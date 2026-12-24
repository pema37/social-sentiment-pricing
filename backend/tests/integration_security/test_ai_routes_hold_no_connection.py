"""
BUG-722 (2026-12-23): a request that waits for an AI model holds no database connection.

Reading the signed-in user opens a transaction on the request's session, on a connection of the
pool. The session is closed when the request is over, for a stream after its last event, and no
route gave the connection back before it asked the model. The pool of db/session.py has 15: with
fifteen AI runs open, every other request waited 30 seconds for a connection and answered 503.

Checked here on main.py's application, with the real sign-in, routes and services, on a database
file behind a pool of db/session.py's class and size. Only the AI providers' clients are replaced
(and the web search before them): each call notes how many connections are out of the pool.

  * On every route that asks a model, none is. The list of these routes is compared with the
    application's, so a new one has to be added here. (Every call fails, and a run whose next
    agent needs the answer, like the autonomous one, ends there: its later calls are not made.)
  * The WebSocket that asks a model takes no session at all.
  * With as many runs open as the pool has connections, another request is answered.
  * A bulk sentiment request still saves all of its texts or none.

Nothing is sent over the network.
"""

import asyncio
import importlib
import inspect
import logging
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from fastapi.routing import APIRoute, APIWebSocketRoute
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from .conftest import BACKEND_URL, SQLITE_TYPES

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

# The first test pays for importing the whole application.
pytestmark = pytest.mark.timeout(300)

# The merchant's own.
PRODUCT = UUID("2f1c8a5e-6b0d-4c7e-9a43-5d8e71b0c926")
COMPETITOR = UUID("b7d2e4f0-3a19-4e65-8c5b-0f6a92d7e138")

PNG = b"\x89PNG\r\n\x1a\n"
CHART = {"image": ("chart.png", PNG, "image/png")}
SCREENSHOT = {"screenshot": ("shot.png", PNG, "image/png")}
LAUNCH = {"competitor": "Acme", "your_product": "Serum", "simulate_launch": "true"}
MARKET = {"product": "Serum", "category": "Skin care"}
PRICING = {"product_name": "Serum", "product_price": "40"}
RUN = {"current_price": 40.0, "product_category": "", "cost_basis": 20.0, "margin_floor_pct": 25.0}
AI = {"use_ai": "true"}
TEXT = {"text": "It broke in a day"}

# Every request that asks a model: the method, the path as the application has it, what is sent.
ASKS = [
    ("GET", "/api/v1/crisis/analyze/stream", {"params": {"product_id": str(PRODUCT)}}),
    ("GET", "/api/v1/crisis/analyze/stream", {"params": {"product": "Serum"}}),
    ("POST", "/api/v1/launch/analyze/stream", {"data": LAUNCH}),
    ("GET", "/api/v1/launch/analyze/stream", {"params": LAUNCH}),
    ("POST", "/api/v1/trends-visual/analyze", {"json": MARKET}),
    ("POST", "/api/v1/trends-visual/analyze/stream", {"json": MARKET}),
    ("POST", "/api/v1/trends-visual/analyze/with-image", {"data": MARKET, "files": CHART}),
    ("POST", "/api/v1/trends-visual/analyze/image-only", {"data": MARKET, "files": CHART}),
    ("POST", "/api/v1/visual-pricing/analyze", {"data": PRICING, "files": SCREENSHOT}),
    ("POST", "/api/v1/visual-pricing/analyze-sync", {"data": PRICING, "files": SCREENSHOT}),
    ("POST", "/api/v1/trend-analysis/analyze", {"json": {}}),
    ("POST", "/api/v1/trend-analysis/opportunity/{product_id}", {}),
    ("POST", "/api/v1/trend-analysis/risks", {}),
    ("POST", "/api/v1/trend-analysis/insight", {}),
    ("POST", "/api/v1/support/chat", {"json": {"message": "How do I connect my store?"}}),
    ("POST", "/api/v1/market-trends/analyze", {"json": {}}),
    ("GET", "/api/v1/market-trends/trends", {}),
    ("POST", "/api/v1/market-intelligence/analyze", {"json": {"product_name": "Serum"}}),
    ("GET", "/api/v1/market-intelligence/analyze", {"params": {"product_name": "Serum"}}),
    ("POST", "/api/v1/sentiment/analyze", {"params": AI, "json": TEXT}),
    ("POST", "/api/v1/sentiment/analyze/{product_id}", {"params": AI, "json": TEXT}),
    ("POST", "/api/v1/sentiment/analyze/{product_id}/bulk", {"params": AI, "json": {"items": [TEXT, TEXT, TEXT]}}),
    ("GET", "/api/v1/competitors/{competitor_id}/ai-analysis", {}),
    ("GET", "/api/v1/alerts/crisis-detection", {}),
    ("GET", "/api/v1/products/{product_id}/price-suggestion", {"params": AI}),
    ("POST", "/api/v1/products/{product_id}/generate-description", {"json": {}}),
    ("POST", "/api/v1/autonomous/trigger", {"json": {"product_id": str(PRODUCT), **RUN}}),
    ("POST", "/api/v1/autonomous/trigger", {"json": {"product_id": "demo-product-001", **RUN}}),
    ("GET", "/api/v1/autonomous/stream/{product_id}", {}),
    ("GET", "/api/v1/autonomous/health", {}),
]

# What the source of a handler that asks a model names: a call that takes from an AI budget
# (core/rate_limit.py, and sentiment/analysis.py's own), or the autonomous health probe, which
# asks the model without one.
_ASKS_A_MODEL = re.compile(r"\b(charge_ai_\w+|grant_ai_calls|ai_pipeline_allowed|_ai_granted|_probe_ai_provider)\b")


# ---------------------------------------------------------------------------
# The application, its database and the model
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def production(real_application_modules):
    """main.py's application. Its import sets up logging (put back) and Sentry (not started): see test_error_contract.py."""
    root_logger = logging.getLogger()
    handlers, level = list(root_logger.handlers), root_logger.level
    structlog_config = structlog.get_config() if structlog.is_configured() else None
    try:
        try:
            with patch("sentry_sdk.init"):
                main = importlib.import_module("main")
        finally:
            root_logger.handlers[:] = handlers
            root_logger.setLevel(level)
        yield main.app
    finally:
        if structlog_config is None:
            structlog.reset_defaults()
        else:
            structlog.configure(**structlog_config)


@pytest_asyncio.fixture
async def engine(production, tmp_path, monkeypatch):
    """
    The database behind the application's own get_session: a SQLite file, with a pool of
    db/session.py's class and size. A request waits 2 seconds for a connection, not 30.
    """
    pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
    session_module = importlib.import_module("db.session")
    pool = session_module.engine.pool
    test_engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        poolclass=type(pool),
        pool_size=pool.size(),
        max_overflow=pool._max_overflow,
        pool_timeout=2,
    )
    test_engine.dialect.colspecs = {**test_engine.dialect.colspecs, **SQLITE_TYPES}
    async with test_engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    sessions = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(session_module, "async_session", sessions)
    yield test_engine
    await test_engine.dispose()


@pytest.fixture
def account(engine, tables):
    """account() -> a new account, with an AI budget of its own: its id, and the headers that sign it in."""
    sessions = importlib.import_module("db.session").async_session
    create_access_token = importlib.import_module("core.security").create_access_token

    async def create():
        user = tables.User(email=f"{uuid4()}@example.com", hashed_password="x", is_active=True)
        async with sessions() as db:
            db.add(user)
            await db.commit()
        return SimpleNamespace(
            id=user.id, headers={"Authorization": f"Bearer {create_access_token({'sub': str(user.id)})}"}
        )

    return create


@pytest_asyncio.fixture
async def merchant(engine, tables, account):
    """An account with PRODUCT, which the posts of the last hours are negative about, and COMPETITOR, whose price fell."""
    own = await account()
    now = datetime.now(UTC)
    offer = importlib.import_module("models.competitor_product").CompetitorProduct(
        product_id=PRODUCT,
        competitor_id=COMPETITOR,
        competitor_product_name="Acme Serum",
        competitor_product_url="https://acme.example/serum",
    )
    async with importlib.import_module("db.session").async_session() as db:
        db.add_all(
            [
                tables.Product(id=PRODUCT, user_id=own.id, name="Serum", sku="S-1", current_price=Decimal(40)),
                importlib.import_module("models.competitor").Competitor(id=COMPETITOR, user_id=own.id, name="Acme"),
            ]
        )
        await db.flush()
        db.add(offer)
        await db.flush()
        db.add(
            importlib.import_module("models.competitor_price_history").CompetitorPriceHistory(
                competitor_product_id=offer.id, new_price=Decimal(36), change_percent=Decimal(-10), observed_at=now
            )
        )
        db.add_all(
            tables.Sentiment(
                product_id=PRODUCT,
                source="reddit",
                raw_text="It broke in a day",
                compound_score=Decimal("-0.6"),
                positive_score=Decimal(0),
                negative_score=Decimal("0.6"),
                neutral_score=Decimal("0.4"),
                analyzed_at=now - timedelta(hours=hours),
            )
            for hours in range(12)  # the crisis detector needs mentions in 10 different hours
        )
        await db.commit()
    return own


class Model:
    """
    The AI providers' clients. A call notes how many connections are out of the pool, waits until
    `answers` is set, and fails: what a route makes of that is checked in other files.
    """

    def __init__(self, pool):
        self._pool = pool
        self.held: list[int] = []  # at each call, in order
        self.answers = asyncio.Event()
        self.answers.set()
        self.gemini = SimpleNamespace(
            models=SimpleNamespace(generate_content=self._ask_from_a_thread),
            aio=SimpleNamespace(models=SimpleNamespace(generate_content=self._ask, generate_content_stream=self._ask)),
        )
        self.openai = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=self._ask)))

    def note(self) -> None:
        self.held.append(self._pool.checkedout())

    def _ask_from_a_thread(self, **_request):
        self.note()
        raise RuntimeError("no model in this test")

    async def _ask(self, **_request):
        self.note()
        await self.answers.wait()
        raise RuntimeError("no model in this test")


@pytest_asyncio.fixture
async def model(engine, settings, monkeypatch):
    stand_in = Model(engine.pool)
    ai_generator = importlib.import_module("services.ai_generator").ai_generator
    monkeypatch.setattr(ai_generator, "gemini_client", stand_in.gemini)
    monkeypatch.setattr(ai_generator, "_using_new_api", True)
    monkeypatch.setattr(ai_generator, "openai_client", stand_in.openai)

    # The market intelligence route searches the web first.
    youcom = importlib.import_module("services.youcom_client")

    async def search(_client, query, **_options):
        stand_in.note()
        found = youcom.WebResult(url="https://acme.example/serum", title="Acme Serum", description="36 dollars")
        return youcom.SearchResponse(query=query, web_results=[found])

    monkeypatch.setattr(youcom.YouComClient, "search", search)
    monkeypatch.setattr(settings, "YOUCOM_API_KEY", "test-youcom-key")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-gemini-key")

    # The autonomous health route keeps its last answer for a minute.
    monkeypatch.setattr(importlib.import_module("api.v1.routes.autonomous_pipeline"), "_health_probe", None)
    return stand_in


@pytest_asyncio.fixture
async def api(production, engine, network):
    """A client of the application, with an empty rate limit."""
    limiter = importlib.import_module("core.rate_limit").limiter
    limiter.reset()
    transport = httpx.ASGITransport(app=production, raise_app_exceptions=False)
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url=BACKEND_URL) as client:
        yield client
    limiter.reset()


# ---------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("method", "path", "sent"), ASKS, ids=[f"{method} {path[8:]}" for method, path, _ in ASKS])
async def test_no_connection_is_held_while_a_model_is_asked(method, path, sent, api, engine, merchant, model):
    url = path.format(product_id=PRODUCT, competitor_id=COMPETITOR)

    response = await api.request(method, url, headers=merchant.headers, **sent)

    assert model.held, f"the model was not asked: {response.status_code} {response.text}"
    assert set(model.held) == {0}
    assert engine.pool.checkedout() == 0


def test_every_route_that_asks_a_model_is_in_the_list(production):
    """A new one: add it to ASKS. It ends its transaction before it asks (core.deps.get_user_and_release_connection)."""
    found = {
        (method, route.path)
        for route in production.routes
        if isinstance(route, APIRoute) and _ASKS_A_MODEL.search(inspect.getsource(route.endpoint))
        for method in route.methods
    }

    assert found == {(method, path) for method, path, _ in ASKS}


def test_the_websocket_that_asks_a_model_takes_no_session(production):
    """Its sign-in reads no database either (api/v1/routes/websockets.py): it has no connection to give back."""
    get_session = importlib.import_module("db.session").get_session
    asking = [
        route
        for route in production.routes
        if isinstance(route, APIWebSocketRoute) and _ASKS_A_MODEL.search(inspect.getsource(route.endpoint))
    ]

    def dependencies(dependant):
        for dependency in dependant.dependencies:
            yield dependency.call
            yield from dependencies(dependency)

    assert [route.path for route in asking] == ["/api/v1/visual-pricing/ws/analyze"]
    assert get_session not in dependencies(asking[0].dependant)


async def test_open_runs_leave_the_connections_to_other_requests(api, engine, account, model):
    connections = engine.pool.size() + engine.pool._max_overflow
    *runners, someone_else = [await account() for _ in range(connections + 1)]
    model.answers.clear()  # the model works on every run until the end of the test
    runs = [
        asyncio.create_task(api.get("/api/v1/autonomous/stream/demo-product-001", headers=runner.headers))
        for runner in runners
    ]
    try:
        async with asyncio.timeout(120):
            while len(model.held) < connections:
                await asyncio.sleep(0.02)

        response = await api.get("/api/v1/auth/me", headers=someone_else.headers)
    finally:
        model.answers.set()
        await asyncio.gather(*runs)

    assert response.status_code == 200, response.text
    assert response.json()["id"] == str(someone_else.id)


@pytest.mark.parametrize(("fails_on", "status", "saved"), [(None, 200, 3), ("third", 500, 0)], ids=["all", "none"])
async def test_a_bulk_request_saves_all_of_its_texts_or_none(
    fails_on, status, saved, api, engine, merchant, model, tables, monkeypatch
):
    route = importlib.import_module("api.v1.routes.sentiment.analysis")
    analyze = route.get_sentiment_result

    async def analysis(text, use_ai=False):
        if text == fails_on:
            raise RuntimeError("the analysis failed")
        return await analyze(text, use_ai)

    monkeypatch.setattr(route, "get_sentiment_result", analysis)
    texts = ["first", "second", "third"]

    response = await api.post(
        f"/api/v1/sentiment/analyze/{PRODUCT}/bulk",
        headers=merchant.headers,
        params=AI,
        json={"items": [{"text": text} for text in texts]},
    )

    assert response.status_code == status, response.text
    async with importlib.import_module("db.session").async_session() as db:
        rows = await db.execute(select(tables.Sentiment).where(tables.Sentiment.raw_text.in_(texts)))
        stored = {str(row.id): row.raw_text for row in rows.scalars()}
    assert len(stored) == saved
    if saved:
        assert stored == {row["sentiment_id"]: row["text"] for row in response.json()["results"]}
