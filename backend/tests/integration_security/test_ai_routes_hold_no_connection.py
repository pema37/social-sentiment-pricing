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
  * A text that is scored without a model holds none while it waits for its turn (BUG-677).
  * A bulk sentiment request still saves all of its texts or none.
  * On the same routes a model that does not answer in time is no error of ours: the merchant is told
    that there is no AI answer, by a 503 or in the words of the page (BUG-1110, 2026-12-29).

BUG-710 (2026-12-29), checked on the same routes: a route that counts each model call takes one unit
of the user's budget for one billed call. OpenAI's, after an answer of Gemini's that was billed and is
of no use, is a second unit, and it is not made when the user has none left.

BUG-709 (2026-12-31), checked on the same routes: what the answers cost counts for the day's total and
for the user's part of it, and once the total is spent the routes answer without asking a model. The owner
hears of that day once: nothing that these requests log or raise would go to Sentry.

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
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from fastapi.routing import APIRoute, APIWebSocketRoute
from sqlalchemy import select
from starlette.exceptions import HTTPException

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

# What each of them answers when no model answers in time: 503, or 200 with this in it.
WITHOUT_AN_ANSWER = {
    "/api/v1/crisis/analyze/stream": "Sentiment change",  # its verdict comes from numbers
    "/api/v1/launch/analyze/stream": "the AI did not answer",
    "/api/v1/trends-visual/analyze": 503,
    "/api/v1/trends-visual/analyze/stream": "Failed to analyze market trends.",
    "/api/v1/trends-visual/analyze/with-image": "Failed to analyze market trends.",
    "/api/v1/trends-visual/analyze/image-only": 503,
    "/api/v1/visual-pricing/analyze": "No price could be read from the screenshot",
    "/api/v1/visual-pricing/analyze-sync": "No price could be read from the screenshot",
    "/api/v1/trend-analysis/analyze": "Unable to generate AI analysis at this time",
    "/api/v1/trend-analysis/opportunity/{product_id}": 503,
    "/api/v1/trend-analysis/risks": 503,
    "/api/v1/trend-analysis/insight": "AI service temporarily unavailable",
    "/api/v1/support/chat": "I'm having trouble right now",
    "/api/v1/market-trends/analyze": "unavailable right now",
    "/api/v1/market-trends/trends": "unavailable right now",
    "/api/v1/market-intelligence/analyze": "the AI request failed",
    "/api/v1/sentiment/analyze": '"ai_powered":false',
    "/api/v1/sentiment/analyze/{product_id}": '"ai_powered":false',
    "/api/v1/sentiment/analyze/{product_id}/bulk": '"ai_powered":false',
    "/api/v1/competitors/{competitor_id}/ai-analysis": '"ai_powered":false',
    "/api/v1/alerts/crisis-detection": '"ai_powered":false',
    "/api/v1/products/{product_id}/price-suggestion": '"ai_powered":false',
    "/api/v1/products/{product_id}/generate-description": 503,
    "/api/v1/autonomous/trigger": 503,
    "/api/v1/autonomous/stream/{product_id}": "The pipeline failed before completing",
    "/api/v1/autonomous/health": '"status":"degraded"',
}

# What each answers on a day whose total for AI is spent (BUG-709). The price suggestion says whether a
# model wrote its reasoning only when one was asked.
ON_A_SPENT_DAY = {**WITHOUT_AN_ANSWER, "/api/v1/products/{product_id}/price-suggestion": '"reasoning":'}

# What the source of a handler that asks a model names: a call that takes from an AI budget
# (core/rate_limit.py, and sentiment/analysis.py's own), or the autonomous health probe, which
# asks the model without one.
_ASKS_A_MODEL = re.compile(r"\b(charge_ai_\w+|grant_ai_calls|ai_pipeline_allowed|_ai_granted|_probe_ai_provider)\b")


# ---------------------------------------------------------------------------
# The application, its database and the model
# ---------------------------------------------------------------------------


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
            for hours in range(36)  # the crisis detector needs mentions in 10 hours, the scan 10 in each of two days
        )
        await db.commit()
    return own


class Model:
    """
    The AI providers' clients. A call notes how many connections are out of the pool, waits until
    `answers` is set, and fails with `error`.
    """

    def __init__(self, pool):
        self._pool = pool
        self.held: list[int] = []  # at each call, in order
        self.asked = 0  # these calls without the web searches
        self.answers = asyncio.Event()
        self.answers.set()
        self.error = RuntimeError("no model in this test")
        self.gemini = SimpleNamespace(
            aio=SimpleNamespace(models=SimpleNamespace(generate_content=self._ask, generate_content_stream=self._ask))
        )
        self.openai = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=self._ask)),
            with_options=lambda **_options: self.openai,
        )

    def note(self) -> None:
        self.held.append(self._pool.checkedout())

    async def _ask(self, **_request):
        self.asked += 1
        self.note()
        await self.answers.wait()
        raise self.error


@pytest.fixture
def nobody_paused(engine, monkeypatch):
    """What a test before this one may have left: the sentiment routes share one analyzer, which leaves a
    provider paused, and the autonomous health route keeps its last answer for a minute."""
    analyzer = importlib.import_module("services.hybrid_sentiment_analyzer").hybrid_sentiment_analyzer
    monkeypatch.setattr(analyzer, "pauses", {})
    monkeypatch.setattr(analyzer, "_late", {})
    monkeypatch.setattr(importlib.import_module("api.v1.routes.autonomous_pipeline"), "_health_probe", None)


@pytest.fixture
def web_search(engine, settings, monkeypatch):
    """The market intelligence route searches the web first, and finds a page. Each search calls the functions in
    this list."""
    youcom = importlib.import_module("services.youcom_client")
    on_search = []

    async def search(_client, query, **_options):
        for call in on_search:
            call()
        found = youcom.WebResult(url="https://acme.example/serum", title="Acme Serum", description="36 dollars")
        return youcom.SearchResponse(query=query, web_results=[found])

    monkeypatch.setattr(youcom.YouComClient, "search", search)
    monkeypatch.setattr(settings, "YOUCOM_API_KEY", "test-youcom-key")
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "test-gemini-key")
    return on_search


@pytest_asyncio.fixture
async def model(engine, web_search, nobody_paused, monkeypatch):
    stand_in = Model(engine.pool)
    ai_generator = importlib.import_module("services.ai_generator").ai_generator
    monkeypatch.setattr(ai_generator, "gemini_client", stand_in.gemini)
    monkeypatch.setattr(ai_generator, "_using_new_api", True)
    monkeypatch.setattr(ai_generator, "openai_client", stand_in.openai)

    web_search.append(stand_in.note)
    return stand_in


@pytest.fixture
def reported(real_application_modules, monkeypatch):
    """reported(): the error lines and the HTTPExceptions with a 5xx so far that core/sentry.py lets through."""
    before_send = importlib.import_module("core.sentry")._before_send
    lines, raised = [], []

    class Lines(logging.Handler):
        def emit(self, record):
            """At once, as the SDK does: while the exception that the line is about is at hand."""
            hint = {"log_record": record, "exc_info": record.exc_info}
            if before_send({"logger": record.name}, hint) is not None:
                lines.append(record.getMessage())

    def note(error, *args, **kwargs):
        real_init(error, *args, **kwargs)
        raised.append(error)

    real_init = HTTPException.__init__
    monkeypatch.setattr(HTTPException, "__init__", note)
    handler = Lines(logging.ERROR)
    logging.getLogger().addHandler(handler)

    def let_through(error):
        return error.status_code >= 500 and before_send({}, {"exc_info": (type(error), error, None)}) is not None

    yield lambda: lines + [error.detail for error in raised if let_through(error)]
    logging.getLogger().removeHandler(handler)


# ---------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------


asks = pytest.mark.parametrize(
    ("method", "path", "sent"), ASKS, ids=[f"{method} {path[8:]}" for method, path, _ in ASKS]
)


@asks
async def test_no_connection_is_held_while_a_model_is_asked(method, path, sent, api, engine, merchant, model):
    url = path.format(product_id=PRODUCT, competitor_id=COMPETITOR)

    response = await api.request(method, url, headers=merchant.headers, **sent)

    assert model.held, f"the model was not asked: {response.status_code} {response.text}"
    assert set(model.held) == {0}
    assert engine.pool.checkedout() == 0


@asks
async def test_a_model_that_does_not_answer_in_time_is_no_error_of_ours(method, path, sent, api, merchant, model):
    model.error = TimeoutError()
    url = path.format(product_id=PRODUCT, competitor_id=COMPETITOR)

    response = await api.request(method, url, headers=merchant.headers, **sent)

    assert model.held, "the model was not asked"
    expected = WITHOUT_AN_ANSWER[path]
    if expected == 503:
        detail = "AI service is temporarily unavailable. Please try again later."
        assert (response.status_code, response.json()["detail"]) == (503, detail)
    else:
        assert response.status_code == 200, response.text
        assert expected in response.text


@asks
async def test_on_a_spent_day_no_model_is_asked(method, path, sent, api, merchant, model, reported):
    """The answers are those of a day on which no provider can be reached. The owner has been told of it once."""
    spend = importlib.import_module("core.ai_spend")
    spend.count_ai_spend(spend.DOLLARS_PER_DAY * 1_000_000)
    [told] = reported()
    assert told.startswith("The day's total for AI is spent")
    url = path.format(product_id=PRODUCT, competitor_id=COMPETITOR)

    response = await api.request(method, url, headers=merchant.headers, **sent)

    assert model.asked == 0
    expected = ON_A_SPENT_DAY[path]
    assert response.status_code == (503 if expected == 503 else 200), response.text
    assert expected == 503 or expected in response.text
    assert reported() == [told]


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


@pytest.mark.parametrize("path", ["", f"/{PRODUCT}"], ids=["not saved", "saved"])
async def test_no_connection_is_held_while_a_text_waits_for_its_turn(path, api, engine, merchant):
    """Fifteen texts that wait for those of ten bulk requests would keep all there are."""
    place = importlib.import_module("api.v1.routes.sentiment.analysis")._ONE_TEXT
    place.acquire_on_behalf_of_nowait("somebody else's text")
    waits = asyncio.create_task(api.post(f"/api/v1/sentiment/analyze{path}", headers=merchant.headers, json=TEXT))
    try:
        async with asyncio.timeout(60):
            while not place.statistics().tasks_waiting:
                await asyncio.sleep(0.01)
        held = engine.pool.checkedout()
    finally:
        place.release_on_behalf_of("somebody else's text")
    response = await waits

    assert response.status_code == 200, response.text
    assert held == 0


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


# ---------------------------------------------------------------------------
# One unit of the AI budget is one billed call (BUG-710)
# ---------------------------------------------------------------------------

# The routes that count each model call (AI_CALL_RATE_LIMIT). The others count a run of several agents
# as one unit of a budget of its own, and only Gemini works on those.
COUNTED_BY_THE_CALL = (
    "/api/v1/trend-analysis/",
    "/api/v1/support/",
    "/api/v1/market-trends/",
    "/api/v1/sentiment/",
    "/api/v1/competitors/",
    "/api/v1/alerts/",
    "/api/v1/products/",
    "/api/v1/trends-visual/analyze/image-only",
)
ONE_BY_ONE = [ask for ask in ASKS if ask[1].startswith(COUNTED_BY_THE_CALL)]
MODEL_CALLS = 30  # a minute


class NoText:
    """An answer of Gemini's that is billed and of no use, whole or as a stream of one chunk: it reached its
    limit while the model was still thinking."""

    text = None
    candidates = (SimpleNamespace(finish_reason="MAX_TOKENS"),)
    usage_metadata = SimpleNamespace(prompt_token_count=1000, thoughts_token_count=100)
    COST = 1000 * 1.5 + 100 * 7.5  # in millionths of a dollar

    async def __aiter__(self):
        yield self


class Providers:
    """The clients of Gemini and OpenAI; `asked` names them in the order they were asked. OpenAI gives no
    answer, and neither does Gemini, unless it `answers` with NoText."""

    def __init__(self):
        self.asked: list[str] = []
        self.answers = False
        models = SimpleNamespace(generate_content=self._gemini, generate_content_stream=self._gemini)
        self.gemini = SimpleNamespace(aio=SimpleNamespace(models=models))
        self.openai = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=self._openai)),
            with_options=lambda **_options: self.openai,
        )

    async def _gemini(self, **_request):
        self.asked.append("gemini")
        if self.answers:
            return NoText()
        raise ConnectionError("no model in this test")

    async def _openai(self, **_request):
        self.asked.append("openai")
        raise ConnectionError("no model in this test")


@pytest.fixture
def providers(engine, nobody_paused, monkeypatch):
    stand_in = Providers()
    ai_generator = importlib.import_module("services.ai_generator").ai_generator
    monkeypatch.setattr(ai_generator, "gemini_client", stand_in.gemini)
    monkeypatch.setattr(ai_generator, "_using_new_api", True)
    monkeypatch.setattr(ai_generator, "openai_client", stand_in.openai)
    return stand_in


@pytest.mark.parametrize(
    ("method", "path", "sent"), ONE_BY_ONE, ids=[f"{method} {path[8:]}" for method, path, _ in ONE_BY_ONE]
)
async def test_one_unit_pays_for_one_billed_call(method, path, sent, api, merchant, providers):
    budget = importlib.import_module("core.rate_limit")
    url = path.format(product_id=PRODUCT, competitor_id=COMPETITOR)

    async def ask(units_left=MODEL_CALLS):
        """Who was asked, what it cost, and the route's status, for a user with so many units left."""
        budget.limiter.reset()
        budget.grant_ai_calls(merchant.id, MODEL_CALLS - units_left)
        providers.asked.clear()
        response = await api.request(method, url, headers=merchant.headers, **sent)
        cost = units_left - budget.grant_ai_calls(merchant.id, MODEL_CALLS)
        return list(providers.asked), cost, response.status_code

    # Gemini gives no answer: it bills none, and OpenAI's call is the unit's.
    asked, cost, _status = await ask()
    assert cost == asked.count("gemini") >= 1

    # Gemini's answer is billed: OpenAI's call is another unit.
    providers.answers = True
    asked, cost, status = await ask()
    assert cost == len(asked) >= 1

    # The last unit: Gemini's answer took it, and the route gives its answer without a model.
    assert await ask(units_left=1) == (["gemini"], 1, status)


@asks
async def test_what_the_answers_cost_counts_for_the_user(method, path, sent, api, merchant, providers, web_search):
    """All of it: of one answer or of several, whole or streamed. Nobody is charged for the health probe."""
    spend = importlib.import_module("core.ai_spend")
    providers.answers = True
    url = path.format(product_id=PRODUCT, competitor_id=COMPETITOR)

    await api.request(method, url, headers=merchant.headers, **sent)

    total = spend._spent("all")
    assert total == providers.asked.count("gemini") * NoText.COST > 0
    assert spend._spent(str(merchant.id)) == (0 if path.endswith("/health") else total)
