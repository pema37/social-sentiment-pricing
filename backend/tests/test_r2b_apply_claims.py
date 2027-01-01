"""
The price apply after round 2b (2026-12-11): the claim and the last write.

  pricing-r3-3   An apply that stops before any store is called gives its claim back,
                 whether it was cancelled (asyncio.CancelledError: what
                 workers/event_loop.run_async raises into a task when Celery's soft time
                 limit fires, or a deploy) or failed, at the refresh right after the claim
                 included, or at the claim's own commit. Until then a cancelled apply
                 (CancelledError is not an Exception) and an error at that refresh left the
                 recommendation claimed for good, with no store called. Once a store may
                 have been called, the claim stays: ApprovalService.recover_expired_claims()
                 gives it back after APPLY_CLAIM_LEASE as PENDING, with a note, and no
                 automatic path applies such a recommendation again.
  pricing-r3-8   reject() writes only a PENDING recommendation, and the APPLIED write only
                 the apply's own claim: conditional UPDATEs checked by their row counts.
                 Until then both wrote by primary key whatever had happened since they read
                 the row (a reject could land on a claimed recommendation, which was then
                 applied and marked APPLIED over it).
  pricing-r3-11  The merchant's Approve is recorded as merchant_decision "accepted" (it was
                 "auto_applied").
  pricing-r3-1   applied_to_platform (VARCHAR(50)) is stored cut to 50 characters.
  VARIANT_PRICES_DIFFER (push area, 2026-12-11: nothing is pushed when a product's variants
                 have different store prices) gives the claim back like any failed push; an
                 automatic apply_price sends the recommendation back to PENDING for review.
  Fix pass       (after review) An automatic apply_price of a merchant's APPROVED
                 recommendation that gives its claim back keeps the approval (it went back
                 to PENDING). A failed push is reported with a fixed text, not the store's
                 answer (the failure note, the failures list, the error); the answer is
                 logged. The test data seed "no blackout hours" as 0-0: seeded None, the
                 settings were stored 0-6 UTC, and the automatic cases failed at those hours.

On a real AsyncSession (in-memory SQLite through aiosqlite, configured like the app's:
expire_on_commit=False), with the real ApprovalService and EcommercePushService. The store
is a stand-in patched onto EcommercePushService._push_to_platform, the last step before
the store client; the price_update event is a stand-in too. Nothing leaves the process.

Limit: every session shares one SQLite connection (StaticPool), so the races here are
interleavings of one connection's statements, not Postgres row locks.
"""

from __future__ import annotations

import asyncio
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
from sqlalchemy import DateTime, delete, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select

from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_history import PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule
from models.pricing_settings import PricingSettings
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.user import User
from services.pricing import approval_service as approval_module
from services.pricing.approval_service import APPLY_CLAIM_LEASE, ApprovalError, ApprovalService

pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

PENDING = RecommendationStatus.PENDING
APPROVED = RecommendationStatus.APPROVED
AUTO_APPROVED = RecommendationStatus.AUTO_APPROVED
APPLIED = RecommendationStatus.APPLIED
REJECTED = RecommendationStatus.REJECTED

# The texts these tests pin (written out: the tests must fail, not error, on the code before).
RECOVERED_NOTE = "The last apply did not finish. Review and approve it again."
VARIANTS_DIFFER = (
    "This product's variants have different prices in your store, so ActualPrice can't apply one price "
    "to all of them. Change these prices in your store."
)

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


# ---------------------------------------------------------------------------
# SQLite stand-ins for what the models get from Postgres
# (as in tests/integration/test_price_apply_idempotency.py)
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    # A column declared UUID has NUMERIC affinity in SQLite: text keeps the 32 hex characters.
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
    """Once this file has run, unload the core/services modules its tests imported (under
    conftest's mocked core.config). models.* stay: a table module imported twice redefines its table."""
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
    """Sessions on a fresh in-memory database, configured like the app's (expire_on_commit=False)."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture(autouse=True)
def price_events():
    """The price_update event the apply sends once the new price is committed (a stand-in)."""
    with patch.object(approval_module, "emit_price_changed", AsyncMock()) as emitted:
        yield emitted


@pytest.fixture
def store():
    """
    The store (EcommercePushService._push_to_platform and decrypt_token are stand-ins, so
    push_price itself runs): it takes every price. .pushed lists the prices sent to it;
    .during_push, when set, is awaited inside the push, before the store answers.
    """
    record = SimpleNamespace(pushed=[], during_push=None)

    async def push_to_platform(self, product, link, **kwargs):
        record.pushed.append(product.current_price)
        if record.during_push is not None:
            await record.during_push()
        return {
            "platform": "shopify",
            "success": True,
            "external_id": link.external_product_id,
            "external_variant_id": link.external_variant_id,
            "new_price": float(product.current_price),
            "old_price": None,
        }

    with (
        patch(
            "services.pricing.ecommerce_push_service.EcommercePushService._push_to_platform",
            autospec=True,
            side_effect=push_to_platform,
        ),
        patch("services.pricing.ecommerce_push_service.decrypt_token", return_value="shpua_fake_token"),
    ):
        yield record


# ---------------------------------------------------------------------------
# The data
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Shop:
    user_id: UUID
    product_id: UUID


async def a_shop(sessions, *, store_prices=(49.99,)) -> Shop:
    """
    A merchant with auto-approval on (confidence 0.70, increases up to 25 %, no daily limit,
    no blackout hours, no high-value threshold) and one product at 49.99, opted in to
    Auto-Pricing, linked to an active Shopify store by one variant link per store price.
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
        current_price=Decimal("49.99"),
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
    links = [
        ProductIntegrationLink(
            id=uuid4(),
            product_id=product.id,
            integration_id=integration.id,
            external_product_id="gid://shopify/Product/1",
            external_variant_id=f"gid://shopify/ProductVariant/{number}",
            external_price=store_price,
            sync_enabled=True,
            created_at=now,
            updated_at=now,
        )
        for number, store_price in enumerate(store_prices, start=1)
    ]
    settings = PricingSettings(
        user_id=user.id,
        auto_approve_enabled=True,
        auto_approve_min_confidence=Decimal("0.70"),
        auto_approve_max_increase=Decimal("25.00"),
        auto_approve_max_decrease=Decimal("10.00"),
        max_auto_changes_per_day=0,
        # No blackout hours: 0-0 is an empty window (start <= hour < end never holds).
        blackout_hours_start=0,
        blackout_hours_end=0,
        require_approval_above_price=None,
    )
    async with sessions() as db:
        for row in (user, product, integration, *links, settings):
            db.add(row)
            await db.flush()
        await db.commit()
    return Shop(user_id=user.id, product_id=product.id)


async def a_recommendation(sessions, shop: Shop, status, *, applied_at=None, note=None) -> UUID:
    """49.99 -> 59.99 (+20 %) at 0.95 confidence, made at the product's price, valid for a day."""
    now = datetime.now(UTC)
    async with sessions() as db:
        recommendation = PriceRecommendation(
            id=uuid4(),
            user_id=shop.user_id,
            product_id=shop.product_id,
            current_price=Decimal("49.99"),
            recommended_price=Decimal("59.99"),
            change_percent=Decimal("20.00"),
            confidence_score=Decimal("0.95"),
            reasoning="Competitors raised their prices.",
            status=status,
            requires_approval=False,
            applied_at=applied_at,
            rejection_reason=note,
            valid_until=now + timedelta(days=1),
            created_at=now,
        )
        db.add(recommendation)
        await db.commit()
        return recommendation.id


async def stored(sessions, shop: Shop, recommendation_id: UUID) -> SimpleNamespace:
    """What the database holds (read in a new session: committed)."""
    async with sessions() as db:
        recommendation = await db.get(PriceRecommendation, recommendation_id)
        product = await db.get(Product, shop.product_id)
        history = (
            (await db.execute(select(PriceHistory).where(PriceHistory.product_id == shop.product_id))).scalars().all()
        )
        return SimpleNamespace(
            status=recommendation.status,
            applied_at=recommendation.applied_at,
            note=recommendation.rejection_reason,
            platform=recommendation.applied_to_platform,
            reviewed_by=recommendation.reviewed_by,
            price=product.current_price,
            history=[(row.old_price, row.new_price) for row in history],
        )


async def age_the_claim(sessions, recommendation_id: UUID, by: timedelta) -> None:
    async with sessions() as db:
        recommendation = await db.get(PriceRecommendation, recommendation_id)
        recommendation.applied_at -= by
        await db.commit()


# The ways a recommendation is applied: (method, keyword arguments, status it is applied
# from, status once its claim is given back, status while it is claimed).
CALLERS = {
    # POST /recommendations/{id}/approve
    "merchant approve": ("auto_approve_and_apply", {"automatic": False}, PENDING, PENDING, APPROVED),
    # process_auto_approvals and the auto-apply after generation
    "automatic approve": ("auto_approve_and_apply", {}, PENDING, PENDING, AUTO_APPROVED),
    # POST /recommendations/{id}/apply
    "merchant apply": ("apply_price", {}, APPROVED, APPROVED, APPROVED),
    # the stuck-recommendation task: back to PENDING, for the merchant to review
    "automatic apply": ("apply_price", {"automatic": True}, AUTO_APPROVED, PENDING, AUTO_APPROVED),
    # an automatic apply of the merchant's own approval (no caller does it today): given
    # back, it keeps the approval, as _return_to_review keeps it (fix pass: it went to PENDING)
    "automatic apply of an approval": ("apply_price", {"automatic": True}, APPROVED, APPROVED, APPROVED),
}


def apply(service: ApprovalService, caller: str, recommendation_id: UUID, user_id: UUID):
    method, kwargs, *_ = CALLERS[caller]
    return getattr(service, method)(recommendation_id, user_id, **kwargs)


def a_blocker():
    """An async callable that never returns once called, and the event it sets then."""
    reached = asyncio.Event()

    async def block(*args, **kwargs):
        reached.set()
        await asyncio.Event().wait()

    return block, reached


async def cancel_once_reached(coroutine, reached: asyncio.Event) -> None:
    """
    Run `coroutine` as a task until it reaches `reached`, then cancel it, as
    workers/event_loop.run_async does when Celery's soft time limit fires, and wait for it.
    """
    task = asyncio.ensure_future(coroutine)
    waiting = asyncio.ensure_future(reached.wait())
    done, _ = await asyncio.wait({task, waiting}, timeout=60, return_when=asyncio.FIRST_COMPLETED)
    waiting.cancel()
    if task in done:
        pytest.fail(f"the apply ended ({task.result()!r}) before it reached the point where it is cancelled")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# ---------------------------------------------------------------------------
# pricing-r3-3: stopped before any store is called -> the claim is given back
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("caller", list(CALLERS))
@pytest.mark.parametrize(
    ("step", "stop"),
    [
        ("refresh", "cancelled"),  # the refresh right after the claim (it was outside the guarded block)
        ("flush", "cancelled"),  # the new price and its history row, written before the push
        ("refresh", "connection lost"),
    ],
)
async def test_an_apply_stopped_before_any_store_is_called_gives_its_claim_back(sessions, store, caller, step, stop):
    shop = await a_shop(sessions)
    _method, _kwargs, status, given_back_as, _claimed_as = CALLERS[caller]
    recommendation_id = await a_recommendation(sessions, shop, status)

    async with sessions() as db:
        service = ApprovalService(db)
        if stop == "cancelled":
            block, reached = a_blocker()
            with patch.object(db, step, new=block):
                await cancel_once_reached(apply(service, caller, recommendation_id, shop.user_id), reached)
        else:

            async def connection_lost(*args, **kwargs):
                raise ConnectionResetError("connection reset by peer")

            with patch.object(db, step, new=connection_lost), pytest.raises(ConnectionResetError):
                await apply(service, caller, recommendation_id, shop.user_id)

    after = await stored(sessions, shop, recommendation_id)
    assert (after.status, after.applied_at) == (given_back_as, None)
    assert (after.price, after.history, store.pushed) == (Decimal("49.99"), [], [])

    # And it can be applied: by the merchant, from where it was given back.
    async with sessions() as db:
        service = ApprovalService(db)
        if given_back_as == PENDING:
            applied = await service.auto_approve_and_apply(recommendation_id, shop.user_id, automatic=False)
        else:
            applied = await service.apply_price(recommendation_id, shop.user_id)
        assert applied.status == APPLIED
    assert store.pushed == [Decimal("59.99")]


@pytest.mark.parametrize("caller", list(CALLERS))
async def test_an_apply_cancelled_while_its_claim_is_committed_gives_the_claim_back(sessions, store, caller):
    """The claim's commit reached the database, but the apply was cancelled before it heard back."""
    shop = await a_shop(sessions)
    _method, _kwargs, status, given_back_as, _claimed_as = CALLERS[caller]
    recommendation_id = await a_recommendation(sessions, shop, status)

    async with sessions() as db:
        real_commit = db.commit
        reached = asyncio.Event()
        commits = []

        async def committed_then_cancelled():
            commits.append(True)
            await real_commit()
            if len(commits) == 1:  # the claim's; the ones after it go through
                reached.set()
                await asyncio.Event().wait()

        with patch.object(db, "commit", new=committed_then_cancelled):
            await cancel_once_reached(apply(ApprovalService(db), caller, recommendation_id, shop.user_id), reached)

    after = await stored(sessions, shop, recommendation_id)
    assert (after.status, after.applied_at, store.pushed) == (given_back_as, None, [])


# ---------------------------------------------------------------------------
# pricing-r3-3: stopped once a store may have the price -> claimed until recovered
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("caller", ["merchant approve", "automatic approve", "merchant apply"])
async def test_an_apply_cancelled_while_the_store_is_called_keeps_its_claim_until_it_is_recovered(
    sessions, store, caller
):
    shop = await a_shop(sessions)
    _method, _kwargs, status, _given_back_as, claimed_as = CALLERS[caller]
    recommendation_id = await a_recommendation(sessions, shop, status)
    block, reached = a_blocker()
    store.during_push = block

    async with sessions() as db:
        await cancel_once_reached(apply(ApprovalService(db), caller, recommendation_id, shop.user_id), reached)
    store.during_push = None

    # The store may have the new price: the claim stays, nothing else applies it.
    after = await stored(sessions, shop, recommendation_id)
    assert (after.status, after.applied_at is not None) == (claimed_as, True)
    assert (after.price, after.history, store.pushed) == (Decimal("49.99"), [], [Decimal("59.99")])
    async with sessions() as db:
        service = ApprovalService(db)
        with pytest.raises(ApprovalError) as refused:
            if caller == "merchant apply":
                await service.apply_price(recommendation_id, shop.user_id)
            else:
                await service.auto_approve_and_apply(recommendation_id, shop.user_id, automatic=False)
        assert refused.value.error_code == "APPLY_IN_PROGRESS"
        assert await service.recover_expired_claims() == 0  # not before the lease is over

    await age_the_claim(sessions, recommendation_id, APPLY_CLAIM_LEASE + timedelta(minutes=1))
    async with sessions() as db:
        assert await ApprovalService(db).recover_expired_claims() == 1

    after = await stored(sessions, shop, recommendation_id)
    assert (after.status, after.applied_at, after.note) == (PENDING, None, RECOVERED_NOTE)

    # No automatic path applies it again: the store may have the price already.
    async with sessions() as db:
        service = ApprovalService(db)
        assert await service.process_auto_approvals(shop.user_id) == []
        assert service.last_auto_approval_failures == []
        with pytest.raises(ApprovalError) as refused:
            await service.auto_approve_and_apply(recommendation_id, shop.user_id)
        assert refused.value.error_code == "REQUIRES_REVIEW"
    assert store.pushed == [Decimal("59.99")]
    assert (await stored(sessions, shop, recommendation_id)).note == RECOVERED_NOTE

    # The merchant approves it again: applied, the note gone.
    async with sessions() as db:
        applied = await ApprovalService(db).auto_approve_and_apply(recommendation_id, shop.user_id, automatic=False)
        assert applied.status == APPLIED
    after = await stored(sessions, shop, recommendation_id)
    assert (after.status, after.note, after.price) == (APPLIED, None, Decimal("59.99"))
    assert store.pushed == [Decimal("59.99"), Decimal("59.99")]


async def test_the_recovery_gives_back_only_claims_older_than_the_lease(sessions):
    shop = await a_shop(sessions)
    now = datetime.now(UTC)
    expired = now - APPLY_CLAIM_LEASE - timedelta(minutes=1)
    rows = {
        "approved, expired claim": (APPROVED, expired),
        "auto-approved, expired claim": (AUTO_APPROVED, expired),
        "auto-approved, live claim": (AUTO_APPROVED, now - timedelta(minutes=1)),
        "auto-approved, never claimed": (AUTO_APPROVED, None),
        "applied": (APPLIED, expired),
        "pending": (PENDING, None),
    }
    ids = {name: await a_recommendation(sessions, shop, status, applied_at=at) for name, (status, at) in rows.items()}

    async with sessions() as db:
        assert await ApprovalService(db).recover_expired_claims() == 2

    after = {name: await stored(sessions, shop, ident) for name, ident in ids.items()}
    assert {name: (row.status, row.applied_at is None, row.note) for name, row in after.items()} == {
        "approved, expired claim": (PENDING, True, RECOVERED_NOTE),
        "auto-approved, expired claim": (PENDING, True, RECOVERED_NOTE),
        "auto-approved, live claim": (AUTO_APPROVED, False, None),
        "auto-approved, never claimed": (AUTO_APPROVED, True, None),
        "applied": (APPLIED, False, None),
        "pending": (PENDING, True, None),
    }


async def test_an_automatic_apply_does_not_take_an_expired_claim_again(sessions, store):
    """apply_price(automatic=True) applies only a recommendation never claimed: after an
    expired claim the store may have the price already; the recovery hands it to the merchant."""
    shop = await a_shop(sessions)
    expired = datetime.now(UTC) - APPLY_CLAIM_LEASE - timedelta(minutes=1)
    recommendation_id = await a_recommendation(sessions, shop, AUTO_APPROVED, applied_at=expired)

    async with sessions() as db:
        with pytest.raises(ApprovalError) as refused:
            await ApprovalService(db).apply_price(recommendation_id, shop.user_id, automatic=True)

    assert refused.value.error_code == "INVALID_STATUS"
    assert store.pushed == []
    after = await stored(sessions, shop, recommendation_id)
    assert (after.status, after.applied_at is not None) == (AUTO_APPROVED, True)


# ---------------------------------------------------------------------------
# pricing-r3-8: the writes are conditional
# ---------------------------------------------------------------------------


async def test_a_reject_does_not_overwrite_a_claim_made_after_it_read_the_recommendation(sessions, store):
    shop = await a_shop(sessions)
    recommendation_id = await a_recommendation(sessions, shop, PENDING)
    claimed_at = datetime.now(UTC)

    async with sessions() as db:
        service = ApprovalService(db)
        read = service._get_recommendation

        async def read_then_claimed_by_an_apply(*args):
            recommendation = await read(*args)  # PENDING, as read
            async with sessions() as other:  # the hourly job claims it meanwhile
                await other.execute(
                    update(PriceRecommendation)
                    .where(PriceRecommendation.id == recommendation_id)
                    .values(status=AUTO_APPROVED, applied_at=claimed_at)
                )
                await other.commit()
            return recommendation

        with (
            patch.object(service, "_get_recommendation", read_then_claimed_by_an_apply),
            pytest.raises(ApprovalError) as refused,
        ):
            await service.reject(recommendation_id, shop.user_id, reason="Too expensive")

    assert refused.value.error_code == "APPLY_IN_PROGRESS"
    after = await stored(sessions, shop, recommendation_id)
    assert (after.status, after.applied_at, after.note, after.reviewed_by) == (AUTO_APPROVED, claimed_at, None, None)


async def test_a_reject_of_a_pending_recommendation_is_stored(sessions):
    shop = await a_shop(sessions)
    recommendation_id = await a_recommendation(sessions, shop, PENDING)

    async with sessions() as db:
        rejected = await ApprovalService(db).reject(recommendation_id, shop.user_id, reason="Too expensive")
        assert (rejected.status, rejected.rejection_reason) == (REJECTED, "Too expensive")

    after = await stored(sessions, shop, recommendation_id)
    assert (after.status, after.note, after.reviewed_by) == (REJECTED, "Too expensive", shop.user_id)


@pytest.mark.parametrize("caller", ["merchant approve", "automatic approve", "merchant apply"])
async def test_the_applied_write_leaves_a_recommendation_changed_during_the_push_alone(
    sessions, store, price_events, caller
):
    """While the store was being called (past the lease), the recovery gave the claim back."""
    shop = await a_shop(sessions)
    _method, _kwargs, status, _given_back_as, _claimed_as = CALLERS[caller]
    recommendation_id = await a_recommendation(sessions, shop, status)

    async def recovered_meanwhile():
        async with sessions() as other:
            await other.execute(
                update(PriceRecommendation)
                .where(PriceRecommendation.id == recommendation_id)
                .values(status=PENDING, applied_at=None, rejection_reason=RECOVERED_NOTE)
            )
            await other.commit()

    store.during_push = recovered_meanwhile

    async with sessions() as db:
        with pytest.raises(ApprovalError) as conflict:
            await apply(ApprovalService(db), caller, recommendation_id, shop.user_id)

    assert conflict.value.error_code == "APPLY_CONFLICT"
    after = await stored(sessions, shop, recommendation_id)
    assert (after.status, after.applied_at, after.note) == (PENDING, None, RECOVERED_NOTE)
    # The store has the new price: so does the product, with its history row.
    assert (after.price, after.history) == (Decimal("59.99"), [(Decimal("49.99"), Decimal("59.99"))])
    assert store.pushed == [Decimal("59.99")]
    price_events.assert_awaited_once()


# ---------------------------------------------------------------------------
# pricing-r3-11: who decided
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("caller", "decision"),
    [
        ("merchant approve", "accepted"),
        ("automatic approve", "auto_applied"),
        ("merchant apply", "accepted"),
        ("automatic apply", "auto_applied"),
        ("automatic apply of an approval", "auto_applied"),
    ],
)
async def test_the_decision_is_recorded_as_the_merchants_or_as_automatic(sessions, store, caller, decision):
    shop = await a_shop(sessions)
    _method, _kwargs, status, _given_back_as, _claimed_as = CALLERS[caller]
    recommendation_id = await a_recommendation(sessions, shop, status)

    with patch.object(ApprovalService, "_record_decision", new_callable=AsyncMock) as recorded:
        async with sessions() as db:
            applied = await apply(ApprovalService(db), caller, recommendation_id, shop.user_id)
            assert applied.status == APPLIED

    assert recorded.await_count == 1
    assert recorded.await_args.kwargs["merchant_decision"] == decision


# ---------------------------------------------------------------------------
# VARIANT_PRICES_DIFFER and applied_to_platform
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("caller", list(CALLERS))
async def test_variants_at_different_store_prices_give_the_claim_back(sessions, store, caller):
    shop = await a_shop(sessions, store_prices=(49.99, 54.99))
    _method, _kwargs, status, given_back_as, _claimed_as = CALLERS[caller]
    recommendation_id = await a_recommendation(sessions, shop, status)

    async with sessions() as db:
        with pytest.raises(ApprovalError) as refused:
            await apply(ApprovalService(db), caller, recommendation_id, shop.user_id)

    assert (refused.value.error_code, refused.value.message) == ("VARIANT_PRICES_DIFFER", VARIANTS_DIFFER)
    assert store.pushed == []
    after = await stored(sessions, shop, recommendation_id)
    assert (after.status, after.applied_at, after.price, after.history) == (given_back_as, None, Decimal("49.99"), [])


async def test_process_auto_approvals_leaves_variants_at_different_prices_for_the_merchant(sessions, store):
    shop = await a_shop(sessions, store_prices=(49.99, 54.99))
    recommendation_id = await a_recommendation(sessions, shop, PENDING)

    async with sessions() as db:
        service = ApprovalService(db)
        assert await service.process_auto_approvals(shop.user_id) == []
        [failure] = service.last_auto_approval_failures

    assert (failure["error_code"], failure["error"]) == ("VARIANT_PRICES_DIFFER", VARIANTS_DIFFER)
    after = await stored(sessions, shop, recommendation_id)
    assert (after.status, after.applied_at, after.note) == (PENDING, None, f"Auto-approval failed: {VARIANTS_DIFFER}")


@pytest.mark.parametrize("caller", list(CALLERS))
async def test_the_platform_is_stored_within_its_column(sessions, caller):
    """price_recommendations.applied_to_platform is VARCHAR(50)."""
    shop = await a_shop(sessions)
    _method, _kwargs, status, _given_back_as, _claimed_as = CALLERS[caller]
    recommendation_id = await a_recommendation(sessions, shop, status)
    platforms = ", ".join(["shopify", "woocommerce"] * 5)  # 98 characters
    pushed = AsyncMock(return_value={"success": True, "platform": platforms})

    with patch("services.pricing.ecommerce_push_service.EcommercePushService.push_price", pushed):
        async with sessions() as db:
            await apply(ApprovalService(db), caller, recommendation_id, shop.user_id)

    after = await stored(sessions, shop, recommendation_id)
    assert (after.status, after.platform) == (APPLIED, platforms[:50])


# ---------------------------------------------------------------------------
# What the merchant is shown of a failed push (round 2b fix pass)
# ---------------------------------------------------------------------------

# A store's own answer: never shown (the failure note, the failures list, the error), nor logged
# (BUG-711): the push services log what stands in for it.
STORE_TEXT = "HTTP 500 from test-store.myshopify.com (request id 7f3a)"


@pytest.mark.parametrize(
    ("per_link_code", "code", "text"),
    [
        pytest.param(
            "API_ERROR",
            "ALL_PLATFORMS_FAILED",
            "Failed to update price in your store. Please try again.",
            id="the store failed",
        ),
        pytest.param(
            "INVALID_CREDENTIALS",
            "CREDENTIALS_INVALID_RECONNECT_REQUIRED",
            "ActualPrice can't use the saved credentials of your store. Reconnect your store under Integrations.",
            id="the store refused the credentials",
        ),
    ],
)
async def test_a_failed_push_is_reported_with_a_fixed_text_not_the_stores(sessions, caplog, per_link_code, code, text):
    """process_auto_approvals stored the push's message ("Platform push failed: shopify:
    <the store's answer>") in the failure note the UI shows, and returned it in its failures
    list (POST /recommendations/process-auto-approvals); the error the other callers get
    carried it too."""
    shop = await a_shop(sessions)
    recommendation_id = await a_recommendation(sessions, shop, PENDING)

    async def refused(self, product, link, **kwargs):
        return {"platform": "shopify", "success": False, "error": STORE_TEXT, "error_code": per_link_code}

    with (
        patch(
            "services.pricing.ecommerce_push_service.EcommercePushService._push_to_platform",
            autospec=True,
            side_effect=refused,
        ),
        patch("services.pricing.ecommerce_push_service.decrypt_token", return_value="shpua_fake_token"),
        caplog.at_level(logging.WARNING),
    ):
        async with sessions() as db:
            service = ApprovalService(db)
            assert await service.process_auto_approvals(shop.user_id) == []
            failures = service.last_auto_approval_failures
        async with sessions() as db:
            with pytest.raises(ApprovalError) as refused_apply:
                await ApprovalService(db).auto_approve_and_apply(recommendation_id, shop.user_id, automatic=False)

    assert failures == [
        {
            "recommendation_id": str(recommendation_id),
            "product_id": str(shop.product_id),
            "error_code": code,
            "error": text,
        }
    ]
    assert (refused_apply.value.error_code, refused_apply.value.message) == (code, text)
    after = await stored(sessions, shop, recommendation_id)
    assert (after.status, after.applied_at, after.note) == (PENDING, None, f"Auto-approval failed: {text}")
    assert STORE_TEXT not in caplog.text
    line = f"Price push failed for recommendation {recommendation_id}: [{code}] shopify: {per_link_code}"
    assert line in caplog.messages


@pytest.mark.parametrize(
    ("meanwhile", "why"),
    [
        pytest.param(IntegrationStatus.PAUSED, "shopify: INTEGRATION_INACTIVE", id="paused"),
        pytest.param(IntegrationStatus.DISCONNECTED, "shopify: INTEGRATION_INACTIVE", id="disconnected"),
        pytest.param("deleted", "unknown: INTEGRATION_NOT_FOUND", id="deleted"),
        pytest.param(None, "shopify: UNSUPPORTED_PLATFORM", id="no client for its platform"),
    ],
)
async def test_the_log_says_why_a_store_was_not_asked(sessions, caplog, meanwhile, why):
    """The merchant pauses, disconnects or deletes the store once its links are chosen: no line said why the
    push failed (2026-12-30). The product has two variants there: the reason stands once."""
    shop = await a_shop(sessions, store_prices=(49.99, 49.99))
    recommendation_id = await a_recommendation(sessions, shop, PENDING)
    push_service = importlib.import_module("services.pricing.ecommerce_push_service").EcommercePushService
    linked_stores = push_service._linked_stores

    async def changed_first(self, links):
        if meanwhile == "deleted":
            await self.db.execute(delete(Integration))
        elif meanwhile:
            await self.db.execute(update(Integration).values(status=meanwhile))
        return await linked_stores(self, links)

    with (
        patch.object(push_service, "_linked_stores", changed_first),
        patch.object(push_service, "_get_service", side_effect=ValueError("no client for it")),
        patch("services.pricing.ecommerce_push_service.decrypt_token", return_value="shpua_fake_token"),
        caplog.at_level(logging.ERROR),
    ):
        async with sessions() as db:
            with pytest.raises(ApprovalError):
                await ApprovalService(db).auto_approve_and_apply(recommendation_id, shop.user_id, automatic=False)

    assert [line for line in caplog.messages if line.startswith("Price push")] == [
        f"Price push failed for recommendation {recommendation_id}: [ALL_PLATFORMS_FAILED] {why}"
    ]


async def test_the_log_names_the_stores_that_failed_and_no_other(sessions, caplog):
    shop = await a_shop(sessions, store_prices=(49.99, 49.99, 49.99))
    recommendation_id = await a_recommendation(sessions, shop, PENDING)
    answers = [
        {"platform": "shopify", "success": True},
        {"platform": "woocommerce", "success": False, "error": STORE_TEXT, "error_code": "RATE_LIMITED"},
        {"platform": "woocommerce", "success": False, "error": STORE_TEXT, "error_code": "API_ERROR"},
    ]

    with (
        patch("services.pricing.ecommerce_push_service.EcommercePushService._push_to_platform", side_effect=answers),
        patch("services.pricing.ecommerce_push_service.decrypt_token", return_value="shpua_fake_token"),
        caplog.at_level(logging.ERROR),
    ):
        async with sessions() as db:
            with pytest.raises(ApprovalError):
                await ApprovalService(db).auto_approve_and_apply(recommendation_id, shop.user_id, automatic=False)

    [line] = [said for said in caplog.messages if said.startswith("Price push")]
    assert line.endswith("[ALL_PLATFORMS_FAILED] woocommerce: RATE_LIMITED, woocommerce: API_ERROR")


async def test_a_failure_before_any_store_is_named_by_its_code_alone(sessions, caplog):
    shop = await a_shop(sessions, store_prices=(49.99, 59.99))
    recommendation_id = await a_recommendation(sessions, shop, PENDING)

    with (
        patch("services.pricing.ecommerce_push_service.decrypt_token", return_value="shpua_fake_token"),
        caplog.at_level(logging.ERROR),
    ):
        async with sessions() as db:
            with pytest.raises(ApprovalError):
                await ApprovalService(db).auto_approve_and_apply(recommendation_id, shop.user_id, automatic=False)

    line = f"Price push failed for recommendation {recommendation_id}: [VARIANT_PRICES_DIFFER]"
    assert [said for said in caplog.messages if said.startswith("Price push")] == [line]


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


async def test_the_shops_settings_hold_no_automatic_change_back_at_any_hour(sessions):
    """Seeded with blackout hours None, the settings were stored with the column defaults
    (0-6 UTC): the ORM left a None out of the INSERT. Every automatic apply here was then
    refused between 00:00 and 06:00 UTC, and those tests failed (round 2b fix pass)."""
    shop = await a_shop(sessions)
    async with sessions() as db:
        query = select(PricingSettings).where(PricingSettings.user_id == shop.user_id)
        stored_settings = (await db.execute(query)).scalars().one()

    assert blackout_hours(stored_settings) == []
