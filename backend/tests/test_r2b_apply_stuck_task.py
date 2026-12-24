"""
pricing-r3-7 (fixed 2026-12-11): the stuck-recommendation task.

workers.tasks.pricing_tasks.apply_stuck_recommendations applied every AUTO_APPROVED
recommendation without a claim through ApprovalService.apply_price(id, owner): the
merchant's path, without the checks of an automatic apply (the Auto-Pricing opt-in, the
price unchanged, the approval settings, volatility). It could not give back a claim left by
an apply that stopped once a store may have had the price (applied_at set, never APPLIED),
it reported each failure by the exception's text, and nothing scheduled it.

Now it first gives back the claims older than APPLY_CLAIM_LEASE
(ApprovalService.recover_expired_claims: PENDING, with a note, for the merchant), then
applies the AUTO_APPROVED recommendations never claimed through
apply_price(..., automatic=True): those the checks refuse, or whose push fails, go back to
PENDING. Each failure is reported by its error code, or the exception's type, never by its
text. Celery beat runs it every 15 minutes on the "celery" queue.

Fix pass (after review): the daily limit of price changes holds its applies back
(apply_price(automatic=True) did not check it); a recommendation refused before its claim
for its bounds goes back to the merchant once (it stayed AUTO_APPROVED and failed every
run); the refusal cases check the reason they were refused for; and the test data seed "no
blackout hours" as 0-0 (seeded None, the settings were stored 0-6 UTC, and the automatic
cases failed at those hours).

On a real AsyncSession (in-memory SQLite through aiosqlite) with the real ApprovalService
and EcommercePushService; the store is a stand-in patched onto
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
from celery.schedules import crontab
from sqlalchemy import DateTime
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_history import ChangeReason, PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule
from models.pricing_settings import PricingSettings
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.user import User
from services.pricing import approval_service as approval_module
from services.pricing.approval_service import APPLY_CLAIM_LEASE

pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

PENDING = RecommendationStatus.PENDING
APPROVED = RecommendationStatus.APPROVED
AUTO_APPROVED = RecommendationStatus.AUTO_APPROVED
APPLIED = RecommendationStatus.APPLIED

RECOVERED_NOTE = "The last apply did not finish. Review and approve it again."
TASK = "workers.tasks.pricing_tasks.apply_stuck_recommendations"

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


@pytest.fixture(scope="module", autouse=True)
def unload_modules_imported_by_tests():
    """Once this file has run, unload the core/services modules its tests imported."""
    loaded_before = set(sys.modules)
    yield
    for name in set(sys.modules) - loaded_before:
        if name.partition(".")[0] not in ("core", "services"):
            continue
        module = sys.modules.pop(name)
        parent_name, _, attribute = name.rpartition(".")
        if getattr(sys.modules.get(parent_name), attribute, None) is module:
            delattr(sys.modules[parent_name], attribute)


@pytest_asyncio.fixture
async def sessions():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def pricing_tasks(sessions, mock_core_config, monkeypatch):
    """
    workers.tasks.pricing_tasks on the test database, with this file's ApprovalService.
    (workers.* stay loaded from one test file to the next while services.* are loaded
    again, so the module may hold another file's copy of the service and its error.)
    """
    mock_core_config.settings.REDIS_URL = "redis://localhost:6379/15"  # if this imports celery_app first
    module = importlib.import_module("workers.tasks.pricing_tasks")
    monkeypatch.setattr(module, "get_task_session_maker", lambda: sessions)
    monkeypatch.setattr(module, "ApprovalService", approval_module.ApprovalService)
    monkeypatch.setattr(module, "ApprovalError", approval_module.ApprovalError, raising=False)
    return module


@pytest.fixture(autouse=True)
def price_events():
    with patch.object(approval_module, "emit_price_changed", AsyncMock()) as emitted:
        yield emitted


@pytest.fixture
def store():
    """
    The store: it takes every price, except for the products in .failing, for which it
    answers with an error that carries details no merchant should see. .pushed lists the
    (product id, price) pairs sent to it.
    """
    record = SimpleNamespace(pushed=[], failing=set())

    async def push_to_platform(self, product, link, **kwargs):
        record.pushed.append((product.id, product.current_price))
        if product.id in record.failing:
            return {
                "platform": "shopify",
                "success": False,
                "error": "HTTP 500 from test-store.myshopify.com (request id 7f3a, token shpua_...)",
                "error_code": "API_ERROR",
            }
        return {"platform": "shopify", "success": True, "new_price": float(product.current_price)}

    with (
        patch(
            "services.pricing.ecommerce_push_service.EcommercePushService._push_to_platform",
            autospec=True,
            side_effect=push_to_platform,
        ),
        patch("services.pricing.ecommerce_push_service.decrypt_token", return_value="shpua_fake_token"),
    ):
        yield record


@pytest.fixture
def refusals(monkeypatch):
    """The answers of the automatic checks (ApprovalService._automatic_apply_refusal), in order:
    a refusal's reason, or None. A test of a refusal checks it was refused for its reason."""
    given = []
    check = approval_module.ApprovalService._automatic_apply_refusal

    async def recorded(self, recommendation, product):
        reason = await check(self, recommendation, product)
        given.append(reason)
        return reason

    monkeypatch.setattr(approval_module.ApprovalService, "_automatic_apply_refusal", recorded)
    return given


# ---------------------------------------------------------------------------
# The data
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Owner:
    user_id: UUID
    integration_id: UUID


async def an_owner(sessions, *, daily_limit=0) -> Owner:
    """A merchant with auto-approval on (confidence 0.70, -10 % / +25 %, no daily limit
    unless `daily_limit`, no blackout hours) and an active Shopify store."""
    now = datetime.now(UTC)
    user = User(
        id=uuid4(),
        email=f"owner-{uuid4().hex[:8]}@example.com",
        username=f"owner-{uuid4().hex[:8]}",
        hashed_password="x",
        is_active=True,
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
    settings = PricingSettings(
        user_id=user.id,
        auto_approve_enabled=True,
        auto_approve_min_confidence=Decimal("0.70"),
        auto_approve_max_increase=Decimal("25.00"),
        auto_approve_max_decrease=Decimal("10.00"),
        max_auto_changes_per_day=daily_limit,
        # No blackout hours: 0-0 is an empty window (start <= hour < end never holds). None does
        # not do: the ORM leaves a None out of the INSERT, so the column defaults (0-6 UTC) apply
        # and every automatic apply between 00:00 and 06:00 UTC is refused.
        blackout_hours_start=0,
        blackout_hours_end=0,
        require_approval_above_price=None,
    )
    async with sessions() as db:
        for row in (user, integration, settings):
            db.add(row)
            await db.flush()
        await db.commit()
    return Owner(user_id=user.id, integration_id=integration.id)


async def a_product(sessions, owner: Owner, *, price="49.99", auto_pricing=True, history=(), max_price=None) -> UUID:
    """A product at `price`, linked to the owner's store; `history`: (new price, days ago) each."""
    now = datetime.now(UTC)
    product = Product(
        id=uuid4(),
        user_id=owner.user_id,
        name="Serum",
        sku=f"SKU-{uuid4().hex[:8]}",
        current_price=Decimal(price),
        max_price=None if max_price is None else Decimal(max_price),
        auto_pricing_enabled=auto_pricing,
        created_at=now,
        updated_at=now,
    )
    link = ProductIntegrationLink(
        id=uuid4(),
        product_id=product.id,
        integration_id=owner.integration_id,
        external_product_id=f"gid://shopify/Product/{uuid4().int % 10**9}",
        external_variant_id=f"gid://shopify/ProductVariant/{uuid4().int % 10**9}",
        sync_enabled=True,
        created_at=now,
        updated_at=now,
    )
    changes = [
        PriceHistory(
            user_id=owner.user_id,
            product_id=product.id,
            old_price=Decimal(price),
            new_price=Decimal(new_price),
            change_percent=Decimal("0.00"),
            change_reason=ChangeReason.MANUAL.value,
            created_at=now - timedelta(days=days_ago, minutes=number),
        )
        for number, (new_price, days_ago) in enumerate(history)
    ]
    async with sessions() as db:
        for row in (product, link, *changes):
            db.add(row)
            await db.flush()
        await db.commit()
    return product.id


async def a_recommendation(
    sessions, owner: Owner, product_id: UUID, *, status=AUTO_APPROVED, applied_at=None, to="54.99"
) -> UUID:
    """Made at 49.99, to `to` (54.99: +10 %) at 0.90 confidence, valid for a day."""
    now = datetime.now(UTC)
    new_price = Decimal(to)
    async with sessions() as db:
        recommendation = PriceRecommendation(
            id=uuid4(),
            user_id=owner.user_id,
            product_id=product_id,
            current_price=Decimal("49.99"),
            recommended_price=new_price,
            change_percent=((new_price - Decimal("49.99")) / Decimal("49.99") * 100).quantize(Decimal("0.01")),
            confidence_score=Decimal("0.90"),
            reasoning="Competitors raised their prices.",
            status=status,
            requires_approval=False,
            applied_at=applied_at,
            valid_until=now + timedelta(days=1),
            created_at=now,
        )
        db.add(recommendation)
        await db.commit()
        return recommendation.id


async def stored(sessions, recommendation_id: UUID) -> SimpleNamespace:
    async with sessions() as db:
        recommendation = await db.get(PriceRecommendation, recommendation_id)
        product = await db.get(Product, recommendation.product_id)
        return SimpleNamespace(
            status=recommendation.status,
            applied_at=recommendation.applied_at,
            note=recommendation.rejection_reason,
            price=product.current_price,
        )


def counts(result: dict) -> tuple:
    return tuple(result[key] for key in ("found", "applied", "skipped", "failed", "recovered"))


# ---------------------------------------------------------------------------
# The automatic checks
# ---------------------------------------------------------------------------


async def test_a_recommendation_that_passes_the_checks_is_applied(pricing_tasks, sessions, store):
    owner = await an_owner(sessions)
    product_id = await a_product(sessions, owner)
    recommendation_id = await a_recommendation(sessions, owner, product_id)

    result = await pricing_tasks._apply_stuck_recommendations()

    assert counts(result) == (1, 1, 0, 0, 0)
    assert result["errors"] == []
    after = await stored(sessions, recommendation_id)
    assert (after.status, after.price) == (APPLIED, Decimal("54.99"))
    assert store.pushed == [(product_id, Decimal("54.99"))]


@pytest.mark.parametrize(
    ("product", "to", "reason"),
    [
        pytest.param(
            {"auto_pricing": False},
            "54.99",
            "Auto-Pricing is off for this product",
            id="Auto-Pricing off for the product",
        ),
        pytest.param(
            {"price": "52.00"},
            "54.99",
            "The product's price changed since this recommendation was made",
            id="the price changed since",
        ),
        pytest.param(
            {},
            "64.99",
            "This change needs the merchant's approval under the pricing settings",
            id="a change above the settings' limit: +30 %",
        ),
        pytest.param(
            {"history": (("30.00", 6), ("50.00", 4), ("70.00", 2))},
            "54.99",
            "High price volatility: this change needs your review.",
            id="a volatile price: 33 %",
        ),
    ],
)
async def test_a_recommendation_the_checks_refuse_goes_back_to_the_merchant(
    pricing_tasks, sessions, store, refusals, product, to, reason
):
    owner = await an_owner(sessions)
    product_id = await a_product(sessions, owner, **product)
    recommendation_id = await a_recommendation(sessions, owner, product_id, to=to)
    price_before = (await stored(sessions, recommendation_id)).price

    result = await pricing_tasks._apply_stuck_recommendations()

    assert counts(result) == (1, 0, 1, 0, 0)
    assert result["errors"] == []
    # Refused for this reason, not another (blackout hours refused them all, 00:00-06:00 UTC).
    assert len(refusals) == 1 and refusals[0].startswith(reason), refusals
    after = await stored(sessions, recommendation_id)
    assert (after.status, after.applied_at, after.price) == (PENDING, None, price_before)
    assert store.pushed == []


async def test_the_daily_limit_counts_the_runs_own_applies_and_leaves_the_rest_to_the_merchant(
    pricing_tasks, sessions, store
):
    """max_auto_changes_per_day counts the price changes applied today, the run's own too: with
    a limit of 2 and one applied earlier today, one stuck recommendation is applied and the
    other goes back to the merchant. (Fix pass: apply_price(automatic=True) did not check the
    limit, which every other automatic path checks, and the task applied both.)"""
    owner = await an_owner(sessions, daily_limit=2)
    await a_recommendation(
        sessions, owner, await a_product(sessions, owner), status=APPLIED, applied_at=datetime.now(UTC)
    )
    first = await a_recommendation(sessions, owner, await a_product(sessions, owner))
    second = await a_recommendation(sessions, owner, await a_product(sessions, owner))

    result = await pricing_tasks._apply_stuck_recommendations()

    assert counts(result) == (2, 1, 1, 0, 0)
    assert result["errors"] == []
    assert [(await stored(sessions, ident)).status for ident in (first, second)] == [APPLIED, PENDING]
    assert len(store.pushed) == 1


async def test_a_recommendation_refused_before_its_claim_goes_back_to_the_merchant_once(pricing_tasks, sessions, store):
    """The product's maximum was lowered below the recommended price since (OUT_OF_BOUNDS). It
    is reported by its code and goes back to PENDING, so the next run does not try it again.
    (Fix pass: it stayed AUTO_APPROVED, out of the merchant's queue, and failed every run.)"""
    owner = await an_owner(sessions)
    recommendation_id = await a_recommendation(sessions, owner, await a_product(sessions, owner, max_price="50.00"))

    first = await pricing_tasks._apply_stuck_recommendations()
    second = await pricing_tasks._apply_stuck_recommendations()

    assert counts(first) == (1, 0, 0, 1, 0)
    assert first["errors"] == [{"id": str(recommendation_id), "error": "OUT_OF_BOUNDS"}]
    assert counts(second) == (0, 0, 0, 0, 0)
    after = await stored(sessions, recommendation_id)
    assert (after.status, after.applied_at, after.price) == (PENDING, None, Decimal("49.99"))
    assert store.pushed == []


# ---------------------------------------------------------------------------
# Claims left by an apply that stopped
# ---------------------------------------------------------------------------


async def test_expired_claims_are_given_back_first_and_not_applied(pricing_tasks, sessions, store):
    owner = await an_owner(sessions)
    expired = datetime.now(UTC) - APPLY_CLAIM_LEASE - timedelta(minutes=1)
    live = datetime.now(UTC) - timedelta(minutes=5)
    auto_approved = await a_recommendation(
        sessions, owner, await a_product(sessions, owner), status=AUTO_APPROVED, applied_at=expired
    )
    approved = await a_recommendation(
        sessions, owner, await a_product(sessions, owner), status=APPROVED, applied_at=expired
    )
    being_applied = await a_recommendation(
        sessions, owner, await a_product(sessions, owner), status=AUTO_APPROVED, applied_at=live
    )

    result = await pricing_tasks._apply_stuck_recommendations()

    assert counts(result) == (0, 0, 0, 0, 2)
    for recommendation_id in (auto_approved, approved):
        after = await stored(sessions, recommendation_id)
        assert (after.status, after.applied_at, after.note) == (PENDING, None, RECOVERED_NOTE)
    after = await stored(sessions, being_applied)
    assert (after.status, after.applied_at, after.note) == (AUTO_APPROVED, live, None)
    assert store.pushed == []


# ---------------------------------------------------------------------------
# Failures
# ---------------------------------------------------------------------------


async def test_a_failed_push_is_reported_by_its_code_and_goes_back_to_the_merchant(pricing_tasks, sessions, store):
    owner = await an_owner(sessions)
    unreachable = await a_product(sessions, owner)
    reachable = await a_product(sessions, owner)
    failing = await a_recommendation(sessions, owner, unreachable)
    applying = await a_recommendation(sessions, owner, reachable)
    store.failing = {unreachable}

    result = await pricing_tasks._apply_stuck_recommendations()

    assert counts(result) == (2, 1, 0, 1, 0)
    assert result["errors"] == [{"id": str(failing), "error": "ALL_PLATFORMS_FAILED"}]
    after = await stored(sessions, failing)
    assert (after.status, after.applied_at, after.price) == (PENDING, None, Decimal("49.99"))
    assert (await stored(sessions, applying)).status == APPLIED


class BrokenApprovalService:
    """An ApprovalService whose apply raises an error carrying what no result may show."""

    calls: list = []

    def __init__(self, db):
        self.db = db

    async def recover_expired_claims(self):
        return 0

    async def apply_price(self, recommendation_id, user_id, *, automatic=False):
        self.calls.append(automatic)
        raise RuntimeError("connection to postgresql://app:s3cret@db.internal failed")


async def test_an_unexpected_error_is_reported_by_its_type_only(pricing_tasks, sessions, monkeypatch):
    owner = await an_owner(sessions)
    recommendation_id = await a_recommendation(sessions, owner, await a_product(sessions, owner))
    monkeypatch.setattr(BrokenApprovalService, "calls", [])
    monkeypatch.setattr(pricing_tasks, "ApprovalService", BrokenApprovalService)

    result = await pricing_tasks._apply_stuck_recommendations()

    assert BrokenApprovalService.calls == [True]  # applied as an automatic apply
    assert counts(result) == (1, 0, 0, 1, 0)
    assert result["errors"] == [{"id": str(recommendation_id), "error": "Unexpected error (RuntimeError)"}]


async def test_the_batch_goes_on_when_the_recovery_fails(pricing_tasks, sessions, store, monkeypatch):
    owner = await an_owner(sessions)
    product_id = await a_product(sessions, owner)
    recommendation_id = await a_recommendation(sessions, owner, product_id)

    async def recovery_fails(self):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(approval_module.ApprovalService, "recover_expired_claims", recovery_fails, raising=False)

    result = await pricing_tasks._apply_stuck_recommendations()

    assert counts(result) == (1, 1, 0, 0, 0)
    assert (await stored(sessions, recommendation_id)).status == APPLIED


# ---------------------------------------------------------------------------
# The schedule
# ---------------------------------------------------------------------------


def test_celery_beat_runs_the_task_every_15_minutes_on_the_celery_queue(pricing_tasks):
    celery_app = importlib.import_module("workers.celery_app").celery_app

    entries = [entry for entry in celery_app.conf.beat_schedule.values() if entry["task"] == TASK]

    # expires: a run no worker took in 14 minutes is dropped, the next one does its work (2026-12-23)
    assert entries == [
        {"task": TASK, "schedule": crontab(minute="*/15"), "options": {"queue": "celery", "expires": 840}}
    ]
    assert TASK in celery_app.tasks


# ---------------------------------------------------------------------------
# The test data: no blackout hours, whatever the hour the tests run at
# ---------------------------------------------------------------------------


def blackout_hours(stored_settings: PricingSettings) -> list[int]:
    """The hours (UTC) in which SettingsService holds automatic changes back under
    `stored_settings` (its blackout hours), with its clock set to each hour of a day in turn."""
    clock = sys.modules[approval_module.SettingsService.__module__]
    hours = []
    for hour in range(24):
        moment = datetime(2026, 12, 11, hour, 30, tzinfo=UTC)
        with patch.object(clock, "datetime", SimpleNamespace(now=lambda tz=None, moment=moment: moment)):
            if approval_module.SettingsService(None)._is_blackout_period(stored_settings):
                hours.append(hour)
    return hours


async def test_the_owners_settings_hold_no_automatic_change_back_at_any_hour(sessions):
    """Seeded with blackout hours None, the settings were stored with the column defaults
    (0-6 UTC): the ORM leaves a None out of the INSERT. The automatic applies here were then
    refused between 00:00 and 06:00 UTC, and those tests failed (round 2b fix pass)."""
    owner = await an_owner(sessions)
    async with sessions() as db:
        query = select(PricingSettings).where(PricingSettings.user_id == owner.user_id)
        stored_settings = (await db.execute(query)).scalars().one()

    assert blackout_hours(stored_settings) == []
