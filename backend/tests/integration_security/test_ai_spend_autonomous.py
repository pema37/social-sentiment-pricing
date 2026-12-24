"""
The autonomous pipeline's routes count against the signed-in user's AI pipeline budget (2026-12-21).

POST /api/v1/autonomous/trigger and GET /api/v1/autonomous/stream/{product_id} each run the
whole pipeline: 3 to 12 Gemini calls, some with Google Search grounding. They had no limit. The
two monitoring routes were worse: each call started a loop that never ended on its own and ran
the pipeline on every pass, and one flag stopped the loops of every user. No frontend called
them, and they are gone.

Checked here, through the real route module on the real core.rate_limit (its in-memory storage),
with the orchestrator replaced by a stand-in that records its runs and asks no model:

  * the monitoring routes are not in the router any more, and a POST to them is not answered 2xx;
  * the trigger and the stream each count as exactly one run of the pipeline budget (and none of
    the single-call budget), share that budget, and answer 429 with Retry-After once it is spent,
    without running the pipeline: the stream's 429 is a response, not an event inside a stream;
  * another user's spent budget refuses nobody else;
  * a request refused for the route's own reasons costs nothing: a product category of 101
    characters (422), or an orchestrator that cannot be built (503);
  * a product category of exactly 100 characters, the most a product's own can have, passes, and
    so does an empty one, which a product can have and the dashboard page sends as it is: each
    is one run (an empty one was refused with 422 for a few hours on 2026-12-21);
  * a run that fails answers 500 with a fixed text, and its log line names the exception's class
    only: no traceback, nothing of the exception's text, which a provider's can fill with the
    prompt (2026-12-21). It keeps a status code the error has (services.ai_generator's
    error_summary);
  * the routes' 5xx answers (500, 502, 503) carry no chain of causes: Sentry's FastAPI
    integration captures a 5xx HTTPException with its causes, their texts included, so a
    provider's error text, or an answer an agent could not use, reached Sentry (2026-12-21).

Nothing is sent over the network, and no run here reads the database: the session the routes
are given fails the test if it is used. (They look up the name of one of the caller's own
products, by an id that is a UUID: test_autonomous_product_name.py.)
"""

import importlib
import json
import logging
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from sentry_sdk.utils import exceptions_from_error_tuple
from slowapi.errors import RateLimitExceeded
from sqlalchemy.exc import SQLAlchemyError

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

# The first test pays for importing every route module and what they import.
pytestmark = pytest.mark.timeout(300)

BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL

RATE_LIMITED = "Too many requests. Please try again later."
PIPELINE_UNAVAILABLE = "The autonomous pipeline is not available: its AI provider is not configured."
PIPELINE_RUNS = 5  # AI_PIPELINE_RATE_LIMIT, a minute
MODEL_CALLS = 30  # AI_CALL_RATE_LIMIT, a minute
CATEGORY_MAX = 100  # the most a product's own category can have (models/product.py)

AI_UNAVAILABLE = "AI service is temporarily unavailable. Please try again later."
TRIGGER = "/api/v1/autonomous/trigger"
STREAM = "/api/v1/autonomous/stream"
ROUTES = ["trigger", "stream"]

# What a request asks for unless the test changes it.
INPUTS = {
    "product_id": "prod-1",
    "current_price": 120.0,
    "product_category": "electronics",
    "cost_basis": 80.0,
    "margin_floor_pct": 25.0,
}
# What the pipeline is then handed: the id is no product's, so there is no name to add.
HANDED_ON = {**INPUTS, "product_name": None}
EVENT = 'data: {"agent": "scout", "phase": "starting", "content": "Scanning"}\n\n'

# What a failing run raises: nothing of it may reach a client or a log line.
SECRET = 'provider said: "quota exceeded" for key sk-live-0000 on prompt <merchant data>'
LEAKS = ("sk-live", "quota exceeded", "merchant data")


# ---------------------------------------------------------------------------
# The application
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def autonomous(real_application_modules):
    """api/v1/routes/autonomous_pipeline.py, imported the way main.py imports it."""
    return importlib.import_module("api.v1.routes.autonomous_pipeline")


@pytest.fixture
def rate_limit(real_application_modules):
    """core.rate_limit on its in-memory storage, with every counter cleared before and after."""
    module = importlib.import_module("core.rate_limit")
    module.limiter.reset()
    yield module
    module.limiter.reset()


@pytest.fixture
def merchant():
    return SimpleNamespace(id=uuid4(), email="merchant@example.com", is_active=True)


class StandInOrchestrator:
    """
    Stands in for the AutonomousOrchestrator: records what each run is handed and asks no model.
    run_pipeline answers with a decision to hold the price (or raises `error` when a test sets
    one), run_pipeline_streaming with one event.
    """

    def __init__(self, decision):
        self.runs: list[dict] = []  # run_pipeline: POST /trigger
        self.streams: list[dict] = []  # run_pipeline_streaming: GET /stream/{product_id}
        self.error: Exception | None = None
        self._decision = decision

    async def run_pipeline(self, **kwargs):
        self.runs.append(kwargs)
        if self.error is not None:
            raise self.error
        return self._decision

    def run_pipeline_streaming(self, **kwargs):
        self.streams.append(kwargs)
        return self._events()

    @staticmethod
    async def _events():
        yield EVENT

    def asked(self) -> int:
        return len(self.runs) + len(self.streams)


@pytest.fixture
def stand_in(autonomous, monkeypatch):
    """The orchestrator the routes get: the stand-in, in place of the one built on first use."""
    decision = autonomous.PricingDecision(
        recommended_price=120.0,
        current_price=120.0,
        change_pct=0.0,
        confidence_score=0.5,
        reasoning="Hold.",
        action="hold",
        risk_acknowledgment="",
        expected_revenue_impact="None",
    )
    orchestrator = StandInOrchestrator(decision)
    monkeypatch.setattr(autonomous, "_orchestrator", orchestrator)
    return orchestrator


@pytest_asyncio.fixture
async def app_for(autonomous, merchant, rate_limit, untouched_db):
    """
    app_for() -> a client of an app with the autonomous router mounted where main.py mounts it,
    answered by the production exception handlers (registered as main.py registers them), the
    merchant signed in, and a database session that fails the test if anything is asked of it
    but the commit before a run (BUG-722).
    """
    untouched_db.commit = AsyncMock()
    handlers = importlib.import_module("core.exception_handlers")
    get_session = importlib.import_module("db.session").get_session
    get_current_user = importlib.import_module("core.deps").get_current_user
    clients = []

    def build():
        app = FastAPI()
        app.state.limiter = rate_limit.limiter
        app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
        app.add_exception_handler(HTTPException, handlers.http_exception_handler)
        app.add_exception_handler(SQLAlchemyError, handlers.database_exception_handler)
        app.add_exception_handler(Exception, handlers.unhandled_exception_handler)
        app.include_router(autonomous.router, prefix="/api/v1")

        async def _get_session():
            yield untouched_db

        app.dependency_overrides[get_session] = _get_session
        app.dependency_overrides[get_current_user] = lambda: merchant
        client = _REAL_ASYNC_CLIENT(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=BACKEND
        )
        clients.append(client)
        return client

    yield build

    for client in clients:
        await client.aclose()
    assert untouched_db.used == []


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
    """429 with Retry-After, as a response of its own (JSON): never an event inside a stream."""
    assert response.status_code == 429, response.text
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert body["detail"] == RATE_LIMITED
    assert body["error"] == RATE_LIMITED
    assert 1 <= int(response.headers["Retry-After"]) <= 60


def assert_nothing_spent(rate_limit, user_id):
    assert pipeline_runs_left(rate_limit, user_id) == PIPELINE_RUNS
    assert model_calls_left(rate_limit, user_id) == MODEL_CALLS


async def send(client, route, **changes):
    """One request to the trigger or the stream ("trigger", "stream"): INPUTS with `changes`."""
    inputs = {**INPUTS, **changes}
    if route == "trigger":
        return await client.post(TRIGGER, json=inputs)
    product_id = inputs.pop("product_id")
    return await client.get(f"{STREAM}/{product_id}", params=inputs)


# ---------------------------------------------------------------------------
# The monitoring routes are gone
# ---------------------------------------------------------------------------


def test_the_monitoring_routes_are_not_in_the_router(autonomous):
    paths = sorted(route.path for route in autonomous.router.routes)

    assert paths == ["/autonomous/health", "/autonomous/stream/{product_id}", "/autonomous/trigger"]
    assert "/autonomous/monitor/start" not in paths
    assert "/autonomous/monitor/stop" not in paths


def test_nothing_of_the_monitoring_loop_is_left(autonomous):
    orchestrator_module = importlib.import_module("services.ai_trend_analysis.autonomous_orchestrator")

    assert not hasattr(orchestrator_module, "AutonomousTrigger")
    assert not hasattr(autonomous, "_trigger")
    assert not hasattr(autonomous, "_get_trigger")
    assert not hasattr(autonomous, "MonitoringStartRequest")
    assert not hasattr(autonomous, "start_monitoring")


@pytest.mark.parametrize("action", ["start", "stop"])
async def test_a_post_to_a_monitoring_route_is_not_answered_2xx(app_for, stand_in, rate_limit, merchant, action):
    client = app_for()

    response = await client.post(f"/api/v1/autonomous/monitor/{action}", json={"product_id": "prod-1"})

    assert not response.is_success
    assert response.status_code in (404, 405), response.text
    assert stand_in.asked() == 0
    assert_nothing_spent(rate_limit, merchant.id)


# ---------------------------------------------------------------------------
# The trigger and the stream: one run of the pipeline budget each
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
async def test_a_request_is_one_run_of_the_pipeline_budget_and_a_spent_budget_refuses_it(
    app_for, stand_in, rate_limit, merchant, route
):
    client = app_for()

    # Within the budget: the pipeline runs with what was asked, and exactly one pipeline run is gone.
    response = await send(client, route)

    assert response.status_code == 200, response.text
    assert stand_in.runs + stand_in.streams == [HANDED_ON]
    assert pipeline_runs_left(rate_limit, merchant.id) == PIPELINE_RUNS - 1
    assert model_calls_left(rate_limit, merchant.id) == MODEL_CALLS

    # Both budgets are spent now: refused, and the pipeline does not run.
    response = await send(client, route)

    assert_refused(response)
    assert stand_in.asked() == 1


async def test_the_stream_is_refused_before_it_starts(app_for, stand_in, rate_limit, merchant):
    """The budget is counted in the handler, before the response: a spent one is a 429, not a stream."""
    client = app_for()

    response = await send(client, "stream")

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.text == EVENT
    assert pipeline_runs_left(rate_limit, merchant.id) == PIPELINE_RUNS - 1

    response = await send(client, "stream")

    assert_refused(response)
    assert EVENT not in response.text
    assert len(stand_in.streams) == 1  # no stream was made for the refused request


async def test_the_trigger_and_the_stream_share_one_budget(app_for, stand_in, rate_limit, merchant):
    client = app_for()
    order = (ROUTES * PIPELINE_RUNS)[: PIPELINE_RUNS + 1]  # trigger, stream, trigger, ...

    answers = [await send(client, route) for route in order]

    assert [answer.status_code for answer in answers[:-1]] == [200] * PIPELINE_RUNS
    assert_refused(answers[-1])
    ran = order[:PIPELINE_RUNS]
    assert (len(stand_in.runs), len(stand_in.streams)) == (ran.count("trigger"), ran.count("stream"))


@pytest.mark.parametrize("route", ROUTES)
async def test_another_users_spent_budget_refuses_nobody_else(app_for, stand_in, rate_limit, route):
    client = app_for()
    someone_else = uuid4()
    pipeline_runs_left(rate_limit, someone_else)
    model_calls_left(rate_limit, someone_else)

    response = await send(client, route)

    assert response.status_code == 200, response.text
    assert stand_in.asked() == 1


# ---------------------------------------------------------------------------
# A request the route refuses for its own reasons costs nothing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("route", ROUTES)
async def test_a_category_over_100_characters_is_refused_and_costs_nothing(
    app_for, stand_in, rate_limit, merchant, route
):
    client = app_for()

    response = await send(client, route, product_category="x" * (CATEGORY_MAX + 1))

    assert response.status_code == 422, response.text
    assert "product_category" in response.text
    assert stand_in.asked() == 0
    assert_nothing_spent(rate_limit, merchant.id)


@pytest.mark.parametrize("route", ROUTES)
async def test_a_pipeline_that_cannot_be_built_is_a_503_that_costs_nothing(
    app_for, autonomous, rate_limit, merchant, monkeypatch, route
):
    """No Gemini client on google-genai (no GEMINI_API_KEY): the real orchestrator refuses to be built."""
    orchestrator_module = importlib.import_module("services.ai_trend_analysis.autonomous_orchestrator")
    monkeypatch.setattr(orchestrator_module.ai_generator, "gemini_client", None)
    monkeypatch.setattr(autonomous, "_orchestrator", None)
    client = app_for()

    response = await send(client, route)

    assert response.status_code == 503, response.text
    assert response.json()["detail"] == PIPELINE_UNAVAILABLE
    assert autonomous._orchestrator is None
    assert_nothing_spent(rate_limit, merchant.id)


# ---------------------------------------------------------------------------
# The longest category passes, and so does an empty one
# ---------------------------------------------------------------------------


def test_the_category_bound_is_the_length_of_a_products_own_category(autonomous):
    """The dashboard page sends the selected product's own category."""
    product = importlib.import_module("models.product").Product

    assert autonomous.CATEGORY_MAX_LENGTH == product.__table__.c.category.type.length == CATEGORY_MAX


@pytest.mark.parametrize("route", ROUTES)
async def test_a_category_of_100_characters_passes(app_for, stand_in, rate_limit, merchant, route):
    client = app_for()
    category = "x" * CATEGORY_MAX

    response = await send(client, route, product_category=category)

    assert response.status_code == 200, response.text
    assert [run["product_category"] for run in stand_in.runs + stand_in.streams] == [category]
    assert pipeline_runs_left(rate_limit, merchant.id) == PIPELINE_RUNS - 1


@pytest.mark.parametrize("route", ROUTES)
async def test_an_empty_category_passes_and_is_one_run(app_for, stand_in, rate_limit, merchant, route):
    """
    A product can have an empty category (models/product.py and its schemas set no minimum), and
    the dashboard page sends the selected product's category as it is: for a few hours on
    2026-12-21 the routes refused it with 422.
    """
    client = app_for()

    response = await send(client, route, product_category="")

    assert response.status_code == 200, response.text
    assert [run["product_category"] for run in stand_in.runs + stand_in.streams] == [""]
    assert pipeline_runs_left(rate_limit, merchant.id) == PIPELINE_RUNS - 1
    assert model_calls_left(rate_limit, merchant.id) == MODEL_CALLS


# ---------------------------------------------------------------------------
# A run that fails
# ---------------------------------------------------------------------------

# Where StandInOrchestrator.run_pipeline raises its error, as the log line names a place.
RAISED_IN_THE_STAND_IN = r"integration_security/test_ai_spend_autonomous\.py:\d+ in run_pipeline"


async def test_a_failed_run_is_a_500_with_a_fixed_text_and_a_log_line_without_the_exceptions_text(
    app_for, autonomous, stand_in, caplog
):
    """
    The failure was logged with logger.exception, whose traceback prints the exception's text: a
    provider's error text can quote the prompt. The log line names the exception's class and the
    place it was raised at: without the traceback, a fault of our own left nothing to find it by.
    """
    stand_in.error = RuntimeError(SECRET)
    client = app_for()
    caplog.set_level(logging.DEBUG)

    response = await send(client, "trigger")

    assert response.status_code == 500, response.text
    assert response.json()["detail"] == autonomous.PIPELINE_FAILED_MESSAGE
    assert not any(leak in response.text for leak in LEAKS)
    assert stand_in.runs == [HANDED_ON]
    # No line of any logger carries a traceback or the exception's text.
    assert [record.name for record in caplog.records if record.exc_info or record.exc_text] == []
    assert not any(leak in record.getMessage() for record in caplog.records for leak in LEAKS)
    assert not any(leak in caplog.text for leak in LEAKS)
    # The route's own line is there, and names the class.
    route_lines = [
        (record.levelno, record.getMessage()) for record in caplog.records if record.name == autonomous.logger.name
    ]
    assert len(route_lines) == 1
    level, line = route_lines[0]
    assert level == logging.ERROR
    assert re.fullmatch(rf"Pipeline trigger failed \(RuntimeError\) at {RAISED_IN_THE_STAND_IN}", line), line


class ProviderError(Exception):
    """What a provider's SDK raises: a status code and status besides its text (google-genai's errors)."""

    code = 429
    status = "RESOURCE_EXHAUSTED"


async def test_the_log_line_of_a_failed_run_keeps_the_errors_status_code(app_for, autonomous, stand_in, caplog):
    stand_in.error = ProviderError(SECRET)
    client = app_for()
    caplog.set_level(logging.DEBUG)

    response = await send(client, "trigger")

    assert response.status_code == 503, response.text
    assert response.json()["detail"] == AI_UNAVAILABLE
    route_lines = [record.getMessage() for record in caplog.records if record.name == autonomous.logger.name]
    assert len(route_lines) == 1
    assert re.fullmatch(
        rf"Pipeline trigger failed \(ProviderError\(code=429, status=RESOURCE_EXHAUSTED\)\) at {RAISED_IN_THE_STAND_IN}",
        route_lines[0],
    ), route_lines[0]
    assert not any(leak in caplog.text for leak in LEAKS)


class RefusedRequest(Exception):
    """A provider that answers, and refuses what we sent."""

    code = 400


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (httpx.ConnectError(SECRET), 503),
        (importlib.import_module("httpx2").ConnectError(SECRET), 503),  # what google-genai sends with
        (RefusedRequest(SECRET), 500),
    ],
    ids=["no-network", "no-network-httpx2", "a-refused-request"],
)
async def test_a_run_no_provider_answers_is_a_503_and_a_fault_a_500(app_for, autonomous, stand_in, error, status):
    stand_in.error = error

    response = await send(app_for(), "trigger")

    assert response.status_code == status, response.text
    assert response.json()["detail"] == (AI_UNAVAILABLE if status == 503 else autonomous.PIPELINE_FAILED_MESSAGE)


# ---------------------------------------------------------------------------
# What Sentry would get of a 5xx
# ---------------------------------------------------------------------------


@pytest.fixture
def raised(monkeypatch):
    """
    The HTTPExceptions the production handler answers, in order, for the apps app_for builds
    after this fixture: the exception objects themselves, with their chains of causes.
    """
    handlers = importlib.import_module("core.exception_handlers")
    answer = handlers.http_exception_handler
    seen: list[HTTPException] = []

    async def recording_handler(request, exc):
        seen.append(exc)
        return await answer(request, exc)

    monkeypatch.setattr(handlers, "http_exception_handler", recording_handler)
    return seen


def what_sentry_gets(exc: BaseException) -> list[dict]:
    """
    The exception values of the event Sentry's SDK builds for `exc`: the exception and every
    cause it follows (__cause__, else __context__ unless __suppress_context__), as its FastAPI
    integration sends them for a 5xx HTTPException.
    """
    return exceptions_from_error_tuple((type(exc), exc, exc.__traceback__))


def assert_sentry_gets_the_answer_alone(exc: HTTPException, status: int):
    values = what_sentry_gets(exc)
    assert exc.status_code == status
    assert [value["type"] for value in values] == ["HTTPException"], values
    assert not any(leak in json.dumps(values, default=str) for leak in LEAKS)


def test_what_sentry_gets_follows_a_cause():
    """The check above sees what it is meant to: a chained cause is in the event, with its text."""
    try:
        try:
            raise RuntimeError(SECRET)
        except RuntimeError as cause:
            raise HTTPException(status_code=500, detail="Failed.") from cause
    except HTTPException as chained:
        values = what_sentry_gets(chained)
    assert [value["type"] for value in values] == ["RuntimeError", "HTTPException"]
    assert values[0]["value"] == SECRET
    assert all(leak in json.dumps(values, default=str) for leak in LEAKS)  # what the check looks for


async def test_a_run_no_provider_answers_sends_sentry_no_cause(app_for, autonomous, stand_in, raised):
    stand_in.error = ProviderError(SECRET)
    client = app_for()

    response = await send(client, "trigger")

    assert response.status_code == 503, response.text
    assert len(raised) == 1
    assert_sentry_gets_the_answer_alone(raised[0], 503)


def _unusable_answer(autonomous) -> Exception:
    """An agent's answer the pipeline could not use, raised from what the answer said."""
    try:
        try:
            raise ValueError(f"1 validation error for AnalystOutput: input_value={SECRET!r}")
        except ValueError as cause:
            raise autonomous.AgentResponseError("analyst", "the answer did not match the contract") from cause
    except autonomous.AgentResponseError as error:
        return error


async def test_an_unusable_answer_is_a_502_that_sends_sentry_no_cause(app_for, autonomous, stand_in, raised):
    stand_in.error = _unusable_answer(autonomous)
    assert stand_in.error.__cause__ is not None  # what the answer said is chained to it
    client = app_for()

    response = await send(client, "trigger")

    assert response.status_code == 502, response.text
    assert not any(leak in response.text for leak in LEAKS)
    assert len(raised) == 1
    assert_sentry_gets_the_answer_alone(raised[0], 502)


@pytest.mark.parametrize("route", ROUTES)
async def test_a_pipeline_that_cannot_be_built_is_a_503_that_sends_sentry_no_cause(
    app_for, autonomous, rate_limit, merchant, monkeypatch, raised, route
):
    class Unbuildable:
        def __init__(self):
            raise RuntimeError(SECRET)

    monkeypatch.setattr(autonomous, "AutonomousOrchestrator", Unbuildable)
    monkeypatch.setattr(autonomous, "_orchestrator", None)
    client = app_for()

    response = await send(client, route)

    assert response.status_code == 503, response.text
    assert response.json()["detail"] == PIPELINE_UNAVAILABLE
    assert len(raised) == 1
    assert_sentry_gets_the_answer_alone(raised[0], 503)
    assert_nothing_spent(rate_limit, merchant.id)
