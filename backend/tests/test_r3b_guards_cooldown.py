"""
Review C1, C-M1 and E2 (fixed 2026-12-16): the merchant's global cooldown is enforced per product.

PricingSettings.global_cooldown_hours (24 by default; "Minimum time between price changes for the
same product", the settings page said) was stored and shown, and read by nothing. A price the
merchant rejected came back at the next hourly run (through the competitor fallback, or a rule
whose own cooldown had passed), and different rules could change one product several times a day.

Now, with a cooldown of N hours (0, None or a negative value: none):

  (a) No automatic apply (ApprovalService._automatic_apply_refusal: the hourly batch, the
      auto-apply after generation, apply_price(automatic=True)) while the product's last price
      change made through ActualPrice is younger than N hours. Which changes count is read from
      the PriceHistory change reason: recommendation_applied, manual, competitor_response,
      scheduled and rollback. A price read from the store (sync), a product import (import) and
      a product's first price (initial) do not. Nor (2026-12-21) within N hours after the
      merchant rejected a recommendation for the product: what the merchant's own Generate
      creates then waits for the merchant. The refusal is the quiet kind (REQUIRES_REVIEW: the
      recommendation stays PENDING, no failure note), like the blackout window. The merchant's
      own Approve is never refused.
  (b) Scheduled generation (the hourly run, the competitor-price check) creates no
      recommendation for the product within N hours after the merchant rejected one for it, or
      after a price change made through ActualPrice: on the rule path and on the competitor
      fallback. A generation the merchant starts (generate_recommendation(...,
      requested_by_merchant=True): the Generate buttons, tests/test_r3b_guards_generate_routes.py)
      is not held back, and what it creates is still not applied automatically inside the
      cooldown (a).

Real services on a real AsyncSession (in-memory SQLite through aiosqlite); the store is a
stand-in patched onto EcommercePushService._push_to_platform, and no price is read from a store.
Nothing leaves the process.
"""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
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

from models.competitor import Competitor
from models.competitor_product import CompetitorProduct
from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_history import ChangeReason, PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule, RuleAction, RuleType
from models.pricing_settings import PricingSettings
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.sentiment import Sentiment
from models.social_mention import SocialMention
from models.user import User
from tests.hourly_run import run_hourly

pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

PENDING, APPLIED = RecommendationStatus.PENDING, RecommendationStatus.APPLIED

# The refusal of an automatic apply inside the default cooldown of 24 hours.
COOLDOWN = "Global cooldown: this product's price was changed less than 24 hours ago."
# The same, after the merchant's rejection of a recommendation for the product.
COOLDOWN_AFTER_REJECTION = "Global cooldown: a recommendation for this product was rejected less than 24 hours ago."

# The PriceHistory reasons of a price change made through ActualPrice, and the others.
COUNTED = [
    ChangeReason.RECOMMENDATION_APPLIED,
    ChangeReason.MANUAL,
    ChangeReason.COMPETITOR_RESPONSE,
    ChangeReason.SCHEDULED,
    ChangeReason.ROLLBACK,
]
NOT_COUNTED = [ChangeReason.SYNC, ChangeReason.IMPORT, ChangeReason.INITIAL]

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
        Competitor,
        CompetitorProduct,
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


# Everything first-party except models.* (a SQLModel table can be defined only once per process)
# and workers.* (one Celery application per process: see pricing_tasks).
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services")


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
            price_sync=importlib.import_module("services.pricing.price_sync_service"),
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


@pytest.fixture(autouse=True)
def no_store_reads(app):
    """Generation starts by reading the product's price from its store: no store is read here."""
    with patch.object(app.price_sync.PriceSyncService, "get_live_price", AsyncMock(return_value=None)):
        yield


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
    a refusal's reason, or None."""
    given = []
    check = app.approval.ApprovalService._automatic_apply_refusal

    async def recorded(self, recommendation, product):
        reason = await check(self, recommendation, product)
        given.append(reason)
        return reason

    monkeypatch.setattr(app.approval.ApprovalService, "_automatic_apply_refusal", recorded)
    return given


@pytest.fixture
def pricing_tasks(app, sessions, monkeypatch):
    """workers.tasks.pricing_tasks on the test database, with this file's services. (workers.* stay
    loaded from one test file to the next while services.* are loaded again, so the module may
    hold another file's copies.)"""
    module = importlib.import_module("workers.tasks.pricing_tasks")
    monkeypatch.setattr(module, "get_task_session_maker", lambda: sessions)
    monkeypatch.setattr(module, "RecommendationService", app.recommendations.RecommendationService)
    monkeypatch.setattr(module, "ApprovalService", app.approval.ApprovalService)
    monkeypatch.setattr(module, "ApprovalError", app.approval.ApprovalError)  # its except clause names it
    return module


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
    rule_id: UUID | None = None

    async def add(self, *rows) -> None:
        async with self.sessions() as db:
            for row in rows:
                db.add(row)
                await db.flush()
            await db.commit()

    async def settings(self, **values) -> None:
        """Change the merchant's pricing settings."""
        async with self.sessions() as db:
            query = select(PricingSettings).where(PricingSettings.user_id == self.user_id)
            stored_settings = (await db.execute(query)).scalars().one()
            for name, value in values.items():
                setattr(stored_settings, name, value)
            await db.commit()

    async def price_change(self, reason: ChangeReason, hours_ago: float, *, product_id: UUID | None = None) -> None:
        """A change of the product's price to 40.00 (from 41.00), `hours_ago`, for `reason`,
        recorded under the merchant (as every writer of PriceHistory records the owner)."""
        await self.add(
            PriceHistory(
                user_id=self.user_id,
                product_id=product_id or self.product_id,
                old_price=Decimal("41.00"),
                new_price=Decimal("40.00"),
                change_percent=Decimal("-2.44"),
                change_reason=reason.value,
                created_at=datetime.now(UTC) - timedelta(hours=hours_ago),
            )
        )

    async def recommendation(
        self, status: RecommendationStatus = PENDING, *, reviewed_hours_ago: float | None = None, **values
    ) -> UUID:
        """A recommendation made at 40.00: a 2 % decrease to 39.20 at 0.90 confidence, which every
        automatic check but the cooldown passes. Rejected `reviewed_hours_ago`, when given."""
        now = datetime.now(UTC)
        fields = {
            "id": uuid4(),
            "user_id": self.user_id,
            "product_id": self.product_id,
            "current_price": Decimal("40.00"),
            "recommended_price": Decimal("39.20"),
            "change_percent": Decimal("-2.00"),
            "confidence_score": Decimal("0.90"),
            "reasoning": "Competitors lowered their prices.",
            "factors": {"data_source": "rule"},
            "status": status,
            "requires_approval": False,
            "valid_until": now + timedelta(days=1),
            "created_at": now if reviewed_hours_ago is None else now - timedelta(hours=reviewed_hours_ago + 1),
        }
        recommendation = PriceRecommendation(**{**fields, **values})
        if reviewed_hours_ago is not None:
            recommendation.reviewed_by = self.user_id
            recommendation.reviewed_at = now - timedelta(hours=reviewed_hours_ago)
        await self.add(recommendation)
        return recommendation.id

    async def rejection(self, hours_ago: float, path: str) -> UUID:
        """The merchant's rejection, `hours_ago`, of a recommendation for the product: the rule's
        (`path` "rule"), else the competitor fallback's."""
        values = {"triggered_rule_id": self.rule_id} if path == "rule" else {}
        return await self.recommendation(
            RecommendationStatus.REJECTED, reviewed_hours_ago=hours_ago, rejection_reason="Too low", **values
        )

    async def rule(self, *, last_triggered_hours_ago: float | None = None) -> None:
        """The merchant's one rule: time-based with no days or hours (it always matches), lowering
        the price by 2 %, with its own cooldown of 1 hour. Last triggered `last_triggered_hours_ago`."""
        now = datetime.now(UTC)
        self.rule_id = uuid4()
        await self.add(
            PricingRule(
                id=self.rule_id,
                user_id=self.user_id,
                name="Every hour",
                rule_type=RuleType.TIME_BASED,
                applies_to_all_products=True,
                action=RuleAction.DECREASE_PERCENT,
                action_value=Decimal("2.00"),
                cooldown_hours=1,
                last_triggered_at=None
                if last_triggered_hours_ago is None
                else now - timedelta(hours=last_triggered_hours_ago),
                created_at=now - timedelta(days=7),
                updated_at=now - timedelta(days=7),
            )
        )

    async def competitor_price(self, price: str) -> None:
        """A competitor selling the product at `price`."""
        competitor_id = uuid4()
        await self.add(
            Competitor(id=competitor_id, user_id=self.user_id, name="Rival"),
            CompetitorProduct(
                product_id=self.product_id,
                competitor_id=competitor_id,
                competitor_product_name="Their serum",
                competitor_product_url="https://rival.example/serum",
                current_price=Decimal(price),
            ),
        )

    async def recommendations(self) -> list[PriceRecommendation]:
        async with self.sessions() as db:
            query = select(PriceRecommendation).order_by(PriceRecommendation.created_at)
            return list((await db.execute(query)).scalars().all())

    async def stored(self, recommendation_id: UUID):
        """(status, note, the product's price, the number of its price changes on record)."""
        async with self.sessions() as db:
            recommendation = await db.get(PriceRecommendation, recommendation_id)
            product = await db.get(Product, self.product_id)
            changes = (
                await db.execute(
                    select(func.count()).select_from(PriceHistory).where(PriceHistory.product_id == self.product_id)
                )
            ).scalar_one()
            return recommendation.status, recommendation.rejection_reason, product.current_price, changes


async def a_shop(sessions, **settings_values) -> Shop:
    """
    A merchant with auto-approval on (confidence 0.70, -10 % / +5 %, no daily limit, no blackout
    hours; the default global cooldown of 24 hours unless `settings_values` say otherwise), and
    one product at 40.00 opted in to Auto-Pricing and linked to an active Shopify store.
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
        **{
            "user_id": user.id,
            "auto_approve_enabled": True,
            "auto_approve_min_confidence": Decimal("0.70"),
            "auto_approve_max_increase": Decimal("5.00"),
            "auto_approve_max_decrease": Decimal("10.00"),
            "max_auto_changes_per_day": 0,
            # No blackout hours: 0-0 is an empty window (start <= hour < end never holds).
            "blackout_hours_start": 0,
            "blackout_hours_end": 0,
            "require_approval_above_price": None,
            **settings_values,
        }
    )
    shop = Shop(sessions=sessions, user_id=user.id, product_id=product.id)
    await shop.add(user, product, integration, link, settings)
    return shop


# ---------------------------------------------------------------------------
# (a) The automatic applies
# ---------------------------------------------------------------------------

AUTOMATIC_PATHS = [
    "process_auto_approvals",
    "auto_approve_and_apply",
    "RecommendationService._try_auto_apply",
    "CompetitorFallbackService._try_auto_apply",
    "apply_price(automatic=True)",
]


def status_for(path: str) -> RecommendationStatus:
    """apply_price applies an approved recommendation (the stuck-recommendation task's AUTO_APPROVED)."""
    return RecommendationStatus.AUTO_APPROVED if path == "apply_price(automatic=True)" else PENDING


async def apply_automatically(app, path: str, shop: Shop, recommendation_id: UUID):
    """Run one automatic apply path, as its callers do; the ApprovalError it raised, if any."""
    async with shop.sessions() as db:
        service = app.approval.ApprovalService(db)
        try:
            if path == "process_auto_approvals":
                applied = await service.process_auto_approvals(shop.user_id)
                assert service.last_auto_approval_failures == []
                assert [recommendation.id for recommendation in applied] in ([], [recommendation_id])
            elif path == "auto_approve_and_apply":
                await service.auto_approve_and_apply(recommendation_id, shop.user_id)
            elif path == "apply_price(automatic=True)":
                await service.apply_price(recommendation_id, shop.user_id, automatic=True)
            else:
                recommendation = await db.get(PriceRecommendation, recommendation_id)
                if path == "RecommendationService._try_auto_apply":
                    await app.recommendations.RecommendationService._try_auto_apply(
                        SimpleNamespace(db=db), recommendation, shop.user_id
                    )
                else:
                    await app.fallback.CompetitorFallbackService(db)._try_auto_apply(
                        recommendation, shop.user_id, SimpleNamespace(auto_approve_enabled=True)
                    )
        except app.approval.ApprovalError as error:
            return error
    return None


def refused_quietly(path: str, error, refusal: str = COOLDOWN) -> bool:
    """The quiet refusal: REQUIRES_REVIEW where the path raises, nothing where it does not."""
    if path in ("auto_approve_and_apply", "apply_price(automatic=True)"):
        return error is not None and (error.error_code, error.message) == ("REQUIRES_REVIEW", refusal)
    return error is None


@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
async def test_inside_the_cooldown_no_automatic_path_applies_a_change(app, sessions, store, refusals, path):
    """ActualPrice applied a recommendation for the product 2 hours ago (24 hours of cooldown)."""
    shop = await a_shop(sessions)
    await shop.price_change(ChangeReason.RECOMMENDATION_APPLIED, hours_ago=2)
    recommendation_id = await shop.recommendation(status_for(path))

    error = await apply_automatically(app, path, shop, recommendation_id)

    assert refused_quietly(path, error), error
    assert refusals == [COOLDOWN]
    assert store == []
    # Left PENDING for the merchant (apply_price sends an AUTO_APPROVED one back), no note.
    assert await shop.stored(recommendation_id) == (PENDING, None, Decimal("40.00"), 1)


@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
async def test_after_the_cooldown_the_change_is_applied_automatically(app, sessions, store, path):
    shop = await a_shop(sessions)
    await shop.price_change(ChangeReason.RECOMMENDATION_APPLIED, hours_ago=25)
    recommendation_id = await shop.recommendation(status_for(path))

    assert await apply_automatically(app, path, shop, recommendation_id) is None

    assert store == [Decimal("39.20")]
    assert await shop.stored(recommendation_id) == (APPLIED, None, Decimal("39.20"), 2)


@pytest.mark.parametrize("reason", COUNTED, ids=[reason.value for reason in COUNTED])
async def test_every_change_made_through_actualprice_starts_the_cooldown(app, sessions, store, refusals, reason):
    shop = await a_shop(sessions)
    await shop.price_change(reason, hours_ago=2)
    recommendation_id = await shop.recommendation()

    async with sessions() as db:
        applied = await app.approval.ApprovalService(db).process_auto_approvals(shop.user_id)

    assert applied == []
    assert refusals == [COOLDOWN]
    assert store == []
    assert await shop.stored(recommendation_id) == (PENDING, None, Decimal("40.00"), 1)


@pytest.mark.parametrize("reason", NOT_COUNTED, ids=[reason.value for reason in NOT_COUNTED])
async def test_store_sync_import_and_first_price_rows_start_no_cooldown(app, sessions, store, refusals, reason):
    """A price read from the store (sync) is not a change ActualPrice made; nor is an import or a
    product's first price."""
    shop = await a_shop(sessions)
    await shop.price_change(reason, hours_ago=1)
    recommendation_id = await shop.recommendation()

    async with sessions() as db:
        applied = await app.approval.ApprovalService(db).process_auto_approvals(shop.user_id)

    assert [recommendation.id for recommendation in applied] == [recommendation_id]
    assert refusals == [None, None]  # the batch's own check, then auto_approve_and_apply's
    assert store == [Decimal("39.20")]


async def test_a_change_to_another_product_starts_no_cooldown_for_this_one(app, sessions, store, refusals):
    shop = await a_shop(sessions)
    now = datetime.now(UTC)
    other = Product(
        id=uuid4(),
        user_id=shop.user_id,
        name="Cleanser",
        sku=f"SKU-{uuid4().hex[:8]}",
        current_price=Decimal("40.00"),
        created_at=now,
        updated_at=now,
    )
    await shop.add(other)
    await shop.price_change(ChangeReason.RECOMMENDATION_APPLIED, hours_ago=1, product_id=other.id)
    recommendation_id = await shop.recommendation()

    async with sessions() as db:
        applied = await app.approval.ApprovalService(db).process_auto_approvals(shop.user_id)

    assert [recommendation.id for recommendation in applied] == [recommendation_id]
    assert store == [Decimal("39.20")]


COOLDOWN_SETTINGS = [
    # (global_cooldown_hours, the last change, hours ago, refused)
    pytest.param(6, 5, True, id="6 hours, changed 5 hours ago"),
    pytest.param(6, 7, False, id="6 hours, changed 7 hours ago"),
    pytest.param(0, 0.1, False, id="no cooldown (0)"),
    pytest.param(-5, 0.1, False, id="a negative cooldown is none"),
    pytest.param(10**9, 24 * 365, True, id="a cooldown past any date is held at its cap"),
]


@pytest.mark.parametrize(("hours", "changed_hours_ago", "refused"), COOLDOWN_SETTINGS)
async def test_the_merchants_setting_decides_the_cooldown(
    app, sessions, store, refusals, hours, changed_hours_ago, refused
):
    shop = await a_shop(sessions, global_cooldown_hours=hours)
    await shop.price_change(ChangeReason.RECOMMENDATION_APPLIED, hours_ago=changed_hours_ago)
    recommendation_id = await shop.recommendation()

    async with sessions() as db:
        applied = await app.approval.ApprovalService(db).process_auto_approvals(shop.user_id)

    if refused:
        assert applied == []
        (reason,) = refusals
        assert reason.startswith("Global cooldown: this product's price was changed less than ")
        assert await shop.stored(recommendation_id) == (PENDING, None, Decimal("40.00"), 1)
    else:
        assert [recommendation.id for recommendation in applied] == [recommendation_id]
        assert store == [Decimal("39.20")]


async def test_the_refusal_names_the_merchants_cooldown(app, sessions, store, refusals):
    shop = await a_shop(sessions, global_cooldown_hours=6)
    await shop.price_change(ChangeReason.MANUAL, hours_ago=5)
    recommendation_id = await shop.recommendation()

    error = await apply_automatically(app, "auto_approve_and_apply", shop, recommendation_id)

    assert (error.error_code, error.message) == (
        "REQUIRES_REVIEW",
        "Global cooldown: this product's price was changed less than 6 hours ago.",
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(24, timedelta(hours=24), id="24"),
        pytest.param(Decimal("1.5"), timedelta(hours=1.5), id="1.5"),
        pytest.param(0, None, id="0"),
        pytest.param(None, None, id="None"),
        pytest.param(-3, None, id="negative"),
        pytest.param(float("nan"), None, id="nan"),
        pytest.param(float("inf"), None, id="infinite"),
        pytest.param(True, None, id="a boolean"),
        pytest.param("24", timedelta(hours=24), id="a numeric text"),
        pytest.param(MagicMock(), None, id="no number"),
    ],
)
def test_the_cooldown_read_from_the_settings(app, value, expected):
    assert app.approval.global_cooldown(SimpleNamespace(global_cooldown_hours=value)) == expected


def test_no_settings_means_no_cooldown(app):
    assert app.approval.global_cooldown(None) is None


# ---------------------------------------------------------------------------
# (a) The merchant
# ---------------------------------------------------------------------------


async def test_the_merchants_own_approval_inside_the_cooldown_is_applied(app, sessions, store, refusals):
    shop = await a_shop(sessions)
    await shop.price_change(ChangeReason.RECOMMENDATION_APPLIED, hours_ago=1)
    recommendation_id = await shop.recommendation()

    async with sessions() as db:
        applied = await app.approval.ApprovalService(db).auto_approve_and_apply(
            recommendation_id, shop.user_id, automatic=False
        )
        assert applied.status == APPLIED

    assert refusals == []  # the automatic checks are not the merchant's
    assert store == [Decimal("39.20")]
    assert await shop.stored(recommendation_id) == (APPLIED, None, Decimal("39.20"), 2)


async def test_the_merchants_approve_then_apply_inside_the_cooldown_is_applied(app, sessions, store, refusals):
    shop = await a_shop(sessions)
    await shop.price_change(ChangeReason.MANUAL, hours_ago=1)
    recommendation_id = await shop.recommendation()

    async with sessions() as db:
        service = app.approval.ApprovalService(db)
        await service.approve(recommendation_id, shop.user_id)
        applied = await service.apply_price(recommendation_id, shop.user_id)
        assert applied.status == APPLIED

    assert refusals == []
    assert store == [Decimal("39.20")]


# ---------------------------------------------------------------------------
# (a) After the merchant's rejection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
async def test_inside_the_cooldown_after_a_rejection_no_automatic_path_applies_a_change(
    app, sessions, store, refusals, path
):
    """The merchant rejected a recommendation for the product 2 hours ago (24 hours of cooldown);
    ActualPrice changed no price. A rejected price must not come back through an automatic apply
    (review E2): a recommendation made since then waits for the merchant."""
    shop = await a_shop(sessions)
    await shop.rejection(hours_ago=2, path="competitor fallback")
    recommendation_id = await shop.recommendation(status_for(path))

    error = await apply_automatically(app, path, shop, recommendation_id)

    assert refused_quietly(path, error, COOLDOWN_AFTER_REJECTION), error
    assert refusals == [COOLDOWN_AFTER_REJECTION]
    assert store == []
    # Left PENDING for the merchant (apply_price sends an AUTO_APPROVED one back), no note.
    assert await shop.stored(recommendation_id) == (PENDING, None, Decimal("40.00"), 0)


@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
async def test_after_the_cooldown_a_rejection_holds_no_automatic_apply_back(app, sessions, store, path):
    shop = await a_shop(sessions)
    await shop.rejection(hours_ago=25, path="competitor fallback")
    recommendation_id = await shop.recommendation(status_for(path))

    assert await apply_automatically(app, path, shop, recommendation_id) is None

    assert store == [Decimal("39.20")]
    assert await shop.stored(recommendation_id) == (APPLIED, None, Decimal("39.20"), 1)


@pytest.mark.parametrize(
    ("hours", "rejected_hours_ago", "refused"),
    [
        pytest.param(6, 5, True, id="6 hours, rejected 5 hours ago"),
        pytest.param(6, 7, False, id="6 hours, rejected 7 hours ago"),
        pytest.param(0, 0.1, False, id="no cooldown (0)"),
    ],
)
async def test_the_merchants_setting_decides_how_long_a_rejection_holds_automatic_applies_back(
    app, sessions, store, refusals, hours, rejected_hours_ago, refused
):
    shop = await a_shop(sessions, global_cooldown_hours=hours)
    await shop.rejection(hours_ago=rejected_hours_ago, path="competitor fallback")
    recommendation_id = await shop.recommendation()

    async with sessions() as db:
        applied = await app.approval.ApprovalService(db).process_auto_approvals(shop.user_id)

    if refused:
        assert applied == []
        assert refusals == ["Global cooldown: a recommendation for this product was rejected less than 6 hours ago."]
        assert await shop.stored(recommendation_id) == (PENDING, None, Decimal("40.00"), 0)
    else:
        assert [recommendation.id for recommendation in applied] == [recommendation_id]
        assert store == [Decimal("39.20")]


@pytest.mark.parametrize("status", [status for status in RecommendationStatus if status.name != "REJECTED"])
async def test_only_a_rejection_counts_as_one(app, sessions, status):
    """Not what expired, was approved or was applied in the same hours."""
    shop = await a_shop(sessions)
    await shop.recommendation(status, reviewed_hours_ago=1)
    asked = shop.product_id, shop.user_id, datetime.now(UTC) - timedelta(hours=24)

    async with sessions() as db:
        assert await app.approval.rejected_since(db, *asked) is False
    await shop.rejection(hours_ago=1, path="competitor fallback")
    async with sessions() as db:
        assert await app.approval.rejected_since(db, *asked) is True


async def test_another_products_rejection_holds_no_automatic_apply_back(app, sessions, store, refusals):
    shop = await a_shop(sessions)
    now = datetime.now(UTC)
    other = Product(
        id=uuid4(),
        user_id=shop.user_id,
        name="Cleanser",
        sku=f"SKU-{uuid4().hex[:8]}",
        current_price=Decimal("40.00"),
        created_at=now,
        updated_at=now,
    )
    await shop.add(other)
    await shop.recommendation(RecommendationStatus.REJECTED, reviewed_hours_ago=1, product_id=other.id)
    recommendation_id = await shop.recommendation()

    async with sessions() as db:
        applied = await app.approval.ApprovalService(db).process_auto_approvals(shop.user_id)

    assert [recommendation.id for recommendation in applied] == [recommendation_id]
    assert store == [Decimal("39.20")]


async def test_the_merchants_own_approval_after_a_rejection_is_applied(app, sessions, store, refusals):
    shop = await a_shop(sessions)
    await shop.rejection(hours_ago=1, path="competitor fallback")
    recommendation_id = await shop.recommendation()

    async with sessions() as db:
        applied = await app.approval.ApprovalService(db).auto_approve_and_apply(
            recommendation_id, shop.user_id, automatic=False
        )
        assert applied.status == APPLIED

    assert refusals == []  # the automatic checks are not the merchant's
    assert store == [Decimal("39.20")]
    assert await shop.stored(recommendation_id) == (APPLIED, None, Decimal("39.20"), 1)


# ---------------------------------------------------------------------------
# (b) Generation
# ---------------------------------------------------------------------------

GENERATION_PATHS = ["rule", "competitor fallback"]
# What each path recommends for the product at 40.00: the rule's 2 % decrease; the fallback's
# 5 % increase towards a competitor at 60.00.
RECOMMENDED = {"rule": Decimal("39.20"), "competitor fallback": Decimal("42.00")}


async def ready_to_recommend(shop: Shop, path: str, *, rule_triggered_hours_ago: float = 2) -> None:
    """What `path` needs to recommend a price: the rule (its own cooldown of 1 hour passed), or a
    competitor's price and no rule."""
    if path == "rule":
        await shop.rule(last_triggered_hours_ago=rule_triggered_hours_ago)
    else:
        await shop.competitor_price("60.00")


async def generate(app, shop: Shop, **kwargs):
    """RecommendationService.generate_recommendation() for the product, as its callers call it."""
    async with shop.sessions() as db:
        product = await db.get(Product, shop.product_id)
        return await app.recommendations.RecommendationService(db).generate_recommendation(
            product, shop.user_id, **kwargs
        )


async def new_recommendations(shop: Shop, before: set[UUID]) -> list[PriceRecommendation]:
    return [recommendation for recommendation in await shop.recommendations() if recommendation.id not in before]


@pytest.mark.parametrize("path", GENERATION_PATHS)
async def test_scheduled_generation_creates_nothing_after_a_rejection_inside_the_cooldown(
    app, sessions, auto_applies, path
):
    """The rejected price came back at the next hourly run (review E2)."""
    shop = await a_shop(sessions)
    await ready_to_recommend(shop, path)
    rejected = await shop.rejection(hours_ago=2, path=path)

    assert await generate(app, shop) is None

    assert await new_recommendations(shop, {rejected}) == []
    assert auto_applies == []


@pytest.mark.parametrize(
    "reason", [ChangeReason.RECOMMENDATION_APPLIED, ChangeReason.MANUAL], ids=["applied", "manual"]
)
@pytest.mark.parametrize("path", GENERATION_PATHS)
async def test_scheduled_generation_creates_nothing_after_a_change_inside_the_cooldown(
    app, sessions, auto_applies, path, reason
):
    shop = await a_shop(sessions)
    await ready_to_recommend(shop, path)
    await shop.price_change(reason, hours_ago=2)

    assert await generate(app, shop) is None

    assert await shop.recommendations() == []


@pytest.mark.parametrize("event", ["rejection", "applied change"])
@pytest.mark.parametrize("path", GENERATION_PATHS)
async def test_scheduled_generation_after_the_cooldown_creates_the_recommendation(
    app, sessions, auto_applies, path, event
):
    shop = await a_shop(sessions)
    await ready_to_recommend(shop, path, rule_triggered_hours_ago=25)
    before = set()
    if event == "rejection":
        before.add(await shop.rejection(hours_ago=25, path=path))
    else:
        await shop.price_change(ChangeReason.RECOMMENDATION_APPLIED, hours_ago=25)

    recommendation = await generate(app, shop)

    assert recommendation is not None
    (created,) = await new_recommendations(shop, before)
    assert (created.status, created.recommended_price) == (PENDING, RECOMMENDED[path])


@pytest.mark.parametrize("reason", NOT_COUNTED, ids=[reason.value for reason in NOT_COUNTED])
@pytest.mark.parametrize("path", GENERATION_PATHS)
async def test_store_sync_rows_hold_no_generation_back(app, sessions, auto_applies, path, reason):
    shop = await a_shop(sessions)
    await ready_to_recommend(shop, path)
    await shop.price_change(reason, hours_ago=1)

    assert await generate(app, shop) is not None

    (created,) = await shop.recommendations()
    assert created.recommended_price == RECOMMENDED[path]


@pytest.mark.parametrize(
    ("hours", "changed_hours_ago", "held_back"),
    [
        pytest.param(6, 5, True, id="6 hours, changed 5 hours ago"),
        pytest.param(6, 7, False, id="6 hours, changed 7 hours ago"),
        pytest.param(0, 0.1, False, id="no cooldown (0)"),
    ],
)
async def test_the_merchants_setting_decides_how_long_generation_is_held_back(
    app, sessions, auto_applies, hours, changed_hours_ago, held_back
):
    shop = await a_shop(sessions, global_cooldown_hours=hours)
    await ready_to_recommend(shop, "competitor fallback")
    await shop.price_change(ChangeReason.RECOMMENDATION_APPLIED, hours_ago=changed_hours_ago)

    recommendation = await generate(app, shop)

    assert (recommendation is None) is held_back
    assert len(await shop.recommendations()) == (0 if held_back else 1)


async def test_another_products_rejection_holds_nothing_back(app, sessions, auto_applies):
    shop = await a_shop(sessions)
    await ready_to_recommend(shop, "competitor fallback")
    now = datetime.now(UTC)
    other = Product(
        id=uuid4(),
        user_id=shop.user_id,
        name="Cleanser",
        sku=f"SKU-{uuid4().hex[:8]}",
        current_price=Decimal("40.00"),
        created_at=now,
        updated_at=now,
    )
    await shop.add(other)
    rejected = await shop.recommendation(RecommendationStatus.REJECTED, reviewed_hours_ago=1, product_id=other.id)

    assert await generate(app, shop) is not None

    (created,) = await new_recommendations(shop, {rejected})
    assert created.product_id == shop.product_id


# ---------------------------------------------------------------------------
# (b) The scheduled tasks (workers/tasks/pricing_tasks.py)
# ---------------------------------------------------------------------------


async def run_scheduled(pricing_tasks, task: str, shop: Shop) -> int:
    """One run of a scheduled generation for the product: how many recommendations it says it created."""
    if task == "the hourly generation":
        result = await run_hourly(pricing_tasks)
        assert (result["products_checked"], result["errors"]) == (1, 0)
        return result["recommendations_created"]
    # What check_competitor_prices queues for a product priced far from a competitor's price.
    result = await pricing_tasks._generate_recommendation_for_product(str(shop.product_id), str(shop.user_id))
    assert result["success"] is True
    return 0 if result["recommendation_id"] is None else 1


@pytest.mark.parametrize("event", ["rejection", "applied change"])
@pytest.mark.parametrize(("hours_ago", "created"), [(2, 0), (25, 1)], ids=["inside the cooldown", "after it"])
@pytest.mark.parametrize("task", ["the hourly generation", "the competitor-price check"])
async def test_the_scheduled_tasks_are_held_back_inside_the_cooldown(
    app, sessions, auto_applies, pricing_tasks, task, hours_ago, created, event
):
    """No scheduled caller of generate_recommendation() says that the merchant asked for it."""
    shop = await a_shop(sessions)
    await ready_to_recommend(shop, "rule")
    before = set()
    if event == "rejection":
        before.add(await shop.rejection(hours_ago=hours_ago, path="rule"))
    else:
        await shop.price_change(ChangeReason.RECOMMENDATION_APPLIED, hours_ago=hours_ago)

    assert await run_scheduled(pricing_tasks, task, shop) == created

    assert len(await new_recommendations(shop, before)) == created
    assert auto_applies == []


# ---------------------------------------------------------------------------
# (b) A generation the merchant starts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("event", ["rejection", "applied change"])
@pytest.mark.parametrize("path", GENERATION_PATHS)
async def test_a_hand_started_generation_inside_the_cooldown_creates_the_recommendation(
    app, sessions, auto_applies, path, event
):
    shop = await a_shop(sessions)
    await ready_to_recommend(shop, path)
    before = set()
    if event == "rejection":
        before.add(await shop.rejection(hours_ago=1, path=path))
    else:
        await shop.price_change(ChangeReason.RECOMMENDATION_APPLIED, hours_ago=1)

    recommendation = await generate(app, shop, requested_by_merchant=True)

    assert recommendation is not None
    (created,) = await new_recommendations(shop, before)
    assert (created.status, created.recommended_price) == (PENDING, RECOMMENDED[path])


async def test_what_a_hand_started_generation_creates_is_not_applied_automatically_inside_the_cooldown(
    app, sessions, store, refusals
):
    """The merchant's confidence threshold is low enough for the rule's recommendation to be
    auto-applied after generation; ActualPrice changed the price an hour ago."""
    shop = await a_shop(sessions, auto_approve_min_confidence=Decimal("0.10"))
    await ready_to_recommend(shop, "rule")
    await shop.price_change(ChangeReason.RECOMMENDATION_APPLIED, hours_ago=1)

    recommendation = await generate(app, shop, requested_by_merchant=True)

    assert recommendation is not None and recommendation.requires_approval is False
    assert refusals == [COOLDOWN]
    assert store == []
    assert await shop.stored(recommendation.id) == (PENDING, None, Decimal("40.00"), 1)


@pytest.mark.parametrize("path", GENERATION_PATHS)
async def test_what_a_hand_started_generation_creates_after_a_rejection_is_not_applied_automatically(
    app, sessions, store, refusals, path
):
    """The merchant rejected the product's recommendation an hour ago and asks for a new one (the
    Generate button). It is created, and waits for the merchant: no automatic apply inside the
    cooldown, although the merchant's thresholds would let it through (review E2: a rejected price
    does not come back by itself)."""
    shop = await a_shop(sessions, auto_approve_min_confidence=Decimal("0.10"))
    await ready_to_recommend(shop, path)
    rejected = await shop.rejection(hours_ago=1, path=path)

    recommendation = await generate(app, shop, requested_by_merchant=True)

    assert recommendation is not None and recommendation.requires_approval is False
    assert refusals == [COOLDOWN_AFTER_REJECTION]
    assert store == []
    (created,) = await new_recommendations(shop, {rejected})
    assert created.recommended_price == RECOMMENDED[path]
    assert await shop.stored(created.id) == (PENDING, None, Decimal("40.00"), 0)


# ---------------------------------------------------------------------------
# The hourly generation runs nothing of the Intelligence Environment (BUG-319, review E4)
# ---------------------------------------------------------------------------


async def test_the_hourly_generation_builds_no_orchestrator_and_starts_no_thread(app, sessions, auto_applies):
    """A rule-based recommendation for a merchant outside IE_ENABLED_MERCHANTS (everyone): the
    rule's price, and nothing of the IE built or run."""
    shop = await a_shop(sessions)
    await ready_to_recommend(shop, "rule")
    factory = MagicMock(name="create_ie_orchestrator")
    to_thread = AsyncMock(name="asyncio.to_thread")

    with (
        patch.object(app.recommendations, "create_ie_orchestrator", factory),
        patch.object(app.recommendations, "asyncio", SimpleNamespace(to_thread=to_thread)),
    ):
        recommendation = await generate(app, shop)

    assert recommendation is not None and recommendation.recommended_price == Decimal("39.20")
    assert "ie_status" not in recommendation.factors
    assert factory.call_count == 0, "an orchestrator was built"
    assert to_thread.await_count == 0, "the scoring engine was run in a thread"
