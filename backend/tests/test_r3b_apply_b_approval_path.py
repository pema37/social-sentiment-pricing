"""
apply-b (2026-12-16): the daily limit of automatic price changes, what the hourly job applies
after the pricing settings were saved, and the note a failed automatic apply leaves on its
recommendation.

Review F2: the merchant's Approve (POST /recommendations/{id}/approve, through
ApprovalService.auto_approve_and_apply(automatic=False)) ran the daily limit of price changes
(PricingSettings.max_auto_changes_per_day, 3 by default, which the settings page does not
show), and the limit counted every recommendation applied that day: the merchant's 4th
approval of a day was refused (DAILY_LIMIT_REACHED, 429 "Try again tomorrow"). Decided: the
limit holds back automatic applies only. The merchant's approvals are never refused by it and
use none of it: it counts the recommendations applied today without the merchant, those
stored with no reviewed_by (every apply the merchant makes stores their id there, POST ./apply
included). Every automatic path keeps the check: process_auto_approvals, the auto-apply after
a recommendation is generated, apply_price(automatic=True) and the stuck-recommendation task.

Review F-M2: saving the pricing settings applies nothing (tests/test_r3b_apply_b_settings_route.py).
The hourly job applies the PENDING recommendations the saved settings let through, of the
merchants with an active pricing rule only.

Failure notes: process_auto_approvals() noted a failed automatic apply on the recommendation
(rejection_reason, which the UI shows) with the ApprovalError's own message, returned it in
its failures list, and logged it. The note and the list now say what the pricing routes answer
for the error's code (one text per code, services/pricing/approval_messages.py: the code's
text, OUT_OF_BOUNDS's own message, else one generic text), and the log line names the code.

On a real AsyncSession (in-memory SQLite through aiosqlite) with the real ApprovalService and
EcommercePushService; the store is a stand-in patched onto EcommercePushService._push_to_platform
and ._access_token (or push_price, for a given push result), and the volatility check (the confidence
calculator's) is stubbed to "steady": these products have no price history. Nothing leaves
the process.
"""

from __future__ import annotations

import importlib
import logging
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

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_history import PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule, RuleAction, RuleType
from models.pricing_settings import PricingSettings
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.user import User
from services.pricing import approval_service as approval_module
from services.pricing.approval_service import ApprovalError, ApprovalService
from tests.hourly_run import run_hourly

pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

pytestmark = pytest.mark.timeout(120)

PENDING = RecommendationStatus.PENDING
APPROVED = RecommendationStatus.APPROVED
AUTO_APPROVED = RecommendationStatus.AUTO_APPROVED
APPLIED = RecommendationStatus.APPLIED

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

# What the pricing routes answer for each code (api/v1/routes/pricing/_helpers.py), and so what
# a failure note says after "Auto-approval failed: ".
PUSH_FAILED = "Failed to update price in your store. Please try again."
RECONNECT = "ActualPrice can't use the saved credentials of your store. Reconnect your store under Integrations."
NOT_LINKED = "Product is not linked to your store. Go to Products → Edit → Link to Store."
RATE_LIMITED = (
    "Your store is limiting how fast ActualPrice can send it changes, so the new price could not be applied. "
    "Wait a few minutes, then try again."
)
VARIANTS_DIFFER = (
    "This product's variants have different prices in your store, so ActualPrice can't apply one price "
    "to all of them. Change these prices in your store."
)
PRICE_UNKNOWN = (
    "ActualPrice does not know yet what this product or one of its variants costs in your store, so it can't "
    "apply the new price. Sync the store under Integrations, then try again. If it has no price in your store, "
    "set one there first."
)
NOT_RECORDED = "The store took the new price, but ActualPrice could not record the push. Try again."
GENERIC = "This recommendation could not be processed. Please try again."

# A store's own answer: logged by the push for the diagnosis, never in a note, a list or a batch log line.
STORE_TEXT = "HTTP 500 from test-store.myshopify.com (request id 7f3a)"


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
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def unload_modules_imported_by_tests():
    """Once this file has run, unload the core/services modules its tests imported (under
    conftest's mocked core.config): left in sys.modules, they would reach the next test file.
    models.* stay loaded: importing a SQLModel table module twice redefines its table."""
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
def quiet_side_channels(monkeypatch):
    """No price_update event (Redis), no outcome row, and a steady price: none of them is what
    these tests look at (the volatility measure is the confidence calculator's). On this file's
    copy of the approval service and on the one the generation's auto-apply imports, if another
    test file loaded another since."""
    for module in {approval_module, importlib.import_module(approval_module.__name__)}:
        monkeypatch.setattr(module, "emit_price_changed", AsyncMock())
        monkeypatch.setattr(module.ApprovalService, "_record_decision", AsyncMock())
        monkeypatch.setattr(module.ApprovalService, "_price_is_volatile", AsyncMock(return_value=False))


def push_module():
    """The push service module the apply imports (lazily, from sys.modules)."""
    return importlib.import_module("services.pricing.ecommerce_push_service")


@pytest.fixture
def store():
    """The store takes every price; .pushed lists the (product id, price) pairs sent to it."""
    record = SimpleNamespace(pushed=[])

    async def push_to_platform(self, product, link, **kwargs):
        record.pushed.append((product.id, product.current_price))
        return {
            "platform": "shopify",
            "success": True,
            "external_id": link.external_product_id,
            "external_variant_id": link.external_variant_id,
            "new_price": float(product.current_price),
            "old_price": None,
        }

    service = push_module().EcommercePushService
    with (
        patch.object(service, "_push_to_platform", push_to_platform),
        patch.object(service, "_access_token", AsyncMock(return_value="shpua_fake_token")),
    ):
        yield record


@pytest.fixture
def pricing_tasks(sessions, mock_core_config, monkeypatch):
    """workers.tasks.pricing_tasks on the test database, with this file's ApprovalService
    (workers.* stay loaded from one test file to the next while services.* are loaded again)."""
    mock_core_config.settings.REDIS_URL = "redis://localhost:6379/15"  # if this imports celery_app first
    module = importlib.import_module("workers.tasks.pricing_tasks")
    monkeypatch.setattr(module, "get_task_session_maker", lambda: sessions)
    monkeypatch.setattr(module, "ApprovalService", ApprovalService)
    monkeypatch.setattr(module, "ApprovalError", ApprovalError, raising=False)
    return module


# ---------------------------------------------------------------------------
# The data
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Owner:
    user_id: UUID
    integration_id: UUID


async def an_owner(sessions, *, daily_limit=0) -> Owner:
    """A merchant with auto-approval on (confidence 0.70, -10 % / +25 %; the daily limit of
    automatic changes `daily_limit`, 0 for none; no blackout hours: 0-0 is an empty window) and
    an active Shopify store."""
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


async def a_product(sessions, owner: Owner, *, min_price=None) -> UUID:
    """A product at 49.99, opted in to Auto-Pricing, linked to the owner's store."""
    now = datetime.now(UTC)
    product = Product(
        id=uuid4(),
        user_id=owner.user_id,
        name="Serum",
        sku=f"SKU-{uuid4().hex[:8]}",
        current_price=Decimal("49.99"),
        min_price=None if min_price is None else Decimal(min_price),
        auto_pricing_enabled=True,
        created_at=now,
        updated_at=now,
    )
    link = ProductIntegrationLink(
        id=uuid4(),
        product_id=product.id,
        integration_id=owner.integration_id,
        external_product_id=f"gid://shopify/Product/{uuid4().int % 10**9}",
        external_variant_id=f"gid://shopify/ProductVariant/{uuid4().int % 10**9}",
        external_price=49.99,
        sync_enabled=True,
        created_at=now,
        updated_at=now,
    )
    async with sessions() as db:
        for row in (product, link):
            db.add(row)
            await db.flush()
        await db.commit()
    return product.id


async def a_recommendation(
    sessions, owner: Owner, product_id: UUID, *, status=PENDING, applied_at=None, reviewed_by=None
) -> UUID:
    """49.99 -> 54.99 (+10 %) at 0.90 confidence, valid for a day: one the settings let apply
    automatically."""
    now = datetime.now(UTC)
    async with sessions() as db:
        recommendation = PriceRecommendation(
            id=uuid4(),
            user_id=owner.user_id,
            product_id=product_id,
            current_price=Decimal("49.99"),
            recommended_price=Decimal("54.99"),
            change_percent=Decimal("10.00"),
            confidence_score=Decimal("0.90"),
            reasoning="Competitors raised their prices.",
            status=status,
            requires_approval=False,
            applied_at=applied_at,
            reviewed_by=reviewed_by,
            valid_until=now + timedelta(days=1),
            created_at=now,
        )
        db.add(recommendation)
        await db.commit()
        return recommendation.id


async def recommendations(sessions, owner: Owner, count: int, **kwargs) -> list[UUID]:
    """`count` recommendations, each for a product of its own."""
    return [await a_recommendation(sessions, owner, await a_product(sessions, owner), **kwargs) for _ in range(count)]


async def stored(sessions, recommendation_id: UUID) -> SimpleNamespace:
    async with sessions() as db:
        recommendation = await db.get(PriceRecommendation, recommendation_id)
        product = await db.get(Product, recommendation.product_id)
        return SimpleNamespace(
            status=recommendation.status,
            applied_at=recommendation.applied_at,
            reviewed_by=recommendation.reviewed_by,
            reviewed_at=recommendation.reviewed_at,
            note=recommendation.rejection_reason,
            price=product.current_price,
        )


async def stored_product_id(sessions, recommendation_id: UUID) -> UUID:
    async with sessions() as db:
        return (await db.get(PriceRecommendation, recommendation_id)).product_id


async def approve(sessions, owner: Owner, recommendation_id: UUID) -> PriceRecommendation:
    """The merchant's Approve button (POST /recommendations/{id}/approve)."""
    async with sessions() as db:
        return await ApprovalService(db).auto_approve_and_apply(recommendation_id, owner.user_id, automatic=False)


async def apply(sessions, owner: Owner, recommendation_id: UUID) -> PriceRecommendation:
    """The merchant's Apply of an approved recommendation (POST /recommendations/{id}/apply)."""
    async with sessions() as db:
        return await ApprovalService(db).apply_price(recommendation_id, owner.user_id)


async def process_auto_approvals(sessions, owner: Owner) -> tuple[list[UUID], list[dict]]:
    """The batch of automatic applies: the ids it applied, and its failures."""
    async with sessions() as db:
        service = ApprovalService(db)
        applied = await service.process_auto_approvals(owner.user_id)
        return [recommendation.id for recommendation in applied], service.last_auto_approval_failures


# ---------------------------------------------------------------------------
# The merchant's approvals and the daily limit (review F2)
# ---------------------------------------------------------------------------


async def test_four_approvals_by_the_merchant_in_one_day_all_apply(sessions, store):
    """With the default limit of 3, the 4th approval was refused: DAILY_LIMIT_REACHED, 429."""
    owner = await an_owner(sessions, daily_limit=3)
    ids = await recommendations(sessions, owner, 4)

    for recommendation_id in ids:
        assert (await approve(sessions, owner, recommendation_id)).status == APPLIED

    assert [(await stored(sessions, ident)).status for ident in ids] == [APPLIED] * 4
    assert len(store.pushed) == 4


@pytest.mark.parametrize("merchant", ["approve", "apply"])
async def test_the_merchants_approvals_leave_the_automatic_allowance_alone(sessions, store, merchant):
    """Two applies by the merchant (Approve, or Apply of an approved recommendation), then the
    batch of automatic applies: three apply (the allowance is 3), the fourth is held back."""
    owner = await an_owner(sessions, daily_limit=3)
    merchants = await recommendations(sessions, owner, 2, status=PENDING if merchant == "approve" else APPROVED)
    automatic = await recommendations(sessions, owner, 4)
    for recommendation_id in merchants:
        await (approve if merchant == "approve" else apply)(sessions, owner, recommendation_id)

    applied, failures = await process_auto_approvals(sessions, owner)

    assert len(applied) == 3
    assert failures == []  # held back is not failed (2026-12-23)
    statuses = [(await stored(sessions, ident)).status for ident in automatic]
    assert sorted(statuses) == sorted([APPLIED, APPLIED, APPLIED, PENDING])
    assert len(store.pushed) == 2 + 3


async def test_an_apply_stores_whether_the_merchant_made_it(sessions, store):
    """What the count tells the applies apart by: reviewed_by, the merchant's id for their own
    applies (Approve, and now Apply), none for an automatic one. Nor does an automatic one have
    a reviewed_at (2026-12-23): the versions before stored that for both and no reviewer for
    either, so the pricing screens could not tell a new automatic apply from an old approval.
    The merchant's own always have one: the time of the approval (2026-12-29: an Apply of a
    recommendation nobody had reviewed had none)."""
    owner = await an_owner(sessions)
    approved_by_merchant, applied_by_merchant, approved_before = await recommendations(sessions, owner, 3)
    an_hour_ago = datetime.now(UTC) - timedelta(hours=1)
    async with sessions() as db:  # approved earlier, applied by the merchant now
        for ident, reviewed_at in ((applied_by_merchant, None), (approved_before, an_hour_ago)):
            recommendation = await db.get(PriceRecommendation, ident)
            recommendation.status, recommendation.reviewed_at = APPROVED, reviewed_at
        await db.commit()
    [automatic] = await recommendations(sessions, owner, 1)

    await approve(sessions, owner, approved_by_merchant)
    await apply(sessions, owner, applied_by_merchant)
    await apply(sessions, owner, approved_before)
    applied, failures = await process_auto_approvals(sessions, owner)

    assert (applied, failures) == ([automatic], [])
    merchants = [await stored(sessions, i) for i in (approved_by_merchant, applied_by_merchant, approved_before)]
    assert [after.reviewed_by for after in merchants] == [owner.user_id] * 3
    assert merchants[0].reviewed_at is not None
    assert merchants[1].reviewed_at is not None
    assert merchants[2].reviewed_at.replace(tzinfo=None) == an_hour_ago.replace(tzinfo=None)
    after = await stored(sessions, automatic)
    assert (after.reviewed_by, after.reviewed_at) == (None, None)
    async with sessions() as db:  # GET /pricing/stats goes by the same: one of four
        assert (await ApprovalService(db).get_approval_stats(owner.user_id))["auto_approval_ratio"] == 0.25


@pytest.mark.parametrize(
    ("limit", "allowed"),
    [
        pytest.param(3, True, id="2 automatic applies today, limit 3: allowed"),
        pytest.param(2, False, id="2 automatic applies today, limit 2: held back"),
    ],
)
async def test_the_limit_counts_the_automatic_applies_of_today_only(sessions, limit, allowed):
    """Applied today without the merchant: 2. Applied today by the merchant: 5. Applied
    automatically yesterday: 3. Not applied: 1."""
    owner = await an_owner(sessions, daily_limit=limit)
    now = datetime.now(UTC)
    today = max(now - timedelta(minutes=1), now.replace(hour=0, minute=0, second=0, microsecond=0))
    yesterday = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=1)
    await recommendations(sessions, owner, 2, status=APPLIED, applied_at=today)
    await recommendations(sessions, owner, 5, status=APPLIED, applied_at=today, reviewed_by=owner.user_id)
    await recommendations(sessions, owner, 3, status=APPLIED, applied_at=yesterday)
    await recommendations(sessions, owner, 1)

    async with sessions() as db:
        within, message = await ApprovalService(db)._check_daily_limit(owner.user_id)

    assert within is allowed
    if not allowed:
        assert "2/2" in message


AUTOMATIC_PATHS = [
    "process_auto_approvals",
    "the auto-apply after generation",
    "apply_price(automatic=True)",
    "the stuck-recommendation task",
]


@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
async def test_the_fourth_automatic_apply_of_a_day_is_still_held_back(request, sessions, store, path):
    owner = await an_owner(sessions, daily_limit=3)
    earlier = await recommendations(sessions, owner, 3)
    assert sorted((await process_auto_approvals(sessions, owner))[0]) == sorted(earlier)
    approved_for_an_automatic_apply = path in ("apply_price(automatic=True)", "the stuck-recommendation task")
    [fourth] = await recommendations(
        sessions, owner, 1, status=AUTO_APPROVED if approved_for_an_automatic_apply else PENDING
    )

    if path == "process_auto_approvals":
        assert await process_auto_approvals(sessions, owner) == ([], [])
    elif path == "the auto-apply after generation":
        recommendation_module = importlib.import_module("services.pricing.recommendation_service")
        async with sessions() as db:
            recommendation = await db.get(PriceRecommendation, fourth)
            # _try_auto_apply uses nothing of the service but its session.
            await recommendation_module.RecommendationService._try_auto_apply(
                SimpleNamespace(db=db), recommendation, owner.user_id
            )
    elif path == "apply_price(automatic=True)":
        with pytest.raises(ApprovalError) as refused:
            async with sessions() as db:
                await ApprovalService(db).apply_price(fourth, owner.user_id, automatic=True)
        assert refused.value.error_code == "DAILY_LIMIT_REACHED"
    else:
        pricing_tasks = request.getfixturevalue("pricing_tasks")
        result = await pricing_tasks._apply_stuck_recommendations()
        assert (result["applied"], result["skipped"], result["failed"]) == (0, 1, 0)

    after = await stored(sessions, fourth)
    assert (after.status, after.applied_at, after.price) == (PENDING, None, Decimal("49.99"))
    assert len(store.pushed) == 3


# ---------------------------------------------------------------------------
# What the scheduled jobs apply after the settings were saved (review F-M2)
# ---------------------------------------------------------------------------


class NothingToGenerate:
    """The hourly job's RecommendationService: each product here has a PENDING recommendation, so
    the real one creates none (it would first read the live price from the store)."""

    def __init__(self, db):
        self.db = db

    async def generate_recommendation(self, product, user_id, requested_by_merchant=False):
        return None

    async def expire_old_recommendations(self):
        return 0


async def an_active_rule(sessions, owner: Owner) -> None:
    """An active pricing rule for every product of the owner."""
    async with sessions() as db:
        db.add(
            PricingRule(
                user_id=owner.user_id,
                name="Follow the market",
                rule_type=RuleType.COMPETITOR_RELATIVE,
                action=RuleAction.INCREASE_PERCENT,
                action_value=Decimal("10.00"),
                applies_to_all_products=True,
                is_active=True,
                created_at=datetime.now(UTC),
            )
        )
        await db.commit()


async def save_max_increase(sessions, owner: Owner, percent: str) -> None:
    """What a save of the page's "Max Auto-Approve Increase" stores."""
    async with sessions() as db:
        query = select(PricingSettings).where(PricingSettings.user_id == owner.user_id)
        settings = (await db.execute(query)).scalars().one()
        settings.auto_approve_max_increase = Decimal(percent)
        await db.commit()


async def test_the_hourly_job_applies_what_the_saved_settings_let_through(sessions, store, pricing_tasks, monkeypatch):
    """Two merchants, each with a PENDING +10 % recommendation that a 5 % limit holds back, then
    raise the limit to 25 %. The next hourly run applies both, also the one of the merchant without an
    active pricing rule (BUG-931: from 2026-12-16 to 2026-12-29 no job looked at that one again)."""
    monkeypatch.setattr(pricing_tasks, "RecommendationService", NothingToGenerate)
    with_a_rule, without_a_rule = await an_owner(sessions), await an_owner(sessions)
    await an_active_rule(sessions, with_a_rule)
    waiting = [
        recommendation
        for owner in (with_a_rule, without_a_rule)
        for recommendation in await recommendations(sessions, owner, 1)
    ]

    for owner in (with_a_rule, without_a_rule):
        await save_max_increase(sessions, owner, "5.00")
    held_back = await run_hourly(pricing_tasks)
    for owner in (with_a_rule, without_a_rule):
        await save_max_increase(sessions, owner, "25.00")
    hourly = await run_hourly(pricing_tasks)
    every_15_minutes = await pricing_tasks._apply_stuck_recommendations()

    assert (held_back["auto_applied"], hourly["auto_applied"], every_15_minutes["found"]) == (0, 2, 0)
    assert [(await stored(sessions, recommendation)).status for recommendation in waiting] == [APPLIED, APPLIED]
    assert sorted(store.pushed) == sorted(
        [(await stored_product_id(sessions, recommendation), Decimal("54.99")) for recommendation in waiting]
    )


# ---------------------------------------------------------------------------
# What a failed automatic apply notes, returns and logs
# ---------------------------------------------------------------------------

# A push's result: its error (what the push service says) and what the merchant is told.
PUSH_FAILURES = {
    "ALL_PLATFORMS_FAILED": (f"Platform push failed: shopify: {STORE_TEXT}", PUSH_FAILED),
    "CREDENTIALS_INVALID_RECONNECT_REQUIRED": (f"Platform push failed: shopify: {STORE_TEXT}", RECONNECT),
    "NO_ACTIVE_INTEGRATION_LINK": ("Product not linked to any active platform", NOT_LINKED),
    "EXCEPTION": ("Unexpected error while pushing the price to the store", PUSH_FAILED),
    "STORE_RATE_LIMITED": (RATE_LIMITED, RATE_LIMITED),
    "VARIANT_PRICES_DIFFER": (VARIANTS_DIFFER, VARIANTS_DIFFER),
    "VARIANT_PRICE_UNKNOWN": (PRICE_UNKNOWN, PRICE_UNKNOWN),
    "METADATA_FLUSH_FAILED": (NOT_RECORDED, NOT_RECORDED),
    # A code the texts do not know (none today): one generic text, never the push's error.
    "SOMETHING_NEW": (f"Platform push failed: shopify: {STORE_TEXT}", GENERIC),
}


def the_batch_log_line(caplog, recommendation_id: UUID, start: str = "Auto-approval failed for") -> str:
    [line] = [
        record.getMessage()
        for record in caplog.records
        if record.getMessage().startswith(f"{start} {recommendation_id}")
    ]
    return line


@pytest.mark.parametrize("code", list(PUSH_FAILURES))
async def test_a_failed_push_is_noted_with_what_the_routes_answer_for_its_code(sessions, caplog, code):
    owner = await an_owner(sessions)
    [automatic] = await recommendations(sessions, owner, 1)
    error, text = PUSH_FAILURES[code]
    failed_push = AsyncMock(return_value={"platform": None, "success": False, "error": error, "error_code": code})

    with (
        patch.object(push_module().EcommercePushService, "push_price", failed_push),
        caplog.at_level(logging.INFO, logger=approval_module.__name__),
    ):
        applied, failures = await process_auto_approvals(sessions, owner)
        [merchants] = await recommendations(sessions, owner, 1)
        with pytest.raises(ApprovalError) as refused:
            await approve(sessions, owner, merchants)

    assert applied == []
    assert failures == [
        {
            "recommendation_id": str(automatic),
            "product_id": str(await stored_product_id(sessions, automatic)),
            "error_code": code,
            "error": text,
        }
    ]
    after = await stored(sessions, automatic)
    assert (after.status, after.applied_at, after.note) == (PENDING, None, f"Auto-approval failed: {text}")
    # The error the other callers (the routes, the auto-apply after generation) get says the same.
    assert (refused.value.error_code, refused.value.message) == (code, text)
    # The batch's own log line names the code; the push's error is logged once, by the apply.
    line = the_batch_log_line(caplog, automatic)
    assert f"[{code}]" in line
    assert text not in line and error not in line


async def test_an_automatic_apply_past_the_daily_limit_is_no_failed_one(sessions, store, caplog):
    """It is only held back, as by the automatic checks: no note and no failure, and a later batch
    applies it. Until 2026-12-23 the merchant read "Auto-approval failed: Today's limit ..."."""
    owner = await an_owner(sessions, daily_limit=1)
    ids = await recommendations(sessions, owner, 2)

    with caplog.at_level(logging.INFO, logger=approval_module.__name__):
        applied, failures = await process_auto_approvals(sessions, owner)

    [held_back] = [ident for ident in ids if ident not in applied]
    assert failures == []
    after = await stored(sessions, held_back)
    assert (after.status, after.applied_at, after.note) == (PENDING, None, None)
    line = the_batch_log_line(caplog, held_back, "Auto-approval skipped")
    assert "[DAILY_LIMIT_REACHED]" in line and "(1/1 today)" in line


async def test_a_price_outside_the_bounds_is_noted_with_the_services_own_message(sessions, store):
    """OUT_OF_BOUNDS keeps the service's message, which names the price and the bounds (as the
    routes answer it)."""
    owner = await an_owner(sessions)
    recommendation_id = await a_recommendation(sessions, owner, await a_product(sessions, owner, min_price="60.00"))
    message = (
        "The recommended price 54.99 is outside the current price bounds (min 60.00, max none). "
        "Generate a new recommendation, or change the bounds."
    )

    applied, failures = await process_auto_approvals(sessions, owner)

    assert applied == []
    assert [(failure["error_code"], failure["error"]) for failure in failures] == [("OUT_OF_BOUNDS", message)]
    assert (await stored(sessions, recommendation_id)).note == f"Auto-approval failed: {message}"
    assert store.pushed == []
