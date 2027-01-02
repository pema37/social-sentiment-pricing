"""
Auto-approval when a store push fails (fixed 2026-12-10).

A failed push rolls the request's AsyncSession back (ApprovalService.auto_approve_and_apply),
and a rollback expires every instance loaded in the session: the pending recommendations,
the pricing settings, the products, the signed-in user. Reading an attribute of an expired
instance outside the session's own calls raises MissingGreenlet. Until 2026-12-10:

  * process_auto_approvals read rec.id in its except branch: the batch ended at the first
    failed push, every later recommendation stayed PENDING, and the exception escaped;
  * PATCH /api/v1/pricing/settings, which ran process_auto_approvals once the settings
    were saved (until 2026-12-16, review F-M2: the save applies nothing now), then read
    current_user.id and answered 500; so did
    POST /api/v1/pricing/recommendations/process-auto-approvals;
  * RecommendationService._try_auto_apply (and CompetitorFallbackService's) read
    recommendation.id in its except branch, and
    POST /api/v1/pricing/recommendations/generate-all read product.id in its: 500.

Also checked: why an auto-approval failed is stored on the recommendation (committed, not
only flushed), and an apply that raised leaves no price change behind for the next commit
to write.

On a real AsyncSession (in-memory SQLite through aiosqlite), with two qualifying PENDING
recommendations: one for a product linked to no store, whose push fails with
NO_ACTIVE_INTEGRATION_LINK, and one for a product linked to an active Shopify integration,
whose push succeeds (EcommercePushService._push_to_platform, the last step before the store
client, is a stand-in). The price_update events are captured: nothing leaves the process.

Everything is imported from the real settings, like tests/test_realtime_sentiment_route_events.py
does: run with test values in the environment and without backend/.env, as CI does.

Added 2026-12-11: the products are opted in to Auto-Pricing and the settings have no
blackout hours (every automatic apply checks both now); an unexpected error is reported by
its type only, by the service and by POST ./process-auto-approvals; the merchant's Approve
button skips the automatic checks, re-checks the min/max bounds (OUT_OF_BOUNDS, 422) and
asks to reconnect when the store rejects the credentials (502, BUG-323).
"""

import contextlib
import importlib
import importlib.machinery
import importlib.util
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from slowapi.errors import RateLimitExceeded
from sqlalchemy import DateTime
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
from models.price_history import PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule, RuleAction, RuleType
from models.pricing_settings import PricingSettings
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.user import User

pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

# The first test pays for importing the models, the database layer and the services.
pytestmark = pytest.mark.timeout(180)

PRICING_ROUTES = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "pricing"
# The pricing route modules are loaded as this package, without api/v1/routes/__init__.py
# (which imports every router of the app). Their relative imports (._helpers) resolve in it.
ROUTES_PACKAGE = "auto_approval_failed_push_tests_pricing_routes"

# The tables the routes and the apply path read or write, and the ones their foreign keys
# point at. models/__init__.py registers every model; SQLite cannot build some of the others.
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
        Competitor,
        CompetitorProduct,
    )
]

# What the merchant is told for NO_ACTIVE_INTEGRATION_LINK, in the failure note and the failures
# list as in the routes' answer (apply-b, 2026-12-16: until then the push service's own text,
# "Product not linked to any active platform").
NOT_LINKED = "Product is not linked to your store. Go to Products → Edit → Link to Store."
# And for an apply that ended with an exception of any other kind.
NOT_APPLIED_BECAUSE_OF_AN_ERROR = (
    "ActualPrice could not apply this price because of an error on its side. Review it and approve it yourself."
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
# The application, on the real settings
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: everything is loaded on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: everything is loaded on the real core.logging."""


# Everything first-party except models.*: a SQLModel table can be defined only once per
# process, so the table modules that are already imported are reused.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {name: module for name, module in sys.modules.items() if name.split(".", 1)[0] in _APPLICATION_PACKAGES}


def _routes_package_modules() -> list[str]:
    return [name for name in sys.modules if name == ROUTES_PACKAGE or name.startswith(ROUTES_PACKAGE + ".")]


@pytest.fixture(scope="module")
def app():
    """The pricing routes and services on freshly imported application modules (other test
    files' copies may hold their stand-ins)."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    spec = importlib.machinery.ModuleSpec(ROUTES_PACKAGE, None, is_package=True)
    spec.submodule_search_locations = [str(PRICING_ROUTES)]
    sys.modules[ROUTES_PACKAGE] = importlib.util.module_from_spec(spec)
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost. Not here,
        # whatever the environment says: without Redis it uses its memory store.
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            rate_limit = importlib.import_module("core.rate_limit")
        yield SimpleNamespace(
            rate_limit=rate_limit,
            deps=importlib.import_module("core.deps"),
            session=importlib.import_module("db.session"),
            websocket=importlib.import_module("core.websocket"),
            settings_routes=importlib.import_module(f"{ROUTES_PACKAGE}.settings"),
            approval_routes=importlib.import_module(f"{ROUTES_PACKAGE}._approval_endpoints"),
            generation_routes=importlib.import_module(f"{ROUTES_PACKAGE}._generation_endpoints"),
            ApprovalService=importlib.import_module("services.pricing.approval_service").ApprovalService,
            RecommendationService=importlib.import_module(
                "services.pricing.recommendation_service"
            ).RecommendationService,
            CompetitorFallbackService=importlib.import_module(
                "services.pricing.competitor_fallback"
            ).CompetitorFallbackService,
            ecommerce_push=importlib.import_module("services.pricing.ecommerce_push_service"),
        )
    finally:
        for name in _routes_package_modules():
            del sys.modules[name]
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


# ---------------------------------------------------------------------------
# The database
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def session_factory():
    """A fresh in-memory database per test, with sessions configured like the app's
    (db/session.py: expire_on_commit=False).

    StaticPool: every session shares the one connection that holds the database, so a
    session's rollback or close also discards the uncommitted writes of the others. What
    a test reads back in a new session after closing its own was committed.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@dataclass(frozen=True)
class Store:
    user_id: UUID
    unlinked_product_id: UUID  # linked to no store: its push fails
    linked_product_id: UUID  # linked to an active Shopify integration: its push succeeds
    unlinked_rec_id: UUID | None
    linked_rec_id: UUID | None


async def seed(session_factory, *, failing_push_first: bool = True, recommendations: bool = True) -> Store:
    """
    A user with auto-approval on (no daily limit, no blackout hours), the two products (32.00
    and 40.00, both opted in to Auto-Pricing, which every automatic apply requires since
    2026-12-11), an active pricing rule for each, and, unless recommendations=False, a qualifying PENDING
    recommendation for each: a 2 % decrease at 0.90 confidence. The one whose push fails
    is stored first unless failing_push_first=False (the tests check the order they ran in).
    """
    now = datetime.now(UTC)
    user = User(
        id=uuid4(),
        email=f"owner-{uuid4().hex[:8]}@example.com",
        username=f"owner-{uuid4().hex[:8]}",
        hashed_password="x",
        is_active=True,
    )
    unlinked = Product(
        id=uuid4(),
        user_id=user.id,
        name="Unlinked Serum",
        sku="UNL-1",
        current_price=Decimal("32.00"),
        auto_pricing_enabled=True,
        created_at=now,
        updated_at=now,
    )
    linked = Product(
        id=uuid4(),
        user_id=user.id,
        name="Linked Serum",
        sku="LNK-1",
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
        product_id=linked.id,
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
        max_auto_changes_per_day=0,  # no daily limit
        # No blackout hours: 0-0 is an empty window (start <= hour < end never holds).
        blackout_hours_start=0,
        blackout_hours_end=0,
    )
    ordered = [unlinked, linked] if failing_push_first else [linked, unlinked]

    async with session_factory() as db:
        for row in (user, *ordered, integration, link, settings):
            db.add(row)
            await db.flush()
        for product in ordered:
            db.add(
                PricingRule(
                    user_id=user.id,
                    product_id=product.id,
                    name="Follow the market",
                    rule_type=RuleType.COMPETITOR_RELATIVE,
                    action=RuleAction.DECREASE_PERCENT,
                    action_value=Decimal("2.00"),
                    created_at=now,
                )
            )
            await db.flush()
        rec_ids = {}
        if recommendations:
            for offset, product in enumerate(ordered):
                rec = PriceRecommendation(
                    id=uuid4(),
                    user_id=user.id,
                    product_id=product.id,
                    current_price=product.current_price,
                    recommended_price=(product.current_price * Decimal("0.98")).quantize(Decimal("0.01")),
                    change_percent=Decimal("-2.00"),
                    confidence_score=Decimal("0.90"),
                    reasoning="Competitors lowered their prices.",
                    status=RecommendationStatus.PENDING,
                    requires_approval=False,
                    valid_until=now + timedelta(days=1, seconds=offset),
                    created_at=now + timedelta(seconds=offset),
                )
                db.add(rec)
                await db.flush()
                rec_ids[product.id] = rec.id
        await db.commit()

    return Store(
        user_id=user.id,
        unlinked_product_id=unlinked.id,
        linked_product_id=linked.id,
        unlinked_rec_id=rec_ids.get(unlinked.id),
        linked_rec_id=rec_ids.get(linked.id),
    )


def failure_of(store: Store, error_code="NO_ACTIVE_INTEGRATION_LINK", error=NOT_LINKED) -> dict:
    """The entry process_auto_approvals reports for the unlinked product's recommendation."""
    return {
        "recommendation_id": str(store.unlinked_rec_id),
        "product_id": str(store.unlinked_product_id),
        "error_code": error_code,
        "error": error,
    }


async def assert_stored(session_factory, store: Store, reason=f"Auto-approval failed: {NOT_LINKED}") -> None:
    """What the database holds once the batch is over (read in a new session: committed)."""
    async with session_factory() as db:
        failed = await db.get(PriceRecommendation, store.unlinked_rec_id)
        applied = await db.get(PriceRecommendation, store.linked_rec_id)
        unlinked = await db.get(Product, store.unlinked_product_id)
        linked = await db.get(Product, store.linked_product_id)
        history = (await db.execute(select(PriceHistory))).scalars().all()

        assert (failed.status, failed.rejection_reason) == (RecommendationStatus.PENDING, reason)
        assert (applied.status, applied.rejection_reason) == (RecommendationStatus.APPLIED, None)
        assert unlinked.current_price == Decimal("32.00")
        assert linked.current_price == Decimal("39.20")
        assert [(h.product_id, h.old_price, h.new_price, h.change_percent) for h in history] == [
            (store.linked_product_id, Decimal("40.00"), Decimal("39.20"), Decimal("-2.00"))
        ]


# ---------------------------------------------------------------------------
# Stand-ins: the store, the realtime events
# ---------------------------------------------------------------------------


@pytest.fixture
def pushes(app):
    """
    EcommercePushService with Shopify accepting every price (_push_to_platform is a
    stand-in). .attempted lists the products push_price() was called for, in order;
    push_price() raises for the product ids put in .raising.
    """
    service_class = app.ecommerce_push.EcommercePushService
    real_push_price = service_class.push_price
    record = SimpleNamespace(attempted=[], raising=set())

    async def push_price(self, product):
        record.attempted.append(product.id)
        if product.id in record.raising:
            raise RuntimeError("store client crashed")
        return await real_push_price(self, product)

    async def push_to_platform(self, product, link):
        return {
            "platform": "shopify",
            "success": True,
            "external_id": link.external_product_id,
            "external_variant_id": link.external_variant_id,
            "new_price": float(product.current_price),
            "old_price": None,
        }

    with (
        patch.object(service_class, "push_price", push_price),
        patch.object(service_class, "_push_to_platform", push_to_platform),
        patch.object(app.ecommerce_push, "decrypt_token", return_value="shpua_fake_token"),
    ):
        yield record


@pytest.fixture
def sent(app):
    """The envelopes the broadcast helpers hand to the Redis bridge."""
    envelopes = []

    async def publish(envelope):
        envelopes.append(envelope)

    with patch.object(app.websocket, "_publish_best_effort", publish):
        yield envelopes


def price_updates(envelopes) -> list[tuple[str, dict]]:
    return [
        (envelope["kwargs"]["message"]["product_id"], envelope["kwargs"]["message"]["data"])
        for envelope in envelopes
        if envelope["kwargs"]["message"]["type"] == "price_update"
    ]


# ---------------------------------------------------------------------------
# ApprovalService.process_auto_approvals
# ---------------------------------------------------------------------------


async def test_a_failed_push_does_not_stop_the_batch(app, session_factory, pushes, sent):
    store = await seed(session_factory)

    async with session_factory() as db:
        service = app.ApprovalService(db)
        applied = await service.process_auto_approvals(store.user_id)

        assert pushes.attempted == [store.unlinked_product_id, store.linked_product_id]  # the failing one first
        assert [(rec.id, rec.status) for rec in applied] == [(store.linked_rec_id, RecommendationStatus.APPLIED)]
        assert service.last_auto_approval_failures == [failure_of(store)]

    await assert_stored(session_factory, store)
    assert price_updates(sent) == [
        (
            str(store.linked_product_id),
            {
                "current_price": 39.2,
                "previous_price": 40.0,
                "change_percent": -2.0,
                "recommendation_id": str(store.linked_rec_id),
            },
        )
    ]


async def test_the_recommendations_applied_before_a_failed_push_are_returned_loaded(app, session_factory, pushes, sent):
    store = await seed(session_factory, failing_push_first=False)

    async with session_factory() as db:
        service = app.ApprovalService(db)
        applied = await service.process_auto_approvals(store.user_id)

        assert pushes.attempted == [store.linked_product_id, store.unlinked_product_id]
        # The failed push's rollback expired the recommendation applied before it: read here,
        # outside the session's own calls, it has been loaded again.
        assert [(rec.id, rec.status, rec.recommended_price) for rec in applied] == [
            (store.linked_rec_id, RecommendationStatus.APPLIED, Decimal("39.20"))
        ]
        assert service.last_auto_approval_failures == [failure_of(store)]

    await assert_stored(session_factory, store)


async def test_an_apply_that_raises_leaves_no_price_change_behind(app, session_factory, pushes, sent):
    store = await seed(session_factory)
    pushes.raising.add(store.unlinked_product_id)

    async with session_factory() as db:
        service = app.ApprovalService(db)
        applied = await service.process_auto_approvals(store.user_id)

        assert [rec.id for rec in applied] == [store.linked_rec_id]
        assert service.last_auto_approval_failures == [
            # A fixed text: the exception's own can carry SQL and its parameters (2026-12-11), and
            # its type says nothing to the merchant (2026-12-23).
            failure_of(store, error_code="UNEXPECTED_ERROR", error=NOT_APPLIED_BECAUSE_OF_AN_ERROR)
        ]

    # Until 2026-12-10 the next apply's commit wrote the unlinked product's new price (and
    # its PriceHistory row), although its push had failed.
    await assert_stored(session_factory, store, reason=f"Auto-approval failed: {NOT_APPLIED_BECAUSE_OF_AN_ERROR}")
    assert [product_id for product_id, _data in price_updates(sent)] == [str(store.linked_product_id)]


async def test_a_product_without_a_store_is_tried_again_once_it_has_one(app, session_factory, pushes, sent):
    """BUG-1118: the hourly job tried it every hour, each time for a fifth of its minute."""
    store = await seed(session_factory)

    async def hourly_job():
        async with session_factory() as db:
            service = app.ApprovalService(db)
            applied = await service.process_auto_approvals(store.user_id)
            return [rec.id for rec in applied], service.last_auto_approval_failures

    assert await hourly_job() == ([store.linked_rec_id], [failure_of(store)])
    pushes.attempted.clear()

    assert await hourly_job() == ([], [])
    assert pushes.attempted == []
    await assert_stored(session_factory, store)  # the merchant still reads why

    async with session_factory() as db:
        link = (await db.execute(select(ProductIntegrationLink))).scalar_one()
        new = {
            "external_product_id": "gid://shopify/Product/2",
            "external_variant_id": "gid://shopify/ProductVariant/2",
        }
        db.add(ProductIntegrationLink(product_id=store.unlinked_product_id, integration_id=link.integration_id, **new))
        await db.commit()

    assert await hourly_job() == ([store.unlinked_rec_id], [])
    assert pushes.attempted == [store.unlinked_product_id]


# ---------------------------------------------------------------------------
# The auto-apply right after a recommendation is generated
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("generator", ["RecommendationService", "CompetitorFallbackService"])
async def test_a_failed_auto_apply_after_generation_leaves_the_recommendation_and_product_readable(
    app, session_factory, pushes, sent, generator
):
    store = await seed(session_factory)

    async with session_factory() as db:
        recommendation = await db.get(PriceRecommendation, store.unlinked_rec_id)
        product = await db.get(Product, store.unlinked_product_id)

        if generator == "RecommendationService":
            # _try_auto_apply uses nothing of the service but its session.
            await app.RecommendationService._try_auto_apply(SimpleNamespace(db=db), recommendation, store.user_id)
        else:
            settings = SimpleNamespace(auto_approve_enabled=True)
            await app.CompetitorFallbackService(db)._try_auto_apply(recommendation, store.user_id, settings)

        assert pushes.attempted == [store.unlinked_product_id]
        # What the callers read next (generate-all, the Celery jobs): loaded again.
        assert (recommendation.id, recommendation.status) == (store.unlinked_rec_id, RecommendationStatus.PENDING)
        assert (product.id, product.current_price) == (store.unlinked_product_id, Decimal("32.00"))

    assert sent == []


# ---------------------------------------------------------------------------
# The routes
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def api(app, session_factory):
    """The pricing routes on the test database, behind the real rate limiter; set .user_id to sign in."""
    signed_in = SimpleNamespace(user_id=None, client=None)

    async def request_session():
        # As db/session.get_session does: one session per request, no commit of its own.
        async with session_factory() as session:
            yield session

    async def current_user(db: AsyncSession = Depends(app.session.get_session)):
        # Loaded in the request's session, as core.deps.get_current_user does: a rollback
        # in the route expires it too.
        return await db.get(User, signed_in.user_id)

    application = FastAPI()
    application.state.limiter = app.rate_limit.limiter
    application.add_exception_handler(RateLimitExceeded, app.rate_limit.rate_limit_exceeded_handler)
    for routes in (app.settings_routes, app.approval_routes, app.generation_routes):
        application.include_router(routes.router, prefix="/api/v1/pricing")
    application.dependency_overrides[app.session.get_session] = request_session
    application.dependency_overrides[app.deps.get_current_user] = current_user
    app.rate_limit.limiter.reset()
    transport = httpx.ASGITransport(app=application, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://api.actualprice.test") as client:
        signed_in.client = client
        yield signed_in
    app.rate_limit.limiter.reset()


async def test_saving_the_settings_saves_them_and_applies_nothing(api, session_factory, pushes, sent):
    """Until 2026-12-16 (review F-M2) the save ran process_auto_approvals, which tried to push
    both recommendations; until 2026-12-10 the route then answered 500 for the failed one. The
    hourly job tries them now, as this merchant has active pricing rules."""
    store = await seed(session_factory)
    api.user_id = store.user_id

    response = await api.client.patch("/api/v1/pricing/settings", json={"auto_approve_max_decrease": "15"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["user_id"] == str(store.user_id)
    assert Decimal(body["auto_approve_max_decrease"]) == Decimal("15")
    assert pushes.attempted == []
    assert price_updates(sent) == []
    async with session_factory() as db:
        saved = (await db.execute(select(PricingSettings))).scalars().one()
        assert saved.auto_approve_max_decrease == Decimal("15")
        for rec_id in (store.unlinked_rec_id, store.linked_rec_id):
            recommendation = await db.get(PriceRecommendation, rec_id)
            assert (recommendation.status, recommendation.rejection_reason, recommendation.applied_at) == (
                RecommendationStatus.PENDING,
                None,
                None,
            )


async def test_processing_the_auto_approvals_reports_the_applied_and_the_failed_recommendation(
    api, session_factory, pushes, sent
):
    store = await seed(session_factory)
    api.user_id = store.user_id

    response = await api.client.post("/api/v1/pricing/recommendations/process-auto-approvals")

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["applied_count"], body["failed_count"]) == (1, 1)
    assert body["results"] == [
        {
            "recommendation_id": str(store.linked_rec_id),
            "product_id": str(store.linked_product_id),
            "status": "applied",
            "recommended_price": "39.20",
            "change_percent": "-2.00",
        }
    ]
    assert body["failures"] == [failure_of(store)]
    await assert_stored(session_factory, store)


async def test_processing_the_auto_approvals_does_not_return_the_text_of_an_unexpected_error(
    app, api, session_factory, pushes, sent
):
    """pricing-r2-5: until 2026-12-11 the route answered 500 with str(exception) as the
    detail, which for a database error is the SQL and its parameters. Now logged only."""
    store = await seed(session_factory)
    api.user_id = store.user_id
    crash = RuntimeError("UPDATE products SET current_price=%(current_price)s [parameters: {'token': 'secret'}]")

    async def process_auto_approvals(self, user_id):
        raise crash

    with patch.object(app.ApprovalService, "process_auto_approvals", process_auto_approvals):
        response = await api.client.post("/api/v1/pricing/recommendations/process-auto-approvals")

    assert response.status_code == 500
    assert response.json() == {"detail": "Failed to process auto-approvals"}


async def approve(api, recommendation_id):
    return await api.client.post(f"/api/v1/pricing/recommendations/{recommendation_id}/approve")


async def test_the_merchant_approves_a_product_that_is_not_opted_in_to_auto_pricing(api, session_factory, pushes, sent):
    """The Approve button is the merchant's own decision: the automatic paths' checks
    (Auto-Pricing opt-in, approval thresholds, 2026-12-11) are not applied to it."""
    store = await seed(session_factory)
    async with session_factory() as db:
        product = await db.get(Product, store.linked_product_id)
        product.auto_pricing_enabled = False  # the model's default
        await db.commit()
    api.user_id = store.user_id

    response = await approve(api, store.linked_rec_id)

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "applied"
    assert pushes.attempted == [store.linked_product_id]


async def test_approving_a_price_outside_the_bounds_set_since_answers_422(api, session_factory, pushes, sent):
    """pricing-v-2: the product's minimum was raised after the recommendation was made."""
    store = await seed(session_factory)
    async with session_factory() as db:
        product = await db.get(Product, store.linked_product_id)
        product.min_price = Decimal("39.50")  # above the recommended 39.20
        await db.commit()
    api.user_id = store.user_id

    response = await approve(api, store.linked_rec_id)

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["error_code"] == "OUT_OF_BOUNDS"
    assert pushes.attempted == []
    async with session_factory() as db:
        recommendation = await db.get(PriceRecommendation, store.linked_rec_id)
        assert (recommendation.status, recommendation.applied_at) == (RecommendationStatus.PENDING, None)


async def test_a_store_that_rejects_the_credentials_answers_502_asking_to_reconnect(
    app, api, session_factory, pushes, sent
):
    """BUG-323: Shopify rejected the token (HTTP 401): the merchant is asked to reconnect."""
    store = await seed(session_factory)
    api.user_id = store.user_id

    async def rejected(self, product, link):
        return {"platform": "shopify", "success": False, "error": "HTTP 401", "error_code": "INVALID_CREDENTIALS"}

    with patch.object(app.ecommerce_push.EcommercePushService, "_push_to_platform", rejected):
        response = await approve(api, store.linked_rec_id)

    assert response.status_code == 502, response.text
    assert response.json()["detail"] == {
        "message": "ActualPrice can't use the saved credentials of your store. Reconnect your store under Integrations.",
        "error_code": "CREDENTIALS_INVALID_RECONNECT_REQUIRED",
    }
    async with session_factory() as db:
        recommendation = await db.get(PriceRecommendation, store.linked_rec_id)
        assert (recommendation.status, recommendation.applied_at) == (RecommendationStatus.PENDING, None)


async def test_generating_all_recommendations_answers_200_when_an_auto_apply_push_fails(
    app, api, session_factory, pushes, sent
):
    store = await seed(session_factory, recommendations=False)
    api.user_id = store.user_id

    async def generate_and_auto_apply(self, product, user_id, **kwargs):
        """Stands in for generate_recommendation(): what it does for a matching rule, without
        the signals: reload the product, commit a 2 % decrease, auto-apply it."""
        await self.db.refresh(product)
        recommendation = PriceRecommendation(
            user_id=user_id,
            product_id=product.id,
            current_price=product.current_price,
            recommended_price=(product.current_price * Decimal("0.98")).quantize(Decimal("0.01")),
            change_percent=Decimal("-2.00"),
            confidence_score=Decimal("0.90"),
            reasoning="Competitors lowered their prices.",
            factors={"data_source": "rule_based"},
            status=RecommendationStatus.PENDING,
            requires_approval=False,
            valid_until=datetime.now(UTC) + timedelta(days=1),
        )
        self.db.add(recommendation)
        await self.db.commit()
        await self.db.refresh(recommendation)
        await self._try_auto_apply(recommendation, user_id)
        return recommendation

    with patch.object(app.RecommendationService, "generate_recommendation", generate_and_auto_apply):
        response = await api.client.post("/api/v1/pricing/recommendations/generate-all")

    assert response.status_code == 200, response.text
    body = response.json()
    assert pushes.attempted == [store.unlinked_product_id, store.linked_product_id]  # the failing one first
    assert body["recommendations_created"] == 2
    assert [
        (result["product_id"], result["product_name"], result["success"], result["current_price"])
        for result in body["results"]
    ] == [
        (str(store.unlinked_product_id), "Unlinked Serum", True, "32.00"),
        (str(store.linked_product_id), "Linked Serum", True, "39.20"),
    ]
    async with session_factory() as db:
        statuses = {
            rec.product_id: rec.status for rec in (await db.execute(select(PriceRecommendation))).scalars().all()
        }
    assert statuses == {
        store.unlinked_product_id: RecommendationStatus.PENDING,
        store.linked_product_id: RecommendationStatus.APPLIED,
    }
    assert [product_id for product_id, _data in price_updates(sent)] == [str(store.linked_product_id)]
