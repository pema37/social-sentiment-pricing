"""
The routes that make paid AI calls count against the signed-in user's AI budgets (2026-12-15).

Before, GET /api/v1/crisis/analyze/stream needed no sign-in at all, most AI routes had no
limit, and the limits that existed were counted per client address and per URL path. One
bulk sentiment request made one model call per text for any number of texts, one crisis scan
one call per product in crisis, and an uploaded image of any size was sent on.

Checked here, through the real route modules on the real core.rate_limit (its in-memory
storage), with the services that would ask a model replaced by stand-ins that count:

  * every route that asks a model counts one unit of the right budget per request, after its
    own validation, and answers 429 with Retry-After once the budget is spent, without asking
    the model (the two budgets and their numbers: test_ai_budgets.py);
  * a request the route refuses for its own reasons (422, 400, 404, 503) costs nothing;
  * the routes with an answer that needs no model (sentiment, price suggestion, competitor
    analysis, crisis scan) give that answer instead of 429;
  * the crisis stream needs a signed-in user, and the texts and images that go to a model are
    bounded;
  * an AI provider's own rate limit no longer answers 500 on the sentiment routes, and
    GET /support/health no longer answers 500.

Nothing is sent over the network.
"""

import base64
import importlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from slowapi.errors import RateLimitExceeded
from sqlalchemy.exc import SQLAlchemyError

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

# The first test pays for importing every route module and what they import.
pytestmark = pytest.mark.timeout(300)

BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL
FRONTEND = "https://app.actualprice.test"  # conftest.FRONTEND_URL

RATE_LIMITED = "Too many requests. Please try again later."
PIPELINE_RUNS = 5  # AI_PIPELINE_RATE_LIMIT, a minute
MODEL_CALLS = 30  # AI_CALL_RATE_LIMIT, a minute

PNG = b"\x89PNG\r\n\x1a\n"
JPEG = b"\xff\xd8\xff\xe0"
WEBP = b"RIFF\x04\x00\x00\x00WEBP"
GIF = b"GIF89a"
NOT_AN_IMAGE = "File must be an image (PNG, JPEG, or WebP)"
IMAGE_TOO_LARGE = "Image too large. Maximum size is 10MB."

# What a failing service raises: nothing of it may reach a client.
SECRET = 'provider said: "quota exceeded" for key sk-live-0000 on prompt <merchant data>'
LEAKS = ("sk-live", "quota exceeded", "merchant data")

MARKET_DATA = {"product": "Serum", "category": "Skin care"}


# ---------------------------------------------------------------------------
# The application
# ---------------------------------------------------------------------------

_ROUTE_MODULES = {
    "crisis": "crisis_detection",
    "launch": "launch_detection",
    "trend_analysis": "trend_analysis",
    "support": "support",
    "market_trends": "market_trends",
    "trends_visual": "market_trends_visual.router",
    "market_intelligence": "market_intelligence",
    "visual_pricing": "visual_pricing",
    "products": "products",
    "sentiment": "sentiment.analysis",
    "competitors": "competitors.analysis",
    "alerts": "alerts.crisis_detection",
}

# Where the application mounts a router that has no prefix of its own.
_PREFIX = {"sentiment": "/api/v1/sentiment", "competitors": "/api/v1/competitors", "alerts": "/api/v1/alerts"}


@pytest.fixture(scope="module")
def routes(real_application_modules):
    """The route modules, imported the way main.py imports them."""
    return SimpleNamespace(
        **{key: importlib.import_module(f"api.v1.routes.{name}") for key, name in _ROUTE_MODULES.items()}
    )


@pytest.fixture
def rate_limit(real_application_modules):
    """core.rate_limit on its in-memory storage, with every counter cleared before and after."""
    module = importlib.import_module("core.rate_limit")
    module.limiter.reset()
    yield module
    module.limiter.reset()


@pytest_asyncio.fixture
async def merchant(db, tables):
    user = tables.User(email="merchant@example.com", hashed_password="x", is_active=True)
    db.add(user)
    await db.commit()
    return SimpleNamespace(id=user.id, email=user.email, is_active=True)


@pytest_asyncio.fixture
async def app_for(session_factory, merchant, rate_limit, routes):
    """
    app_for("crisis", signed_in=True, overrides=None) -> a client of an app with that route
    module's router mounted where the application mounts it, answered by the production
    exception handlers (registered as main.py registers them), the database a SQLite session,
    and the merchant signed in (or nobody: the real core.deps.get_current_user then runs).
    """
    handlers = importlib.import_module("core.exception_handlers")
    get_session = importlib.import_module("db.session").get_session
    get_current_user = importlib.import_module("core.deps").get_current_user
    clients = []

    def build(key, signed_in=True, overrides=None):
        app = FastAPI()
        app.state.limiter = rate_limit.limiter
        app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
        app.add_exception_handler(HTTPException, handlers.http_exception_handler)
        app.add_exception_handler(SQLAlchemyError, handlers.database_exception_handler)
        app.add_exception_handler(Exception, handlers.unhandled_exception_handler)
        app.include_router(getattr(routes, key).router, prefix=_PREFIX.get(key, "/api/v1"))

        async def _get_session():
            async with session_factory() as request_session:
                yield request_session

        app.dependency_overrides[get_session] = _get_session
        if signed_in:
            app.dependency_overrides[get_current_user] = lambda: merchant
        app.dependency_overrides.update(overrides or {})
        client = _REAL_ASYNC_CLIENT(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=BACKEND
        )
        clients.append(client)
        return client

    yield build

    for client in clients:
        await client.aclose()


# ---------------------------------------------------------------------------
# Budgets, as a test sees them
# ---------------------------------------------------------------------------


def pipeline_runs_left(rate_limit, user_id) -> int:
    """How many multi-agent runs the user had left. Spends them: the budget is empty afterwards."""
    left = 0
    while rate_limit.ai_pipeline_allowed(user_id):
        left += 1
    return left


def model_calls_left(rate_limit, user_id) -> int:
    """How many single model calls the user had left. Spends them: the budget is empty afterwards."""
    return rate_limit.grant_ai_calls(user_id, 10_000)


def assert_refused(response):
    assert response.status_code == 429, response.text
    body = response.json()
    assert body["detail"] == RATE_LIMITED
    assert body["error"] == RATE_LIMITED
    assert 1 <= int(response.headers["Retry-After"]) <= 60


def assert_nothing_spent(rate_limit, user_id):
    assert pipeline_runs_left(rate_limit, user_id) == PIPELINE_RUNS
    assert model_calls_left(rate_limit, user_id) == MODEL_CALLS


def events(response) -> list[dict]:
    return [json.loads(line[len("data: ") :]) for line in response.text.splitlines() if line.startswith("data: ")]


# ---------------------------------------------------------------------------
# Stand-ins for what would ask a model
# ---------------------------------------------------------------------------


def agent_message(agent="monitor", content="Scanning"):
    """What the detectors and analyzers yield, as the routes read it."""
    return SimpleNamespace(
        agent=SimpleNamespace(value=agent),
        thought_type=SimpleNamespace(value="observation"),
        content=content,
        is_final=False,
        metadata=None,
        to_dict=lambda: {"agent": agent, "content": content},
    )


class Stream:
    """An async-generator method that records its calls, yields `messages`, then raises `error`."""

    def __init__(self, *messages, error=None):
        self.calls: list[dict] = []
        self._messages = messages or (agent_message(),)
        self._error = error

    def __call__(self, *args, **kwargs):
        self.calls.append(kwargs)
        return self._run()

    async def _run(self):
        for message in self._messages:
            yield message
        if self._error is not None:
            raise self._error

    def asked(self) -> int:
        return len(self.calls)


def _fail(*args, **kwargs):
    raise RuntimeError(SECRET)


class Asked:
    """An AsyncMock, or several: how often the model would have been asked."""

    def __init__(self, *mocks):
        self._mocks = mocks

    def asked(self) -> int:
        return sum(mock.await_count for mock in self._mocks)


def _trend_analyzer(routes, monkeypatch):
    """
    AITrendAnalyzer replaced: each of its four analyses counts the call where the real one does,
    through the before_model_call it is handed (2026-12-21: the routes no longer count it up
    front), right before it asks the model, which fails. With the budget spent that callback
    raises the 429, and the model is not asked.
    """
    model = AsyncMock(side_effect=_fail)

    class Analyzer:
        def __init__(self, db):
            pass

        async def _analysis(self, *, before_model_call, **kwargs):
            before_model_call()
            return await model(**kwargs)

        analyze = get_product_opportunity = detect_risks = generate_insight = _analysis

    monkeypatch.setattr(routes.trend_analysis, "AITrendAnalyzer", Analyzer)
    return Asked(model)


class Pipeline:
    """MarketIntelligencePipeline replaced: one event, or `error`; counts its runs and closes."""

    runs = 0
    closed = 0
    error: Exception | None = None

    def run(self, request):
        type(self).runs += 1
        return self._run()

    async def _run(self):
        yield SimpleNamespace(to_dict=lambda: {"agent": "scout", "content": "Searching"})
        if self.error is not None:
            raise self.error

    async def close(self):
        type(self).closed += 1

    @classmethod
    def asked(cls) -> int:
        return cls.runs


@pytest.fixture
def pipeline(routes, monkeypatch, settings):
    """The market intelligence route with You.com configured and its pipeline replaced."""
    monkeypatch.setattr(settings, "YOUCOM_API_KEY", "test-youcom-key")
    Pipeline.runs = Pipeline.closed = 0
    Pipeline.error = None
    monkeypatch.setattr(routes.market_intelligence, "MarketIntelligencePipeline", Pipeline)
    return Pipeline


def stream_on(target, name, monkeypatch, **kwargs) -> Stream:
    stream = Stream(**kwargs)
    monkeypatch.setattr(target, name, stream)
    return stream


def mock_on(target, name, monkeypatch, **kwargs) -> Asked:
    mock = AsyncMock(**kwargs)
    monkeypatch.setattr(target, name, mock)
    return Asked(mock)


# ---------------------------------------------------------------------------
# Every route that asks a model, and answers 429 when the budget is spent
# ---------------------------------------------------------------------------

SCREENSHOT = {"screenshot": ("shot.png", PNG, "image/png")}
CHART = {"image": ("chart.png", PNG, "image/png")}
VISUAL_PRICING_FORM = {"product_name": "Serum", "product_price": "40"}
# A simulated run: any other one asks Reddit for posts first (BUG-545).
LAUNCH_FORM = {"competitor": "Acme", "your_product": "Serum", "simulate_launch": "true"}


class Case:
    def __init__(self, name, route, budget, status, stub, send):
        self.name = name
        self.route = route  # the key of the route module
        self.budget = budget  # "pipeline" or "call"
        self.status = status  # the answer within the budget
        self.stub = stub  # (routes, monkeypatch) -> an object with asked()
        self.send = send  # (client) -> the request


CASES = [
    Case(
        "crisis stream",
        "crisis",
        "pipeline",
        200,
        lambda r, mp: stream_on(r.crisis.crisis_detector, "analyze", mp),
        lambda c: c.get("/api/v1/crisis/analyze/stream", params={"product": "Serum"}),
    ),
    Case(
        "launch stream (POST)",
        "launch",
        "pipeline",
        200,
        lambda r, mp: stream_on(r.launch.launch_detector, "analyze", mp),
        lambda c: c.post("/api/v1/launch/analyze/stream", data=LAUNCH_FORM),
    ),
    Case(
        "launch stream (GET)",
        "launch",
        "pipeline",
        200,
        lambda r, mp: stream_on(r.launch.launch_detector, "analyze", mp),
        lambda c: c.get("/api/v1/launch/analyze/stream", params=LAUNCH_FORM),
    ),
    Case(
        "trends visual analysis",
        "trends_visual",
        "pipeline",
        200,
        lambda r, mp: stream_on(r.trends_visual.market_trends_analyzer, "analyze_stream", mp),
        lambda c: c.post("/api/v1/trends-visual/analyze", json=MARKET_DATA),
    ),
    Case(
        "trends visual stream",
        "trends_visual",
        "pipeline",
        200,
        lambda r, mp: stream_on(r.trends_visual.market_trends_analyzer, "analyze_stream", mp),
        lambda c: c.post("/api/v1/trends-visual/analyze/stream", json=MARKET_DATA),
    ),
    Case(
        "trends visual stream with a chart",
        "trends_visual",
        "pipeline",
        200,
        lambda r, mp: stream_on(r.trends_visual.market_trends_analyzer, "analyze_stream", mp),
        lambda c: c.post("/api/v1/trends-visual/analyze/with-image", data=MARKET_DATA, files=CHART),
    ),
    Case(
        "trends visual chart alone",
        "trends_visual",
        "call",
        200,
        lambda r, mp: mock_on(r.trends_visual.market_trends_analyzer, "analyze_image", mp, return_value="Rising"),
        lambda c: c.post("/api/v1/trends-visual/analyze/image-only", data=MARKET_DATA, files=CHART),
    ),
    Case(
        "visual pricing stream",
        "visual_pricing",
        "pipeline",
        200,
        lambda r, mp: stream_on(r.visual_pricing.visual_analyzer, "analyze", mp),
        lambda c: c.post("/api/v1/visual-pricing/analyze", data=VISUAL_PRICING_FORM, files=SCREENSHOT),
    ),
    Case(
        "visual pricing answer",
        "visual_pricing",
        "pipeline",
        200,
        lambda r, mp: stream_on(r.visual_pricing.visual_analyzer, "analyze", mp),
        lambda c: c.post("/api/v1/visual-pricing/analyze-sync", data=VISUAL_PRICING_FORM, files=SCREENSHOT),
    ),
    Case(
        "trend analysis",
        "trend_analysis",
        "call",
        500,
        _trend_analyzer,
        lambda c: c.post("/api/v1/trend-analysis/analyze", json={}),
    ),
    Case(
        "trend analysis: opportunity",
        "trend_analysis",
        "call",
        500,
        _trend_analyzer,
        lambda c: c.post("/api/v1/trend-analysis/opportunity/p-1"),
    ),
    Case(
        "trend analysis: risks",
        "trend_analysis",
        "call",
        500,
        _trend_analyzer,
        lambda c: c.post("/api/v1/trend-analysis/risks"),
    ),
    Case(
        "trend analysis: insight",
        "trend_analysis",
        "call",
        500,
        _trend_analyzer,
        lambda c: c.post("/api/v1/trend-analysis/insight"),
    ),
    Case(
        "support chat",
        "support",
        "call",
        200,
        lambda r, mp: mock_on(r.support.ai_support_service, "chat", mp, return_value={"message": "Open Integrations."}),
        lambda c: c.post("/api/v1/support/chat", json={"message": "How do I connect my store?"}),
    ),
    Case(
        "market trends analysis",
        "market_trends",
        "call",
        500,
        lambda r, mp: mock_on(r.market_trends.market_trends_service, "get_trends", mp, side_effect=_fail),
        lambda c: c.post("/api/v1/market-trends/analyze", json={}),
    ),
    Case(
        "market trends list",
        "market_trends",
        "call",
        500,
        lambda r, mp: mock_on(r.market_trends.market_trends_service, "get_trends", mp, side_effect=_fail),
        lambda c: c.get("/api/v1/market-trends/trends"),
    ),
]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
async def test_a_request_is_one_unit_of_the_budget_and_a_spent_budget_refuses_it(
    case, routes, app_for, rate_limit, merchant, monkeypatch
):
    service = case.stub(routes, monkeypatch)
    client = app_for(case.route)

    # Within the budget: the model is asked, and exactly one unit of the right budget is gone.
    response = await case.send(client)

    assert response.status_code == case.status, response.text
    assert service.asked() == 1
    runs_left = pipeline_runs_left(rate_limit, merchant.id)
    calls_left = model_calls_left(rate_limit, merchant.id)
    if case.budget == "pipeline":
        assert (runs_left, calls_left) == (PIPELINE_RUNS - 1, MODEL_CALLS)
    else:
        assert (runs_left, calls_left) == (PIPELINE_RUNS, MODEL_CALLS - 1)

    # Both budgets are spent now: refused, and the model is not asked.
    response = await case.send(client)

    assert_refused(response)
    assert service.asked() == 1


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.name)
async def test_another_users_spent_budget_refuses_nobody_else(case, routes, app_for, rate_limit, monkeypatch):
    service = case.stub(routes, monkeypatch)
    client = app_for(case.route)
    someone_else = uuid4()
    pipeline_runs_left(rate_limit, someone_else)
    model_calls_left(rate_limit, someone_else)

    response = await case.send(client)

    assert response.status_code == case.status, response.text
    assert service.asked() == 1


@pytest.mark.parametrize(
    ("method", "request_kwargs"),
    [
        ("POST", {"json": {"product_name": "Serum", "current_price": 40}}),
        ("GET", {"params": {"product_name": "Serum", "current_price": 40}}),
    ],
    ids=["post", "get"],
)
async def test_a_market_intelligence_run_is_one_unit_and_a_spent_budget_refuses_it(
    app_for, rate_limit, merchant, pipeline, method, request_kwargs
):
    client = app_for("market_intelligence")

    response = await client.request(method, "/api/v1/market-intelligence/analyze", **request_kwargs)

    assert response.status_code == 200, response.text
    assert events(response) == [{"agent": "scout", "content": "Searching"}, {"done": True}]
    assert (pipeline.asked(), pipeline.closed) == (1, 1)
    assert pipeline_runs_left(rate_limit, merchant.id) == PIPELINE_RUNS - 1

    response = await client.request(method, "/api/v1/market-intelligence/analyze", **request_kwargs)

    assert_refused(response)
    assert pipeline.asked() == 1


# ---------------------------------------------------------------------------
# The crisis stream
# ---------------------------------------------------------------------------

CRISIS = "/api/v1/crisis/analyze/stream"


async def test_the_crisis_stream_needs_a_signed_in_user(routes, app_for, rate_limit, monkeypatch):
    """It ran three Gemini streams for anyone who knew the URL."""
    detector = stream_on(routes.crisis.crisis_detector, "analyze", monkeypatch)
    client = app_for("crisis", signed_in=False)

    response = await client.get(CRISIS, params={"product": "Serum"})

    assert response.status_code == 401, response.text
    assert detector.asked() == 0


async def test_the_crisis_stream_sends_the_agents_messages_then_done(routes, app_for, monkeypatch):
    stream_on(routes.crisis.crisis_detector, "analyze", monkeypatch)
    client = app_for("crisis")

    response = await client.get(CRISIS, params={"product": "Serum", "simulate_crisis": "true"})

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert events(response) == [
        {"agent": "monitor", "thought_type": "observation", "content": "Scanning", "is_final": False, "metadata": None},
        {"done": True},
    ]


@pytest.mark.parametrize(
    "params",
    [
        {"product": ""},
        {"product": "x" * 256},
        {"product": "Serum", "baseline": "nan"},
        {"product": "Serum", "baseline": "inf"},
        {"product": "Serum", "baseline": "1.5"},
        {"product": "Serum", "baseline": "-1.01"},
        {},
    ],
    ids=["empty-name", "name-too-long", "nan", "inf", "baseline-above-1", "baseline-below-minus-1", "no-name"],
)
async def test_a_crisis_request_out_of_bounds_is_refused_and_costs_nothing(
    routes, app_for, rate_limit, merchant, monkeypatch, params
):
    detector = stream_on(routes.crisis.crisis_detector, "analyze", monkeypatch)
    client = app_for("crisis")

    response = await client.get(CRISIS, params=params)

    assert response.status_code == 422, response.text
    assert detector.asked() == 0
    assert_nothing_spent(rate_limit, merchant.id)


async def test_the_longest_crisis_request_passes(routes, app_for, monkeypatch):
    detector = stream_on(routes.crisis.crisis_detector, "analyze", monkeypatch)
    client = app_for("crisis")

    response = await client.get(CRISIS, params={"product": "x" * 255, "baseline": "-1"})

    assert response.status_code == 200, response.text
    assert detector.asked() == 1


async def test_a_failed_crisis_analysis_ends_the_stream_with_a_fixed_text(routes, app_for, monkeypatch):
    """The exception's text went out inside a hand-built JSON string, which a quote in it broke."""
    stream_on(routes.crisis.crisis_detector, "analyze", monkeypatch, error=RuntimeError(SECRET))
    client = app_for("crisis")

    response = await client.get(CRISIS, params={"product": "Serum"})

    assert response.status_code == 200
    assert events(response)[-1] == {"error": "Crisis analysis failed."}
    assert not any(leak in response.text for leak in LEAKS)


# ---------------------------------------------------------------------------
# Launch detection: the screenshot
# ---------------------------------------------------------------------------

LAUNCH = "/api/v1/launch/analyze/stream"


def multipart_with_an_empty_file_field(fields: dict[str, str], file_field: str) -> dict:
    """What a browser sends for a form whose file input was left empty: a part with filename=""."""
    boundary = "----test-boundary-7f3a"
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
        for name, value in fields.items()
    ]
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename=""\r\n'
        "Content-Type: application/octet-stream\r\n\r\n\r\n"
    )
    parts.append(f"--{boundary}--\r\n")
    return {
        "content": "".join(parts).encode(),
        "headers": {"Content-Type": f"multipart/form-data; boundary={boundary}"},
    }


@pytest.mark.parametrize(
    ("data", "content_type", "image_type"),
    [(PNG, "image/png", "png"), (JPEG, "image/pjpeg", "jpeg"), (WEBP, "image/webp", "webp")],
)
async def test_a_launch_screenshot_reaches_the_detector_with_its_type(
    routes, app_for, monkeypatch, data, content_type, image_type
):
    detector = stream_on(routes.launch.launch_detector, "analyze", monkeypatch)
    client = app_for("launch")

    response = await client.post(LAUNCH, data=LAUNCH_FORM, files={"image": ("shot", data, content_type)})

    assert response.status_code == 200, response.text
    (call,) = detector.calls
    assert (call["image_data"], call["image_type"]) == (data, image_type)
    assert (call["competitor_name"], call["your_product"]) == ("Acme", "Serum")


@pytest.mark.parametrize("request_of", ["no-file-field", "empty-file-field", "empty-file"])
async def test_a_launch_request_without_a_screenshot_runs_without_one(routes, app_for, monkeypatch, request_of):
    detector = stream_on(routes.launch.launch_detector, "analyze", monkeypatch)
    client = app_for("launch")

    if request_of == "no-file-field":
        response = await client.post(LAUNCH, data=LAUNCH_FORM)
    elif request_of == "empty-file-field":
        response = await client.post(LAUNCH, **multipart_with_an_empty_file_field(LAUNCH_FORM, "image"))
    else:
        response = await client.post(LAUNCH, data=LAUNCH_FORM, files={"image": ("shot.png", b"", "image/png")})

    assert response.status_code == 200, response.text
    (call,) = detector.calls
    assert call["image_data"] is None


@pytest.mark.parametrize(
    ("upload", "text"),
    [
        (("notes.pdf", b"%PDF-1.7", "application/pdf"), NOT_AN_IMAGE),
        (("shot.bmp", b"BM", "image/bmp"), NOT_AN_IMAGE),
        (("shot.gif", GIF, "image/gif"), NOT_AN_IMAGE),
        (("shot.png", b"\x89PNG", "image/png"), NOT_AN_IMAGE),
        (("shot.png", b"x" * 17, "image/png"), IMAGE_TOO_LARGE),
    ],
    ids=["not-an-image", "a-type-not-taken", "a-gif", "cut-off", "too-large"],
)
async def test_a_launch_screenshot_that_is_refused_costs_nothing(
    routes, app_for, rate_limit, merchant, monkeypatch, upload, text
):
    monkeypatch.setattr(importlib.import_module("core.uploads"), "MAX_IMAGE_BYTES", 16)
    detector = stream_on(routes.launch.launch_detector, "analyze", monkeypatch)
    client = app_for("launch")

    response = await client.post(LAUNCH, data=LAUNCH_FORM, files={"image": upload})

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == text
    assert detector.asked() == 0
    assert_nothing_spent(rate_limit, merchant.id)


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("field", ["competitor", "your_product"])
@pytest.mark.parametrize("value", ["", "x" * 256], ids=["empty", "too-long"])
async def test_a_launch_name_out_of_bounds_is_refused_and_costs_nothing(
    routes, app_for, rate_limit, merchant, monkeypatch, method, field, value
):
    detector = stream_on(routes.launch.launch_detector, "analyze", monkeypatch)
    client = app_for("launch")
    form = {**LAUNCH_FORM, field: value}

    response = await client.request(method, LAUNCH, **({"params": form} if method == "GET" else {"data": form}))

    assert response.status_code == 422, response.text
    assert detector.asked() == 0
    assert_nothing_spent(rate_limit, merchant.id)


async def test_a_failed_launch_analysis_ends_the_stream_with_a_fixed_text(routes, app_for, monkeypatch):
    stream_on(routes.launch.launch_detector, "analyze", monkeypatch, error=RuntimeError(SECRET))
    client = app_for("launch")

    response = await client.get(LAUNCH, params=LAUNCH_FORM)

    assert response.status_code == 200
    assert events(response)[-1] == {"error": "Launch analysis failed."}
    assert not any(leak in response.text for leak in LEAKS)


# ---------------------------------------------------------------------------
# Market trends visual and visual pricing: the image and the texts
# ---------------------------------------------------------------------------

IMAGE_ROUTES = [
    ("trends_visual", "/api/v1/trends-visual/analyze/with-image", MARKET_DATA, "image"),
    ("trends_visual", "/api/v1/trends-visual/analyze/image-only", MARKET_DATA, "image"),
    ("visual_pricing", "/api/v1/visual-pricing/analyze", VISUAL_PRICING_FORM, "screenshot"),
    ("visual_pricing", "/api/v1/visual-pricing/analyze-sync", VISUAL_PRICING_FORM, "screenshot"),
]


def _nothing_may_be_asked(routes, monkeypatch) -> list:
    return [
        stream_on(routes.trends_visual.market_trends_analyzer, "analyze_stream", monkeypatch),
        mock_on(routes.trends_visual.market_trends_analyzer, "analyze_image", monkeypatch, return_value="x"),
        stream_on(routes.visual_pricing.visual_analyzer, "analyze", monkeypatch),
    ]


@pytest.mark.parametrize(("route", "path", "form", "field"), IMAGE_ROUTES, ids=[row[1] for row in IMAGE_ROUTES])
@pytest.mark.parametrize(
    ("upload", "text"),
    [
        (("notes.pdf", b"%PDF-1.7", "application/pdf"), NOT_AN_IMAGE),
        (("shot.bmp", b"BM", "image/bmp"), NOT_AN_IMAGE),
        (("shot.gif", GIF, "image/gif"), NOT_AN_IMAGE),
        (("shot.png", b"\x89PNG", "image/png"), NOT_AN_IMAGE),
        (("shot.png", b"x" * 17, "image/png"), IMAGE_TOO_LARGE),
    ],
    ids=["not-an-image", "a-type-not-taken", "a-gif", "cut-off", "too-large"],
)
async def test_an_image_that_is_refused_costs_nothing(
    routes, app_for, rate_limit, merchant, monkeypatch, route, path, form, field, upload, text
):
    """The market trends routes read an upload of any size into memory and sent it on."""
    monkeypatch.setattr(importlib.import_module("core.uploads"), "MAX_IMAGE_BYTES", 16)
    services = _nothing_may_be_asked(routes, monkeypatch)
    client = app_for(route)

    response = await client.post(path, data=form, files={field: upload})

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == text
    assert [service.asked() for service in services] == [0, 0, 0]
    assert_nothing_spent(rate_limit, merchant.id)


@pytest.mark.parametrize(("route", "path", "form", "field"), IMAGE_ROUTES, ids=[row[1] for row in IMAGE_ROUTES])
async def test_an_empty_image_costs_nothing(
    routes, app_for, rate_limit, merchant, monkeypatch, route, path, form, field
):
    services = _nothing_may_be_asked(routes, monkeypatch)

    response = await app_for(route).post(path, data=form, files={field: ("shot.png", b"", "image/png")})

    assert (response.status_code, response.json()["detail"]) == (400, NOT_AN_IMAGE)
    assert [service.asked() for service in services] == [0, 0, 0]
    assert_nothing_spent(rate_limit, merchant.id)


TEXT_BOUNDS = [
    # route, path, the valid form, the file field, the text field, its bound
    ("trends_visual", "/api/v1/trends-visual/analyze/with-image", MARKET_DATA, "image", "product", 255),
    ("trends_visual", "/api/v1/trends-visual/analyze/with-image", MARKET_DATA, "image", "category", 255),
    ("trends_visual", "/api/v1/trends-visual/analyze/with-image", MARKET_DATA, "image", "sentiment_trend", 50),
    ("trends_visual", "/api/v1/trends-visual/analyze/with-image", MARKET_DATA, "image", "seasonality", 50),
    ("trends_visual", "/api/v1/trends-visual/analyze/image-only", MARKET_DATA, "image", "product", 255),
    ("trends_visual", "/api/v1/trends-visual/analyze/image-only", MARKET_DATA, "image", "category", 255),
    ("visual_pricing", "/api/v1/visual-pricing/analyze", VISUAL_PRICING_FORM, "screenshot", "product_name", 255),
    ("visual_pricing", "/api/v1/visual-pricing/analyze", VISUAL_PRICING_FORM, "screenshot", "product_currency", 10),
    ("visual_pricing", "/api/v1/visual-pricing/analyze", VISUAL_PRICING_FORM, "screenshot", "product_features", 2000),
    ("visual_pricing", "/api/v1/visual-pricing/analyze-sync", VISUAL_PRICING_FORM, "screenshot", "product_name", 255),
    (
        "visual_pricing",
        "/api/v1/visual-pricing/analyze-sync",
        VISUAL_PRICING_FORM,
        "screenshot",
        "product_features",
        2000,
    ),
]


@pytest.mark.parametrize(
    ("route", "path", "form", "file_field", "field", "bound"),
    TEXT_BOUNDS,
    ids=[f"{row[1]}:{row[4]}" for row in TEXT_BOUNDS],
)
async def test_a_form_text_over_its_bound_is_refused_and_costs_nothing(
    routes, app_for, rate_limit, merchant, monkeypatch, route, path, form, file_field, field, bound
):
    services = _nothing_may_be_asked(routes, monkeypatch)
    client = app_for(route)
    files = {file_field: ("shot.png", PNG, "image/png")}

    too_long = await client.post(path, data={**form, field: "x" * (bound + 1)}, files=files)

    assert too_long.status_code == 422, too_long.text
    assert [service.asked() for service in services] == [0, 0, 0]
    assert_nothing_spent(rate_limit, merchant.id)

    rate_limit.limiter.reset()
    at_the_bound = await client.post(path, data={**form, field: "x" * bound}, files=files)

    assert at_the_bound.status_code == 200, at_the_bound.text


@pytest.mark.parametrize("path", ["/api/v1/trends-visual/analyze", "/api/v1/trends-visual/analyze/stream"])
@pytest.mark.parametrize(
    ("field", "bound"),
    [("product", 255), ("category", 255), ("volume_trend", 50), ("social_trend", 50), ("market_position", 50)],
)
async def test_a_trends_text_over_its_bound_is_refused_and_costs_nothing(
    routes, app_for, rate_limit, merchant, monkeypatch, path, field, bound
):
    services = _nothing_may_be_asked(routes, monkeypatch)
    client = app_for("trends_visual")

    response = await client.post(path, json={**MARKET_DATA, field: "x" * (bound + 1)})

    assert response.status_code == 422, response.text
    assert [service.asked() for service in services] == [0, 0, 0]
    assert_nothing_spent(rate_limit, merchant.id)


async def test_a_visual_pricing_screenshot_reaches_the_analyzer_with_its_features(routes, app_for, monkeypatch):
    analyzer = stream_on(routes.visual_pricing.visual_analyzer, "analyze", monkeypatch)
    client = app_for("visual_pricing")

    response = await client.post(
        "/api/v1/visual-pricing/analyze-sync",
        data={**VISUAL_PRICING_FORM, "product_features": "vegan, 30 ml ,"},
        files={"screenshot": ("SHOT.JPG", JPEG, "image/jpg")},
    )

    assert response.status_code == 200, response.text
    (call,) = analyzer.calls
    assert (call["image_data"], call["image_type"]) == (JPEG, "jpeg")
    assert call["your_product_features"] == ["vegan", "30 ml"]


# ---------------------------------------------------------------------------
# Visual pricing: the WebSocket
# ---------------------------------------------------------------------------

ANALYZE_SOCKET = "/api/v1/visual-pricing/ws/analyze"
SOCKET_REQUEST = {
    "image_base64": "iVBORw0KGgo=",  # PNG, in base64
    "image_type": "png",
    "product_name": "Serum",
    "product_price": 40,
    "product_features": ["vegan"],
}


@pytest.fixture
def socket(routes, rate_limit, settings, monkeypatch):
    """socket(user_id) -> an open, authenticated visual-pricing socket (the session cookie, from the frontend)."""
    monkeypatch.setattr(settings, "CORS_ORIGINS", FRONTEND)
    create_access_token = importlib.import_module("core.security").create_access_token
    app = FastAPI()
    app.include_router(routes.visual_pricing.router, prefix="/api/v1")

    with TestClient(app, base_url=BACKEND) as client:

        def connect(user_id: str):
            headers = httpx.Headers(
                [("Origin", FRONTEND), ("Cookie", f"ssp_access_token={create_access_token({'sub': user_id})}")]
            )
            return client.websocket_connect(ANALYZE_SOCKET, headers=headers)

        yield connect


def test_a_socket_analysis_is_one_run_of_the_budget(routes, socket, rate_limit, monkeypatch):
    analyzer = stream_on(routes.visual_pricing.visual_analyzer, "analyze", monkeypatch)
    user_id = str(uuid4())

    with socket(user_id) as connection:
        connection.send_json({**SOCKET_REQUEST, "image_base64": "/9j/4A=="})
        first, last = connection.receive_json(), connection.receive_json()

    assert first["content"] == "Scanning" and last == {"done": True}
    (call,) = analyzer.calls
    assert (call["image_data"], call["image_type"]) == (JPEG, "jpeg")
    assert pipeline_runs_left(rate_limit, user_id) == PIPELINE_RUNS - 1


def test_a_socket_analysis_shares_the_budget_of_the_http_routes_and_is_refused_once_it_is_spent(
    routes, socket, rate_limit, monkeypatch
):
    analyzer = stream_on(routes.visual_pricing.visual_analyzer, "analyze", monkeypatch)
    user = uuid4()
    for _ in range(PIPELINE_RUNS):
        rate_limit.charge_ai_pipeline(user)  # as the HTTP routes count: by the UUID

    with socket(str(user)) as connection:
        connection.send_json(SOCKET_REQUEST)
        answer = connection.receive_json()

    assert answer == {"error": RATE_LIMITED}
    assert analyzer.asked() == 0


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"image_base64": "eHh4eHh4eHh4eHh4eHh4eHh4"}, IMAGE_TOO_LARGE),  # 18 bytes, over the bound of 16 set below
        ({"product_name": "x" * 256}, "texts"),
        ({"product_name": 7}, "texts"),
        ({"product_currency": "x" * 11}, "texts"),
        ({"product_features": "vegan, 30 ml"}, "texts"),
        ({"product_features": ["vegan", 7]}, "texts"),
        ({"product_features": ["x" * 1000, "y" * 1001]}, "texts"),
    ],
    ids=[
        "image-too-large",
        "name-too-long",
        "name-not-a-text",
        "currency-too-long",
        "features-not-a-list",
        "a-feature-not-a-text",
        "features-too-long",
    ],
)
def test_a_socket_request_out_of_bounds_is_refused_and_costs_nothing(
    routes, socket, rate_limit, monkeypatch, change, error
):
    """The socket took a screenshot of any size and texts of any length."""
    monkeypatch.setattr(routes.visual_pricing, "MAX_IMAGE_BYTES", 16)
    analyzer = stream_on(routes.visual_pricing.visual_analyzer, "analyze", monkeypatch)
    user_id = str(uuid4())

    with socket(user_id) as connection:
        connection.send_json({**SOCKET_REQUEST, **change})
        answer = connection.receive_json()

    assert answer == {"error": IMAGE_TOO_LARGE if error == IMAGE_TOO_LARGE else routes.visual_pricing.TEXTS_NOT_VALID}
    assert analyzer.asked() == 0
    assert_nothing_spent(rate_limit, user_id)


def test_a_socket_request_at_the_bounds_passes(routes, socket, monkeypatch):
    analyzer = stream_on(routes.visual_pricing.visual_analyzer, "analyze", monkeypatch)

    with socket(str(uuid4())) as connection:
        connection.send_json(
            {
                **SOCKET_REQUEST,
                "product_name": "x" * 255,
                "product_currency": "x" * 10,
                "product_features": ["x" * 1000, "y" * 1000],
            }
        )
        answers = [connection.receive_json(), connection.receive_json()]

    assert answers[-1] == {"done": True}
    assert analyzer.asked() == 1


@pytest.mark.parametrize(
    "image_base64",
    ["Qk0AAA==", base64.b64encode(GIF).decode(), "iVBORw==", "!!!!"],
    ids=["bmp", "gif", "png-cut-off", "nothing"],
)
def test_a_socket_image_of_a_type_not_taken_is_refused_and_costs_nothing(
    routes, socket, rate_limit, monkeypatch, image_base64
):
    analyzer = stream_on(routes.visual_pricing.visual_analyzer, "analyze", monkeypatch)
    user_id = str(uuid4())

    with socket(user_id) as connection:
        connection.send_json({**SOCKET_REQUEST, "image_base64": image_base64})
        assert connection.receive_json() == {"error": NOT_AN_IMAGE}

    assert analyzer.asked() == 0
    assert_nothing_spent(rate_limit, user_id)


# ---------------------------------------------------------------------------
# Market intelligence
# ---------------------------------------------------------------------------

INTELLIGENCE = "/api/v1/market-intelligence/analyze"


@pytest.mark.parametrize(
    "features",
    [["x"] * 21, ["x" * 201]],
    ids=["too-many", "one-too-long"],
)
async def test_market_intelligence_features_out_of_bounds_are_refused_and_cost_nothing(
    app_for, rate_limit, merchant, pipeline, features
):
    client = app_for("market_intelligence")

    response = await client.post(INTELLIGENCE, json={"product_name": "Serum", "features": features})

    assert response.status_code == 422, response.text
    assert pipeline.asked() == 0
    assert_nothing_spent(rate_limit, merchant.id)


async def test_market_intelligence_features_at_the_bounds_pass(app_for, pipeline):
    client = app_for("market_intelligence")

    response = await client.post(INTELLIGENCE, json={"product_name": "Serum", "features": ["x" * 200] * 20})

    assert response.status_code == 200, response.text
    assert pipeline.asked() == 1


async def test_market_intelligence_without_its_search_key_costs_nothing(
    app_for, rate_limit, merchant, pipeline, settings, monkeypatch
):
    monkeypatch.setattr(settings, "YOUCOM_API_KEY", None)
    client = app_for("market_intelligence")

    response = await client.post(INTELLIGENCE, json={"product_name": "Serum"})

    assert response.status_code == 503, response.text
    assert pipeline.asked() == 0
    assert_nothing_spent(rate_limit, merchant.id)


async def test_a_failed_market_intelligence_run_ends_the_stream_with_a_fixed_text(app_for, pipeline):
    """The stream ended with the exception's own text: You.com's or Gemini's message."""
    pipeline.error = RuntimeError(SECRET)
    client = app_for("market_intelligence")

    response = await client.post(INTELLIGENCE, json={"product_name": "Serum"})

    assert response.status_code == 200
    assert events(response)[-1] == {"error": "Market analysis failed."}
    assert not any(leak in response.text for leak in LEAKS)
    assert pipeline.closed == 1


# ---------------------------------------------------------------------------
# Market trends, support
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "params",
    [{"limit": 51}, {"limit": 0}, {"category": "x" * 51}, {"source": "x" * 51}],
    ids=["limit-over", "limit-zero", "category-too-long", "source-too-long"],
)
async def test_a_market_trends_query_out_of_bounds_is_refused_and_costs_nothing(
    routes, app_for, rate_limit, merchant, monkeypatch, params
):
    service = mock_on(routes.market_trends.market_trends_service, "get_trends", monkeypatch, side_effect=_fail)
    client = app_for("market_trends")

    response = await client.get("/api/v1/market-trends/trends", params=params)

    assert response.status_code == 422, response.text
    assert service.asked() == 0
    assert_nothing_spent(rate_limit, merchant.id)


async def test_a_support_chat_history_out_of_bounds_is_refused_and_costs_nothing(
    routes, app_for, rate_limit, merchant, monkeypatch
):
    service = mock_on(routes.support.ai_support_service, "chat", monkeypatch, return_value={"message": "x"})
    client = app_for("support")
    turn = {"role": "user", "content": "Hello"}

    response = await client.post("/api/v1/support/chat", json={"message": "Hi", "conversation_history": [turn] * 51})

    assert response.status_code == 422, response.text
    assert service.asked() == 0
    assert_nothing_spent(rate_limit, merchant.id)


async def test_support_health_answers(routes, app_for, monkeypatch):
    """It read a `model` key that the support service's health does not have: every request answered 500."""
    health = routes.support.ai_support_service.get_health()
    assert "model" not in health  # the key the route used to read
    client = app_for("support")

    response = await client.get("/api/v1/support/health")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["model"] == (health.get("gemini_model") or health.get("openai_model") or "none")
    assert (body["status"], body["service"]) == (health["status"], "ai_support")
    assert body["features"] == health["features"]


# ---------------------------------------------------------------------------
# Products: price suggestion (an answer without the model) and description (none)
# ---------------------------------------------------------------------------


def _suggestion(product_id):
    return {
        "product_id": product_id,
        "current_price": Decimal("40.00"),
        "suggested_price": Decimal("42.00"),
        "change_percent": Decimal("5.00"),
        "reasoning": "Positive sentiment supports a small increase.",
        "confidence": Decimal("0.70"),
        "factors": {"sentiment_score": 0.4, "trend": "improving", "mention_volume": 12},
    }


@pytest.fixture
def product_service(routes):
    """ProductService replaced: one product, with a rule-based suggestion (a fresh one per request)."""
    product = SimpleNamespace(name="Serum", category="Skin", keywords=[], description=None)
    service = SimpleNamespace(
        get_price_suggestion=AsyncMock(side_effect=lambda product_id, user_id: _suggestion(product_id)),
        get_by_id=AsyncMock(return_value=product),
    )
    return service, {routes.products.get_product_service: lambda: service}


@pytest.fixture
def ai(monkeypatch, real_application_modules):
    """services.ai_generator's singleton, available, with its text methods replaced by mocks."""
    generator = importlib.import_module("services.ai_generator").ai_generator
    monkeypatch.setattr(generator, "is_available", lambda: True)
    explanation = AsyncMock(
        return_value={"explanation": "The model's reasoning.", "key_factors": ["demand"], "ai_generated": True}
    )
    description = AsyncMock(
        return_value={
            "description": "A serum.",
            "seo_title": "Serum",
            "meta_description": "A serum for the night.",
            "suggested_keywords": ["serum"],
        }
    )
    text = AsyncMock()
    monkeypatch.setattr(generator, "generate_pricing_explanation", explanation)
    monkeypatch.setattr(generator, "generate_product_description", description)
    monkeypatch.setattr(generator, "generate_text", text)
    return SimpleNamespace(generator=generator, explanation=explanation, description=description, text=text)


async def test_a_price_suggestion_explained_by_the_model_is_one_call(
    app_for, rate_limit, merchant, product_service, ai
):
    _service, overrides = product_service
    client = app_for("products", overrides=overrides)

    response = await client.get(f"/api/v1/products/{uuid4()}/price-suggestion", params={"use_ai": "true"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["reasoning"] == "The model's reasoning."
    assert body["factors"]["ai_powered"] is True
    assert ai.explanation.await_count == 1
    assert model_calls_left(rate_limit, merchant.id) == MODEL_CALLS - 1


async def test_a_price_suggestion_with_the_budget_spent_keeps_its_rule_based_reasoning(
    app_for, rate_limit, merchant, product_service, ai
):
    """No 429: the suggestion itself needs no model. The route's own limit counts each product apart."""
    _service, overrides = product_service
    client = app_for("products", overrides=overrides)
    model_calls_left(rate_limit, merchant.id)

    answers = [
        await client.get(f"/api/v1/products/{uuid4()}/price-suggestion", params={"use_ai": "true"}) for _ in range(3)
    ]

    assert [answer.status_code for answer in answers] == [200, 200, 200]
    for answer in answers:
        body = answer.json()
        assert body["reasoning"] == "Positive sentiment supports a small increase."
        assert "ai_powered" not in body["factors"]
    assert ai.explanation.await_count == 0


async def test_a_price_suggestion_without_the_model_costs_nothing(app_for, rate_limit, merchant, product_service, ai):
    _service, overrides = product_service
    client = app_for("products", overrides=overrides)

    response = await client.get(f"/api/v1/products/{uuid4()}/price-suggestion")

    assert response.status_code == 200, response.text
    assert ai.explanation.await_count == 0
    assert_nothing_spent(rate_limit, merchant.id)


async def test_a_description_is_one_call_and_a_spent_budget_refuses_it(
    app_for, rate_limit, merchant, product_service, ai
):
    _service, overrides = product_service
    client = app_for("products", overrides=overrides)

    response = await client.post(f"/api/v1/products/{uuid4()}/generate-description", json={"tone": "luxury"})

    assert response.status_code == 200, response.text
    assert response.json()["description"] == "A serum."
    assert ai.description.await_args.kwargs["tone"] == "luxury"
    assert model_calls_left(rate_limit, merchant.id) == MODEL_CALLS - 1

    # Another product: the route's own limit would count it apart.
    response = await client.post(f"/api/v1/products/{uuid4()}/generate-description", json={})

    assert_refused(response)
    assert ai.description.await_count == 1


@pytest.mark.parametrize("body", [{"tone": "x" * 51}, {"length": "x" * 51}], ids=["tone", "length"])
async def test_a_description_request_out_of_bounds_is_refused_and_costs_nothing(
    app_for, rate_limit, merchant, product_service, ai, body
):
    """`tone` is written into the prompt."""
    _service, overrides = product_service
    client = app_for("products", overrides=overrides)

    response = await client.post(f"/api/v1/products/{uuid4()}/generate-description", json=body)

    assert response.status_code == 422, response.text
    assert ai.description.await_count == 0
    assert_nothing_spent(rate_limit, merchant.id)


async def test_a_description_of_a_product_that_is_not_the_callers_costs_nothing(
    app_for, rate_limit, merchant, product_service, ai
):
    service, overrides = product_service
    service.get_by_id.return_value = None
    client = app_for("products", overrides=overrides)

    response = await client.post(f"/api/v1/products/{uuid4()}/generate-description", json={})

    assert response.status_code == 404, response.text
    assert ai.description.await_count == 0
    assert_nothing_spent(rate_limit, merchant.id)


# ---------------------------------------------------------------------------
# Sentiment: the model per text, VADER for what the budget does not cover
# ---------------------------------------------------------------------------


def _model_result(compound=0.8):
    """What hybrid_sentiment_analyzer.analyze returns when Gemini analyzed the text."""
    return SimpleNamespace(
        compound=compound,
        label="positive",
        confidence=0.9,
        positive=0.8,
        negative=0.05,
        neutral=0.15,
        topics=["quality"],
        is_sarcastic=False,
        sources_used=["vader", "gemini"],
    )


@pytest.fixture
def analyzers(routes, monkeypatch):
    """The sentiment route with the model (hybrid analyzer) and VADER replaced, and no realtime event."""
    model = AsyncMock(side_effect=lambda text, use_ai: _model_result())
    monkeypatch.setattr(routes.sentiment.hybrid_sentiment_analyzer, "analyze", model)

    class Vader:
        async def analyze(self, text):
            return SimpleNamespace(
                score=0.1,
                label="neutral",
                confidence=0.5,
                emotions={"positive": 0.2, "negative": 0.1, "neutral": 0.7},
            )

    monkeypatch.setattr(routes.sentiment, "sentiment_analyzer", Vader())
    monkeypatch.setattr(routes.sentiment, "broadcast_sentiment_update", AsyncMock())
    return SimpleNamespace(model=model, provider_limit=routes.sentiment.RateLimitError)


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


def _bulk(count: int) -> dict:
    return {"items": [{"text": f"Review {number}"} for number in range(1, count + 1)]}


async def test_a_text_analyzed_by_the_model_is_one_call(app_for, rate_limit, merchant, analyzers):
    client = app_for("sentiment")

    response = await client.post("/api/v1/sentiment/analyze", params={"use_ai": "true"}, json={"text": "Love it"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["ai_powered"], body["sentiment_label"], body["topics"]) == (True, "positive", ["quality"])
    assert analyzers.model.await_count == 1
    assert model_calls_left(rate_limit, merchant.id) == MODEL_CALLS - 1


async def test_a_text_is_analyzed_without_the_model_once_the_budget_is_spent(app_for, rate_limit, merchant, analyzers):
    """No 429: VADER needs no model, and the answer says who analyzed the text."""
    client = app_for("sentiment")
    model_calls_left(rate_limit, merchant.id)

    response = await client.post("/api/v1/sentiment/analyze", params={"use_ai": "true"}, json={"text": "Love it"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["ai_powered"], body["sentiment_label"]) == (False, "neutral")
    assert analyzers.model.await_count == 0


async def test_a_text_analyzed_without_the_model_costs_nothing(app_for, rate_limit, merchant, analyzers):
    client = app_for("sentiment")

    response = await client.post("/api/v1/sentiment/analyze", json={"text": "Love it"})

    assert response.status_code == 200, response.text
    assert response.json()["ai_powered"] is False
    assert analyzers.model.await_count == 0
    assert_nothing_spent(rate_limit, merchant.id)


async def test_a_saved_analysis_counts_per_user_not_per_product(app_for, rate_limit, merchant, analyzers, serum):
    """The route's own limit counts each product's URL apart: no bound on an account's spend."""
    client = app_for("sentiment")

    response = await client.post(
        f"/api/v1/sentiment/analyze/{serum}", params={"use_ai": "true"}, json={"text": "Love it"}
    )

    assert response.status_code == 200, response.text
    assert response.json()["ai_powered"] is True
    assert model_calls_left(rate_limit, merchant.id) == MODEL_CALLS - 1

    response = await client.post(
        f"/api/v1/sentiment/analyze/{serum}", params={"use_ai": "true"}, json={"text": "Love it"}
    )

    assert response.status_code == 200, response.text
    assert response.json()["ai_powered"] is False
    assert analyzers.model.await_count == 1


@pytest.mark.parametrize("path", ["/api/v1/sentiment/analyze", "/api/v1/sentiment/analyze/{product_id}"])
@pytest.mark.parametrize(("overloaded", "why"), [(False, "is over its rate limit"), (True, "does not keep up")])
async def test_the_providers_own_rate_limit_is_not_a_500(app_for, analyzers, serum, path, overloaded, why, caplog):
    """The hybrid analyzer raises RateLimitError for it; nothing caught it. It raises the same when no
    provider answered in time, and the log tells the two apart (BUG-1110)."""
    analyzers.model.side_effect = analyzers.provider_limit("Gemini", retry_after=30, overloaded=overloaded)
    client = app_for("sentiment")

    response = await client.post(path.format(product_id=serum), params={"use_ai": "true"}, json={"text": "Love it"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["ai_powered"], body["sentiment_label"]) == (False, "neutral")
    assert "provider_rate_limited" not in response.text
    assert f"Gemini {why}: the text is analyzed without the model" in caplog.text


async def test_a_bulk_request_asks_the_model_for_as_many_texts_as_the_budget_covers(
    app_for, rate_limit, merchant, analyzers, serum
):
    client = app_for("sentiment")
    rate_limit.grant_ai_calls(merchant.id, MODEL_CALLS - 2)  # two calls left

    response = await client.post(f"/api/v1/sentiment/analyze/{serum}/bulk", params={"use_ai": "true"}, json=_bulk(5))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["count"] == 5
    assert [row["ai_powered"] for row in body["results"]] == [True, True, False, False, False]
    assert [row["sources_used"] for row in body["results"]][2:] == [["vader"]] * 3
    assert body["ai_powered"] is True
    assert analyzers.model.await_count == 2
    assert model_calls_left(rate_limit, merchant.id) == 0


async def test_a_bulk_request_with_the_budget_spent_is_analyzed_without_the_model(
    app_for, rate_limit, merchant, analyzers, serum
):
    client = app_for("sentiment")
    model_calls_left(rate_limit, merchant.id)

    response = await client.post(f"/api/v1/sentiment/analyze/{serum}/bulk", params={"use_ai": "true"}, json=_bulk(3))

    assert response.status_code == 200, response.text
    body = response.json()
    assert [row["ai_powered"] for row in body["results"]] == [False, False, False]
    assert body["ai_powered"] is False  # it said True whenever the request asked for the model
    assert analyzers.model.await_count == 0


async def test_a_bulk_request_counts_one_call_per_text(app_for, rate_limit, merchant, analyzers, serum):
    client = app_for("sentiment")

    response = await client.post(f"/api/v1/sentiment/analyze/{serum}/bulk", params={"use_ai": "true"}, json=_bulk(4))

    assert response.status_code == 200, response.text
    assert analyzers.model.await_count == 4
    assert model_calls_left(rate_limit, merchant.id) == MODEL_CALLS - 4


async def test_a_bulk_request_stops_asking_once_the_provider_refuses(app_for, rate_limit, merchant, analyzers, serum):
    """One refused text, then VADER for the rest: no further calls into a provider that said stop."""
    answers = iter([_model_result(), analyzers.provider_limit("Gemini", retry_after=30)])

    def answer(text, use_ai):
        result = next(answers)
        if isinstance(result, Exception):
            raise result
        return result

    analyzers.model.side_effect = answer
    client = app_for("sentiment")

    response = await client.post(f"/api/v1/sentiment/analyze/{serum}/bulk", params={"use_ai": "true"}, json=_bulk(5))

    assert response.status_code == 200, response.text
    body = response.json()
    assert [row["ai_powered"] for row in body["results"]] == [True, False, False, False, False]
    assert analyzers.model.await_count == 2
    assert model_calls_left(rate_limit, merchant.id) == MODEL_CALLS - 2
    assert "provider_rate_limited" not in response.text


async def test_a_bulk_request_without_the_model_costs_nothing(app_for, rate_limit, merchant, analyzers, serum):
    client = app_for("sentiment")

    response = await client.post(f"/api/v1/sentiment/analyze/{serum}/bulk", json=_bulk(3))

    assert response.status_code == 200, response.text
    assert response.json()["ai_powered"] is False
    assert analyzers.model.await_count == 0
    assert_nothing_spent(rate_limit, merchant.id)


@pytest.mark.parametrize(
    "body",
    [_bulk(51), {"items": [{"text": "x" * 5001}]}],
    ids=["too-many-texts", "a-text-too-long"],
)
async def test_a_bulk_request_out_of_bounds_is_refused_and_costs_nothing(
    app_for, rate_limit, merchant, analyzers, serum, body
):
    """One request made one model call per text, for any number of texts of any length."""
    client = app_for("sentiment")

    response = await client.post(f"/api/v1/sentiment/analyze/{serum}/bulk", params={"use_ai": "true"}, json=body)

    assert response.status_code == 422, response.text
    assert analyzers.model.await_count == 0
    assert_nothing_spent(rate_limit, merchant.id)


async def test_the_largest_bulk_request_is_fifty_texts(app_for, rate_limit, merchant, analyzers, serum):
    client = app_for("sentiment")

    response = await client.post(f"/api/v1/sentiment/analyze/{serum}/bulk", params={"use_ai": "true"}, json=_bulk(50))

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["count"] == 50
    # Thirty model calls a minute: the other twenty texts are analyzed without the model.
    assert [row["ai_powered"] for row in body["results"]] == [True] * MODEL_CALLS + [False] * (50 - MODEL_CALLS)
    assert analyzers.model.await_count == MODEL_CALLS


async def test_ten_bulk_requests_a_minute_whatever_the_product(app_for, analyzers, serum):
    """Each product's address had a limit of its own, so an account with many products had many at work (BUG-677)."""
    client = app_for("sentiment")
    products = [serum, *(uuid4() for _ in range(10))]

    answers = [await client.post(f"/api/v1/sentiment/analyze/{product}/bulk", json=_bulk(1)) for product in products]

    assert [answer.status_code for answer in answers] == [200] + [404] * 9 + [429]
    assert answers[-1].json() == {"detail": RATE_LIMITED}
    assert answers[-1].headers["Retry-After"] == "60"


# ---------------------------------------------------------------------------
# Competitor analysis and the crisis scan: called as the existing tests call them
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return list(self._rows)


class _Session:
    """Hands the endpoint one prepared result per execute(), in order. It commits before it asks a model (BUG-722)."""

    def __init__(self, *results):
        self._results = list(results)

    async def execute(self, _statement):
        return _Result(self._results.pop(0))

    async def commit(self):
        return None


COMPETITOR_ID = uuid4()
NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
ANALYSIS_JSON = json.dumps({"analysis": "Acme undercuts on promotions.", "recommendation": "Hold price."})


def _competitor_session():
    competitor = SimpleNamespace(id=COMPETITOR_ID, name="Acme Outlet")
    product = SimpleNamespace(id=uuid4(), competitor_product_name="Acme Widget")
    history = [
        SimpleNamespace(change_percent=Decimal("-10.00"), change_type="promotion", observed_at=NOW),
        SimpleNamespace(change_percent=Decimal("-4.00"), change_type="price_change", observed_at=NOW),
    ]
    return _Session([competitor], [product], history)


async def _competitor_analysis(routes, user):
    return await routes.competitors.get_ai_competitor_analysis(
        request=None, competitor_id=COMPETITOR_ID, db=_competitor_session(), current_user=user
    )


async def test_a_competitor_analysis_by_the_model_is_one_call(routes, rate_limit, ai):
    ai.text.return_value = (ANALYSIS_JSON, "gemini")
    user = SimpleNamespace(id=uuid4())

    response = await _competitor_analysis(routes, user)

    assert (response.analysis, response.ai_powered) == ("Acme undercuts on promotions.", True)
    assert ai.text.await_count == 1
    assert model_calls_left(rate_limit, user.id) == MODEL_CALLS - 1


async def test_a_competitor_analysis_with_the_budget_spent_is_the_non_ai_analysis(routes, rate_limit, ai):
    ai.text.return_value = (ANALYSIS_JSON, "gemini")
    user = SimpleNamespace(id=uuid4())
    model_calls_left(rate_limit, user.id)

    response = await _competitor_analysis(routes, user)

    basic = routes.competitors._generate_basic_analysis("Acme Outlet", "aggressive", -7.0, 2)
    assert (response.analysis, response.recommended_response) == basic
    assert response.ai_powered is False
    assert response.confidence == pytest.approx(0.36)
    assert ai.text.await_count == 0


async def test_a_competitor_analysis_the_model_did_not_write_says_so(routes, rate_limit, ai):
    """It said ai_powered whenever a provider was configured, also for the non-AI analysis."""
    ai.text.side_effect = RuntimeError(SECRET)

    response = await _competitor_analysis(routes, SimpleNamespace(id=uuid4()))

    basic = routes.competitors._generate_basic_analysis("Acme Outlet", "aggressive", -7.0, 2)
    assert (response.analysis, response.recommended_response) == basic
    assert response.ai_powered is False


CRISIS_JSON = json.dumps({"summary": "Reports of breakage.", "actions": ["Reply to reviews", "Check the batch"]})


RECENT_SCORE = Decimal("-0.2")  # a negative mention (below -0.1), and no crisis on its own (not below -0.3)
MENTIONS = 10  # in each of the two periods: with fewer the scan gives no verdict


def _scan_session(drops: list[float], without_texts: tuple[int, ...] = ()):
    """
    One product per drop, "Product 1" first: MENTIONS recent ones at RECENT_SCORE, with a text
    unless the product's number is in `without_texts`, and as many of the period before,
    higher by the drop. A drop of 0.4 or more is critical, of 0.25 or more a warning, of
    0.2 or more a watch (the scan's threshold in these tests), and less is no alert.
    """
    products = [SimpleNamespace(id=uuid4(), name=f"Product {number}") for number in range(1, len(drops) + 1)]
    recent, previous = [], []
    for number, (product, drop) in enumerate(zip(products, drops, strict=True), start=1):
        text = None if number in without_texts else f"Complaint about product {number}"
        recent += [SimpleNamespace(product_id=product.id, compound_score=RECENT_SCORE, raw_text=text)] * MENTIONS
        before = RECENT_SCORE + Decimal(str(drop))
        previous += [SimpleNamespace(product_id=product.id, compound_score=before, raw_text="Fine")] * MENTIONS
    return _Session(products, recent, previous)


async def _scan(routes, user, session):
    return await routes.alerts.detect_sentiment_crises(
        request=None, hours=24, threshold=0.2, session=session, current_user=user
    )


def _summarized(ai) -> list[str]:
    """The products the model was asked about, in order."""
    return [call.args[1].split("Product: ")[1].split("\n")[0] for call in ai.text.await_args_list]


async def test_a_scan_asks_the_model_for_the_five_most_severe_alerts_only(routes, rate_limit, ai):
    """It asked once for every product in crisis: hundreds of calls for one request of a large store."""
    ai.text.return_value = (CRISIS_JSON, "gemini")
    user = SimpleNamespace(id=uuid4())
    # Critical: products 2, 4, 6, 8 and 7. Warnings: 5 and 3. A watch: 1.
    drops = [0.22, 0.90, 0.30, 0.80, 0.35, 0.70, 0.45, 0.60]

    response = await _scan(routes, user, _scan_session(drops))

    assert response.crises_detected == 8
    assert [alert.product_name for alert in response.alerts] == [
        "Product 2",
        "Product 4",
        "Product 6",
        "Product 8",
        "Product 7",
        "Product 5",
        "Product 3",
        "Product 1",
    ]
    assert _summarized(ai) == ["Product 2", "Product 4", "Product 6", "Product 8", "Product 7"]
    assert [alert.ai_powered for alert in response.alerts] == [True] * 5 + [False] * 3
    assert response.alerts[0].ai_summary == "Reports of breakage."
    # The others carry the summary a scan gives without a provider.
    last = response.alerts[-1]
    assert (last.severity, last.negative_mentions) == ("watch", MENTIONS)
    assert (last.ai_summary, last.recommended_actions) == routes.alerts._generate_basic_crisis_summary(
        "Product 1", "watch", 0.22, MENTIONS
    )
    assert model_calls_left(rate_limit, user.id) == MODEL_CALLS - 5


async def test_a_scan_asks_for_no_more_alerts_than_the_budget_covers(routes, rate_limit, ai):
    ai.text.return_value = (CRISIS_JSON, "gemini")
    user = SimpleNamespace(id=uuid4())
    rate_limit.grant_ai_calls(user.id, MODEL_CALLS - 2)  # two calls left

    response = await _scan(routes, user, _scan_session([0.9, 0.8, 0.7, 0.6]))

    assert _summarized(ai) == ["Product 1", "Product 2"]
    assert [alert.ai_powered for alert in response.alerts] == [True, True, False, False]


async def test_a_scan_with_the_budget_spent_still_lists_every_alert(routes, rate_limit, ai):
    ai.text.return_value = (CRISIS_JSON, "gemini")
    user = SimpleNamespace(id=uuid4())
    model_calls_left(rate_limit, user.id)

    response = await _scan(routes, user, _scan_session([0.9, 0.8, 0.7]))

    assert response.crises_detected == 3
    assert [alert.ai_powered for alert in response.alerts] == [False, False, False]
    assert ai.text.await_count == 0


async def test_an_alert_without_texts_is_not_one_of_the_five(routes, rate_limit, ai):
    """The model has nothing to read for it: the next alert with texts is summarized instead."""
    ai.text.return_value = (CRISIS_JSON, "gemini")
    user = SimpleNamespace(id=uuid4())

    response = await _scan(routes, user, _scan_session([0.9, 0.8, 0.7, 0.6, 0.5, 0.45, 0.42], without_texts=(1, 3)))

    assert _summarized(ai) == ["Product 2", "Product 4", "Product 5", "Product 6", "Product 7"]
    assert [alert.ai_powered for alert in response.alerts] == [False, True, False, True, True, True, True]
    assert model_calls_left(rate_limit, user.id) == MODEL_CALLS - 5


async def test_a_scan_without_alerts_costs_nothing(routes, rate_limit, ai):
    user = SimpleNamespace(id=uuid4())

    response = await _scan(routes, user, _scan_session([0.0, 0.05]))

    assert response.crises_detected == 0
    assert ai.text.await_count == 0
    assert_nothing_spent(rate_limit, user.id)


@pytest.mark.parametrize(
    "answer",
    [
        json.dumps({"summary": 7, "actions": ["Reply"]}),
        json.dumps({"summary": "Breakage.", "actions": "Reply to reviews"}),
        json.dumps({"summary": "Breakage."}),
        json.dumps(["Breakage."]),
        "I'm sorry, I can't produce JSON for this request.",
    ],
    ids=["summary-not-a-text", "actions-not-a-list", "no-actions", "a-list", "not-json"],
)
async def test_a_model_answer_of_another_shape_leaves_the_alert_as_it_is(routes, rate_limit, ai, answer):
    """Such an answer raised when the alert was built: the whole scan answered 500."""
    ai.text.return_value = (answer, "gemini")

    response = await _scan(routes, SimpleNamespace(id=uuid4()), _scan_session([0.9]))

    (alert,) = response.alerts
    assert alert.ai_powered is False
    assert (alert.severity, alert.negative_mentions) == ("critical", MENTIONS)
    assert (alert.ai_summary, alert.recommended_actions) == routes.alerts._generate_basic_crisis_summary(
        "Product 1", "critical", 0.9, MENTIONS
    )
    assert ai.text.await_count == 1
