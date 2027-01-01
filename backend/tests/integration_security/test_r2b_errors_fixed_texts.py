"""
The routes that answered a 5xx with the exception's text answer a fixed text now, and log the
exception on the server (2026-12-11, auth-rv-2 = FE-R2-4).

Round 2 made the body of every HTTPException carry `detail` (core/exception_handlers.py), and
the frontend shows it (parseErrorMessage in frontend/lib/api/client.ts). These routes raised
their 5xx with detail=str(e) or f"...{e!s}", so a failure put the exception's own text in
front of the merchant: the SQL statement and parameters of a failed delete, an AI provider's
or SDK's message, the MNEE API's. The market trends visual streams ended with an
{"error": str(e)} event, and a product of a bulk competitor match carried "error": str(e).

Each test makes the service behind a route fail with an exception whose text a client must
never see (SECRET) and checks the answer the frontend gets, built by the production handlers
(core.exception_handlers, registered as main.py registers them): the route's fixed text under
`detail` and `error`, nothing of the exception; and that the route logged the exception
(logger.exception, which records the traceback).

Two cases go further (2026-12-11, after review):
- the product import whose commit fails runs the real ProductImportService on the request's
  session, with the signed-in user loaded in that session as core.deps.get_current_user loads
  it: the service's rollback expires the user, and the route's except block read the user's
  id from it, which raised MissingGreenlet (answered 503 by the database handler);
- the description route logs the types of the exception chain, not a traceback: the AI
  provider's error is chained to the one the route catches, and its text can echo the prompt
  (BUG-475 keeps that text out of the server log).

tests/test_r2b_errors_no_exception_text.py checks every module under backend/api/ statically.

The route modules are loaded from their files on the real application modules (conftest.py);
the services they call are stand-ins, the database (where a route reads one) is SQLite. Nothing
is sent over the network.
"""

import base64
import hashlib
import hmac
import importlib
import importlib.util
import json
import logging
import sys
import types
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm.exc import StaleDataError

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

# The first test pays for importing the route modules and what they import.
pytestmark = pytest.mark.timeout(300)

ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes"
BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL
CLIENT_SECRET = "test-client-secret-for-hmac"  # conftest.CLIENT_SECRET: Shopify's webhook key here

# What the failing services raise: nothing of it may reach a client.
SECRET = (
    "(psycopg.errors.UndefinedColumn) column products.secret does not exist "
    "[SQL: DELETE FROM products WHERE products.id = %(id)s] [parameters: {'id': 'x'}] api_key=sk-live-0000"
)
LEAKS = ("sk-live", "SQL", "psycopg", "parameters")


def _fail(*args, **kwargs):
    raise RuntimeError(SECRET)


async def _fail_async(*args, **kwargs):
    raise RuntimeError(SECRET)


# ---------------------------------------------------------------------------
# The route modules
# ---------------------------------------------------------------------------


# Every module this file loads is named r2b_errors_*: registered in sys.modules while the
# file runs (pydantic looks up the module of a generic model such as PaginatedResponse[...]).
_PREFIX = "r2b_errors_"


def _load(relative: str):
    """A route module loaded from its file (its package __init__ would import every router)."""
    name = _PREFIX + relative.replace("/", "_").removesuffix(".py")
    spec = importlib.util.spec_from_file_location(name, ROUTES / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _load_trends_visual():
    """market_trends_visual/router.py, whose relative imports need its package (without its __init__)."""
    package_name = _PREFIX + "market_trends_visual"
    package = types.ModuleType(package_name)
    package.__path__ = [str(ROUTES / "market_trends_visual")]
    sys.modules[package_name] = package
    return importlib.import_module(f"{package_name}.router")


@pytest.fixture(scope="module")
def routes(real_application_modules):
    try:
        yield SimpleNamespace(
            products=_load("products.py"),
            matching=_load("competitors/matching.py"),
            market_trends=_load("market_trends.py"),
            trends_visual=_load_trends_visual(),
            wallet=_load("payments/wallet.py"),
            support=_load("support.py"),
            trend_analysis=_load("trend_analysis.py"),
            trust_scoring=_load("trust_scoring.py"),
            webhooks=_load("webhooks.py"),
        )
    finally:
        for name in [name for name in sys.modules if name.startswith(_PREFIX)]:
            del sys.modules[name]


@pytest_asyncio.fixture
async def merchant(db, tables):
    user = tables.User(email="merchant@example.com", hashed_password="x", is_active=True)
    db.add(user)
    await db.commit()
    return SimpleNamespace(id=user.id, email=user.email, is_active=True)


@pytest_asyncio.fixture
async def app_for(session_factory, merchant):
    """
    app_for(route_module, prefix, session=None, overrides=None) -> a client of an app with the
    module's router, mounted where the application mounts it, answered by the production
    exception handlers (registered as main.py registers them), with the merchant signed in,
    the database a SQLite session (or `session`) and the dependencies in `overrides` replaced.
    """
    from fastapi import FastAPI, HTTPException
    from slowapi.errors import RateLimitExceeded
    from sqlalchemy.exc import SQLAlchemyError

    rate_limit = importlib.import_module("core.rate_limit")
    handlers = importlib.import_module("core.exception_handlers")
    get_session = importlib.import_module("db.session").get_session
    get_current_user = importlib.import_module("core.deps").get_current_user
    clients = []

    def build(module, prefix="/api/v1", session=None, overrides=None):
        app = FastAPI()
        app.state.limiter = rate_limit.limiter
        app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
        app.add_exception_handler(HTTPException, handlers.http_exception_handler)
        app.add_exception_handler(SQLAlchemyError, handlers.database_exception_handler)
        app.add_exception_handler(Exception, handlers.unhandled_exception_handler)
        app.include_router(module.router, prefix=prefix)

        async def _get_session():
            if session is not None:
                yield session
                return
            async with session_factory() as request_session:
                yield request_session

        app.dependency_overrides[get_session] = _get_session
        app.dependency_overrides[get_current_user] = lambda: merchant
        app.dependency_overrides.update(overrides or {})
        rate_limit.limiter.reset()
        client = _REAL_ASYNC_CLIENT(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=BACKEND
        )
        clients.append(client)
        return client

    yield build

    for client in clients:
        await client.aclose()
    rate_limit.limiter.reset()


@pytest.fixture
def logged(monkeypatch):
    """logged(module) -> the module's logger, replaced by a mock that records the calls."""

    def replace(module):
        logger = MagicMock()
        # raising=False: before the fix some of these modules had no logger.
        monkeypatch.setattr(module, "logger", logger, raising=False)
        return logger

    return replace


def assert_fixed_answer(response, status_code: int, text: str):
    assert response.status_code == status_code, response.text
    body = response.json()
    assert body["detail"] == text
    assert body["error"] == text
    assert not any(leak in response.text for leak in LEAKS), response.text


def assert_logged_once(logger):
    """One logger.exception call (the traceback goes with it), its message free of the exception's text."""
    assert logger.exception.call_count == 1
    assert not any(leak in repr(logger.exception.call_args) for leak in LEAKS)


def assert_logged_once_by_type(logger):
    """
    One logger.error call that names the exception's type, and no traceback (it ends with the
    exception's text). The webhook routes, since 2026-12-23: logger.exception before.
    """
    assert logger.exception.call_count == 0
    assert logger.error.call_count == 1
    call = logger.error.call_args
    assert "RuntimeError" in call.args and "exc_info" not in call.kwargs
    assert not any(leak in repr(call) for leak in LEAKS)


# ---------------------------------------------------------------------------
# Products
# ---------------------------------------------------------------------------


async def test_a_failed_product_delete(routes, app_for, logged):
    logger = logged(routes.products)
    service = SimpleNamespace(delete=AsyncMock(side_effect=_fail))
    client = app_for(routes.products, overrides={routes.products.get_product_service: lambda: service})

    response = await client.delete(f"/api/v1/products/{uuid4()}")

    assert_fixed_answer(response, 500, "Failed to delete the product.")
    assert_logged_once(logger)


@pytest.mark.parametrize(
    "lost",
    [
        DBAPIError("DELETE", {}, SimpleNamespace(sqlstate="40P01")),
        DBAPIError("DELETE", {}, SimpleNamespace(sqlstate="23503")),
        StaleDataError(),
    ],
    ids=["a deadlock", "something new names it", "the row is gone"],
)
async def test_a_product_deletion_that_lost_against_another_request(routes, app_for, logged, lost):
    """Twice (services/pricing/row_locks.py, tried_twice): the merchant reads what to do (BUG-1059)."""
    logger = logged(routes.products)
    service = SimpleNamespace(delete=AsyncMock(side_effect=lost))
    client = app_for(routes.products, overrides={routes.products.get_product_service: lambda: service})

    response = await client.delete(f"/api/v1/products/{uuid4()}")

    assert_fixed_answer(
        response,
        409,
        "Something this needs was changed or deleted at the same moment. Reload the page and try again.",
    )
    assert logger.exception.call_count == 0


async def test_a_failed_product_import(routes, app_for, logged):
    logger = logged(routes.products)
    service = SimpleNamespace(import_products=AsyncMock(side_effect=_fail))
    client = app_for(routes.products, overrides={routes.products.get_import_service: lambda: service})

    response = await client.post("/api/v1/products/import", json={"products": [{"name": "Serum", "base_price": "40"}]})

    assert_fixed_answer(response, 500, "Failed to import the products.")
    assert_logged_once_by_type(logger)


async def test_an_import_whose_commit_fails(routes, app_for, caplog, sqlite, db, tables, merchant):
    """
    The commit of the import fails: here a trigger refuses the row; on Postgres, for example, a
    price beyond the NUMERIC(10, 2) column. ProductImportService rolls the request's session
    back, which expires every row loaded in it, the signed-in user included (core.deps
    loads the user in the request's session). The route still answers its fixed text and logs.
    It read the user's id from the expired user in its except block, which raised
    MissingGreenlet: the database handler answered 503 (and alerts in production), and nothing
    was logged by the route.

    Nothing the merchant sent is in the log, nor what the database answered (2026-12-23): the
    route logged the exception's traceback, which ends with the statement and its rows.
    """
    from fastapi import Depends
    from sqlalchemy import select, text

    async with sqlite.engine.begin() as connection:
        await connection.execute(
            text(
                "CREATE TRIGGER refuse_the_row BEFORE INSERT ON products WHEN NEW.name = 'Serum' "
                "BEGIN SELECT RAISE(ABORT, 'refused: api_key=sk-live-0000'); END;"
            )
        )
    get_session = importlib.import_module("db.session").get_session

    async def user_of_the_request_session(session=Depends(get_session)):
        # What core.deps.get_current_user does: the user, loaded in the request's own session.
        return (await session.execute(select(tables.User).where(tables.User.id == merchant.id))).scalars().first()

    client = app_for(routes.products, overrides={routes.products.get_current_user: user_of_the_request_session})
    row = {"name": "Serum", "base_price": "40", "sku": "MERCHANT-SKU-9", "description": "A private note"}

    response = await client.post("/api/v1/products/import", json={"products": [row]})

    assert_fixed_answer(response, 500, "Failed to import the products.")
    assert f"Product import failed for user {merchant.id}: IntegrityError" in caplog.text
    in_the_log = [text for text in (row["sku"], row["description"], "sk-live-0000", "[SQL:") if text in caplog.text]
    assert in_the_log == []
    assert (await db.execute(select(tables.Product))).scalars().all() == []


class _ProviderError(Exception):
    """What an AI provider's SDK raises: its text can echo the prompt, merchant data included."""

    status_code = 400


PROMPT_ECHO = "Request refused: 'Product Name: Serum for Jane Doe <jane@example.com>, Keywords: night'"


async def test_a_failed_description(routes, app_for, monkeypatch, caplog):
    """
    ai_generator raises a ValueError whose own text names error types only, chained to the
    provider's error (`raise ... from e`). logger.exception would print that chained error,
    text included, with the traceback: BUG-475 keeps a provider's text out of the server log.
    The route logs the types of the chain instead.
    """
    ai_generator = importlib.import_module("services.ai_generator").ai_generator
    monkeypatch.setattr(ai_generator, "is_available", lambda: True)

    async def _the_provider_refuses(**kwargs):
        try:
            raise _ProviderError(PROMPT_ECHO)
        except _ProviderError as e:
            raise ValueError("AI generation failed: All AI services failed: _ProviderError(status_code=400)") from e

    monkeypatch.setattr(ai_generator, "generate_product_description", _the_provider_refuses)
    product = SimpleNamespace(name="Serum", category="Skin", keywords=[], description=None)
    service = SimpleNamespace(get_by_id=AsyncMock(return_value=product))
    client = app_for(routes.products, overrides={routes.products.get_product_service: lambda: service})
    product_id = uuid4()

    with caplog.at_level(logging.INFO, logger=routes.products.logger.name):
        response = await client.post(f"/api/v1/products/{product_id}/generate-description", json={})

    assert_fixed_answer(response, 500, "Failed to generate the product description.")
    (record,) = [record for record in caplog.records if record.name == routes.products.logger.name]
    assert record.levelno == logging.ERROR
    assert "Jane Doe" not in caplog.text
    assert "jane@example.com" not in caplog.text
    assert str(product_id) in record.getMessage()
    assert "ValueError <- _ProviderError(status_code=400)" in record.getMessage()


class _Unreachable(Exception):
    status_code = 503


@pytest.mark.parametrize(
    ("gemini", "openai", "status", "text"),
    [
        (_Unreachable, _Unreachable, 503, "AI service is temporarily unavailable. Please try again later."),
        (_Unreachable, None, 503, "AI service is temporarily unavailable. Please try again later."),
        (_Unreachable, _ProviderError, 500, "Failed to generate the product description."),
        (_ProviderError, _Unreachable, 500, "Failed to generate the product description."),
        (_ProviderError, None, 500, "Failed to generate the product description."),
    ],
)
async def test_a_description_no_provider_answers_is_a_503(
    routes, app_for, monkeypatch, caplog, gemini, openai, status, text
):
    ai_generator = importlib.import_module("services.ai_generator").ai_generator
    monkeypatch.setattr(ai_generator, "gemini_client", object())
    monkeypatch.setattr(ai_generator, "openai_client", object() if openai else None)
    monkeypatch.setattr(ai_generator, "_call_gemini", AsyncMock(side_effect=gemini(PROMPT_ECHO)))
    monkeypatch.setattr(ai_generator, "_call_openai", AsyncMock(side_effect=openai and openai(PROMPT_ECHO)))
    product = SimpleNamespace(name="Serum", category="Skin", keywords=[], description=None)
    service = SimpleNamespace(get_by_id=AsyncMock(return_value=product))
    client = app_for(routes.products, overrides={routes.products.get_product_service: lambda: service})

    response = await client.post(f"/api/v1/products/{uuid4()}/generate-description", json={})

    assert_fixed_answer(response, status, text)
    assert "Jane Doe" not in caplog.text


# ---------------------------------------------------------------------------
# Competitor matching
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def serum(db, tables, merchant):
    product = tables.Product(
        user_id=merchant.id,
        name="Serum",
        sku="SKU-1",
        base_price=40,
        current_price=40,
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    db.add(product)
    await db.commit()
    return product.id


async def test_a_failed_competitor_search(routes, app_for, logged, monkeypatch):
    monkeypatch.setattr(routes.matching.competitor_matching_service, "find_competitors", AsyncMock(side_effect=_fail))
    logger = logged(routes.matching)
    client = app_for(routes.matching, prefix="/api/v1/competitors")

    response = await client.post("/api/v1/competitors/match/search", json={"product_name": "Serum"})

    assert_fixed_answer(response, 500, "Failed to search for competitor products.")
    assert_logged_once(logger)


async def test_a_failed_product_match(routes, app_for, logged, monkeypatch, serum):
    monkeypatch.setattr(routes.matching.competitor_matching_service, "find_competitors", AsyncMock(side_effect=_fail))
    logger = logged(routes.matching)
    client = app_for(routes.matching, prefix="/api/v1/competitors")

    response = await client.post("/api/v1/competitors/match/product", json={"product_id": str(serum)})

    assert_fixed_answer(response, 500, "Failed to find competitors for the product.")
    assert_logged_once(logger)


async def test_a_failed_product_of_a_bulk_match(routes, app_for, logged, monkeypatch, serum):
    """The bulk match answers 200 with a result per product; a failed one carries a fixed text."""
    monkeypatch.setattr(routes.matching.competitor_matching_service, "find_competitors", AsyncMock(side_effect=_fail))
    logger = logged(routes.matching)
    client = app_for(routes.matching, prefix="/api/v1/competitors")

    response = await client.post("/api/v1/competitors/match/bulk", json={"product_ids": [str(serum)]})

    assert response.status_code == 200, response.text
    assert response.json()["results"] == {
        str(serum): {"product_name": "Serum", "success": False, "error": "Failed to find competitors for the product."}
    }
    assert not any(leak in response.text for leak in LEAKS)
    assert_logged_once(logger)


# ---------------------------------------------------------------------------
# Market trends
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "body", "text"),
    [
        ("POST", "/api/v1/market-trends/analyze", {}, "Failed to analyze market trends."),
        ("GET", "/api/v1/market-trends/trends", None, "Failed to load market trends."),
    ],
    ids=["analyze", "trends"],
)
async def test_failed_market_trends(routes, app_for, logged, monkeypatch, method, path, body, text):
    monkeypatch.setattr(routes.market_trends.market_trends_service, "get_trends", AsyncMock(side_effect=_fail))
    logger = logged(routes.market_trends)
    client = app_for(routes.market_trends)

    response = await client.request(method, path, json=body)

    assert_fixed_answer(response, 500, text)
    assert_logged_once(logger)


# ---------------------------------------------------------------------------
# Market trends visual: two answers and two streams
# ---------------------------------------------------------------------------

MARKET_DATA = {"product": "Serum", "category": "Skin care"}
OBSERVATION = {"agent": "observer", "thought_type": "observation", "content": "Scanning", "is_final": False}


async def _observes_then_fails(**kwargs):
    """An analysis that sends one message and then fails."""
    yield SimpleNamespace(to_dict=lambda: OBSERVATION)
    raise RuntimeError(SECRET)


def events(response) -> list[dict]:
    return [json.loads(line[len("data: ") :]) for line in response.text.splitlines() if line.startswith("data: ")]


async def test_a_failed_trends_visual_analysis(routes, app_for, logged, monkeypatch):
    monkeypatch.setattr(routes.trends_visual.market_trends_analyzer, "analyze_stream", _observes_then_fails)
    logger = logged(routes.trends_visual)
    client = app_for(routes.trends_visual)

    response = await client.post("/api/v1/trends-visual/analyze", json=MARKET_DATA)

    assert_fixed_answer(response, 500, "Failed to analyze market trends.")
    assert_logged_once(logger)


async def test_a_failed_trends_visual_stream_ends_with_a_fixed_error_event(routes, app_for, logged, monkeypatch):
    monkeypatch.setattr(routes.trends_visual.market_trends_analyzer, "analyze_stream", _observes_then_fails)
    logger = logged(routes.trends_visual)
    client = app_for(routes.trends_visual)

    response = await client.post("/api/v1/trends-visual/analyze/stream", json=MARKET_DATA)

    assert response.status_code == 200
    assert events(response) == [OBSERVATION, {"error": "Failed to analyze market trends."}]
    assert not any(leak in response.text for leak in LEAKS)
    assert_logged_once(logger)


async def test_a_failed_trends_visual_stream_with_an_image_ends_with_a_fixed_error_event(
    routes, app_for, logged, monkeypatch
):
    monkeypatch.setattr(routes.trends_visual.market_trends_analyzer, "analyze_stream", _observes_then_fails)
    logger = logged(routes.trends_visual)
    client = app_for(routes.trends_visual)

    response = await client.post(
        "/api/v1/trends-visual/analyze/with-image",
        data=MARKET_DATA,
        files={"image": ("chart.png", b"\x89PNG\r\n\x1a\n", "image/png")},
    )

    assert response.status_code == 200
    assert events(response) == [OBSERVATION, {"error": "Failed to analyze market trends."}]
    assert not any(leak in response.text for leak in LEAKS)
    assert_logged_once(logger)


async def test_a_failed_chart_image_analysis(routes, app_for, logged, monkeypatch):
    monkeypatch.setattr(routes.trends_visual.market_trends_analyzer, "analyze_image", AsyncMock(side_effect=_fail))
    logger = logged(routes.trends_visual)
    client = app_for(routes.trends_visual)

    response = await client.post(
        "/api/v1/trends-visual/analyze/image-only",
        data=MARKET_DATA,
        files={"image": ("chart.png", b"\x89PNG\r\n\x1a\n", "image/png")},
    )

    assert_fixed_answer(response, 500, "Failed to analyze the chart image.")
    assert_logged_once(logger)


# ---------------------------------------------------------------------------
# Wallet balance (502), support chat
# ---------------------------------------------------------------------------


async def test_a_failed_balance_lookup(routes, app_for, logged, monkeypatch):
    mnee = SimpleNamespace(validate_bsv_address=lambda address: None, get_balance=AsyncMock(side_effect=_fail))
    monkeypatch.setattr(routes.wallet, "get_mnee_service", lambda: mnee)
    logger = logged(routes.wallet)
    client = app_for(routes.wallet, prefix="/api/v1/payments")

    response = await client.get("/api/v1/payments/balance/1BoatSLRHtKNngkdXEeobR76b53LETtpyT")

    assert_fixed_answer(response, 502, "Failed to fetch the balance.")
    assert_logged_once(logger)


async def test_a_failed_support_chat(routes, app_for, logged, monkeypatch):
    monkeypatch.setattr(routes.support.ai_support_service, "chat", AsyncMock(side_effect=_fail))
    logger = logged(routes.support)
    client = app_for(routes.support)

    response = await client.post("/api/v1/support/chat", json={"message": "How do I connect my store?"})

    assert_fixed_answer(response, 500, "Failed to get an answer from the support assistant.")
    assert_logged_once(logger)


# ---------------------------------------------------------------------------
# Trend analysis
# ---------------------------------------------------------------------------


class _FailingAnalyzer:
    def __init__(self, db):
        pass

    analyze = get_product_opportunity = detect_risks = generate_insight = AsyncMock(side_effect=_fail)


@pytest.mark.parametrize(
    ("path", "body", "text"),
    [
        ("/api/v1/trend-analysis/analyze", {}, "Failed to run the trend analysis."),
        ("/api/v1/trend-analysis/opportunity/p-1", None, "Failed to analyze the product's pricing opportunity."),
        ("/api/v1/trend-analysis/risks", None, "Failed to detect risks."),
        ("/api/v1/trend-analysis/insight", None, "Failed to generate the market insight."),
    ],
    ids=["analyze", "opportunity", "risks", "insight"],
)
async def test_a_failed_trend_analysis(routes, app_for, logged, monkeypatch, path, body, text):
    monkeypatch.setattr(routes.trend_analysis, "AITrendAnalyzer", _FailingAnalyzer)
    logger = logged(routes.trend_analysis)
    client = app_for(routes.trend_analysis)

    response = await client.post(path, json=body)

    assert_fixed_answer(response, 500, text)
    assert_logged_once(logger)


async def test_failed_trend_statistics(routes, app_for, logged):
    logger = logged(routes.trend_analysis)
    client = app_for(routes.trend_analysis, session=SimpleNamespace(execute=AsyncMock(side_effect=_fail)))

    response = await client.get("/api/v1/trend-analysis/quick-stats")

    assert_fixed_answer(response, 500, "Failed to load the trend statistics.")
    assert_logged_once(logger)


# ---------------------------------------------------------------------------
# Trust scoring
# ---------------------------------------------------------------------------

MENTIONS = [
    {"mention_id": f"m{n}", "author_id": f"a{n}", "content": "Great serum", "published_at": "2026-12-01T10:00:00Z"}
    for n in range(5)
]


@pytest.mark.parametrize(
    ("path", "body", "text"),
    [
        (
            "/api/v1/trust/author/score",
            {"author_id": "a1", "username": "shopper", "source": "reddit"},
            "Failed to score the author.",
        ),
        (
            "/api/v1/trust/content/analyze",
            {"content_id": "c1", "text": "Great serum"},
            "Failed to analyze the content.",
        ),
        ("/api/v1/trust/campaign/detect", {"mentions": MENTIONS}, "Failed to check for a coordinated campaign."),
        ("/api/v1/trust/sentiment/weighted", {"mentions": MENTIONS}, "Failed to calculate the weighted sentiment."),
    ],
    ids=["author", "content", "campaign", "weighted-sentiment"],
)
async def test_a_failed_trust_scoring(routes, app_for, logged, path, body, text):
    failing = SimpleNamespace(
        author_scorer=SimpleNamespace(score_author=_fail),
        content_analyzer=SimpleNamespace(analyze=_fail),
        detect_campaign=_fail,
        calculate_trust_adjusted_sentiment=_fail,
    )
    logger = logged(routes.trust_scoring)
    client = app_for(routes.trust_scoring, overrides={routes.trust_scoring.get_service: lambda: failing})

    response = await client.post(path, json=body)

    assert_fixed_answer(response, 500, text)
    assert_logged_once(logger)


# ---------------------------------------------------------------------------
# A store's webhook (answered to Shopify, not to a merchant)
# ---------------------------------------------------------------------------


async def test_a_shopify_webhook_that_fails_to_process(routes, app_for, logged, monkeypatch, db, tables, merchant):
    integration = tables.Integration(
        user_id=merchant.id,
        platform=tables.EcommercePlatform.SHOPIFY,
        store_url="serum-shop.myshopify.com",
        status=tables.IntegrationStatus.ACTIVE,
        access_token_encrypted=b"not-used-here",
    )
    db.add(integration)
    await db.commit()
    monkeypatch.setattr(
        routes.webhooks, "SyncService", lambda session: SimpleNamespace(sync_single_product=_fail_async)
    )
    logger = logged(routes.webhooks)
    client = app_for(routes.webhooks)
    body = b'{"id": 123}'
    signature = base64.b64encode(hmac.new(CLIENT_SECRET.encode(), body, hashlib.sha256).digest()).decode()

    response = await client.post(
        f"/api/v1/webhooks/shopify/{integration.id}",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Shopify-Topic": "products/update",
            "X-Shopify-Hmac-Sha256": signature,
            "X-Shopify-Shop-Domain": "serum-shop.myshopify.com",
        },
    )

    assert_fixed_answer(response, 500, "Failed to process the webhook.")
    assert_logged_once_by_type(logger)


async def test_a_woocommerce_webhook_that_fails_to_process(routes, app_for, logged, monkeypatch, tables):
    """
    The database is a stand-in here: this route compares the integrations' UUID column with the
    text of the path, which Postgres casts and SQLite's UUID type cannot bind.
    """
    secret = "the-woocommerce-webhook-secret"
    integration = SimpleNamespace(
        id=uuid4(),
        status=tables.IntegrationStatus.ACTIVE,
        webhook_secret_encrypted=importlib.import_module("core.encryption").encrypt_token(secret),
    )
    found = SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: integration))
    monkeypatch.setattr(
        routes.webhooks, "SyncService", lambda session: SimpleNamespace(sync_single_product=_fail_async)
    )
    logger = logged(routes.webhooks)
    client = app_for(routes.webhooks, session=SimpleNamespace(execute=AsyncMock(return_value=found)))
    body = b'{"id": 123}'
    signature = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()

    response = await client.post(
        f"/api/v1/webhooks/woocommerce/{integration.id}",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-WC-Webhook-Topic": "product.updated",
            "X-WC-Webhook-Signature": signature,
            "X-WC-Webhook-Source": "https://serum-shop.example",
        },
    )

    assert_fixed_answer(response, 500, "Failed to process the webhook.")
    assert_logged_once_by_type(logger)
