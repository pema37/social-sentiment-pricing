"""
pricing-r3-5 (fixed 2026-12-11): no automatic apply for a product whose price is volatile.

CLAUDE.md: "High-volatility signals: flag for manual review — do not auto-apply." Until
2026-12-11 nothing on any automatic path looked at volatility: the one check every automatic
apply runs (ApprovalService._automatic_apply_refusal) covered the Auto-Pricing opt-in, the
live price and the approval settings, and the confidence score that carries a
market-stability component is computed without a session (BUG-325), so it never measured it.

Now the check measures it when the apply runs, from the product's PriceHistory, as the
confidence calculator's market-stability score does
(ConfidenceCalculator._calculate_price_volatility: the coefficient of variation of the prices
of the last 14 days; fewer than 3 changes count as stable), and refuses at its
high-volatility threshold (15 %): REQUIRES_REVIEW, "High price volatility: this change needs
your review.". The merchant's own Approve is not held back.

Fix pass (after review): the volatile cases check that the volatility was the reason for
the refusal, and the test data seed "no blackout hours" as 0-0. Seeded None, the settings
were stored 0-6 UTC: between 00:00 and 06:00 UTC the settings check refused every automatic
apply, the volatile cases passed without testing volatility, and the others failed.

On a real AsyncSession (in-memory SQLite through aiosqlite) with the real services; the store
is a stand-in patched onto EcommercePushService._push_to_platform. Nothing leaves the process.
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
from sqlalchemy import DateTime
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
from services.pricing import approval_service as approval_module
from services.pricing.approval_service import ApprovalError, ApprovalService

pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

VOLATILE = "High price volatility: this change needs your review."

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


@pytest.fixture(autouse=True)
def price_events():
    with patch.object(approval_module, "emit_price_changed", AsyncMock()) as emitted:
        yield emitted


@pytest.fixture
def store():
    """The store takes every price; the list of prices pushed to it."""
    pushed = []

    async def push_to_platform(self, product, link, **kwargs):
        pushed.append(product.current_price)
        return {"platform": "shopify", "success": True, "new_price": float(product.current_price)}

    with (
        patch(
            "services.pricing.ecommerce_push_service.EcommercePushService._push_to_platform",
            autospec=True,
            side_effect=push_to_platform,
        ),
        patch("services.pricing.ecommerce_push_service.decrypt_token", return_value="shpua_fake_token"),
    ):
        yield pushed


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


@dataclass(frozen=True)
class Seeded:
    user_id: UUID
    product_id: UUID
    rec_id: UUID


async def seed(sessions, *, history=(), status=RecommendationStatus.PENDING) -> Seeded:
    """
    A merchant with auto-approval on (confidence 0.70, -10 % / +5 %, no daily limit, no
    blackout hours), one product at 40.00 opted in to Auto-Pricing and linked to an active
    Shopify store, its price changes `history` ((new price, days ago) each), and a
    recommendation made at 40.00: a 2 % decrease to 39.20 at 0.90 confidence.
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
        # No blackout hours: 0-0 is an empty window (start <= hour < end never holds). None does
        # not do: the ORM leaves a None out of the INSERT, so the column defaults (0-6 UTC) apply
        # and every automatic apply between 00:00 and 06:00 UTC is refused.
        blackout_hours_start=0,
        blackout_hours_end=0,
        require_approval_above_price=None,
    )
    changes = [
        PriceHistory(
            user_id=user.id,
            product_id=product.id,
            old_price=Decimal("40.00"),
            new_price=Decimal(new_price),
            change_percent=Decimal("0.00"),
            change_reason=ChangeReason.MANUAL.value,
            created_at=now - timedelta(days=days_ago, minutes=number),
        )
        for number, (new_price, days_ago) in enumerate(history)
    ]
    recommendation = PriceRecommendation(
        id=uuid4(),
        user_id=user.id,
        product_id=product.id,
        current_price=Decimal("40.00"),
        recommended_price=Decimal("39.20"),
        change_percent=Decimal("-2.00"),
        confidence_score=Decimal("0.90"),
        reasoning="Competitors lowered their prices.",
        status=status,
        requires_approval=False,
        valid_until=now + timedelta(days=1),
        created_at=now,
    )
    async with sessions() as db:
        for row in (user, product, integration, link, settings, *changes, recommendation):
            db.add(row)
            await db.flush()
        await db.commit()
    return Seeded(user_id=user.id, product_id=product.id, rec_id=recommendation.id)


async def stored_status(sessions, seeded: Seeded):
    async with sessions() as db:
        recommendation = await db.get(PriceRecommendation, seeded.rec_id)
        product = await db.get(Product, seeded.product_id)
        return recommendation.status, recommendation.rejection_reason, product.current_price


# 30.00, 50.00, 70.00 within the last week: a coefficient of variation of 0.33.
SWINGING = (("30.00", 6), ("50.00", 4), ("70.00", 2))

AUTOMATIC_PATHS = [
    "process_auto_approvals",
    "auto_approve_and_apply",
    "RecommendationService._try_auto_apply",
    "CompetitorFallbackService._try_auto_apply",
    "apply_price(automatic=True)",
]


async def apply_automatically(path: str, sessions, seeded: Seeded) -> ApprovalError | None:
    """Run one automatic apply path, as its callers do; the ApprovalError it raised, if any."""
    async with sessions() as db:
        service = ApprovalService(db)
        try:
            if path == "process_auto_approvals":
                await service.process_auto_approvals(seeded.user_id)
                assert service.last_auto_approval_failures == []
            elif path == "auto_approve_and_apply":
                await service.auto_approve_and_apply(seeded.rec_id, seeded.user_id)
            elif path == "apply_price(automatic=True)":
                await service.apply_price(seeded.rec_id, seeded.user_id, automatic=True)
            else:
                recommendation = await db.get(PriceRecommendation, seeded.rec_id)
                if path == "RecommendationService._try_auto_apply":
                    module = importlib.import_module("services.pricing.recommendation_service")
                    await module.RecommendationService._try_auto_apply(
                        SimpleNamespace(db=db), recommendation, seeded.user_id
                    )
                else:
                    module = importlib.import_module("services.pricing.competitor_fallback")
                    await module.CompetitorFallbackService(db)._try_auto_apply(
                        recommendation, seeded.user_id, SimpleNamespace(auto_approve_enabled=True)
                    )
        except ApprovalError as error:
            return error
    return None


def status_for(path: str) -> RecommendationStatus:
    """apply_price applies an approved recommendation (the stuck-recommendation task's AUTO_APPROVED)."""
    return RecommendationStatus.AUTO_APPROVED if path == "apply_price(automatic=True)" else RecommendationStatus.PENDING


@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
async def test_a_volatile_price_is_left_for_the_merchant_on_every_automatic_path(sessions, store, refusals, path):
    seeded = await seed(sessions, history=SWINGING, status=status_for(path))

    error = await apply_automatically(path, sessions, seeded)

    if path in ("auto_approve_and_apply", "apply_price(automatic=True)"):
        assert error is not None and (error.error_code, error.message) == ("REQUIRES_REVIEW", VOLATILE), error
    else:
        assert error is None
    # Refused for its volatility, not another reason (blackout hours refused them all, 00:00-06:00 UTC).
    assert refusals == [VOLATILE]
    assert store == []
    # Left PENDING for the merchant (apply_price sends an AUTO_APPROVED one back), no note.
    assert await stored_status(sessions, seeded) == (RecommendationStatus.PENDING, None, Decimal("40.00"))


async def test_the_merchants_approval_is_not_held_back_by_volatility(sessions, store):
    seeded = await seed(sessions, history=SWINGING)

    async with sessions() as db:
        applied = await ApprovalService(db).auto_approve_and_apply(seeded.rec_id, seeded.user_id, automatic=False)
        assert applied.status == RecommendationStatus.APPLIED

    assert store == [Decimal("39.20")]


@pytest.mark.parametrize(
    "history",
    [
        pytest.param((), id="no change"),
        pytest.param((("39.00", 6), ("40.00", 4), ("41.00", 2)), id="steady: 2.0 %"),
        pytest.param((("34.00", 6), ("40.00", 4), ("46.00", 2)), id="just below the threshold: 12.2 %"),
        pytest.param((("30.00", 25), ("50.00", 20), ("70.00", 15)), id="swinging, but more than 14 days ago"),
        pytest.param((("30.00", 6), ("70.00", 2)), id="two changes only"),
    ],
)
@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
async def test_a_price_that_is_not_volatile_now_is_applied_automatically(sessions, store, path, history):
    seeded = await seed(sessions, history=history, status=status_for(path))

    assert await apply_automatically(path, sessions, seeded) is None

    assert store == [Decimal("39.20")]
    assert await stored_status(sessions, seeded) == (RecommendationStatus.APPLIED, None, Decimal("39.20"))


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


async def test_the_seeded_settings_hold_no_automatic_change_back_at_any_hour(sessions):
    """Seeded with blackout hours None, the settings were stored with the column defaults
    (0-6 UTC): the ORM leaves a None out of the INSERT. Every automatic apply here was then
    refused between 00:00 and 06:00 UTC: the volatile cases passed without testing volatility
    and the others failed (round 2b fix pass)."""
    seeded = await seed(sessions)
    async with sessions() as db:
        query = select(PricingSettings).where(PricingSettings.user_id == seeded.user_id)
        stored_settings = (await db.execute(query)).scalars().one()

    assert blackout_hours(stored_settings) == []
