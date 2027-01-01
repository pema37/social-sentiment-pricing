"""
Guards on applying a price recommendation (fixed 2026-12-11).

Every path that applies a recommendation without the merchant runs one check,
ApprovalService._automatic_apply_refusal(), on the product and the pricing settings as the
database holds them at that moment:

  * the product's Auto-Pricing opt-in, Product.auto_pricing_enabled, off by default
    (pricing-v-1);
  * the product's price is still the one the recommendation was made at (pricing-r2-3);
  * SettingsService.check_requires_approval() with the change the apply would make now:
    confidence, the increase and decrease limits, high-value products, blackout hours
    (pricing-r2-2).

The paths: process_auto_approvals() (the hourly job and
POST /recommendations/process-auto-approvals; PATCH /pricing/settings ran it until
2026-12-16, review F-M2), and the auto-apply right after a
recommendation is generated (RecommendationService._try_auto_apply,
CompetitorFallbackService._try_auto_apply), both through auto_approve_and_apply(). A
recommendation that fails the check stays PENDING for the merchant, untouched.

Every apply, the merchant's included, checks the min/max bounds as they are now (the
triggering rule's, else the product's) before the store is called: OUT_OF_BOUNDS
(pricing-v-2).

Also: applying a recommendation clears its rejection_reason (an earlier auto-approval
failure note); a failure note is written only while the recommendation is PENDING, and cut
to the column's 500 characters (pricing-r2-1, pricing-v-3); an unexpected error is reported
with a fixed text, never its own (pricing-r2-5), and with another one when the store may have
the price already; the PriceHistory row's change_percent fits NUMERIC(5,2) and the row is
written before the store is called (pricing-r2-6).

On a real AsyncSession (in-memory SQLite through aiosqlite), configured like the app's
(expire_on_commit=False). The store is a stand-in for EcommercePushService._push_to_platform,
the last step before the store client; nothing leaves the process.
"""

from __future__ import annotations

import contextlib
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

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_history import PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule, RuleAction, RuleType
from models.pricing_settings import PricingSettings
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.user import User
from services.pricing import approval_service
from services.pricing.approval_service import ApprovalError, ApprovalService

pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

pytestmark = pytest.mark.timeout(120)

# The tables the apply path reads or writes, and the ones their foreign keys point at.
TABLES = (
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


# ---------------------------------------------------------------------------
# SQLite stand-ins for what the models get from Postgres
# (as in tests/integration/test_price_apply_idempotency.py)
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    # A column declared UUID has NUMERIC affinity in SQLite: an all-digit id would be
    # stored as a number. Text keeps the 32 hex characters SQLAlchemy binds.
    return "CHAR(32)"


class _TimestampTZ(SQLITE_DATETIME):
    """DateTime(timezone=True) the way Postgres timestamptz behaves: store UTC, return aware UTC."""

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
    """Once this file has run, unload the core/services modules its tests imported.

    They were imported under conftest's mocked core.config (the push service, the
    generators); left in sys.modules, those copies would reach the next test file.
    models.* stay loaded: importing a SQLModel table module twice redefines its table.
    """
    loaded_before = set(sys.modules)
    yield
    for name in set(sys.modules) - loaded_before:
        if name.partition(".")[0] not in ("core", "services"):
            continue
        module = sys.modules.pop(name)
        parent_name, _, attribute = name.rpartition(".")
        if getattr(sys.modules.get(parent_name), attribute, None) is module:
            delattr(sys.modules[parent_name], attribute)


@pytest.fixture(autouse=True)
def no_side_channels():
    """No price_update event (Redis) and no outcome row: neither is what these tests look at."""
    with (
        patch.object(approval_service, "emit_price_changed", AsyncMock()),
        patch.object(ApprovalService, "_record_decision", AsyncMock()),
    ):
        yield


@pytest_asyncio.fixture
async def session_factory():
    """A fresh in-memory database per test; sessions configured like the app's."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=[model.__table__ for model in TABLES])
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def store():
    """
    The store: takes every price. Returns the list of (product id, price) pushed to it.
    EcommercePushService._push_to_platform is the stand-in, so push_price() itself runs.
    """
    pushed: list[tuple[UUID, Decimal]] = []

    async def push_to_platform(self, product, link):
        pushed.append((product.id, product.current_price))
        return {
            "platform": "shopify",
            "success": True,
            "external_id": link.external_product_id,
            "external_variant_id": link.external_variant_id,
            "new_price": float(product.current_price),
            "old_price": None,
        }

    push_module = importlib.import_module("services.pricing.ecommerce_push_service")
    with (
        patch.object(push_module.EcommercePushService, "_push_to_platform", push_to_platform),
        patch.object(push_module, "decrypt_token", return_value="shpua_fake_token"),
    ):
        yield pushed


@dataclass(frozen=True)
class Seeded:
    user_id: UUID
    product_id: UUID
    rec_id: UUID


async def seed(
    session_factory,
    *,
    auto_pricing: bool = True,
    product_price: str = "40.00",
    made_at: str = "40.00",
    recommended: str = "39.20",
    change: str = "-2.00",
    confidence: str = "0.90",
    status: RecommendationStatus = RecommendationStatus.PENDING,
    rejection_reason: str | None = None,
    product_bounds: tuple[str | None, str | None] = (None, None),
    rule_bounds: tuple[str | None, str | None] | None = None,
    **settings,
) -> Seeded:
    """
    A merchant with auto-approval on (thresholds 0.70 / +5 % / -10 %, no daily limit, no
    blackout hours, no high-value threshold; `settings` overrides any of them), one product
    linked to an active Shopify store, and one recommendation for it: by default PENDING,
    made at the product's price 40.00, a 2 % decrease to 39.20 at 0.90 confidence. With
    rule_bounds, the recommendation was triggered by a rule with those (min, max) bounds.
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
        current_price=Decimal(product_price),
        min_price=Decimal(product_bounds[0]) if product_bounds[0] else None,
        max_price=Decimal(product_bounds[1]) if product_bounds[1] else None,
        auto_pricing_enabled=auto_pricing,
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
    pricing_settings = PricingSettings(
        user_id=user.id,
        auto_approve_enabled=True,
        auto_approve_min_confidence=Decimal("0.70"),
        auto_approve_max_increase=Decimal("5.00"),
        auto_approve_max_decrease=Decimal("10.00"),
        max_auto_changes_per_day=0,  # no daily limit
        # No blackout hours: 0-0 is an empty window (start <= hour < end never holds).
        blackout_hours_start=0,
        blackout_hours_end=0,
        require_approval_above_price=None,
    )
    for name, value in settings.items():
        assert hasattr(pricing_settings, name), name
        setattr(pricing_settings, name, value)

    async with session_factory() as db:
        for row in (user, product, integration, link, pricing_settings):
            db.add(row)
            await db.flush()
        rule_id = None
        if rule_bounds is not None:
            rule = PricingRule(
                user_id=user.id,
                product_id=product.id,
                name="Follow the market",
                rule_type=RuleType.COMPETITOR_RELATIVE,
                action=RuleAction.DECREASE_PERCENT,
                action_value=Decimal("2.00"),
                min_price=Decimal(rule_bounds[0]) if rule_bounds[0] else None,
                max_price=Decimal(rule_bounds[1]) if rule_bounds[1] else None,
                created_at=now,
            )
            db.add(rule)
            await db.flush()
            rule_id = rule.id
        recommendation = PriceRecommendation(
            id=uuid4(),
            user_id=user.id,
            product_id=product.id,
            triggered_rule_id=rule_id,
            current_price=Decimal(made_at),
            recommended_price=Decimal(recommended),
            change_percent=Decimal(change),
            confidence_score=Decimal(confidence),
            reasoning="Competitors lowered their prices.",
            status=status,
            requires_approval=False,
            rejection_reason=rejection_reason,
            valid_until=now + timedelta(days=1),
            created_at=now,
        )
        db.add(recommendation)
        await db.commit()

    return Seeded(user_id=user.id, product_id=product.id, rec_id=recommendation.id)


async def stored(session_factory, seeded: Seeded) -> SimpleNamespace:
    """What the database holds (read in a new session: committed)."""
    async with session_factory() as db:
        recommendation = await db.get(PriceRecommendation, seeded.rec_id)
        product = await db.get(Product, seeded.product_id)
        history = (await db.execute(select(PriceHistory))).scalars().all()
        return SimpleNamespace(
            status=recommendation.status,
            rejection_reason=recommendation.rejection_reason,
            applied_at=recommendation.applied_at,
            price=product.current_price,
            history=[(row.old_price, row.new_price, row.change_percent) for row in history],
        )


# ---------------------------------------------------------------------------
# The automatic paths
# ---------------------------------------------------------------------------

AUTOMATIC_PATHS = [
    "process_auto_approvals",
    "RecommendationService._try_auto_apply",
    "CompetitorFallbackService._try_auto_apply",
]


async def apply_automatically(path: str, session_factory, seeded: Seeded) -> None:
    """Run one automatic apply path for the seeded recommendation, as its callers do."""
    async with session_factory() as db:
        if path == "process_auto_approvals":
            await ApprovalService(db).process_auto_approvals(seeded.user_id)
            return
        recommendation = await db.get(PriceRecommendation, seeded.rec_id)
        if path == "RecommendationService._try_auto_apply":
            module = importlib.import_module("services.pricing.recommendation_service")
            # _try_auto_apply uses nothing of the service but its session.
            await module.RecommendationService._try_auto_apply(SimpleNamespace(db=db), recommendation, seeded.user_id)
        else:
            module = importlib.import_module("services.pricing.competitor_fallback")
            await module.CompetitorFallbackService(db)._try_auto_apply(
                recommendation, seeded.user_id, SimpleNamespace(auto_approve_enabled=True)
            )
        # What the callers read next: loaded, whatever happened.
        assert recommendation.id == seeded.rec_id


@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
async def test_an_eligible_recommendation_is_applied_on_every_automatic_path(session_factory, store, path):
    seeded = await seed(session_factory)

    await apply_automatically(path, session_factory, seeded)

    assert store == [(seeded.product_id, Decimal("39.20"))]
    after = await stored(session_factory, seeded)
    assert (after.status, after.price) == (RecommendationStatus.APPLIED, Decimal("39.20"))
    assert after.history == [(Decimal("40.00"), Decimal("39.20"), Decimal("-2.00"))]


# The time SettingsService's blackout check reads while a case of
# test_a_recommendation_the_checks_refuse_is_left_pending_untouched runs (settings_clock_at):
# inside the "blackout hours" case's window. Until 2026-12-16 (apply-b) that window ran from the
# hour before to the end of the hour after the real UTC hour H at which this file was imported,
# so the case failed from (H+2):00 on: one to two hours after collection, depending on the
# minute (a slow full-suite run). The window wrapped past midnight correctly.
CHECK_TIME = datetime(2026, 12, 16, 3, 30, tzinfo=UTC)


@contextlib.contextmanager
def settings_clock_at(moment: datetime):
    """SettingsService's clock (the datetime its blackout check reads) set to `moment`, as the
    round 2b blackout tests set it: on this file's copy of the approval service and on the one
    the generation's auto-apply imports, if another test file loaded another since."""
    clock = SimpleNamespace(now=lambda tz=None: moment)
    with contextlib.ExitStack() as stack:
        for module in {approval_service, importlib.import_module(approval_service.__name__)}:
            stack.enter_context(patch.dict(module.SettingsService._is_blackout_period.__globals__, datetime=clock))
        yield


LEFT_FOR_REVIEW = {
    # pricing-v-1: the merchant never turned Auto-Pricing on for the product (the default)
    "auto-pricing off": {"auto_pricing": False},
    # pricing-r2-3: the price moved from 40.00 to 50.00 since; 39.20 would now be -21.6 %
    "price changed since": {"product_price": "50.00"},
    # pricing-r2-2: high-value product
    "above the approval price": {"require_approval_above_price": Decimal("35.00")},
    # pricing-r2-2: no automatic change during blackout hours (02:00-05:00 UTC, the check run at CHECK_TIME)
    "blackout hours": {"blackout_hours_start": 2, "blackout_hours_end": 5},
    # the -2 % change is beyond a 1 % decrease limit
    "beyond the decrease limit": {"auto_approve_max_decrease": Decimal("1.00")},
    # 0.90 is below the threshold
    "below the confidence threshold": {"auto_approve_min_confidence": Decimal("0.95")},
}


@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
@pytest.mark.parametrize("case", list(LEFT_FOR_REVIEW))
async def test_a_recommendation_the_checks_refuse_is_left_pending_untouched(session_factory, store, path, case):
    seeded = await seed(session_factory, **LEFT_FOR_REVIEW[case])
    price_before = (await stored(session_factory, seeded)).price

    with settings_clock_at(CHECK_TIME):
        await apply_automatically(path, session_factory, seeded)

    assert store == []
    after = await stored(session_factory, seeded)
    assert (after.status, after.rejection_reason, after.applied_at) == (RecommendationStatus.PENDING, None, None)
    assert (after.price, after.history) == (price_before, [])


async def test_process_auto_approvals_reports_no_failure_for_a_recommendation_left_for_review(session_factory, store):
    seeded = await seed(session_factory, auto_pricing=False)

    async with session_factory() as db:
        service = ApprovalService(db)
        applied = await service.process_auto_approvals(seeded.user_id)

    assert (applied, service.last_auto_approval_failures) == ([], [])


@pytest.mark.parametrize("changed", ["product", "settings"])
async def test_the_automatic_check_reads_the_product_and_settings_as_they_are_now(session_factory, store, changed):
    """The session already holds the product and the settings as they were; another
    session (the merchant's request) changes one of them since. The check uses the new values."""
    seeded = await seed(session_factory)

    async with session_factory() as db:
        service = ApprovalService(db)
        await db.get(Product, seeded.product_id)  # loaded here, before the change
        await service._get_user_settings(seeded.user_id)

        async with session_factory() as other:
            if changed == "product":
                product = await other.get(Product, seeded.product_id)
                product.auto_pricing_enabled = False
            else:
                settings = (await other.execute(select(PricingSettings))).scalars().one()
                settings.require_approval_above_price = Decimal("35.00")
            await other.commit()

        with pytest.raises(ApprovalError) as refused:
            await service.auto_approve_and_apply(seeded.rec_id, seeded.user_id)

    assert refused.value.error_code == "REQUIRES_REVIEW"
    assert store == []
    assert (await stored(session_factory, seeded)).status == RecommendationStatus.PENDING


async def test_apply_price_for_an_automatic_caller_returns_a_refused_recommendation_to_review(session_factory, store):
    """The stuck-recommendation task applies AUTO_APPROVED recommendations without the merchant."""
    seeded = await seed(session_factory, auto_pricing=False, status=RecommendationStatus.AUTO_APPROVED)

    async with session_factory() as db:
        with pytest.raises(ApprovalError) as refused:
            await ApprovalService(db).apply_price(seeded.rec_id, seeded.user_id, automatic=True)

    assert refused.value.error_code == "REQUIRES_REVIEW"
    assert store == []
    assert (await stored(session_factory, seeded)).status == RecommendationStatus.PENDING


async def test_the_merchants_own_approval_does_not_need_the_automatic_checks(session_factory, store):
    """POST /recommendations/{id}/approve: the merchant approves, Auto-Pricing or not."""
    seeded = await seed(session_factory, auto_pricing=False, require_approval_above_price=Decimal("35.00"))

    async with session_factory() as db:
        applied = await ApprovalService(db).auto_approve_and_apply(seeded.rec_id, seeded.user_id, automatic=False)
        assert (applied.status, applied.reviewed_by) == (RecommendationStatus.APPLIED, seeded.user_id)

    assert store == [(seeded.product_id, Decimal("39.20"))]


# ---------------------------------------------------------------------------
# The min/max bounds, at every apply (pricing-v-2)
# ---------------------------------------------------------------------------

OUT_OF_BOUNDS = {
    "product min raised since": {"product_bounds": ("45.00", None)},
    "product max lowered since": {"recommended": "41.00", "change": "2.50", "product_bounds": (None, "40.50")},
    "rule min": {"rule_bounds": ("39.50", None)},
    "rule max": {"recommended": "41.00", "change": "2.50", "rule_bounds": (None, "40.50")},
}

APPLIES = {
    "process_auto_approvals": RecommendationStatus.PENDING,
    "approve (merchant)": RecommendationStatus.PENDING,
    "apply_price (merchant)": RecommendationStatus.APPROVED,
}


async def apply(how: str, session_factory, seeded: Seeded) -> ApprovalError | None:
    """Apply the seeded recommendation `how`; the ApprovalError it ended with, if any."""
    async with session_factory() as db:
        service = ApprovalService(db)
        try:
            if how == "process_auto_approvals":
                await service.process_auto_approvals(seeded.user_id)
                [failure] = service.last_auto_approval_failures or [None]
                return None if failure is None else ApprovalError(failure["error"], failure["error_code"])
            if how == "approve (merchant)":
                await service.auto_approve_and_apply(seeded.rec_id, seeded.user_id, automatic=False)
            else:
                await service.apply_price(seeded.rec_id, seeded.user_id)
        except ApprovalError as error:
            return error
    return None


@pytest.mark.parametrize("how", list(APPLIES))
@pytest.mark.parametrize("case", list(OUT_OF_BOUNDS))
async def test_a_price_outside_the_bounds_now_is_refused_before_the_store_is_called(session_factory, store, how, case):
    seeded = await seed(session_factory, status=APPLIES[how], **OUT_OF_BOUNDS[case])

    error = await apply(how, session_factory, seeded)

    assert error is not None and error.error_code == "OUT_OF_BOUNDS", error
    assert store == []
    after = await stored(session_factory, seeded)
    assert (after.status, after.applied_at, after.price, after.history) == (
        APPLIES[how],
        None,
        Decimal("40.00"),
        [],
    )


async def test_a_rule_bound_takes_the_place_of_the_products_as_when_the_price_was_generated(session_factory, store):
    """BoundaryEnforcer: rule.min_price or product.min_price. A rule minimum of 30.00 lets
    39.20 through although the product's own minimum is 45.00."""
    seeded = await seed(session_factory, product_bounds=("45.00", None), rule_bounds=("30.00", None))

    assert await apply("approve (merchant)", session_factory, seeded) is None
    assert store == [(seeded.product_id, Decimal("39.20"))]


async def test_process_auto_approvals_records_why_a_price_outside_the_bounds_was_not_applied(session_factory, store):
    seeded = await seed(session_factory, product_bounds=("45.00", None))

    async with session_factory() as db:
        service = ApprovalService(db)
        await service.process_auto_approvals(seeded.user_id)
        [failure] = service.last_auto_approval_failures

    assert failure["error_code"] == "OUT_OF_BOUNDS"
    after = await stored(session_factory, seeded)
    assert after.status == RecommendationStatus.PENDING
    assert after.rejection_reason.startswith("Auto-approval failed: ")


async def test_every_automatic_path_notes_the_same_why_a_price_was_not_applied(session_factory, store):
    """Until 2026-12-31 the two that apply right after a generation noted nothing: the merchant saw a
    pending recommendation without a reason, until the scheduled batch tried it again."""
    notes = []
    for path in AUTOMATIC_PATHS:
        seeded = await seed(session_factory, product_bounds=("45.00", None))
        await apply_automatically(path, session_factory, seeded)
        after = await stored(session_factory, seeded)
        assert after.status == RecommendationStatus.PENDING
        notes.append(after.rejection_reason)

    assert notes[0].startswith("Auto-approval failed: ")
    assert notes == [notes[0]] * 3


# ---------------------------------------------------------------------------
# rejection_reason (pricing-r2-1, pricing-v-3)
# ---------------------------------------------------------------------------

EARLIER_NOTE = "Auto-approval failed: Product not linked to any active platform"


@pytest.mark.parametrize(
    ("method", "status"),
    [
        ("auto_approve_and_apply", RecommendationStatus.PENDING),
        ("apply_price", RecommendationStatus.APPROVED),
    ],
)
async def test_applying_clears_an_earlier_failure_note(session_factory, store, method, status):
    seeded = await seed(session_factory, status=status, rejection_reason=EARLIER_NOTE)

    async with session_factory() as db:
        await getattr(ApprovalService(db), method)(seeded.rec_id, seeded.user_id)

    after = await stored(session_factory, seeded)
    assert (after.status, after.rejection_reason) == (RecommendationStatus.APPLIED, None)


@pytest.mark.parametrize(
    "status",
    [RecommendationStatus.APPLIED, RecommendationStatus.REJECTED, RecommendationStatus.AUTO_APPROVED],
)
async def test_a_failure_note_is_written_only_on_a_pending_recommendation(session_factory, status):
    merchants_reason = "Too aggressive" if status == RecommendationStatus.REJECTED else None
    seeded = await seed(session_factory, status=status, rejection_reason=merchants_reason)

    async with session_factory() as db:
        await ApprovalService(db)._note_auto_approval_failure(seeded.rec_id, "Auto-approval failed: Invalid status")

    after = await stored(session_factory, seeded)
    assert (after.status, after.rejection_reason) == (status, merchants_reason)


async def test_a_failure_note_is_cut_to_what_the_column_holds(session_factory):
    """A note carries one text per error code: no push's own text ("Platform push failed: shopify:
    ...", one part per store link that failed) since round 2b, and the routes' text since apply-b
    (2026-12-16). None reads this long: the cut stays as a safety net."""
    seeded = await seed(session_factory)
    note = "Auto-approval failed: " + " ".join(f"Reason {n} of many." for n in range(60))
    assert len(note) > 500

    async with session_factory() as db:
        await ApprovalService(db)._note_auto_approval_failure(seeded.rec_id, note)

    assert (await stored(session_factory, seeded)).rejection_reason == note[:500]


# ---------------------------------------------------------------------------
# An unexpected error (pricing-r2-5)
# ---------------------------------------------------------------------------

NOT_APPLIED_BECAUSE_OF_AN_ERROR = (
    "ActualPrice could not apply this price because of an error on its side. Review it and approve it yourself."
)


async def test_an_unexpected_error_is_reported_with_a_fixed_text(session_factory, store):
    """Until 2026-12-23 the note, which the review queue shows, and the list named the exception's type."""
    seeded = await seed(session_factory)
    push_module = importlib.import_module("services.pricing.ecommerce_push_service")
    crash = AsyncMock(side_effect=RuntimeError("UPDATE products SET current_price=... [parameters: secret]"))

    async with session_factory() as db:
        service = ApprovalService(db)
        with patch.object(push_module.EcommercePushService, "push_price", crash):
            applied = await service.process_auto_approvals(seeded.user_id)

    assert applied == []
    assert service.last_auto_approval_failures == [
        {
            "recommendation_id": str(seeded.rec_id),
            "product_id": str(seeded.product_id),
            "error_code": "UNEXPECTED_ERROR",
            "error": NOT_APPLIED_BECAUSE_OF_AN_ERROR,
        }
    ]
    after = await stored(session_factory, seeded)
    # Free to be tried again: the apply's claim was given back.
    assert (after.status, after.applied_at, after.price) == (RecommendationStatus.PENDING, None, Decimal("40.00"))
    assert after.rejection_reason == f"Auto-approval failed: {NOT_APPLIED_BECAUSE_OF_AN_ERROR}"


@pytest.mark.parametrize("path", AUTOMATIC_PATHS)
async def test_an_unexpected_error_leaves_its_note_on_every_automatic_path(session_factory, store, path):
    seeded = await seed(session_factory)
    push_module = importlib.import_module("services.pricing.ecommerce_push_service")
    crash = AsyncMock(side_effect=RuntimeError("UPDATE products SET current_price=... [parameters: secret]"))

    with patch.object(push_module.EcommercePushService, "push_price", crash):
        await apply_automatically(path, session_factory, seeded)

    after = await stored(session_factory, seeded)
    assert (after.status, after.applied_at, after.price) == (RecommendationStatus.PENDING, None, Decimal("40.00"))
    assert after.rejection_reason == f"Auto-approval failed: {NOT_APPLIED_BECAUSE_OF_AN_ERROR}"


NOT_RECORDED = "The store took the new price, but ActualPrice could not record the push. Try again."


@pytest.mark.parametrize(
    ("recorded", "readable"),
    [
        pytest.param(False, True, id="the commit fails"),
        pytest.param(True, True, id="the answer to the commit is lost"),
        pytest.param(False, False, id="the database cannot be read after it either"),
    ],
)
async def test_an_error_once_the_store_has_the_price_is_not_reported_as_not_applied(
    session_factory, store, recorded, readable
):
    """The connection is lost at the commit that records the price, which the store has by then.
    The list said that ActualPrice could not apply it, and to approve it (found 2026-12-23); then
    that the store may have the price, and the claim stood for 30 minutes. BUG-930 (2026-12-24):
    the claim is given back with the text written for this case, and a commit that went through
    is an apply like any other."""
    seeded = await seed(session_factory)

    async with session_factory() as db:
        commit, get = db.commit, db.get
        lost = []

        async def lost_after_the_push():
            if lost or not store:
                return await commit()
            lost.append(True)
            if recorded:
                await commit()
            raise ConnectionResetError("connection lost")

        async def read(*args, **kwargs):
            if lost and not readable:
                raise ConnectionResetError("connection lost")
            return await get(*args, **kwargs)

        service = ApprovalService(db)
        with patch.object(db, "commit", lost_after_the_push), patch.object(db, "get", read):
            applied = await service.process_auto_approvals(seeded.user_id)

    assert store == [(seeded.product_id, Decimal("39.20"))]
    after = await stored(session_factory, seeded)
    if recorded:
        assert ([rec.id for rec in applied], service.last_auto_approval_failures) == ([seeded.rec_id], [])
        assert (after.status, after.rejection_reason, after.price) == (
            RecommendationStatus.APPLIED,
            None,
            Decimal("39.20"),
        )
        assert after.applied_at is not None
        return

    assert applied == []
    assert service.last_auto_approval_failures == [
        {
            "recommendation_id": str(seeded.rec_id),
            "product_id": str(seeded.product_id),
            "error_code": "METADATA_FLUSH_FAILED",
            "error": NOT_RECORDED,
        }
    ]
    assert (after.status, after.applied_at, after.price) == (RecommendationStatus.PENDING, None, Decimal("40.00"))
    assert after.rejection_reason == (f"Auto-approval failed: {NOT_RECORDED}" if readable else None)


# ---------------------------------------------------------------------------
# The PriceHistory row (pricing-r2-6)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("old_price", "new_price", "recommendation_change", "expected"),
    [
        # the change between the row's own prices
        ("40.00", "39.20", "-2.00", "-2.00"),
        ("25.00", "29.49", "-7.84", "17.96"),
        # no old price to compute against: the recommendation's figure, within the column
        ("0.00", "10.00", "-7.84", "-7.84"),
        ("0.00", "10.00", "1500.00", "999.99"),
        ("0.00", "10.00", "-1500.00", "-999.99"),
        # beyond what NUMERIC(5, 2) holds: the column's limit
        ("1.00", "50.00", "5.00", "999.99"),
    ],
)
def test_the_history_change_percent_always_fits_the_column(old_price, new_price, recommendation_change, expected):
    value = approval_service._history_change_percent(
        Decimal(old_price), Decimal(new_price), Decimal(recommendation_change)
    )
    assert value == Decimal(expected)


@pytest.mark.parametrize("method", ["auto_approve_and_apply", "apply_price"])
async def test_the_history_row_is_written_before_the_store_is_called(session_factory, method):
    """A row the database refuses must fail the apply before any store has the new price."""
    status = RecommendationStatus.PENDING if method == "auto_approve_and_apply" else RecommendationStatus.APPROVED
    seeded = await seed(session_factory, status=status)
    push_module = importlib.import_module("services.pricing.ecommerce_push_service")
    unwritten_when_pushed = []

    async def push_price(self, product):
        unwritten_when_pushed.extend(row for row in self.db.new if isinstance(row, PriceHistory))
        return {"success": True, "platform": "shopify"}

    async with session_factory() as db:
        with patch.object(push_module.EcommercePushService, "push_price", push_price):
            await getattr(ApprovalService(db), method)(seeded.rec_id, seeded.user_id)

    assert unwritten_when_pushed == []
    assert (await stored(session_factory, seeded)).history == [(Decimal("40.00"), Decimal("39.20"), Decimal("-2.00"))]
