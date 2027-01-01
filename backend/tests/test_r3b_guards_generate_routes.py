"""
A generation the merchant asks for is not held back by the global cooldown (review C1, C-M1, E2;
2026-12-21).

RecommendationService.generate_recommendation() creates nothing inside the merchant's global
cooldown (PricingSettings.global_cooldown_hours, 24 by default) after a price change made
through ActualPrice or after the merchant's rejection of a recommendation for the product,
unless it is called with requested_by_merchant=True. The decided behaviour: the scheduled runs
are held back; a generation the merchant asks for by hand is not, and what it creates still
waits for the merchant inside the cooldown (tests/test_r3b_guards_cooldown.py, at the service
and at the scheduled tasks).

The routes the merchant calls (api/v1/routes/pricing/_generation_endpoints.py) pass it: POST
./generate/{product_id} and POST ./generate-all (the pricing page's Generate buttons). Without it,
inside the cooldown generate would answer null and generate-all would count 0. GET
./diagnose/{product_id} shows what they would recommend, stores nothing (BUG-1039), and says that
the hourly run waits.

The routes are loaded on the real core.config, as in tests/test_r2b_apply_routes.py (run with
test values in the environment and without backend/.env, as CI does), on a real AsyncSession
(in-memory SQLite through aiosqlite). Auto-approval is off, and no price is read from a store.
Nothing leaves the process.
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
from unittest.mock import AsyncMock, patch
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
from models.integration import Integration, ProductIntegrationLink
from models.price_history import ChangeReason, PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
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

# The first test pays for importing the models, the database layer and the services.
pytestmark = pytest.mark.timeout(300)

PRICING_ROUTES = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "pricing"
# Loaded as this package, without api/v1/routes/__init__.py (which imports every router).
ROUTES_PACKAGE = "r3b_guards_generate_routes_tests_pricing_routes"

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

ROUTES = ["generate", "generate-all"]

# What the rule recommends for the product at 40.00: 5 % more.
RECOMMENDED = Decimal("42.00")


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
# The application, on the real settings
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
    """The generation routes and the services on freshly imported application modules; the
    copies that were loaded before are put back afterwards."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    spec = importlib.machinery.ModuleSpec(ROUTES_PACKAGE, None, is_package=True)
    spec.submodule_search_locations = [str(PRICING_ROUTES)]
    sys.modules[ROUTES_PACKAGE] = importlib.util.module_from_spec(spec)
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost: not here.
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            rate_limit = importlib.import_module("core.rate_limit")
        yield SimpleNamespace(
            rate_limit=rate_limit,
            deps=importlib.import_module("core.deps"),
            session=importlib.import_module("db.session"),
            generation_routes=importlib.import_module(f"{ROUTES_PACKAGE}._generation_endpoints"),
            price_sync=importlib.import_module("services.pricing.price_sync_service"),
        )
    finally:
        for name in [n for n in sys.modules if n == ROUTES_PACKAGE or n.startswith(ROUTES_PACKAGE + ".")]:
            del sys.modules[name]
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture(autouse=True)
def no_store_reads(app):
    """Generation starts by reading the product's price from its store: no store is read here."""
    with patch.object(app.price_sync.PriceSyncService, "get_live_price", AsyncMock(return_value=None)):
        yield


@pytest_asyncio.fixture
async def api(app, session_factory):
    """The generation routes on the test database; set .user_id to sign in."""
    signed_in = SimpleNamespace(user_id=None, client=None)

    async def request_session():
        async with session_factory() as session:
            yield session

    async def current_user(db: AsyncSession = Depends(app.session.get_session)):
        return await db.get(User, signed_in.user_id)

    application = FastAPI()
    application.state.limiter = app.rate_limit.limiter
    application.add_exception_handler(RateLimitExceeded, app.rate_limit.rate_limit_exceeded_handler)
    application.include_router(app.generation_routes.router, prefix="/api/v1/pricing")
    application.dependency_overrides[app.session.get_session] = request_session
    application.dependency_overrides[app.deps.get_current_user] = current_user
    app.rate_limit.limiter.reset()
    transport = httpx.ASGITransport(app=application, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://api.actualprice.test") as client:
        signed_in.client = client
        yield signed_in
    app.rate_limit.limiter.reset()


# ---------------------------------------------------------------------------
# The data
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Shop:
    user_id: UUID
    product_id: UUID


async def a_shop(session_factory, event: str | None) -> Shop:
    """
    A merchant with auto-approval off (nothing is applied) and the default global cooldown of 24
    hours, and one product at 40.00 with a rule that raises it by 5 % (42.00). `event`, an hour
    ago: "applied change" (ActualPrice applied a recommendation for the product), "rejection" (the
    merchant rejected one), or None. No competitor is linked to the product: the routes with one
    are in tests/test_r3b_gen_a_pricing_routes.py.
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
        created_at=now,
        updated_at=now,
    )
    rule = PricingRule(
        id=uuid4(),
        user_id=user.id,
        product_id=product.id,
        name="Raise it",
        rule_type=RuleType.TIME_BASED,
        action=RuleAction.INCREASE_PERCENT,
        action_value=Decimal("5.00"),
        created_at=now,
        updated_at=now,
    )
    rows = [
        user,
        product,
        rule,
        PricingSettings(user_id=user.id, auto_approve_enabled=False, global_cooldown_hours=24),
    ]
    if event == "applied change":
        rows.append(
            PriceHistory(
                user_id=user.id,
                product_id=product.id,
                old_price=Decimal("41.00"),
                new_price=Decimal("40.00"),
                change_percent=Decimal("-2.44"),
                change_reason=ChangeReason.RECOMMENDATION_APPLIED.value,
                created_at=now - timedelta(hours=1),
            )
        )
    elif event == "rejection":
        rows.append(
            PriceRecommendation(
                id=uuid4(),
                user_id=user.id,
                product_id=product.id,
                triggered_rule_id=rule.id,
                current_price=Decimal("40.00"),
                recommended_price=RECOMMENDED,
                change_percent=Decimal("5.00"),
                confidence_score=Decimal("0.60"),
                reasoning="The rule raises it.",
                factors={},
                status=RecommendationStatus.REJECTED,
                requires_approval=True,
                valid_until=now + timedelta(days=1),
                reviewed_by=user.id,
                reviewed_at=now - timedelta(hours=1),
                rejection_reason="Not now",
                created_at=now - timedelta(hours=2),
            )
        )
    async with session_factory() as db:
        for row in rows:
            db.add(row)
            await db.flush()
        await db.commit()
    return Shop(user_id=user.id, product_id=product.id)


async def pending(session_factory, shop: Shop) -> list[PriceRecommendation]:
    """The product's PENDING recommendations."""
    async with session_factory() as db:
        query = select(PriceRecommendation).where(
            PriceRecommendation.product_id == shop.product_id,
            PriceRecommendation.status == RecommendationStatus.PENDING,
        )
        return list((await db.execute(query)).scalars().all())


async def ask(api, route: str, shop: Shop):
    """The merchant's request to `route`: its answer, as JSON."""
    if route == "generate":
        response = await api.client.post(f"/api/v1/pricing/recommendations/generate/{shop.product_id}")
    elif route == "generate-all":
        response = await api.client.post("/api/v1/pricing/recommendations/generate-all")
    else:
        response = await api.client.get(f"/api/v1/pricing/recommendations/diagnose/{shop.product_id}")
    assert response.status_code == 200, response.text
    return response.json()


def created(route: str, body) -> int:
    """How many recommendations the route's answer says it created."""
    if route == "generate":
        return 0 if body is None else 1
    return body["recommendations_created"]


# ---------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
async def test_outside_the_cooldown_the_merchants_request_creates_the_recommendation(api, session_factory, route):
    shop = await a_shop(session_factory, event=None)
    api.user_id = shop.user_id

    body = await ask(api, route, shop)

    assert created(route, body) == 1
    (recommendation,) = await pending(session_factory, shop)
    assert recommendation.recommended_price == RECOMMENDED


@pytest.mark.parametrize("event", ["applied change", "rejection"])
@pytest.mark.parametrize("route", ROUTES)
async def test_inside_the_cooldown_the_merchants_request_still_creates_the_recommendation(
    api, session_factory, route, event
):
    """ActualPrice applied a price an hour ago, or the merchant rejected a recommendation an hour
    ago (24 hours of cooldown): a scheduled run creates nothing now, the merchant's request does."""
    shop = await a_shop(session_factory, event=event)
    api.user_id = shop.user_id

    body = await ask(api, route, shop)

    assert created(route, body) == 1
    (recommendation,) = await pending(session_factory, shop)
    assert recommendation.recommended_price == RECOMMENDED


HOURLY_RUN_WAITS = {
    None: [],
    "applied change": ["its price was changed through ActualPrice within the global cooldown"],
    "rejection": ["the merchant rejected a recommendation for it within the global cooldown"],
}


@pytest.mark.parametrize("event", HOURLY_RUN_WAITS)
async def test_the_diagnosis_shows_the_price_and_says_that_the_hourly_run_waits(api, session_factory, event):
    shop = await a_shop(session_factory, event=event)
    api.user_id = shop.user_id

    body = await ask(api, "diagnose", shop)

    assert [Decimal(found["recommended_price"]) for found in body["recommendations"]] == [RECOMMENDED]
    assert [issue for issue in body["issues"] if issue.startswith("HOURLY_RUN_WAITS")] == [
        f"HOURLY_RUN_WAITS: The hourly run recommends nothing for this product now, because {why}"
        for why in HOURLY_RUN_WAITS[event]
    ]
    assert await pending(session_factory, shop) == []
