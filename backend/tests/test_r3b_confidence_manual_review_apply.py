"""
BUG-325 / audit-r2-4 (fixed 2026-12-16): a recommendation flagged for manual review is never
applied without the merchant.

Since 2026-12-16 a recommendation for a product whose price is highly volatile is stored with
requires_approval = True and factors["manual_review_required"] = {"source": ..., ...}
(tests/test_r3b_confidence_generation.py). requires_approval alone holds nothing back after
generation: the hourly batch (ApprovalService.process_auto_approvals) and every other automatic
apply decide from the settings and the product as stored at that moment, through
ApprovalService._automatic_apply_refusal, which read neither the field nor the flag. A flagged
recommendation at 0.90 confidence was applied by the next hourly run.

Now that check refuses a recommendation whose factors carry manual_review_required, whatever the
flag's source or content, with a fixed text ("Flagged for manual review: this change needs your
review."): REQUIRES_REVIEW, the recommendation stays PENDING, no store is called and no price
changes. The merchant's own Approve is not held back. Round 2b's check of the price history at
apply time (tests/test_r2b_apply_volatility.py) stays, and reads what generation reads: the
changes recorded under the product's owner.

As tests/test_r2b_apply_volatility.py: a real AsyncSession (in-memory SQLite through aiosqlite)
with the real services; the store is a stand-in patched onto
EcommercePushService._push_to_platform. Nothing leaves the process.
"""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import DateTime, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select

from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_history import ChangeReason, PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule
from models.pricing_settings import PricingSettings
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.user import User

pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

FLAGGED = "Flagged for manual review: this change needs your review."
VOLATILE = "High price volatility: this change needs your review."

# The flags generation writes (services/pricing/confidence_calculator.py, Volatility.manual_review).
MARKET_FLAG = {"source": "market_volatility", "combined": 0.36, "threshold": 0.15}
PRICE_FLAG = {"source": "price_volatility", "price": 0.16, "threshold": 0.15}

TABLES = [
    model.__table__
    for model in (
        User,
        Product,
        PricingRule,
        PricingSettings,
        PriceRecommendation,
        PriceHistory,
        Integration,
        ProductIntegrationLink,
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
            approval=importlib.import_module("services.pricing.approval_service"),
            recommendations=importlib.import_module("services.pricing.recommendation_service"),
            fallback=importlib.import_module("services.pricing.competitor_fallback"),
            ecommerce_push=importlib.import_module("services.pricing.ecommerce_push_service"),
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


@pytest.fixture(autouse=True)
def price_events(app):
    with patch.object(app.approval, "emit_price_changed", AsyncMock()) as emitted:
        yield emitted


@pytest.fixture
def store(app):
    """The store takes every price; the list of prices pushed to it."""
    pushed = []

    async def push_to_platform(self, product, link, **kwargs):
        pushed.append(product.current_price)
        return {"platform": "shopify", "success": True, "new_price": float(product.current_price)}

    with (
        patch.object(
            app.ecommerce_push.EcommercePushService, "_push_to_platform", autospec=True, side_effect=push_to_platform
        ),
        patch.object(app.ecommerce_push, "decrypt_token", return_value="shpua_fake_token"),
    ):
        yield pushed


@pytest.fixture
def refusals(app, monkeypatch):
    """The answers of the automatic checks (ApprovalService._automatic_apply_refusal), in order:
    a refusal's reason, or None. A test of a refusal checks it was refused for its reason."""
    given = []
    check = app.approval.ApprovalService._automatic_apply_refusal

    async def recorded(self, recommendation, product):
        reason = await check(self, recommendation, product)
        given.append(reason)
        return reason

    monkeypatch.setattr(app.approval.ApprovalService, "_automatic_apply_refusal", recorded)
    return given


# ---------------------------------------------------------------------------
# The data
# ---------------------------------------------------------------------------

_UNSET = object()


@dataclass(frozen=True)
class Seeded:
    user_id: UUID
    product_id: UUID
    rec_id: UUID


async def seed(
    sessions,
    *,
    flag=_UNSET,
    requires_approval: bool = False,
    history=(),
    history_owner: UUID | None = None,
    status=RecommendationStatus.PENDING,
) -> Seeded:
    """
    A merchant with auto-approval on (confidence 0.70, -10 % / +5 %, no daily limit, no blackout
    hours), one product at 40.00 opted in to Auto-Pricing and linked to an active Shopify store,
    and a recommendation made at 40.00: a 2 % decrease to 39.20 at 0.90 confidence, which every
    automatic check passes. `flag`: its factors["manual_review_required"], when given.
    `history`: the product's price changes ((new price, days ago) each), recorded under the
    merchant, or under `history_owner`.
    """
    now = datetime.now(UTC)
    user = User(
        id=uuid4(),
        email=f"owner-{uuid4().hex[:8]}@example.com",
        username=f"owner-{uuid4().hex[:8]}",
        hashed_password="x",
        is_active=True,
    )
    product = Product(
        id=uuid4(),
        user_id=user.id,
        name="Serum",
        sku=f"SKU-{uuid4().hex[:8]}",
        current_price=Decimal("40.00"),
        auto_pricing_enabled=True,
        created_at=now,
        updated_at=now,
    )
    integration = Integration(
        id=uuid4(),
        user_id=user.id,
        platform=EcommercePlatform.SHOPIFY,
        store_url="test-store.myshopify.com",
        status=IntegrationStatus.ACTIVE,
        access_token_encrypted=b"fake-encrypted-token",
        created_at=now,
        updated_at=now,
    )
    link = ProductIntegrationLink(
        id=uuid4(),
        product_id=product.id,
        integration_id=integration.id,
        external_product_id="gid://shopify/Product/1",
        external_variant_id="gid://shopify/ProductVariant/1",
        sync_enabled=True,
        created_at=now,
        updated_at=now,
    )
    settings = PricingSettings(
        user_id=user.id,
        auto_approve_enabled=True,
        auto_approve_min_confidence=Decimal("0.70"),
        auto_approve_max_increase=Decimal("5.00"),
        auto_approve_max_decrease=Decimal("10.00"),
        max_auto_changes_per_day=0,
        # No blackout hours: 0-0 is an empty window (start <= hour < end never holds).
        blackout_hours_start=0,
        blackout_hours_end=0,
        require_approval_above_price=None,
    )
    others = []
    if history_owner is not None:
        others.append(
            User(
                id=history_owner,
                email=f"other-{uuid4().hex[:8]}@example.com",
                username=f"other-{uuid4().hex[:8]}",
                hashed_password="x",
                is_active=True,
            )
        )
    changes = [
        PriceHistory(
            user_id=history_owner or user.id,
            product_id=product.id,
            old_price=Decimal("40.00"),
            new_price=Decimal(new_price),
            change_percent=Decimal("0.00"),
            change_reason=ChangeReason.MANUAL.value,
            created_at=now - timedelta(days=days_ago, minutes=number),
        )
        for number, (new_price, days_ago) in enumerate(history)
    ]
    factors = {"data_source": "rule"}
    if flag is not _UNSET:
        factors["manual_review_required"] = flag
    recommendation = PriceRecommendation(
        id=uuid4(),
        user_id=user.id,
        product_id=product.id,
        current_price=Decimal("40.00"),
        recommended_price=Decimal("39.20"),
        change_percent=Decimal("-2.00"),
        confidence_score=Decimal("0.90"),
        reasoning="Competitors lowered their prices.",
        factors=factors,
        status=status,
        requires_approval=requires_approval,
        valid_until=now + timedelta(days=1),
        created_at=now,
    )
    async with sessions() as db:
        for row in (user, *others, product, integration, link, settings, *changes, recommendation):
            db.add(row)
            await db.flush()
        await db.commit()
    return Seeded(user_id=user.id, product_id=product.id, rec_id=recommendation.id)


async def stored(sessions, seeded: Seeded):
    """(status, note, the product's price, the number of its price changes on record)."""
    async with sessions() as db:
        recommendation = await db.get(PriceRecommendation, seeded.rec_id)
        product = await db.get(Product, seeded.product_id)
        changes = (
            await db.execute(
                select(func.count()).select_from(PriceHistory).where(PriceHistory.product_id == seeded.product_id)
            )
        ).scalar_one()
        return recommendation.status, recommendation.rejection_reason, product.current_price, changes


AUTOMATIC_PATHS = [
    "process_auto_approvals",
    "auto_approve_and_apply",
    "RecommendationService._try_auto_apply",
    "CompetitorFallbackService._try_auto_apply",
    "apply_price(automatic=True)",
]


async def apply_automatically(app, path: str, sessions, seeded: Seeded):
    """Run one automatic apply path, as its callers do; the ApprovalError it raised, if any."""
    async with sessions() as db:
        service = app.approval.ApprovalService(db)
        try:
            if path == "process_auto_approvals":
                applied = await service.process_auto_approvals(seeded.user_id)
                assert service.last_auto_approval_failures == []
                assert [recommendation.id for recommendation in applied] in ([], [seeded.rec_id])
            elif path == "auto_approve_and_apply":
                await service.auto_approve_and_apply(seeded.rec_id, seeded.user_id)
            elif path == "apply_price(automatic=True)":
                await service.apply_price(seeded.rec_id, seeded.user_id, automatic=True)
            else:
                recommendation = await db.get(PriceRecommendation, seeded.rec_id)
                if path == "RecommendationService._try_auto_apply":
                    await app.recommendations.RecommendationService._try_auto_apply(
                        SimpleNamespace(db=db), recommendation, seeded.user_id
                    )
                else:
                    await app.fallback.CompetitorFallbackService(db)._try_auto_apply(
                        recommendation, seeded.user_id, SimpleNamespace(auto_approve_enabled=True)
                    )
        except app.approval.ApprovalError as error:
            return error
    return None


def status_for(path: str) -> RecommendationStatus:
    """apply_price applies an approved recommendation (the stuck-recommendation task's AUTO_APPROVED)."""
    return RecommendationStatus.AUTO_APPROVED if path == "apply_price(automatic=True)" else RecommendationStatus.PENDING


# ---------------------------------------------------------------------------
# The hourly batch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("flag", [MARKET_FLAG, PRICE_FLAG], ids=["market volatility", "price volatility"])
async def test_the_hourly_auto_apply_leaves_a_flagged_recommendation_to_the_merchant(
    app, sessions, store, refusals, flag
):
    """As generation stores it: requires_approval True and the flag. Nothing else holds it back:
    0.90 confidence, a 2 % decrease, a price history with no change in it."""
    seeded = await seed(sessions, flag=flag, requires_approval=True)

    async with sessions() as db:
        service = app.approval.ApprovalService(db)
        applied = await service.process_auto_approvals(seeded.user_id)

    assert applied == []
    assert service.last_auto_approval_failures == []
    assert refusals == [FLAGGED]
    assert store == []
    # Left PENDING, with no failure note, at the price it had; no price change on record.
    assert await stored(sessions, seeded) == (RecommendationStatus.PENDING, None, Decimal("40.00"), 0)


async def test_the_hourly_auto_apply_applies_the_same_recommendation_without_the_flag(app, sessions, store, refusals):
    """The batch decides from the settings as stored now, not from requires_approval: without
    the flag, the recommendation above is applied."""
    seeded = await seed(sessions, requires_approval=True)

    async with sessions() as db:
        applied = await app.approval.ApprovalService(db).process_auto_approvals(seeded.user_id)

    assert [recommendation.id for recommendation in applied] == [seeded.rec_id]
    assert store == [Decimal("39.20")]
    assert await stored(sessions, seeded) == (RecommendationStatus.APPLIED, None, Decimal("39.20"), 1)


# ---------------------------------------------------------------------------
# Every automatic path, whatever the flag says
# ---------------------------------------------------------------------------

FLAGS = [
    pytest.param(MARKET_FLAG, id="market volatility"),
    pytest.param(PRICE_FLAG, id="price volatility"),
    pytest.param({"source": "another_check", "detail": "internal-note-7731"}, id="another source"),
    pytest.param({}, id="no detail"),
    pytest.param(True, id="true"),
    pytest.param("review", id="a text"),
]


@pytest.mark.parametrize("flag", FLAGS)
@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
async def test_a_flagged_recommendation_is_left_for_the_merchant_on_every_automatic_path(
    app, sessions, store, refusals, path, flag
):
    seeded = await seed(sessions, flag=flag, status=status_for(path))

    error = await apply_automatically(app, path, sessions, seeded)

    if path in ("auto_approve_and_apply", "apply_price(automatic=True)"):
        # The fixed text: nothing of the flag's content.
        assert error is not None and (error.error_code, error.message) == ("REQUIRES_REVIEW", FLAGGED), error
    else:
        assert error is None
    assert refusals == [FLAGGED]
    assert store == []
    # Left PENDING for the merchant (apply_price sends an AUTO_APPROVED one back), no note.
    assert await stored(sessions, seeded) == (RecommendationStatus.PENDING, None, Decimal("40.00"), 0)


@pytest.mark.parametrize("flag", [_UNSET, None, False], ids=["no flag", "null", "false"])
@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
async def test_a_recommendation_that_is_not_flagged_is_applied_automatically(app, sessions, store, path, flag):
    seeded = await seed(sessions, flag=flag, status=status_for(path))

    assert await apply_automatically(app, path, sessions, seeded) is None

    assert store == [Decimal("39.20")]
    assert await stored(sessions, seeded) == (RecommendationStatus.APPLIED, None, Decimal("39.20"), 1)


@pytest.mark.parametrize("factors", [None, [], "text"], ids=["null", "a list", "a text"])
async def test_factors_that_are_not_an_object_carry_no_flag(app, sessions, store, factors):
    seeded = await seed(sessions)
    async with sessions() as db:
        recommendation = await db.get(PriceRecommendation, seeded.rec_id)
        product = await db.get(Product, seeded.product_id)
        recommendation.factors = factors

        assert await app.approval.ApprovalService(db)._automatic_apply_refusal(recommendation, product) is None


# ---------------------------------------------------------------------------
# The merchant
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("flag", [MARKET_FLAG, PRICE_FLAG], ids=["market volatility", "price volatility"])
async def test_the_merchants_own_approval_applies_a_flagged_recommendation(app, sessions, store, flag):
    seeded = await seed(sessions, flag=flag, requires_approval=True)

    async with sessions() as db:
        applied = await app.approval.ApprovalService(db).auto_approve_and_apply(
            seeded.rec_id, seeded.user_id, automatic=False
        )
        assert applied.status == RecommendationStatus.APPLIED
        # The flag stays on the record of what was applied.
        assert applied.factors["manual_review_required"] == flag

    assert store == [Decimal("39.20")]
    assert await stored(sessions, seeded) == (RecommendationStatus.APPLIED, None, Decimal("39.20"), 1)
    # The change is on the audit record, as the merchant's.
    async with sessions() as db:
        (change,) = (
            (await db.execute(select(PriceHistory).where(PriceHistory.product_id == seeded.product_id))).scalars().all()
        )
    assert (change.user_id, change.old_price, change.new_price) == (seeded.user_id, Decimal("40.00"), Decimal("39.20"))
    assert (change.change_reason, change.recommendation_id) == (
        ChangeReason.RECOMMENDATION_APPLIED.value,
        seeded.rec_id,
    )


# ---------------------------------------------------------------------------
# Round 2b's check of the price history, kept
# ---------------------------------------------------------------------------

# 30.00, 50.00, 70.00 within the last week: a coefficient of variation of 0.33.
SWINGING = (("30.00", 6), ("50.00", 4), ("70.00", 2))


@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
async def test_a_price_that_became_volatile_after_generation_is_still_held_back(app, sessions, store, refusals, path):
    """Not flagged when it was generated; the price has swung since. The check at apply time
    (round 2b, pricing-r3-5) measures the history as it is now."""
    seeded = await seed(sessions, history=SWINGING, status=status_for(path))

    error = await apply_automatically(app, path, sessions, seeded)

    if path in ("auto_approve_and_apply", "apply_price(automatic=True)"):
        assert error is not None and (error.error_code, error.message) == ("REQUIRES_REVIEW", VOLATILE), error
    else:
        assert error is None
    assert refusals == [VOLATILE]
    assert store == []
    assert await stored(sessions, seeded) == (RecommendationStatus.PENDING, None, Decimal("40.00"), 3)


async def test_the_check_at_apply_time_reads_the_owners_price_history(app, sessions, store, refusals):
    """As the calculator reads it at generation: the product's changes recorded under its owner
    (every writer of PriceHistory records the owner). Rows under another merchant's id are not
    this product's history."""
    seeded = await seed(sessions, history=SWINGING, history_owner=uuid4())

    async with sessions() as db:
        applied = await app.approval.ApprovalService(db).process_auto_approvals(seeded.user_id)

    assert [recommendation.id for recommendation in applied] == [seeded.rec_id]
    assert refusals == [None, None]  # the batch's own check, then auto_approve_and_apply's
    assert store == [Decimal("39.20")]


async def test_both_checks_measure_volatility_with_one_threshold(app):
    """The flag written at generation and the check at apply time share the calculator's 15 %."""
    confidence = importlib.import_module("services.pricing.confidence_calculator")

    assert confidence.ConfidenceCalculator.HIGH_VOLATILITY_THRESHOLD == Decimal("0.15")
    at_threshold = confidence.Volatility(price=Decimal("0.15"))
    below = confidence.Volatility(price=Decimal("0.14"))
    assert at_threshold.manual_review() == {"source": "price_volatility", "price": 0.15, "threshold": 0.15}
    assert below.manual_review() is None
