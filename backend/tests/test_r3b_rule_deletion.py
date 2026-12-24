"""
DELETE /pricing/rules/{id} (2026-12-23): a rule that has made recommendations can be deleted.

price_recommendations.triggered_rule_id and recommendation_outcomes.rule_id are foreign keys to
pricing_rules without ON DELETE. The route deleted the rule only, so PostgreSQL refused the
deletion of every rule that had ever made a recommendation, and the merchant read "A database
error occurred. Please try again later." (503). The recommendations and outcomes stay now,
without the rule.

The real route on a real AsyncSession (in-memory SQLite with its foreign keys switched on), the
application modules on the real core.config, as in tests/test_r3b_apply_b_settings_route.py.
"""

import contextlib
import importlib
import importlib.machinery
import importlib.util
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from sqlalchemy import event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select

from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule, RuleAction, RuleType
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.user import User

pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")

# The first test pays for importing the models, the database layer and the routes.
pytestmark = pytest.mark.timeout(180)

PRICING_ROUTES = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "pricing"
# Loaded as this package, without api/v1/routes/__init__.py (which imports every router).
ROUTES_PACKAGE = "r3b_rule_deletion_tests_pricing_routes"
TABLES = [model.__table__ for model in (User, Product, PricingRule, PriceRecommendation, RecommendationOutcome)]


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: everything is loaded on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: everything is loaded on the real core.logging."""


_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {name: module for name, module in sys.modules.items() if name.split(".", 1)[0] in _APPLICATION_PACKAGES}


@pytest.fixture(scope="module")
def app():
    """The rules routes on freshly imported application modules."""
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
            routes=importlib.import_module(f"{ROUTES_PACKAGE}.rules"),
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

    @event.listens_for(engine.sync_engine, "connect")
    def _foreign_keys_on(connection, _record):
        connection.execute("PRAGMA foreign_keys=ON")

    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def api(app, session_factory):
    """The rules routes on the test database; set .user_id to sign in."""
    signed_in = SimpleNamespace(user_id=None, client=None)

    async def request_session():
        async with session_factory() as session:
            yield session

    async def current_user(db: AsyncSession = Depends(app.session.get_session)):
        return await db.get(User, signed_in.user_id)

    application = FastAPI()
    application.state.limiter = app.rate_limit.limiter
    application.include_router(app.routes.router, prefix="/api/v1/pricing")
    application.dependency_overrides[app.session.get_session] = request_session
    application.dependency_overrides[app.deps.get_current_user] = current_user
    app.rate_limit.limiter.reset()
    transport = httpx.ASGITransport(app=application, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://api.actualprice.test") as client:
        signed_in.client = client
        yield signed_in
    app.rate_limit.limiter.reset()


async def a_merchant(session_factory) -> UUID:
    name = f"owner-{uuid4().hex[:8]}"
    user = User(id=uuid4(), email=f"{name}@example.com", username=name, hashed_password="x", is_active=True)
    async with session_factory() as db:
        db.add(user)
        await db.commit()
    return user.id


async def a_rule(session_factory, user_id: UUID, *, recommendations: int = 0) -> UUID:
    """A rule for all products and, for each of `recommendations`, one it made and its outcome."""
    now = datetime.now(UTC)
    rule = PricingRule(
        id=uuid4(),
        user_id=user_id,
        applies_to_all_products=True,
        name="Cheaper than the rival",
        rule_type=RuleType.SENTIMENT_THRESHOLD,
        action=RuleAction.DECREASE_PERCENT,
        action_value=Decimal("2.00"),
        created_at=now,
    )
    product = Product(id=uuid4(), user_id=user_id, name="Serum", created_at=now, updated_at=now)
    async with session_factory() as db:
        db.add_all([rule, product])
        await db.flush()
        for number in range(recommendations):
            recommendation = PriceRecommendation(
                id=uuid4(),
                user_id=user_id,
                product_id=product.id,
                triggered_rule_id=rule.id,
                current_price=Decimal("40.00"),
                recommended_price=Decimal("39.20"),
                change_percent=Decimal("-2.00"),
                confidence_score=Decimal("0.90"),
                reasoning=f"The rule triggered ({number})",
                status=RecommendationStatus.APPLIED if number % 2 else RecommendationStatus.PENDING,
                valid_until=now,
                created_at=now,
            )
            db.add(recommendation)
            await db.flush()
            db.add(
                RecommendationOutcome(
                    id=uuid4(),
                    user_id=user_id,
                    product_id=product.id,
                    recommendation_id=recommendation.id,
                    rule_id=rule.id,
                    rule_type="sentiment_threshold",
                    price_before=Decimal("40.00"),
                    price_after=Decimal("39.20"),
                    price_change_percent=Decimal("-2.00"),
                    original_confidence=Decimal("0.90"),
                    price_applied_at=now,
                    created_at=now,
                )
            )
        await db.commit()
    return rule.id


async def rows(session_factory, model, user_id: UUID) -> list:
    async with session_factory() as db:
        return list((await db.execute(select(model).where(model.user_id == user_id))).scalars().all())


async def test_a_rule_that_made_recommendations_can_be_deleted(api, session_factory):
    api.user_id = await a_merchant(session_factory)
    rule_id = await a_rule(session_factory, api.user_id, recommendations=2)

    response = await api.client.delete(f"/api/v1/pricing/rules/{rule_id}")

    assert response.status_code == 204, response.text
    assert await rows(session_factory, PricingRule, api.user_id) == []


async def test_its_recommendations_and_outcomes_stay_without_the_rule(api, session_factory):
    api.user_id = await a_merchant(session_factory)
    rule_id = await a_rule(session_factory, api.user_id, recommendations=2)

    await api.client.delete(f"/api/v1/pricing/rules/{rule_id}")

    recommendations = await rows(session_factory, PriceRecommendation, api.user_id)
    assert [r.triggered_rule_id for r in recommendations] == [None, None]
    assert {r.status for r in recommendations} == {RecommendationStatus.PENDING, RecommendationStatus.APPLIED}
    assert {r.reasoning for r in recommendations} == {"The rule triggered (0)", "The rule triggered (1)"}
    outcomes = await rows(session_factory, RecommendationOutcome, api.user_id)
    # The accuracy of the merchant's rules counts by type: it keeps these.
    assert [(o.rule_id, o.rule_type) for o in outcomes] == [(None, "sentiment_threshold")] * 2


async def test_the_other_rules_keep_theirs(api, session_factory):
    api.user_id = await a_merchant(session_factory)
    deleted = await a_rule(session_factory, api.user_id, recommendations=1)
    kept = await a_rule(session_factory, api.user_id, recommendations=1)

    assert (await api.client.delete(f"/api/v1/pricing/rules/{deleted}")).status_code == 204

    assert [r.id for r in await rows(session_factory, PricingRule, api.user_id)] == [kept]
    recommendations = await rows(session_factory, PriceRecommendation, api.user_id)
    assert sorted(str(r.triggered_rule_id) for r in recommendations) == sorted([str(None), str(kept)])


async def test_another_merchants_rule_is_not_found_and_stays_whole(api, session_factory):
    owner = await a_merchant(session_factory)
    rule_id = await a_rule(session_factory, owner, recommendations=1)
    api.user_id = await a_merchant(session_factory)

    response = await api.client.delete(f"/api/v1/pricing/rules/{rule_id}")

    assert response.status_code == 404
    assert [r.id for r in await rows(session_factory, PricingRule, owner)] == [rule_id]
    assert [r.triggered_rule_id for r in await rows(session_factory, PriceRecommendation, owner)] == [rule_id]


async def test_a_rule_that_never_triggered_is_deleted_as_before(api, session_factory):
    api.user_id = await a_merchant(session_factory)
    rule_id = await a_rule(session_factory, api.user_id)

    assert (await api.client.delete(f"/api/v1/pricing/rules/{rule_id}")).status_code == 204
    assert (await api.client.delete(f"/api/v1/pricing/rules/{rule_id}")).status_code == 404
