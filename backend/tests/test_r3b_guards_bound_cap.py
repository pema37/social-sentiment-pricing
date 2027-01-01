"""
pricing-r3-6, round 2b review (fixed 2026-12-16): a price bound that takes the recommended price
past the rule's max change sends the change to the merchant.

BoundaryEnforcer caps the rule's change at max_change_percent first, and then holds the price
between min_price and max_price, which win (CLAUDE.md: never below min_price or above max_price).
A bound beyond the capped price moves it past the cap: a product at 10.00 with a minimum of 15.00
and a 10 % cap is recommended 15.00, +50 %. Nothing marked such a change: with auto-approve limits
that allowed it, it was applied automatically.

Now RecommendationService stores such a recommendation with requires_approval = True and the
reason in factors["manual_review_required"], in the shape of the volatility flag ({"source": ...}):
{"source": "max_change_exceeded", "bound": "min_price" | "max_price", "change_percent": ...,
"max_change_percent": ...}. A reason already there (a volatile market) is kept, and this one added
to its "also" list. Every automatic apply refuses a flagged recommendation
(ApprovalService._automatic_apply_refusal, BUG-325). A change past the cap by the rounding of the
price to the cent alone is not a bound's (9.99 with a 10 % cap: 10.99, +10.01 %).

Real services on a real AsyncSession (in-memory SQLite through aiosqlite), the real
BoundaryEnforcer; the automatic apply after generation is recorded, not run.
"""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import DateTime
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select

from models.price_history import ChangeReason, PriceHistory
from models.price_recommendation import PriceRecommendation
from models.pricing_rule import PricingRule, RuleAction, RuleType
from models.pricing_settings import PricingSettings
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.sentiment import Sentiment
from models.social_mention import SocialMention
from models.user import User

pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

FLAGGED = "Flagged for manual review: this change needs your review."

TABLES = [
    model.__table__
    for model in (
        User,
        Product,
        PricingRule,
        PricingSettings,
        PriceRecommendation,
        PriceHistory,
        Sentiment,
        SocialMention,
        RecommendationOutcome,
    )
]


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


class _TimestampTZ(SQLITE_DATETIME):
    """DateTime(timezone=True) as Postgres timestamptz behaves: stored in UTC, read back aware."""

    def bind_processor(self, dialect):
        process = super().bind_processor(dialect)

        def to_utc(value):
            if isinstance(value, datetime) and value.tzinfo is not None:
                value = value.astimezone(UTC)
            return process(value)

        return to_utc if self.timezone else process

    def result_processor(self, dialect, coltype):
        process = super().result_processor(dialect, coltype)

        def as_utc(value):
            value = process(value)
            return value if value is None else value.replace(tzinfo=UTC)

        return as_utc if self.timezone else process


# ---------------------------------------------------------------------------
# The services, freshly imported on the real settings
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: everything is loaded on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: everything is loaded on the real core.logging."""


# Everything first-party except models.*: a SQLModel table can be defined only once per process.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {name: module for name, module in sys.modules.items() if name.split(".", 1)[0] in _APPLICATION_PACKAGES}


@pytest.fixture(scope="module")
def app():
    """The pricing services on freshly imported modules (other test files' copies may hold
    their stand-ins); the copies that were loaded before are put back afterwards."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        yield SimpleNamespace(
            recommendations=importlib.import_module("services.pricing.recommendation_service"),
            approval=importlib.import_module("services.pricing.approval_service"),
            ie=importlib.import_module("services.scoring.ie_orchestrator"),
            MarketSignals=importlib.import_module("services.pricing.rule_evaluator").MarketSignals,
        )
    finally:
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def auto_applies(app, monkeypatch):
    """The automatic applies attempted after generation (ApprovalService.auto_approve_and_apply
    is recorded, not run): the ids of the recommendations."""
    attempted = []

    async def auto_approve_and_apply(self, recommendation_id, user_id, **kwargs):
        attempted.append(recommendation_id)

    monkeypatch.setattr(app.approval.ApprovalService, "auto_approve_and_apply", auto_approve_and_apply)
    return attempted


# ---------------------------------------------------------------------------
# The data
# ---------------------------------------------------------------------------


@dataclass
class Shop:
    sessions: async_sessionmaker
    user_id: UUID
    product_id: UUID
    rule_id: UUID

    async def add(self, *rows) -> None:
        async with self.sessions() as db:
            for row in rows:
                db.add(row)
                await db.flush()
            await db.commit()

    async def recommendations(self) -> list[PriceRecommendation]:
        async with self.sessions() as db:
            return list((await db.execute(select(PriceRecommendation))).scalars().all())


async def a_shop(
    sessions,
    *,
    price: str,
    action: RuleAction,
    action_value: str,
    max_change_percent: str = "10",
    rule_bounds: tuple[str | None, str | None] = (None, None),
    product_bounds: tuple[str | None, str | None] = (None, None),
    prices_before: tuple[str, ...] = (),
) -> Shop:
    """
    A merchant whose auto-approval would apply any of these changes (confidence 0.10, +-100 %, no
    daily limit, no blackout hours), a product at `price`, and the merchant's one rule: time-based
    (it always matches), changing the price by `action` `action_value` %, capped at
    `max_change_percent`. Bounds (min, max) on the rule and on the product; `prices_before`: the
    product's earlier prices, one every two days within the last week.
    """
    now = datetime.now(UTC)
    user = User(
        id=uuid4(),
        email=f"owner-{uuid4().hex[:8]}@example.com",
        username=f"owner-{uuid4().hex[:8]}",
        hashed_password="x",
        is_active=True,
    )
    product_min, product_max = (None if bound is None else Decimal(bound) for bound in product_bounds)
    product = Product(
        id=uuid4(),
        user_id=user.id,
        name="Serum",
        sku=f"SKU-{uuid4().hex[:8]}",
        current_price=Decimal(price),
        min_price=product_min,
        max_price=product_max,
        auto_pricing_enabled=True,
        created_at=now,
        updated_at=now,
    )
    rule_min, rule_max = (None if bound is None else Decimal(bound) for bound in rule_bounds)
    rule = PricingRule(
        id=uuid4(),
        user_id=user.id,
        name="The rule",
        rule_type=RuleType.TIME_BASED,
        applies_to_all_products=True,
        action=action,
        action_value=Decimal(action_value),
        max_change_percent=Decimal(max_change_percent),
        min_price=rule_min,
        max_price=rule_max,
        created_at=now,
        updated_at=now,
    )
    settings = PricingSettings(
        user_id=user.id,
        auto_approve_enabled=True,
        auto_approve_min_confidence=Decimal("0.10"),
        auto_approve_max_increase=Decimal("100.00"),
        auto_approve_max_decrease=Decimal("100.00"),
        max_auto_changes_per_day=0,
        # No blackout hours: 0-0 is an empty window (start <= hour < end never holds).
        blackout_hours_start=0,
        blackout_hours_end=0,
        require_approval_above_price=None,
    )
    history = [
        PriceHistory(
            user_id=user.id,
            product_id=product.id,
            old_price=Decimal(price),
            new_price=Decimal(earlier),
            change_percent=Decimal("0.00"),
            change_reason=ChangeReason.MANUAL.value,
            created_at=now - timedelta(days=6 - 2 * number),
        )
        for number, earlier in enumerate(prices_before)
    ]
    shop = Shop(sessions=sessions, user_id=user.id, product_id=product.id, rule_id=rule.id)
    await shop.add(user, product, rule, settings, *history)
    return shop


async def recommend(app, shop: Shop, *, ie_result=None) -> PriceRecommendation | None:
    """RecommendationService._create_rule_based_recommendation() for the product and the rule, as
    generate_recommendation() calls it once the rule has matched (no market signals). The
    Intelligence Environment answers `ie_result`."""
    async with shop.sessions() as db:
        service = app.recommendations.RecommendationService(db)
        service._try_ie_recommendation = AsyncMock(return_value=ie_result)
        product = await db.get(Product, shop.product_id)
        rule = await db.get(PricingRule, shop.rule_id)
        return await service._create_rule_based_recommendation(
            product, shop.user_id, rule, {"rule_type": "time_based"}, app.MarketSignals()
        )


def past_the_cap(bound: str, change: float, cap: float = 10.0) -> dict:
    return {"source": "max_change_exceeded", "bound": bound, "change_percent": change, "max_change_percent": cap}


def first_reason(recommendation: PriceRecommendation) -> dict:
    """The flag without the reasons added to it: changes of 25 % and 50 % also pass the limit on the
    total change (tests/test_total_change_limit.py)."""
    flag = recommendation.factors["manual_review_required"]
    return {key: value for key, value in flag.items() if key != "also"}


# ---------------------------------------------------------------------------
# A bound past the cap
# ---------------------------------------------------------------------------


async def test_a_minimum_past_the_cap_sends_the_change_to_the_merchant(app, sessions, auto_applies):
    """10.00, a minimum of 15.00, a 10 % cap: +50 % (the review's example)."""
    shop = await a_shop(
        sessions, price="10.00", action=RuleAction.INCREASE_PERCENT, action_value="5", rule_bounds=("15.00", None)
    )

    await recommend(app, shop)

    (stored,) = await shop.recommendations()
    assert (stored.recommended_price, stored.change_percent) == (Decimal("15.00"), Decimal("50.00"))
    assert stored.requires_approval is True
    assert first_reason(stored) == past_the_cap("min_price", 50.0)
    assert auto_applies == []


async def test_a_maximum_past_the_cap_sends_the_change_to_the_merchant(app, sessions, auto_applies):
    shop = await a_shop(
        sessions, price="20.00", action=RuleAction.DECREASE_PERCENT, action_value="2", rule_bounds=(None, "15.00")
    )

    await recommend(app, shop)

    (stored,) = await shop.recommendations()
    assert (stored.recommended_price, stored.change_percent) == (Decimal("15.00"), Decimal("-25.00"))
    assert stored.requires_approval is True
    assert first_reason(stored) == past_the_cap("max_price", -25.0)
    assert auto_applies == []


async def test_the_products_own_bound_counts_too(app, sessions, auto_applies):
    """BoundaryEnforcer takes the product's bounds where the rule sets none."""
    shop = await a_shop(
        sessions,
        price="10.00",
        action=RuleAction.INCREASE_PERCENT,
        action_value="5",
        max_change_percent="15",
        product_bounds=("15.00", None),
    )

    await recommend(app, shop)

    (stored,) = await shop.recommendations()
    assert stored.recommended_price == Decimal("15.00")
    assert stored.requires_approval is True
    assert first_reason(stored) == past_the_cap("min_price", 50.0, cap=15.0)


async def test_the_flagged_recommendation_is_refused_by_the_automatic_checks(app, sessions, auto_applies):
    shop = await a_shop(
        sessions, price="10.00", action=RuleAction.INCREASE_PERCENT, action_value="5", rule_bounds=("15.00", None)
    )
    await recommend(app, shop)

    (stored,) = await shop.recommendations()
    async with sessions() as db:
        product = await db.get(Product, shop.product_id)
        assert await app.approval.ApprovalService(db)._automatic_apply_refusal(stored, product) == FLAGGED


# ---------------------------------------------------------------------------
# No bound past the cap
# ---------------------------------------------------------------------------


async def test_a_bound_within_the_cap_sends_nothing_to_the_merchant(app, sessions, auto_applies):
    """10.00 raised 2 %, held at a minimum of 10.50: +5 %, within the 10 % cap."""
    shop = await a_shop(
        sessions, price="10.00", action=RuleAction.INCREASE_PERCENT, action_value="2", rule_bounds=("10.50", None)
    )

    recommendation = await recommend(app, shop)

    (stored,) = await shop.recommendations()
    assert (stored.recommended_price, stored.change_percent) == (Decimal("10.50"), Decimal("5.00"))
    assert stored.requires_approval is False
    assert "manual_review_required" not in stored.factors
    assert auto_applies == [recommendation.id]


async def test_the_cap_alone_sends_nothing_to_the_merchant(app, sessions, auto_applies):
    """A 20 % increase capped at 10 %: no bound moved the price."""
    shop = await a_shop(sessions, price="10.00", action=RuleAction.INCREASE_PERCENT, action_value="20")

    recommendation = await recommend(app, shop)

    (stored,) = await shop.recommendations()
    assert (stored.recommended_price, stored.change_percent) == (Decimal("11.00"), Decimal("10.00"))
    assert "manual_review_required" not in stored.factors
    assert auto_applies == [recommendation.id]


async def test_the_rounding_to_the_cent_is_not_a_bound(app, sessions, auto_applies):
    """9.99 raised 20 %, capped at 10 % (10.989) and rounded to 10.99: +10.01 %, past the cap by
    the rounding alone."""
    shop = await a_shop(sessions, price="9.99", action=RuleAction.INCREASE_PERCENT, action_value="20")

    recommendation = await recommend(app, shop)

    (stored,) = await shop.recommendations()
    assert (stored.recommended_price, stored.change_percent) == (Decimal("10.99"), Decimal("10.01"))
    assert stored.requires_approval is False
    assert "manual_review_required" not in stored.factors
    assert auto_applies == [recommendation.id]


# ---------------------------------------------------------------------------
# With another reason, and on the Intelligence Environment's price
# ---------------------------------------------------------------------------


async def test_the_volatility_flag_is_kept_and_the_bound_added_to_it(app, sessions, auto_applies):
    """8.00, 10.00 and 12.00 within the last week: a price volatility of 0.16, over the 15 %
    threshold, flagged first; the bound's reason is added."""
    shop = await a_shop(
        sessions,
        price="10.00",
        action=RuleAction.INCREASE_PERCENT,
        action_value="5",
        rule_bounds=("15.00", None),
        prices_before=("8.00", "10.00", "12.00"),
    )

    await recommend(app, shop)

    (stored,) = await shop.recommendations()
    flag = stored.factors["manual_review_required"]
    assert {key: flag[key] for key in ("source", "threshold")} == {"source": "market_volatility", "threshold": 0.15}
    assert flag["also"][0] == past_the_cap("min_price", 50.0)
    assert stored.requires_approval is True
    assert auto_applies == []


async def test_a_bound_past_the_cap_on_the_intelligence_environments_price(app, sessions, auto_applies):
    """An allowlisted merchant's IE suggests 10.40; the minimum of 15.00 takes it to +50 %."""
    shop = await a_shop(
        sessions, price="10.00", action=RuleAction.INCREASE_PERCENT, action_value="5", rule_bounds=("15.00", None)
    )
    ie_result = SimpleNamespace(
        status=app.ie.IEStatus.SUCCESS,
        suggested_price=10.40,
        calibrated_confidence=0.55,
        raw_confidence=0.5,
        pipeline_version="test",
        total_duration_ms=3,
        experiment=None,
        calibration=None,
        warnings=[],
        timings=[],
    )

    await recommend(app, shop, ie_result=ie_result)

    (stored,) = await shop.recommendations()
    assert stored.factors["ie_status"] == "success"
    assert stored.recommended_price == Decimal("15.00")
    assert stored.requires_approval is True
    assert first_reason(stored) == past_the_cap("min_price", 50.0)
    assert auto_applies == []
