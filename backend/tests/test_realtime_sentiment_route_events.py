"""
Realtime WebSocket events from POST /api/v1/sentiment/analyze/{product_id} and .../bulk.

Through the real route (loaded from its file, behind the real rate limiter):

  * a saved analysis sends one sentiment_update on the product's sentiment channel,
    scoped to the signed-in owner, after the commit; its analyzed_by names the analyzer
    ("vader", "gemini" or "openai"), not where the text came from (fixed 2026-12-10: the
    single-text route sent the request's source, e.g. "reddit");
  * a bulk request sends one event for the whole request (its last row and how many rows
    it saved), not one per row; an empty one, or one for an unknown product, sends none;
  * a publish that fails or hangs never fails or holds up the request.

Replaced: the database session (a stand-in that hands the route the product and records
what it is given), who is signed in, the analyzer (get_sentiment_result) and
core.websocket._publish_best_effort / core.ws_bridge.publish. Nothing leaves the process.

The route module is imported from the real settings, like tests/test_competitor_scrape_route.py
does: run with test values in the environment and without backend/.env, as CI does.
"""

import asyncio
import contextlib
import importlib
import importlib.util
import itertools
import json
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from slowapi.errors import RateLimitExceeded

# The first test pays for importing the models, the database layer and the services.
pytestmark = pytest.mark.timeout(180)

ROUTE_FILE = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "sentiment" / "analysis.py"


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: the route is loaded on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: the route is loaded on the real core.logging."""


# Everything first-party except models.*: a SQLModel table can be defined only once per
# process, so the table modules that are already imported are reused.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {name: module for name, module in sys.modules.items() if name.split(".", 1)[0] in _APPLICATION_PACKAGES}


@pytest.fixture(scope="module")
def route():
    """analysis.py on freshly imported application modules (other test files' copies may hold their stand-ins)."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost. Not
        # here, whatever the environment says: without Redis it uses its memory store.
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            rate_limit = importlib.import_module("core.rate_limit")
        spec = importlib.util.spec_from_file_location("realtime_sentiment_route_tests_analysis", ROUTE_FILE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield SimpleNamespace(
            analysis=module,
            rate_limit=rate_limit,
            websocket=importlib.import_module("core.websocket"),
            ws_bridge=importlib.import_module("core.ws_bridge"),
            Product=importlib.import_module("models.product").Product,
        )
    finally:
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


class Session:
    """Stands in for the request's AsyncSession: the route's SELECT gets `product`; commits go in `log`."""

    def __init__(self, product, log):
        self.product = product
        self.log = log
        self.added: list = []
        self.commits = 0

    async def execute(self, statement):
        return SimpleNamespace(scalar_one_or_none=lambda: self.product)

    def add(self, obj) -> None:
        self.added.append(obj)

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1
        self.log.append("commit")

    async def refresh(self, obj) -> None:
        return None


def analysis(score, label, positive, negative, neutral):
    """What get_sentiment_result() returns for a VADER-only analysis."""
    return {
        "score": score,
        "label": label,
        "confidence": 0.9,
        "emotions": {"positive": positive, "negative": negative, "neutral": neutral},
        "topics": [],
        "is_sarcastic": False,
        "ai_powered": False,
        "sources_used": ["vader"],
    }


LOVE_IT = analysis(0.8, "positive", 0.7, 0.0, 0.3)
HATE_IT = analysis(-0.6, "negative", 0.0, 0.6, 0.4)
MEH = analysis(0.05, "neutral", 0.1, 0.05, 0.85)


def by_ai(result, model):
    """What get_sentiment_result(use_ai=True) returns when `model` analyzed the text."""
    return {**result, "ai_powered": True, "sources_used": ["vader", model, "trust_scoring"]}


@pytest.fixture
def owner():
    return SimpleNamespace(id=uuid.uuid4())


@pytest.fixture
def product(route, owner):
    return route.Product(user_id=owner.id, name="Widget", sku="W-1")


@pytest.fixture
def log():
    """What happened, in order: "commit" for each commit, "publish" for each envelope."""
    return []


@pytest.fixture
def sent(route, log):
    """The envelopes the broadcast helpers hand to the Redis bridge."""
    envelopes = []

    async def publish(envelope):
        envelopes.append(envelope)
        log.append("publish")

    with patch.object(route.websocket, "_publish_best_effort", publish):
        yield envelopes


@pytest.fixture
async def post(route, owner, log):
    """
    post(path, body, product, analyses) -> (response, Session): POST to the analysis routes as `owner`. Without
    `analyses` the texts are analyzed for real.
    """
    clients = []

    async def call(path, body, product, analyses=None):
        session = Session(product, log)
        app = FastAPI()
        app.state.limiter = route.rate_limit.limiter
        app.add_exception_handler(RateLimitExceeded, route.rate_limit.rate_limit_exceeded_handler)
        app.include_router(route.analysis.router, prefix="/api/v1/sentiment")
        app.dependency_overrides[route.analysis.get_session] = lambda: session
        app.dependency_overrides[route.analysis.get_current_user] = lambda: owner
        route.rate_limit.limiter.reset()
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="https://api.actualprice.test"
        )
        clients.append(client)
        prepared = contextlib.nullcontext()
        if analyses is not None:
            prepared = patch.object(route.analysis, "get_sentiment_result", AsyncMock(side_effect=analyses))
        with prepared:
            response = await client.post(path, json=body)
        return response, session

    yield call
    for client in clients:
        await client.aclose()
    route.rate_limit.limiter.reset()


def sentiment_update(product_id, owner_id, data):
    return {
        "method": "broadcast_sentiment",
        "kwargs": {
            "product_id": str(product_id),
            "message": {"type": "sentiment_update", "product_id": str(product_id), "data": data},
            "user_id": str(owner_id),
        },
    }


async def test_a_saved_analysis_sends_one_sentiment_update_to_the_owner_after_the_commit(
    post, sent, log, owner, product
):
    response, session = await post(
        f"/api/v1/sentiment/analyze/{product.id}", {"text": "Love it", "source": "reddit"}, product, [LOVE_IT]
    )

    assert response.status_code == 200
    [row] = session.added
    assert sent == [
        sentiment_update(
            product.id,
            owner.id,
            {
                "sentiment_id": str(row.id),
                "sentiment_score": 0.8,
                "sentiment_label": "positive",
                "confidence": 0.9,
                "emotions": {"positive": 0.7, "negative": 0.0, "neutral": 0.3},
                "topics": [],
                "analyzed_by": "vader",
                "count": 1,
            },
        )
    ]
    assert json.loads(json.dumps(sent[0])) == sent[0]
    assert log == ["commit", "commit", "publish"]  # the first gives the connection back before the analysis
    assert row.source == "reddit"  # the row keeps where the text came from
    assert (row.sentiment_label, row.confidence, row.analyzer) == ("positive", 0.9, "vader")


@pytest.mark.parametrize("model", ["gemini", "openai"])
@pytest.mark.parametrize("suffix", ["", "/bulk"])
async def test_an_ai_analysis_is_reported_as_analyzed_by_the_model(post, sent, product, model, suffix):
    body = {"items": [{"text": "Love it"}]} if suffix else {"text": "Love it", "source": "reddit"}

    response, session = await post(
        f"/api/v1/sentiment/analyze/{product.id}{suffix}?use_ai=true", body, product, [by_ai(LOVE_IT, model)]
    )

    assert response.status_code == 200
    [row] = session.added
    assert (row.source, row.analyzer) == (model, model)
    assert (row.sentiment_label, row.confidence) == ("positive", 0.9)  # as answered (BUG-392)
    assert sent[0]["kwargs"]["message"]["data"]["analyzed_by"] == model


async def test_a_bulk_request_sends_one_event_with_its_last_row_and_the_count(post, sent, log, owner, product):
    items = [{"text": "Love it"}, {"text": "Hate it"}, {"text": "Meh"}]

    response, session = await post(
        f"/api/v1/sentiment/analyze/{product.id}/bulk", {"items": items}, product, [LOVE_IT, HATE_IT, MEH]
    )

    assert response.status_code == 200
    assert response.json()["count"] == 3
    assert len(session.added) == 3
    assert sent == [
        sentiment_update(
            product.id,
            owner.id,
            {
                "sentiment_id": str(session.added[-1].id),
                "sentiment_score": 0.05,
                "sentiment_label": "neutral",
                "confidence": 0.9,
                "emotions": {"positive": 0.1, "negative": 0.05, "neutral": 0.85},
                "topics": [],
                "analyzed_by": "vader",
                "count": 3,
            },
        )
    ]
    assert json.loads(json.dumps(sent[0])) == sent[0]
    assert log[-2:] == ["commit", "publish"]


async def test_a_bulk_request_stores_where_each_text_came_from(post, sent, product):
    """The route took an item's source, author and address, and forgot them (BUG-1145)."""
    items = [
        {"text": "Love it", "source": "reddit", "author": "mia", "url": "https://forum.example/1"},
        {"text": "Hate it"},
        {"text": "Meh", "source": "twitter", "author": "sam"},
    ]

    response, session = await post(
        f"/api/v1/sentiment/analyze/{product.id}/bulk",
        {"items": items},
        product,
        [LOVE_IT, HATE_IT, by_ai(MEH, "gemini")],
    )

    assert response.status_code == 200
    assert [(row.source, row.analyzer, row.author, row.url) for row in session.added] == [
        ("reddit", "vader", "mia", "https://forum.example/1"),
        ("vader", "vader", None, None),
        ("gemini", "gemini", "sam", None),
    ]
    assert sent[0]["kwargs"]["message"]["data"]["analyzed_by"] == "gemini"


async def test_a_bulk_request_keeps_no_connection_while_it_analyzes(post, sent, log, product):
    """Fifteen at a time kept all there are, and nobody else could sign in (BUG-672)."""

    def analyses(text, _use_ai):
        log.append(text)
        return LOVE_IT

    items = [{"text": "Love it"}, {"text": "Hate it"}]
    await post(f"/api/v1/sentiment/analyze/{product.id}/bulk", {"items": items}, product, analyses)

    assert log == ["commit", "Love it", "Hate it", "commit", "publish"]


@pytest.mark.parametrize("query", ["", "?use_ai=true"], ids=["no-ai", "no-provider"])
@pytest.mark.parametrize("requests", [1, 10])
async def test_everybody_else_has_a_turn_between_two_texts_of_a_bulk_request(
    route, post, sent, product, requests, query
):
    """
    Nothing waits while a text is scored without a model, so all others waited for the last of 50 (BUG-672). With ten
    requests at once they waited for a text of each before every turn they had (BUG-677).
    """
    turns = 0
    at_each_text = []

    async def somebody_else():
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    def polarity_scores(_text):
        at_each_text.append(turns)
        return {"compound": 0.8, "pos": 0.7, "neg": 0.0, "neu": 0.3}

    path, body = f"/api/v1/sentiment/analyze/{product.id}/bulk{query}", {"items": [{"text": "Love it"}] * 5}
    other = asyncio.create_task(somebody_else())
    try:
        with (
            patch.object(route.analysis.sentiment_analyzer.analyzer, "polarity_scores", polarity_scores),
            patch.object(route.analysis.hybrid_sentiment_analyzer, "_ai_providers", lambda: (False, False)),
        ):
            answers = await asyncio.gather(*(post(path, body, product) for _ in range(requests)))
    finally:
        other.cancel()

    assert [response.status_code for response, _session in answers] == [200] * requests
    assert len(at_each_text) == 5 * requests
    # One turn while the place goes to the next text, and one by the sleep
    assert min(after - before for before, after in itertools.pairwise(at_each_text)) >= 2


async def test_a_slow_model_holds_up_no_other_text(route):
    """A text gives its place back before its model is asked, and gets it again when the model refuses (BUG-677)."""
    asked, refuses = asyncio.Event(), asyncio.Event()

    async def analyze(_text, use_ai):
        asked.set()
        await refuses.wait()
        raise route.analysis.RateLimitError("gemini")

    with patch.object(route.analysis.hybrid_sentiment_analyzer, "analyze", analyze):
        slow = asyncio.create_task(route.analysis.get_sentiment_result("Love it", use_ai=True))
        async with asyncio.timeout(30):
            await asked.wait()
            other = await route.analysis.get_sentiment_result("Hate it")
            refuses.set()
            result = await slow

    assert (other["label"], result["label"]) == ("very_negative", "very_positive")


async def test_a_request_that_is_gone_gives_its_place_back(route):
    """Cancelled while its text waits for its turn or has it, whenever that is: the next text is scored all the same."""
    place = route.analysis._ONE_TEXT
    had_its_turn = set()

    for rounds in range(8):
        first, gone, last = (asyncio.create_task(route.analysis.get_sentiment_result("Love it")) for _ in range(3))
        for _ in range(rounds):
            await asyncio.sleep(0)
        had_its_turn.add(gone in place.statistics().borrowers)
        gone.cancel()
        async with asyncio.timeout(30):
            assert [(await text)["label"] for text in (first, last)] == ["very_positive"] * 2

    assert had_its_turn == {False, True}
    assert place.statistics().borrowed_tokens == 0


async def test_a_text_is_analyzed_without_reading_the_word_list_again(route):
    vader = importlib.import_module("services.sentiment_analyzer").Vader
    with patch.object(vader, "__init__", side_effect=AssertionError("a second analyzer")):
        result = await route.analysis.get_sentiment_result("Love it")

    assert (result["label"], result["sources_used"]) == ("very_positive", ["vader"])


async def test_an_empty_bulk_request_sends_nothing(post, sent, product):
    response, _session = await post(f"/api/v1/sentiment/analyze/{product.id}/bulk", {"items": []}, product, [])

    assert response.status_code == 200
    assert sent == []


@pytest.mark.parametrize("suffix", ["", "/bulk"])
async def test_an_unknown_product_sends_nothing(post, sent, suffix):
    body = {"items": [{"text": "Love it"}]} if suffix else {"text": "Love it"}

    response, session = await post(f"/api/v1/sentiment/analyze/{uuid.uuid4()}{suffix}", body, None, [LOVE_IT])

    assert response.status_code == 404
    assert session.commits == 0
    assert sent == []


@pytest.mark.parametrize("suffix", ["", "/bulk"])
async def test_a_failing_redis_does_not_fail_the_request(route, post, product, suffix):
    body = {"items": [{"text": "Love it"}]} if suffix else {"text": "Love it"}

    with patch.object(route.ws_bridge, "publish", AsyncMock(side_effect=ConnectionError("Redis is down"))) as publish:
        response, session = await post(f"/api/v1/sentiment/analyze/{product.id}{suffix}", body, product, [LOVE_IT])

    publish.assert_awaited_once()
    assert response.status_code == 200
    assert session.commits == 2


async def test_a_hung_redis_holds_the_request_up_for_the_bound_at_most(route, post, product):
    async def hang(envelope):
        await asyncio.Event().wait()

    with (
        patch.object(route.analysis, "_BROADCAST_TIMEOUT_SECONDS", 0.05),
        patch.object(route.ws_bridge, "publish", hang),
    ):
        started = time.monotonic()
        response, session = await post(
            f"/api/v1/sentiment/analyze/{product.id}", {"text": "Love it"}, product, [LOVE_IT]
        )
        elapsed = time.monotonic() - started

    assert response.status_code == 200
    assert session.commits == 2
    assert elapsed < 1.0
