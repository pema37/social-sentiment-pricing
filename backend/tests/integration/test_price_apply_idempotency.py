"""
Integration tests for the boss bug:
ApprovalService.auto_approve_and_apply() must be idempotent and must not
push to Shopify twice for the same logical decision.

Tests 1 and 2 reproduced the production bug deterministically (BUGS.md
BUG-321, docs/bugs/price-apply-idempotency.md) and were xfail(strict=True)
until the repair of 2026-12-11. They pass now: before the store is called,
the apply claims the recommendation with a conditional UPDATE, committed
(PENDING -> APPROVED / AUTO_APPROVED with applied_at set; for apply_price(),
applied_at set on an APPROVED / AUTO_APPROVED one that holds no live claim).
Only one apply can make that UPDATE; the others get APPLY_IN_PROGRESS or
INVALID_STATUS. A failed push gives the claim back. They run both as the
merchant's Approve button (automatic=False) and as the automatic paths.
The apply_price() tests at the end cover the manual sibling path.

Limit: every session here shares one in-memory SQLite connection, so this
shows the claim working on the read-before-write race, not Postgres row
locking (the claim does not depend on a lock held during the push).

Run with:
    cd backend
    pytest tests/integration/test_price_apply_idempotency.py -v

Needs aiosqlite (requirements-dev.txt); without it the file is skipped.

The tests use:
- in-memory SQLite for speed (the double push reproduces there; see the limit above)
- an autospecced stand-in patched onto EcommercePushService._push_to_platform,
  the last step before the store client (no live Shopify needed)
- real ApprovalService + real EcommercePushService (the code under test)
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import DateTime
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_history import PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule
from models.pricing_settings import PricingSettings
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.user import User
from services.pricing.approval_service import ApprovalError, ApprovalService

# The async SQLite driver is a dev/CI dependency. Where it is not installed, skip
# the file with a reason instead of erroring in every fixture.
pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

# ---------------------------------------------------------------------------
# SQLite stand-ins for what the models get from Postgres
# ---------------------------------------------------------------------------

# The models whose tables the price-apply path reads or writes, plus the ones
# their foreign keys point at. create_all() is limited to these tables:
# models/__init__.py registers every model, and SQLite cannot build some of the
# others (alert.py has ARRAY columns).
PRICE_APPLY_MODELS = (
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


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    """SQLite has no JSONB; its JSON type stores the same documents."""
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    """Store uuids in a text column.

    SQLAlchemy binds them as 32 hex characters, but a column declared UUID has
    NUMERIC affinity in SQLite: an id that happens to be all digits is stored as
    a number and can no longer be read back.
    """
    return "CHAR(32)"


class _TimestampTZ(SQLITE_DATETIME):
    """DateTime(timezone=True) the way Postgres timestamptz behaves.

    SQLite stores datetimes as naive text and returns them naive, but the code
    under test compares valid_until with datetime.now(UTC), which raises
    TypeError on a naive value. Store UTC, return aware UTC.
    """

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

    The apply path imports ecommerce_push_service and outcome_service on first
    use, which here means while conftest's mocked core.config is installed, so
    core.encryption and the Shopify client hold a MagicMock settings object. Left
    in sys.modules, those copies would be handed to the next test file that
    imports them. models.* stay loaded: they read no settings, and importing a
    SQLModel table module twice redefines its table.
    """
    loaded_before = set(sys.modules)
    yield
    for name in set(sys.modules) - loaded_before:
        if name.partition(".")[0] not in ("core", "services"):
            continue
        module = sys.modules.pop(name)
        parent_name, _, attribute = name.rpartition(".")
        if getattr(sys.modules.get(parent_name), attribute, None) is module:
            delattr(sys.modules[parent_name], attribute)  # set by the import, on the package


@pytest_asyncio.fixture
async def engine():
    """Fresh in-memory SQLite per test. No persistence between tests."""
    # StaticPool: every session shares the one connection that holds the database.
    # The sessions are therefore NOT isolated transactions: an uncommitted write of
    # one session is visible to the others, and one session's close or rollback
    # discards the others' uncommitted work. Fine for counting store pushes; keep it
    # in mind before asserting on product or price_history rows across sessions.
    eng = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False, poolclass=StaticPool)
    # Instance-level colspecs: only this engine adapts DateTime to _TimestampTZ.
    eng.dialect.colspecs = {**eng.dialect.colspecs, DateTime: _TimestampTZ}
    tables = [model.__table__ for model in PRICE_APPLY_MODELS]
    async with eng.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all, tables=tables)
    yield eng
    await eng.dispose()


@pytest.fixture
def session_factory(engine):
    """Sessions configured like the app's (db/session.py: expire_on_commit=False)."""
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture
async def db(session_factory) -> AsyncSession:
    """One AsyncSession per test."""
    async with session_factory() as session:
        yield session


@pytest_asyncio.fixture
async def fixture_user(db: AsyncSession) -> User:
    user = User(
        id=uuid4(),
        email=f"test-{uuid4().hex[:8]}@example.com",
        username=f"test-{uuid4().hex[:8]}",
        hashed_password="x",
        is_active=True,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


@pytest_asyncio.fixture
async def fixture_product(db: AsyncSession, fixture_user: User) -> Product:
    """A product with a current_price ready to be updated, opted in to Auto-Pricing."""
    p = Product(
        id=uuid4(),
        user_id=fixture_user.id,
        name="Test Serum 30ml",
        sku=f"SKU-{uuid4().hex[:8]}",
        current_price=Decimal("49.99"),
        cost=Decimal("15.00"),
        auto_pricing_enabled=True,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    db.add(p)
    await db.commit()
    await db.refresh(p)
    return p


@pytest_asyncio.fixture
async def fixture_settings(db: AsyncSession, fixture_user: User) -> PricingSettings:
    """Pricing settings under which the recommendation below may be applied automatically
    too (+20 % within a 25 % limit, no blackout hours, no daily limit)."""
    s = PricingSettings(
        user_id=fixture_user.id,
        auto_approve_enabled=True,
        auto_approve_min_confidence=Decimal("0.70"),
        auto_approve_max_increase=Decimal("25.00"),
        auto_approve_max_decrease=Decimal("10.00"),
        max_auto_changes_per_day=0,
        # No blackout hours: 0-0 is an empty window (start <= hour < end never holds). None does
        # not do: the ORM leaves a None out of the INSERT, so the column defaults (0-6 UTC) apply
        # and every automatic apply between 00:00 and 06:00 UTC is refused.
        blackout_hours_start=0,
        blackout_hours_end=0,
    )
    db.add(s)
    await db.commit()
    return s


async def _recommendation(db: AsyncSession, user: User, product: Product, status: RecommendationStatus):
    r = PriceRecommendation(
        id=uuid4(),
        user_id=user.id,
        product_id=product.id,
        current_price=product.current_price,
        recommended_price=Decimal("59.99"),
        change_percent=Decimal("20.00"),
        confidence_score=Decimal("0.95"),
        reasoning="Competitors raised prices; demand is steady.",
        status=status,
        valid_until=datetime.now(UTC) + timedelta(days=1),
        created_at=datetime.now(UTC),
    )
    db.add(r)
    await db.commit()
    await db.refresh(r)
    return r


@pytest_asyncio.fixture
async def pending_recommendation(
    db: AsyncSession, fixture_user: User, fixture_product: Product, fixture_settings: PricingSettings
) -> PriceRecommendation:
    """A PENDING recommendation ready to be approved + applied."""
    return await _recommendation(db, fixture_user, fixture_product, RecommendationStatus.PENDING)


@pytest_asyncio.fixture
async def approved_recommendation(
    db: AsyncSession, fixture_user: User, fixture_product: Product, fixture_settings: PricingSettings
) -> PriceRecommendation:
    """An APPROVED recommendation, not applied yet: what POST .../apply applies."""
    return await _recommendation(db, fixture_user, fixture_product, RecommendationStatus.APPROVED)


# The two ways auto_approve_and_apply() is called: the merchant's Approve button
# (automatic=False) and the automatic paths (the default).
APPROVE_AND_APPLY_CALLERS = {"merchant": {"automatic": False}, "automatic": {}}


@pytest.fixture
def mock_shopify_success():
    """
    Patches EcommercePushService._push_to_platform to simulate a successful
    Shopify push WITHOUT calling the network. Returns the mock so the test
    can assert call counts.

    We patch _push_to_platform (the internal method that actually invokes
    ShopifyService) rather than push_price (the orchestrator) so that the
    DB metadata-update logic in push_price still runs. This is what real
    production calls do; mocking too high gives us a false-green.
    """

    async def fake_push(self, product, link):
        return {
            "platform": "shopify",
            "success": True,
            "external_id": "gid://shopify/Product/123",
            "external_variant_id": "gid://shopify/ProductVariant/456",
            "new_price": float(product.current_price),
            "old_price": 49.99,
        }

    # autospec on the patch (not on a hand-made AsyncMock): the replacement is
    # then still called as a method, with self, like the real one.
    with patch(
        "services.pricing.ecommerce_push_service.EcommercePushService._push_to_platform",
        autospec=True,
        side_effect=fake_push,
    ) as m:
        yield m


# ---------------------------------------------------------------------------
# Helper: create an ACTIVE Shopify integration link so push_price has
# something to iterate over. Without a link, push_price returns
# NO_ACTIVE_INTEGRATION_LINK and the bug never reproduces.
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def active_shopify_link(db: AsyncSession, fixture_user: User, fixture_product: Product):
    integ = Integration(
        id=uuid4(),
        user_id=fixture_user.id,
        platform=EcommercePlatform.SHOPIFY,
        store_url="test-store.myshopify.com",
        status=IntegrationStatus.ACTIVE,
        access_token_encrypted=b"fake-encrypted-token",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    db.add(integ)
    await db.commit()
    await db.refresh(integ)

    link = ProductIntegrationLink(
        id=uuid4(),
        product_id=fixture_product.id,
        integration_id=integ.id,
        external_product_id="gid://shopify/Product/123",
        external_variant_id="gid://shopify/ProductVariant/456",
        sync_enabled=True,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    db.add(link)
    await db.commit()
    await db.refresh(link)

    # Decrypt is mocked so the fake token above never has to be real ciphertext.
    # (Importing ecommerce_push_service still validates settings.ENCRYPTION_KEY;
    # conftest's mocked settings carry a real key for that.)
    with patch(
        "services.pricing.ecommerce_push_service.decrypt_token",
        return_value="shpua_fake_token",
    ):
        yield link


# ---------------------------------------------------------------------------
# TEST 1 — Concurrent double-click
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("caller", list(APPROVE_AND_APPLY_CALLERS))
@pytest.mark.asyncio
async def test_concurrent_apply_pushes_to_shopify_only_once(
    db: AsyncSession,
    session_factory,
    fixture_user: User,
    pending_recommendation: PriceRecommendation,
    active_shopify_link,
    mock_shopify_success,
    caller,
):
    """
    THE BOSS BUG.

    Two concurrent calls to auto_approve_and_apply() for the same
    recommendation. Real production scenario: David double-clicks the
    Approve button, or the frontend's useMutation retries on a 503,
    or two Celery workers race after a Railway restart.

    Expected (post-repair):
      - Exactly ONE Shopify push.
      - One call returns the applied recommendation; the other raises
        an INVALID_STATUS or APPLY_IN_PROGRESS error.
      - Recommendation ends in APPLIED.

    Pre-repair: Shopify mutation fired twice (AssertionError: assert 2 == 1),
    the deterministic reproduction of the boss bug.
    """

    async def attempt():
        # One session per call, as get_session() gives every request its own. (Two
        # concurrent tasks cannot share an AsyncSession.)
        async with session_factory() as session:
            try:
                return await ApprovalService(session).auto_approve_and_apply(
                    pending_recommendation.id, fixture_user.id, **APPROVE_AND_APPLY_CALLERS[caller]
                )
            except ApprovalError as e:
                return e

    # Fire both at the same time
    results = await asyncio.gather(attempt(), attempt(), return_exceptions=True)

    # CRITICAL ASSERTION: only one Shopify push fired
    assert mock_shopify_success.call_count == 1, (
        f"BOSS BUG: Shopify pushed {mock_shopify_success.call_count} times "
        f"for the same recommendation. Expected exactly 1."
    )

    # One should succeed, one should be a clear error (not silent)
    successes = [r for r in results if isinstance(r, PriceRecommendation)]
    errors = [r for r in results if isinstance(r, ApprovalError)]

    assert len(successes) == 1, f"Expected 1 success, got {results}"
    assert len(errors) == 1, f"Expected 1 error, got {results}"
    assert errors[0].error_code in ("INVALID_STATUS", "APPLY_IN_PROGRESS")

    # Verify final state in the DB
    await db.refresh(pending_recommendation)
    assert pending_recommendation.status == RecommendationStatus.APPLIED


# ---------------------------------------------------------------------------
# TEST 2 — DB commit failure after successful Shopify push
# ---------------------------------------------------------------------------


def fail_the_first_commit_after_the_push(db: AsyncSession, push):
    """db.commit raising once, at the first commit after `push` was called (the commit
    that would record the applied price); every other commit goes through. The claim
    the apply commits before the push is not the one that fails."""
    original_commit = db.commit
    failed = []

    async def flaky_commit():
        if push.call_count == 1 and not failed:
            failed.append(True)
            raise RuntimeError("simulated DB commit failure (network blip)")
        return await original_commit()

    return patch.object(db, "commit", side_effect=flaky_commit)


@pytest.mark.parametrize("caller", list(APPROVE_AND_APPLY_CALLERS))
@pytest.mark.asyncio
async def test_db_commit_failure_after_shopify_push_does_not_double_push_on_retry(
    db: AsyncSession,
    fixture_user: User,
    pending_recommendation: PriceRecommendation,
    active_shopify_link,
    mock_shopify_success,
    caller,
):
    """
    The two-phase-commit failure mode.

    Sequence:
      1. push_price() succeeds (Shopify has the new price).
      2. db.commit() fails (network blip to Neon, deadlock).
      3. The caller (or Celery) retries auto_approve_and_apply().

    Expected (post-repair):
      - Second attempt either returns the cached result without pushing,
        OR fails fast with a clear "already executed" error.
      - In neither case does Shopify get a second mutation.

    Pre-repair: The recommendation was still PENDING (commit failed),
    so the second attempt re-pushed: Shopify count = 2.
    """
    service = ApprovalService(db)
    # Read the ids now: the rollback further down expires every loaded object.
    recommendation_id, user_id = pending_recommendation.id, fixture_user.id

    # First attempt: force the commit after the push to fail
    with fail_the_first_commit_after_the_push(db, mock_shopify_success):
        with pytest.raises(RuntimeError, match="simulated DB commit failure"):
            await service.auto_approve_and_apply(recommendation_id, user_id, **APPROVE_AND_APPLY_CALLERS[caller])

    # At this point: Shopify pushed once, DB commit failed.
    assert mock_shopify_success.call_count == 1

    # A COMMIT that fails persists nothing, and the request that hit it has its
    # session rolled back when get_session() closes it. Do the same here: without
    # it this session still holds the never-committed APPLIED status in memory,
    # and the retry is turned away by the status guard without reading the row.
    await db.rollback()

    # Second attempt — exactly the retry shape that produced the bug
    with pytest.raises(ApprovalError) as refused:
        await service.auto_approve_and_apply(recommendation_id, user_id, **APPROVE_AND_APPLY_CALLERS[caller])
    # The claim committed before the push holds: the store may have the price.
    assert refused.value.error_code == "APPLY_IN_PROGRESS"

    # CRITICAL ASSERTION
    assert mock_shopify_success.call_count == 1, (
        f"BOSS BUG: retry after DB commit failure produced "
        f"{mock_shopify_success.call_count} Shopify pushes. Expected 1."
    )


# ---------------------------------------------------------------------------
# TEST 3 — Already-APPLIED recommendation cannot be re-applied
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("caller", list(APPROVE_AND_APPLY_CALLERS))
@pytest.mark.asyncio
async def test_already_applied_recommendation_cannot_push_again(
    db: AsyncSession,
    fixture_user: User,
    pending_recommendation: PriceRecommendation,
    active_shopify_link,
    mock_shopify_success,
    caller,
):
    """
    Sanity test: once a recommendation is APPLIED, no further push
    is allowed. This passed before the repair too (the status guard
    catches it); it is locked in so a future refactor doesn't
    silently regress.
    """
    service = ApprovalService(db)

    # First apply succeeds
    await service.auto_approve_and_apply(
        pending_recommendation.id, fixture_user.id, **APPROVE_AND_APPLY_CALLERS[caller]
    )
    assert mock_shopify_success.call_count == 1

    # Second apply must fail without pushing
    with pytest.raises(ApprovalError) as exc_info:
        await service.auto_approve_and_apply(
            pending_recommendation.id, fixture_user.id, **APPROVE_AND_APPLY_CALLERS[caller]
        )

    assert exc_info.value.error_code == "INVALID_STATUS"
    assert mock_shopify_success.call_count == 1


# ---------------------------------------------------------------------------
# A failed push gives the claim back
# ---------------------------------------------------------------------------


@pytest.fixture
def store_failing_once():
    """_push_to_platform stand-in: the store refuses the first push, accepts the next ones."""
    calls = []

    async def push(self, product, link):
        calls.append(product.current_price)
        if len(calls) == 1:
            return {"platform": "shopify", "success": False, "error": "HTTP 503", "error_code": "API_ERROR"}
        return {"platform": "shopify", "success": True, "new_price": float(product.current_price)}

    with patch(
        "services.pricing.ecommerce_push_service.EcommercePushService._push_to_platform",
        autospec=True,
        side_effect=push,
    ):
        yield calls


@pytest.mark.parametrize(
    ("method", "kwargs", "status_after_failure"),
    [
        ("auto_approve_and_apply", {"automatic": False}, RecommendationStatus.PENDING),
        ("auto_approve_and_apply", {}, RecommendationStatus.PENDING),
        ("apply_price", {}, RecommendationStatus.APPROVED),
    ],
)
@pytest.mark.asyncio
async def test_a_failed_push_gives_the_claim_back_so_the_apply_can_be_retried(
    db: AsyncSession,
    session_factory,
    fixture_user: User,
    fixture_product: Product,
    fixture_settings: PricingSettings,
    active_shopify_link,
    store_failing_once,
    method,
    kwargs,
    status_after_failure,
):
    status = RecommendationStatus.APPROVED if method == "apply_price" else RecommendationStatus.PENDING
    recommendation = await _recommendation(db, fixture_user, fixture_product, status)
    recommendation_id, user_id = recommendation.id, fixture_user.id

    async with session_factory() as session:
        with pytest.raises(ApprovalError):
            await getattr(ApprovalService(session), method)(recommendation_id, user_id, **kwargs)
    async with session_factory() as session:
        after_failure = await session.get(PriceRecommendation, recommendation_id)
        assert (after_failure.status, after_failure.applied_at) == (status_after_failure, None)

    async with session_factory() as session:
        applied = await getattr(ApprovalService(session), method)(recommendation_id, user_id, **kwargs)
        assert applied.status == RecommendationStatus.APPLIED

    assert store_failing_once == [Decimal("59.99"), Decimal("59.99")]


# ---------------------------------------------------------------------------
# apply_price() — the manual sibling path (POST /recommendations/{id}/apply)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_apply_price_pushes_to_the_store_only_once(
    db: AsyncSession,
    session_factory,
    fixture_user: User,
    approved_recommendation: PriceRecommendation,
    active_shopify_link,
    mock_shopify_success,
):
    async def attempt():
        async with session_factory() as session:
            try:
                return await ApprovalService(session).apply_price(approved_recommendation.id, fixture_user.id)
            except ApprovalError as e:
                return e

    results = await asyncio.gather(attempt(), attempt(), return_exceptions=True)

    assert mock_shopify_success.call_count == 1, f"pushed {mock_shopify_success.call_count} times"
    assert len([r for r in results if isinstance(r, PriceRecommendation)]) == 1, results
    [error] = [r for r in results if isinstance(r, ApprovalError)]
    assert error.error_code in ("INVALID_STATUS", "APPLY_IN_PROGRESS")
    await db.refresh(approved_recommendation)
    assert approved_recommendation.status == RecommendationStatus.APPLIED


@pytest.mark.asyncio
async def test_apply_price_commit_failure_after_the_push_does_not_push_again_on_retry(
    db: AsyncSession,
    fixture_user: User,
    approved_recommendation: PriceRecommendation,
    active_shopify_link,
    mock_shopify_success,
):
    service = ApprovalService(db)
    recommendation_id, user_id = approved_recommendation.id, fixture_user.id

    with fail_the_first_commit_after_the_push(db, mock_shopify_success):
        with pytest.raises(RuntimeError, match="simulated DB commit failure"):
            await service.apply_price(recommendation_id, user_id)
    assert mock_shopify_success.call_count == 1
    await db.rollback()

    with pytest.raises(ApprovalError) as refused:
        await service.apply_price(recommendation_id, user_id)

    # The claim committed before the push is still live: the store may have the price.
    assert refused.value.error_code == "APPLY_IN_PROGRESS"
    assert mock_shopify_success.call_count == 1


@pytest.mark.parametrize(
    ("claimed_ago", "applies"),
    [
        (timedelta(minutes=1), False),  # an apply in progress, or one that crashed a minute ago
        (timedelta(hours=2), True),  # left by a crashed apply, older than APPLY_CLAIM_LEASE
    ],
)
@pytest.mark.asyncio
async def test_a_claim_keeps_other_applies_out_until_its_lease_runs_out(
    db: AsyncSession,
    fixture_user: User,
    approved_recommendation: PriceRecommendation,
    active_shopify_link,
    mock_shopify_success,
    claimed_ago,
    applies,
):
    approved_recommendation.applied_at = datetime.now(UTC) - claimed_ago
    await db.commit()
    recommendation_id, user_id = approved_recommendation.id, fixture_user.id

    if applies:
        applied = await ApprovalService(db).apply_price(recommendation_id, user_id)
        assert applied.status == RecommendationStatus.APPLIED
        assert mock_shopify_success.call_count == 1
    else:
        with pytest.raises(ApprovalError) as refused:
            await ApprovalService(db).apply_price(recommendation_id, user_id)
        assert refused.value.error_code == "APPLY_IN_PROGRESS"
        assert mock_shopify_success.call_count == 0
