"""
GET /products/{product_id}/price-suggestion, for a product with linked competitors and with
use_ai=true (round 3b, step gen-a; 2026-12-23).

  BUG-921  ProductService._fetch_competitor_prices read CompetitorProduct.last_checked_at, which the
           model does not have: 500 for every product with an active competitor whose price counts.
           It reads last_price_update, the time the scraper stored the price (None until it did).
  BUG-716  use_ai=true called the generator's built-in text AI-written, and replaced the engine's
           reasoning with it: ai_generator.generate_pricing_explanation does not raise when the
           model fails, it answers with ai_generated False. The model was not told the competitors'
           prices either. The route passes them now, and takes the explanation over only when the
           model wrote one.

The real route, ProductService and pricing engine on a real AsyncSession (in-memory SQLite through
aiosqlite), on the real core.config, as in tests/test_r3b_gen_a_pricing_routes.py. The explanation
comes from a stand-in: no model is asked, and nothing leaves the process.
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
from slowapi.errors import RateLimitExceeded
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

from models.competitor import Competitor
from models.competitor_product import CompetitorProduct
from models.integration import Integration, ProductIntegrationLink
from models.product import Product
from models.sentiment import Sentiment
from models.user import User

pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

# The first test pays for importing the models, the database layer and the services.
pytestmark = pytest.mark.timeout(300)

ROUTES = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes"
# Loaded as this package, without api/v1/routes/__init__.py (which imports every router).
ROUTES_PACKAGE = "r3b_gen_a_price_suggestion_tests_routes"

# The two of the stores say in which currency the product is sold (BUG-625).
_MODELS = (User, Product, Sentiment, Competitor, CompetitorProduct, Integration, ProductIntegrationLink)
TABLES = [model.__table__ for model in _MODELS]


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    return "CHAR(32)"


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
    """The products routes and the services on freshly imported application modules; the copies
    that were loaded before are put back afterwards."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    spec = importlib.machinery.ModuleSpec(ROUTES_PACKAGE, None, is_package=True)
    spec.submodule_search_locations = [str(ROUTES)]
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
            products=importlib.import_module(f"{ROUTES_PACKAGE}.products"),
            ai_generator=importlib.import_module("services.ai_generator").ai_generator,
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
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def shop(app, session_factory):
    """A merchant, signed in, with a product at 40.00: .suggestion() asks the route for its price."""

    async def request_session():
        async with session_factory() as session:
            yield session

    merchant_id, product_id = uuid4(), uuid4()

    async def current_user(db: AsyncSession = Depends(app.session.get_session)):
        return await db.get(User, merchant_id)

    application = FastAPI()
    application.state.limiter = app.rate_limit.limiter
    application.add_exception_handler(RateLimitExceeded, app.rate_limit.rate_limit_exceeded_handler)
    application.include_router(app.products.router, prefix="/api/v1")
    application.dependency_overrides[app.session.get_session] = request_session
    application.dependency_overrides[app.deps.get_current_user] = current_user
    app.rate_limit.limiter.reset()

    async with session_factory() as db:
        db.add(User(id=merchant_id, email="owner@example.com", username="owner", hashed_password="x", is_active=True))
        await db.flush()
        db.add(
            Product(
                id=product_id,
                user_id=merchant_id,
                name="Serum",
                sku="SER-1",
                base_price=Decimal("40.00"),
                current_price=Decimal("40.00"),
            )
        )
        await db.commit()

    async def suggestion(**query) -> dict:
        response = await client.get(f"/api/v1/products/{product_id}/price-suggestion", params=query)
        assert response.status_code == 200, response.text
        return response.json()

    async def add_competitor(name: str, price: str | None, **fields) -> UUID:
        competitor = Competitor(id=uuid4(), user_id=merchant_id, name=name)
        listing = CompetitorProduct(
            product_id=product_id,
            competitor_id=competitor.id,
            competitor_product_name=f"{name} serum",
            competitor_product_url="https://rival.example/serum",
            current_price=price and Decimal(price),
            **fields,
        )
        async with session_factory() as db:
            db.add(competitor)
            await db.flush()
            db.add(listing)
            await db.commit()
        return competitor.id

    transport = httpx.ASGITransport(app=application, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://api.actualprice.test") as client:
        yield SimpleNamespace(suggestion=suggestion, add_competitor=add_competitor)
    app.rate_limit.limiter.reset()


@pytest.fixture
def explains(app, monkeypatch):
    """
    explains(answer) -> what the generator is asked, one dict of arguments per call; it answers
    with `answer`, or raises it. In place of ai_generator.generate_pricing_explanation, which is
    available then.
    """

    def install(answer) -> list[dict]:
        asked: list[dict] = []

        async def generate_pricing_explanation(**arguments):
            asked.append(arguments)
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(app.ai_generator, "is_available", lambda: True)
        monkeypatch.setattr(app.ai_generator, "generate_pricing_explanation", generate_pricing_explanation)
        return asked

    return install


# What ai_generator.generate_pricing_explanation answers: the model's explanation, and the
# built-in text it falls back to when the model fails.
WRITTEN = {
    "explanation": "Two rivals sell it for less on average.",
    "key_factors": ["The rivals' average price"],
    "confidence_reason": "Two current prices.",
    "ai_generated": True,
    "ai_provider": "gemini",
}
BUILT_IN = {
    "explanation": "Based on current market conditions, we recommend lowering the price to $35.76.",
    "key_factors": ["Market analysis", "Sentiment data"],
    "confidence_reason": "Based on available data",
    "ai_generated": False,
    "ai_provider": "none",
}


# ---------------------------------------------------------------------------
# A product with a competitor (BUG-921)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stored_at", [None, datetime(2026, 12, 20, 8, 30, tzinfo=UTC)], ids=["price not dated", "price dated"]
)
async def test_a_product_with_a_priced_competitor_gets_its_suggestion(shop, stored_at):
    await shop.add_competitor("Rival", "30.00", last_price_update=stored_at)

    body = await shop.suggestion()

    # Towards 2 % below the competitor (29.40), at the competitors' weight of 40 %: 10.60 * 0.4.
    assert (body["current_price"], body["suggested_price"], body["change_percent"]) == ("40.00", "35.76", "-10.60")
    assert body["factors"]["data_source"] == "competitor_only"
    assert "ai_powered" not in body["factors"]


async def test_a_competitor_without_a_price_does_not_count(shop):
    await shop.add_competitor("Unpriced", None)

    body = await shop.suggestion()

    assert (body["suggested_price"], body["factors"]["data_source"]) == ("40.00", "none")
    assert "competitor_avg_price" not in body["factors"]


async def test_the_product_page_gets_the_competitors_average_price(shop):
    """The page looked for the average in a field no answer had (BUG-1010)."""
    await shop.add_competitor("Rival", "30.00")
    await shop.add_competitor("Other", "35.01")

    body = await shop.suggestion()

    assert body["factors"]["competitor_avg_price"] == "32.50"  # 32.505


# ---------------------------------------------------------------------------
# use_ai=true (BUG-716)
# ---------------------------------------------------------------------------


async def test_the_model_is_told_the_competitors_prices_and_its_explanation_is_shown(shop, explains):
    await shop.add_competitor("Rival", "30.00")
    await shop.add_competitor("Other", "32.50")
    await shop.add_competitor("Unpriced", None)
    asked = explains(WRITTEN)

    body = await shop.suggestion(use_ai=True)

    (question,) = asked
    assert sorted(question["competitor_prices"]) == [30.0, 32.5]
    assert (question["product_name"], question["current_price"]) == ("Serum", 40.0)
    assert question["suggested_price"] == float(body["suggested_price"])
    assert body["reasoning"] == WRITTEN["explanation"]
    assert body["factors"]["ai_key_factors"] == WRITTEN["key_factors"]
    assert body["factors"]["ai_powered"] is True


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(BUILT_IN, id="the generator's built-in text"),
        pytest.param({**WRITTEN, "explanation": ""}, id="an answer of the model without an explanation"),
        pytest.param(RuntimeError("no answer"), id="a generator that fails"),
    ],
)
async def test_without_an_explanation_of_the_model_the_engines_reasoning_stays(shop, explains, answer):
    await shop.add_competitor("Rival", "30.00")
    rule_based = await shop.suggestion()
    asked = explains(answer)

    body = await shop.suggestion(use_ai=True)

    assert len(asked) == 1
    assert body["reasoning"] == rule_based["reasoning"]
    assert "ai_key_factors" not in body["factors"]
    assert body["factors"]["ai_powered"] is False
    assert body["suggested_price"] == rule_based["suggested_price"]


async def test_the_explanation_of_a_product_without_competitors_names_no_price(shop, explains):
    asked = explains(WRITTEN)

    body = await shop.suggestion(use_ai=True)

    (question,) = asked
    assert not question["competitor_prices"]
    assert body["factors"]["ai_powered"] is True
