"""
The review fixes of 2026-12-21 to the AI spend change: what a request costs, and what an answer
says about the model.

  * services/ai_trend_analysis/analyzer.py and api/v1/routes/trend_analysis.py: the four trend
    analyses count the call against the caller's AI call budget right before the model is asked
    (the analyzer's before_model_call), no longer before the analysis starts. An opportunity for
    a product that is not the caller's (404) and an analysis of an account without products ask
    no model, and cost nothing now. With the budget spent, the analysis stops with the 429 before
    the model is asked. The routes refuse a spent budget before the analysis reads anything
    (core.rate_limit.check_ai_call_budget, which counts nothing): an analysis reads the
    account's data, with no LIMIT, before it knows whether it will ask the model.
  * api/v1/routes/alerts/crisis_detection.py: the scan's own ai_powered, the AI Powered badge of
    the alerts page's card, says whether the model wrote at least one of its summaries. It said
    whether a provider was configured, so a scan whose summaries were all written without the
    model (budget spent, provider failing) still showed the badge.
  * api/v1/routes/products.py, POST /products/{id}/generate-description: a stored product's
    description and keywords have no length limit, and went into the prompt whole: one unit of the
    budget could carry a prompt of any size. The prompt gets at most 4,000 characters of the
    description and 20 keywords of at most 100 characters. Its 500 is raised `from None`: Sentry
    captures a 5xx HTTPException with its chain of causes, and ai_generator chains the
    provider's error, whose text can quote the prompt.

Checked as test_ai_spend_routes.py checks the change itself: through the real route modules on
the real core.rate_limit (its in-memory storage), answered by the production exception handlers.
The trend analyses run the real AITrendAnalyzer, with two stand-ins where it looks them up: its
data collector (no database: each query answers what the real one answers when there is nothing
for the user, the products excepted) and its model client, ai_clients, which counts its calls.

Found by these tests, and fixed with them (2026-12-21): /insight answered an account without
products with 500, not with its placeholder. generate_insight handed parse_insight_response a
keyword the parser does not take (mentions_count=, where its parameter is data_points), and so
did its placeholder for a model client that raises. TestTheInsightPlaceholders.

The budgets' moving windows: test_ai_budgets.py. The autonomous routes' empty category and their
failure log: test_ai_spend_autonomous.py and tests/test_autonomous_orchestrator.py.

Nothing is sent over the network.
"""

import importlib
import inspect
import json
import logging
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from sentry_sdk.consts import DEFAULT_OPTIONS
from sentry_sdk.utils import exceptions_from_error_tuple
from slowapi.errors import RateLimitExceeded
from sqlalchemy.exc import SQLAlchemyError

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

# The first test pays for importing every route module and what they import.
pytestmark = pytest.mark.timeout(300)

BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL

RATE_LIMITED = "Too many requests. Please try again later."
PIPELINE_RUNS = 5  # AI_PIPELINE_RATE_LIMIT, a minute
MODEL_CALLS = 30  # AI_CALL_RATE_LIMIT, a minute

# What a failing provider raises: nothing of it may reach a client.
SECRET = 'provider said: "quota exceeded" for key sk-live-0000 on prompt <merchant data>'


# ---------------------------------------------------------------------------
# The application (as in test_ai_spend_routes.py)
# ---------------------------------------------------------------------------

_ROUTE_MODULES = {
    "trend_analysis": "trend_analysis",
    "products": "products",
    "alerts": "alerts.crisis_detection",
}

# Where the application mounts a router that has no prefix of its own.
_PREFIX = {"alerts": "/api/v1/alerts"}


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
    app_for("trend_analysis", overrides=None) -> a client of an app with that route module's
    router mounted where the application mounts it, answered by the production exception
    handlers (registered as main.py registers them), the database a SQLite session, and the
    merchant signed in.
    """
    handlers = importlib.import_module("core.exception_handlers")
    get_session = importlib.import_module("db.session").get_session
    get_current_user = importlib.import_module("core.deps").get_current_user
    clients = []

    def build(key, overrides=None):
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


def assert_sentry_gets_the_answer_alone(exc: HTTPException):
    """
    What Sentry's SDK sends of it: the exception and each cause it follows, as its FastAPI
    integration does for a 5xx HTTPException, without local variables, as core/sentry.py sets
    it. Here no cause, and nothing of a provider's text.
    """
    options = {**DEFAULT_OPTIONS, "include_local_variables": False}
    values = exceptions_from_error_tuple((type(exc), exc, exc.__traceback__), options)
    assert [value["type"] for value in values] == ["HTTPException"], values
    assert not any(leak in json.dumps(values, default=str) for leak in ("sk-live", "quota exceeded", "merchant data"))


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


# ---------------------------------------------------------------------------
# Trend analysis: the real analyzer, with its data and its model replaced
# ---------------------------------------------------------------------------


def _collector_class(products: list, lookups: list) -> type:
    """
    A stand-in for services.ai_trend_analysis.data_collector.DataCollector. Each query answers
    what the real one answers when the database holds nothing for the user, except get_products:
    the products of `products` the real query finds (the user's own; of those, the ids asked
    for), with the user it was asked for written in `lookups`. It reads no database.
    """

    class Collector:
        def __init__(self, db):
            self.db = db

        async def get_products(self, user_id, product_ids=None):
            lookups.append(str(user_id))
            return [
                product
                for product in products
                if str(product.user_id) == str(user_id) and (not product_ids or str(product.id) in product_ids)
            ]

        async def get_min_margin_percent(self, user_id):
            return Decimal("10.0")

        async def get_currencies(self, products):
            return {}

        async def get_sentiment_history(self, user_id, days, product_ids=None):
            return []

        async def get_product_scores(self, product_id, days):
            return []

        async def get_mentions_summary(self, user_id, days, product_ids=None):
            return []

        async def get_product_mentions(self, product_id, days):
            return []

        async def get_negative_mentions(self, user_id, days):
            return []

        async def get_competitor_data(self, user_id, product_ids=None):
            return []

        async def get_current_alerts(self, user_id):
            return []

        async def get_sentiment_drops(self, user_id, days):
            return []

        async def get_recent_competitor_activities(self, user_id, days=1, product_ids=None):
            return []

    return Collector


class Model:
    """
    Stands in for ai_clients, the analyzer's model client: each call is written in `order` as
    "model", and answered with an empty JSON object by "gemini" (the analyzer's parsers fill in
    their defaults).
    """

    def __init__(self, order: list[str]):
        self.order = order
        self.calls = 0

    async def call(self, system_prompt: str, user_prompt: str, use_model: str = "openai") -> tuple[dict, str]:
        self.calls += 1
        self.order.append("model")
        return {}, "gemini"

    def asked(self) -> int:
        return self.calls


@pytest.fixture
def analyzer_module(real_application_modules):
    return importlib.import_module("services.ai_trend_analysis.analyzer")


@pytest.fixture
def trend(analyzer_module, routes, monkeypatch):
    """
    The analyzer's data collector and model client replaced, in the analyzer's module, where it
    looks them up. trend.products: what the collector finds (none: an account without products);
    trend.lookups: the users whose products it was asked for; trend.model: the model;
    trend.order: in which order the analyzer's transaction ended ("commit"), the budget was
    charged ("charge", by trend.charge, a before_model_call) and the model asked ("model").
    """
    assert routes.trend_analysis.AITrendAnalyzer is analyzer_module.AITrendAnalyzer  # the routes run the real one
    products: list = []
    lookups: list[str] = []
    order: list[str] = []
    model = Model(order)
    monkeypatch.setattr(analyzer_module, "DataCollector", _collector_class(products, lookups))
    monkeypatch.setattr(analyzer_module, "ai_clients", model)
    return SimpleNamespace(
        products=products, lookups=lookups, model=model, order=order, charge=lambda: order.append("charge")
    )


@pytest.fixture
def analyzer(analyzer_module, trend, untouched_db):
    """
    The real AITrendAnalyzer, on a session that fails the test if anything is asked of it but the
    commit that gives its connection back before the model is asked (BUG-722).
    """

    async def commit():
        trend.order.append("commit")

    untouched_db.commit = commit
    yield analyzer_module.AITrendAnalyzer(untouched_db)
    assert untouched_db.used == []


def a_product(owner) -> SimpleNamespace:
    """A product with what the analyzer reads of one (models/product.py)."""
    return SimpleNamespace(
        id=uuid4(),
        user_id=owner,
        name="Serum",
        category="Skin care",
        base_price=Decimal("40.00"),
        current_price=Decimal("40.00"),
        min_price=None,
        max_price=None,
        cost=None,
    )


ANALYSES = ["analyze", "get_product_opportunity", "detect_risks", "generate_insight"]


async def run_analysis(analyzer, analysis: str, user_id, product_id, before_model_call):
    """One of the analyzer's four analyses, called by keyword as its route calls it."""
    if analysis == "get_product_opportunity":
        return await analyzer.get_product_opportunity(
            user_id=str(user_id), product_id=str(product_id), before_model_call=before_model_call
        )
    return await getattr(analyzer, analysis)(user_id=str(user_id), before_model_call=before_model_call)


def test_the_stand_in_collector_has_the_queries_of_the_real_one(real_application_modules):
    """The same queries, with the same parameters: the analyzer would find a query the stand-in lacks."""
    real = importlib.import_module("services.ai_trend_analysis.data_collector").DataCollector
    stand_in = _collector_class([], [])

    def queries(cls) -> dict:
        return {
            name: [(parameter.name, parameter.default) for parameter in inspect.signature(method).parameters.values()]
            for name, method in inspect.getmembers(cls, inspect.iscoroutinefunction)
            if not name.startswith("_")
        }

    assert queries(stand_in) == queries(real)


class TestTheAnalyzerChargesRightBeforeTheModel:
    """Fix 2: before_model_call is called once, right before the model, and only when it is asked."""

    @pytest.mark.parametrize("analysis", ["analyze", "detect_risks", "generate_insight"])
    async def test_without_products_neither_the_budget_nor_the_model_is_asked(self, analyzer, trend, analysis):
        user = uuid4()

        await run_analysis(analyzer, analysis, user, None, trend.charge)

        assert trend.lookups == [str(user)]  # it looked for the user's products, and found none
        assert trend.order == []

    @pytest.mark.parametrize("whose", ["someone-elses", "nobodys"])
    async def test_an_opportunity_for_a_product_not_found_raises_before_either_is_asked(self, analyzer, trend, whose):
        product = a_product(owner=uuid4())
        if whose == "someone-elses":
            trend.products.append(product)
        caller = uuid4()

        with pytest.raises(ValueError, match="not found"):
            await run_analysis(analyzer, "get_product_opportunity", caller, product.id, trend.charge)

        assert trend.lookups == [str(caller)]
        assert trend.order == []

    @pytest.mark.parametrize("analysis", ANALYSES)
    async def test_with_a_product_the_budget_is_charged_once_right_before_the_model(self, analyzer, trend, analysis):
        user = uuid4()
        product = a_product(owner=user)
        trend.products.append(product)

        await run_analysis(analyzer, analysis, user, product.id, trend.charge)

        assert trend.order == ["commit", "charge", "model"]

    @pytest.mark.parametrize("analysis", ANALYSES)
    async def test_a_spent_budget_ends_the_analysis_before_the_model_is_asked(self, analyzer, trend, analysis):
        """The charge is outside the analyzer's own try around the model call, which would answer a fallback."""
        user = uuid4()
        product = a_product(owner=user)
        trend.products.append(product)
        refusal = HTTPException(status_code=429, detail=RATE_LIMITED, headers={"Retry-After": "12"})

        def spent():
            trend.order.append("charge")
            raise refusal

        with pytest.raises(HTTPException) as caught:
            await run_analysis(analyzer, analysis, user, product.id, spent)

        assert caught.value is refusal
        assert trend.order == ["commit", "charge"]
        assert trend.model.asked() == 0


class TestTheInsightPlaceholders:
    """
    generate_insight's two answers without the model: an account without products, and a model
    client that raises. Both passed parse_insight_response a keyword it does not take (a
    TypeError). An account without products got a 500 of /insight for it; no request reaches the
    other one, since ai_clients.call answers a failed call with its own fallback.
    """

    async def test_an_account_without_products_gets_the_no_data_placeholder(self, analyzer, trend):
        insight = await analyzer.generate_insight(user_id=str(uuid4()))

        assert insight.title == "No Data Available"
        assert insight.data_points_analyzed == 0
        assert insight.model_used == "openai"  # the use_model it was asked with (the default)
        assert trend.model.asked() == 0

    async def test_a_model_client_that_raises_gets_the_unavailable_placeholder(self, analyzer, trend):
        user = uuid4()
        trend.products.append(a_product(owner=user))

        async def failing_call(system_prompt, user_prompt, use_model="openai"):
            trend.order.append("model")
            raise RuntimeError("the model client failed")

        trend.model.call = failing_call

        insight = await analyzer.generate_insight(user_id=str(user), before_model_call=trend.charge)

        assert insight.title == "Analysis Unavailable"
        assert insight.model_used == "fallback"
        assert insight.data_points_analyzed == 0  # the mentions the stand-in collector finds: none
        assert trend.order == ["commit", "charge", "model"]


TREND = "/api/v1/trend-analysis"


async def trend_request(client, analysis: str, product_id=None):
    """The route of an analysis ("analyze", "opportunity", "risks", "insight"), with its defaults."""
    if analysis == "analyze":
        return await client.post(f"{TREND}/analyze", json={})
    if analysis == "opportunity":
        return await client.post(f"{TREND}/opportunity/{product_id}")
    return await client.post(f"{TREND}/{analysis}")


class TestTheTrendRoutesCountOnlyWhatAsksTheModel:
    """Fix 3: the routes no longer count the call up front; the analyzer counts it."""

    @pytest.mark.parametrize("whose", ["someone-elses", "nobodys"])
    async def test_an_opportunity_for_a_product_that_is_not_the_callers_is_a_404_that_costs_nothing(
        self, app_for, rate_limit, merchant, trend, whose
    ):
        product = a_product(owner=uuid4())
        if whose == "someone-elses":
            trend.products.append(product)
        client = app_for("trend_analysis")

        response = await trend_request(client, "opportunity", product.id)

        assert response.status_code == 404, response.text
        assert trend.lookups == [str(merchant.id)]  # the analyzer's own lookup, of the caller's products
        assert trend.model.asked() == 0
        assert_nothing_spent(rate_limit, merchant.id)

    @pytest.mark.parametrize("analysis", ["analyze", "risks", "insight"])
    async def test_an_analysis_of_an_account_without_products_costs_nothing(
        self, app_for, rate_limit, merchant, trend, analysis
    ):
        """What it answers: the next test."""
        client = app_for("trend_analysis")

        await trend_request(client, analysis)

        assert trend.lookups == [str(merchant.id)]  # the analysis ran, and found none of the caller's products
        assert trend.model.asked() == 0
        assert_nothing_spent(rate_limit, merchant.id)

    @pytest.mark.parametrize("analysis", ["analyze", "risks", "insight"])
    async def test_an_analysis_of_an_account_without_products_answers_200(self, app_for, trend, analysis):
        client = app_for("trend_analysis")

        response = await trend_request(client, analysis)

        assert response.status_code == 200, response.text
        if analysis == "insight":
            assert response.json()["title"] == "No Data Available"

    @pytest.mark.parametrize("analysis", ["analyze", "opportunity", "risks", "insight"])
    async def test_an_analysis_of_the_callers_product_is_one_call(self, app_for, rate_limit, merchant, trend, analysis):
        product = a_product(owner=merchant.id)
        trend.products.append(product)
        client = app_for("trend_analysis")

        response = await trend_request(client, analysis, product.id)

        assert response.status_code == 200, response.text
        assert trend.model.asked() == 1
        assert pipeline_runs_left(rate_limit, merchant.id) == PIPELINE_RUNS
        assert model_calls_left(rate_limit, merchant.id) == MODEL_CALLS - 1

    @pytest.mark.parametrize(
        ("analysis", "answer", "text", "line"),
        [
            (
                "analyze",
                {"recommended_actions": [{"do": "sk-live-0000"}, "Raise the price", {"do": "sk-live-0000"}]},
                "Failed to run the trend analysis.",
                "Trend analysis for user {user}: the result does not fit the response (recommended_actions)",
            ),
            (
                "analyze",
                {"predictions": [{"predicted_change": float("nan"), "reasoning": "sk-live-0000"}]},
                "Failed to run the trend analysis.",
                "Trend analysis for user {user}: the result does not fit the response (predictions.predicted_change)",
            ),
            (
                "opportunity",
                {"risks": [{"risk": "sk-live-0000"}]},
                "Failed to analyze the product's pricing opportunity.",
                "Opportunity analysis for product {product}: the result does not fit the response (triggers)",
            ),
            (
                "risks",
                {"risks": [{"title": {"text": "sk-live-0000"}}]},
                "Failed to detect risks.",
                "Risk detection for user {user}: the result does not fit the response (title)",
            ),
            (
                "insight",
                {"title": ["sk-live-0000"], "summary": {"text": "sk-live-0000"}},
                "Failed to generate the market insight.",
                "Insight generation for user {user}: the result does not fit the response (summary, title)",
            ),
        ],
        ids=["analyze", "analyze-nan", "opportunity", "risks", "insight"],
    )
    async def test_an_answer_that_does_not_fit_the_response_is_a_500_that_quotes_nothing(
        self, app_for, rate_limit, merchant, trend, raised, caplog, analysis, answer, text, line
    ):
        """
        FIX (2026-12-23): a model that answers with an object where the response takes a text.
        pydantic's error quotes the answer (short enough here to be quoted whole). /opportunity
        sent it to the caller, as a 404: a ValidationError is a ValueError, and so was the
        missing product. The other three logged it, and Sentry got it as the 500's cause. A NaN
        passed, and failed only when the answer was written, after the route had returned.
        """
        product = a_product(owner=merchant.id)
        trend.products.append(product)
        trend.model.call = AsyncMock(return_value=(answer, "gemini"))
        client = app_for("trend_analysis")
        caplog.set_level(logging.DEBUG)

        response = await trend_request(client, analysis, product.id)

        assert response.status_code == 500, response.text
        assert response.json()["detail"] == text
        assert "sk-live-0000" not in response.text
        errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
        assert errors == [line.format(user=merchant.id, product=product.id)]
        assert "sk-live-0000" not in caplog.text
        assert [type(exc.__cause__) for exc in raised] == [type(None)]
        assert_sentry_gets_the_answer_alone(raised[0])
        assert model_calls_left(rate_limit, merchant.id) == MODEL_CALLS - 1  # the model was asked

    async def test_an_answer_the_parser_cannot_read_is_a_500_and_not_a_missing_product(
        self, app_for, merchant, trend, caplog
    ):
        """json reads NaN, and timedelta refuses it with a ValueError: a 404 until 2026-12-23, and no log line."""
        product = a_product(owner=merchant.id)
        trend.products.append(product)
        trend.model.call = AsyncMock(return_value=({"timing": {"optimal_window_days": float("nan")}}, "gemini"))
        client = app_for("trend_analysis")

        response = await trend_request(client, "opportunity", product.id)

        assert response.status_code == 500, response.text
        assert response.json()["detail"] == "Failed to analyze the product's pricing opportunity."
        errors = [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]
        assert errors == [f"Opportunity analysis failed for product {product.id}"]

    @pytest.mark.parametrize("analysis", ["analyze", "opportunity", "risks", "insight"])
    async def test_with_the_budget_spent_an_analysis_is_refused_before_it_reads_anything(
        self, app_for, rate_limit, merchant, trend, analysis
    ):
        """
        The route checks the budget before the analysis starts (check_ai_call_budget): the
        analysis reads the account's data, with no LIMIT, before it knows whether it will ask the
        model, and a client at 429 repeated those reads. (The analyzer's own refusal, right
        before the model: TestTheAnalyzerChargesRightBeforeTheModel.)
        """
        product = a_product(owner=merchant.id)
        trend.products.append(product)
        client = app_for("trend_analysis")
        model_calls_left(rate_limit, merchant.id)

        response = await trend_request(client, analysis, product.id)

        assert_refused(response)
        assert trend.lookups == []  # not even the caller's products were looked up
        assert trend.model.asked() == 0

    @pytest.mark.parametrize("analysis", ["analyze", "opportunity", "risks", "insight"])
    async def test_with_one_call_left_an_analysis_gets_it(self, app_for, rate_limit, merchant, trend, analysis):
        """The check before the analysis takes nothing: the analysis counts the last call itself."""
        product = a_product(owner=merchant.id)
        trend.products.append(product)
        client = app_for("trend_analysis")
        assert rate_limit.grant_ai_calls(merchant.id, MODEL_CALLS - 1) == MODEL_CALLS - 1

        response = await trend_request(client, analysis, product.id)

        assert response.status_code == 200, response.text
        assert trend.model.asked() == 1
        assert model_calls_left(rate_limit, merchant.id) == 0


# ---------------------------------------------------------------------------
# The crisis scan: called as test_ai_spend_routes.py calls it
# ---------------------------------------------------------------------------


@pytest.fixture
def ai(monkeypatch, real_application_modules):
    """services.ai_generator's singleton, available, with its text methods replaced by mocks."""
    generator = importlib.import_module("services.ai_generator").ai_generator
    monkeypatch.setattr(generator, "is_available", lambda: True)
    description = AsyncMock(
        return_value={
            "description": "A serum.",
            "seo_title": "Serum",
            "meta_description": "A serum for the night.",
            "suggested_keywords": ["serum"],
        }
    )
    text = AsyncMock()
    monkeypatch.setattr(generator, "generate_product_description", description)
    monkeypatch.setattr(generator, "generate_text", text)
    return SimpleNamespace(generator=generator, description=description, text=text)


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


CRISIS_JSON = json.dumps({"summary": "Reports of breakage.", "actions": ["Reply to reviews", "Check the batch"]})

RECENT_SCORE = Decimal("-0.2")  # a negative mention (below -0.1), and no crisis on its own (not below -0.3)
MENTIONS = 10  # in each of the two periods: with fewer the scan gives no verdict


def _scan_session(drops: list[float]):
    """
    One product per drop, "Product 1" first: MENTIONS recent ones at RECENT_SCORE, with a text, and
    as many of the period before, higher by the drop. A drop of 0.4 or more is critical, of
    0.25 or more a warning, of 0.2 or more a watch (the scan's threshold in these tests).
    """
    products = [SimpleNamespace(id=uuid4(), name=f"Product {number}") for number in range(1, len(drops) + 1)]
    recent, previous = [], []
    for number, (product, drop) in enumerate(zip(products, drops, strict=True), start=1):
        text = f"Complaint about product {number}"
        recent += [SimpleNamespace(product_id=product.id, compound_score=RECENT_SCORE, raw_text=text)] * MENTIONS
        before = RECENT_SCORE + Decimal(str(drop))
        previous += [SimpleNamespace(product_id=product.id, compound_score=before, raw_text="Fine")] * MENTIONS
    return _Session(products, recent, previous)


async def _scan(routes, user, session):
    return await routes.alerts.detect_sentiment_crises(
        request=None, hours=24, threshold=0.2, session=session, current_user=user
    )


class TestTheScanSaysWhetherTheModelWroteASummary:
    """Fix 4: the scan's ai_powered is whether any alert's summary is the model's, not is_available()."""

    async def test_a_scan_without_products_is_not_ai_powered(self, routes, rate_limit, ai):
        user = SimpleNamespace(id=uuid4())

        response = await _scan(routes, user, _Session([]))

        assert (response.crises_detected, response.ai_powered) == (0, False)
        assert ai.text.await_count == 0
        assert_nothing_spent(rate_limit, user.id)

    @pytest.mark.parametrize("why", ["budget-spent", "provider-fails"])
    async def test_a_scan_whose_summaries_were_all_written_without_the_model_is_not_ai_powered(
        self, routes, rate_limit, ai, why
    ):
        user = SimpleNamespace(id=uuid4())
        if why == "budget-spent":
            ai.text.return_value = (CRISIS_JSON, "gemini")
            model_calls_left(rate_limit, user.id)
        else:
            ai.text.side_effect = RuntimeError(SECRET)

        response = await _scan(routes, user, _scan_session([0.9, 0.8, 0.7]))

        assert response.crises_detected == 3
        assert [alert.ai_powered for alert in response.alerts] == [False, False, False]
        assert response.ai_powered is False
        assert ai.text.await_count == (0 if why == "budget-spent" else 3)

    async def test_a_scan_with_one_summary_by_the_model_is_ai_powered(self, routes, rate_limit, ai):
        ai.text.return_value = (CRISIS_JSON, "gemini")
        user = SimpleNamespace(id=uuid4())
        rate_limit.grant_ai_calls(user.id, MODEL_CALLS - 1)  # one call left

        response = await _scan(routes, user, _scan_session([0.9, 0.8, 0.7]))

        assert [alert.ai_powered for alert in response.alerts] == [True, False, False]
        assert response.alerts[0].ai_summary == "Reports of breakage."
        assert response.ai_powered is True


# ---------------------------------------------------------------------------
# Generate-description: what the stored product puts into the prompt
# ---------------------------------------------------------------------------

DESCRIPTION = "/api/v1/products/{product_id}/generate-description"


@pytest.fixture
def stored(routes):
    """ProductService replaced: get_by_id finds the product the test stores in `stored.product`."""
    found = SimpleNamespace(product=None)

    async def get_by_id(product_id, user_id):
        return found.product

    service = SimpleNamespace(get_by_id=get_by_id)
    found.overrides = {routes.products.get_product_service: lambda: service}
    return found


def test_the_prompt_bounds(routes):
    """Changing a number is a decision: how large one budget unit's prompt can be."""
    products = routes.products
    assert products.PROMPT_DESCRIPTION_MAX_LENGTH == 4000
    assert (products.PROMPT_KEYWORDS_MAX, products.PROMPT_KEYWORD_MAX_LENGTH) == (20, 100)


async def test_a_long_description_and_many_long_keywords_reach_the_prompt_bounded(
    app_for, rate_limit, merchant, stored, ai
):
    description = "Night serum, 30 ml. " * 2_500
    keywords = [f"keyword {number:03d} " + "x" * 488 for number in range(100)]
    assert (len(description), len(keywords), {len(keyword) for keyword in keywords}) == (50_000, 100, {500})
    stored.product = SimpleNamespace(name="Serum", category="Skin care", description=description, keywords=keywords)
    client = app_for("products", overrides=stored.overrides)

    response = await client.post(DESCRIPTION.format(product_id=uuid4()), json={})

    assert response.status_code == 200, response.text
    asked = ai.description.await_args.kwargs
    assert asked["current_description"] == description[:4_000]
    assert asked["keywords"] == [keyword[:100] for keyword in keywords[:20]]
    assert [len(keyword) for keyword in asked["keywords"]] == [100] * 20
    assert (asked["name"], asked["category"]) == ("Serum", "Skin care")
    assert model_calls_left(rate_limit, merchant.id) == MODEL_CALLS - 1


@pytest.mark.parametrize(("description", "keywords"), [(None, None), ("", [])], ids=["none", "empty"])
async def test_a_product_without_a_description_or_keywords_gives_the_prompt_none_and_no_keywords(
    app_for, stored, ai, description, keywords
):
    stored.product = SimpleNamespace(name="Serum", category="Skin care", description=description, keywords=keywords)
    client = app_for("products", overrides=stored.overrides)

    response = await client.post(DESCRIPTION.format(product_id=uuid4()), json={})

    assert response.status_code == 200, response.text
    asked = ai.description.await_args.kwargs
    assert (asked["current_description"], asked["keywords"]) == (None, [])


def _provider_failure() -> ValueError:
    """What ai_generator raises when no provider answers: a fixed text, `from` the provider's error."""
    try:
        try:
            raise RuntimeError(SECRET)
        except RuntimeError as cause:
            raise ValueError("Failed to generate the product description.") from cause
    except ValueError as error:
        return error


async def test_a_failed_description_is_a_500_that_sends_sentry_no_cause(app_for, stored, ai, raised):
    ai.description.side_effect = _provider_failure()
    stored.product = SimpleNamespace(name="Serum", category="Skin care", description="", keywords=[])
    client = app_for("products", overrides=stored.overrides)

    response = await client.post(DESCRIPTION.format(product_id=uuid4()), json={})

    assert response.status_code == 500, response.text
    assert "sk-live" not in response.text
    assert len(raised) == 1
    assert_sentry_gets_the_answer_alone(raised[0])
