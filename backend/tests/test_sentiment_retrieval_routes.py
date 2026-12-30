"""
GET /api/v1/sentiment/{sentiment_id} and GET /api/v1/sentiment/product/{product_id},
through the real routes.

Both built the response with SentimentResponse.model_validate(row, from_attributes=True),
but the sentiments table kept only the four scores (compound, positive, negative,
neutral): no sentiment_score, label or confidence to read. Every call failed validation
and answered 500, and the product history worked only while it was empty. Pinned here:
both answer 200 with the score, the label and the confidence, and the history keeps its
pagination. Label, confidence and analyzer are the stored ones (BUG-392); only for a row
from before they were stored they are derived from the scores the way SentimentAnalyzer
derives them. The round trip through the analyze routes, on a real session:
tests/integration_security/test_sentiment_retrieval_ownership.py.

The route module is loaded from its file on the real settings (run with test values in
the environment and without backend/.env, as CI does). Replaced: the database session (a
stand-in that hands out prepared results) and who is signed in.

The stand-in ignores the statements it is given, so nothing here shows whose rows a query
selects. That one merchant cannot read or delete another's rows is tested on a real
session: tests/integration_security/test_sentiment_retrieval_ownership.py.
"""

import contextlib
import importlib
import importlib.util
import sys
import uuid
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI

# The first test pays for importing the models, the database layer and the services.
pytestmark = pytest.mark.timeout(180)

ROUTE_FILE = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "sentiment" / "retrieval.py"
MODULE_NAME = "sentiment_retrieval_tests_retrieval"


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
    """retrieval.py on freshly imported application modules (other test files' copies may hold their stand-ins)."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost. Not
        # here, whatever the environment says: without Redis it uses its memory store.
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            importlib.import_module("core.rate_limit")
        spec = importlib.util.spec_from_file_location(MODULE_NAME, ROUTE_FILE)
        module = importlib.util.module_from_spec(spec)
        # Registered while loaded: pydantic resolves PaginatedResponse[...] in its module.
        sys.modules[MODULE_NAME] = module
        spec.loader.exec_module(module)
        yield SimpleNamespace(
            retrieval=module,
            Sentiment=importlib.import_module("models.sentiment").Sentiment,
            SentimentAnalyzer=importlib.import_module("services.sentiment_analyzer").SentimentAnalyzer,
        )
    finally:
        sys.modules.pop(MODULE_NAME, None)
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


class Session:
    """Stands in for the request's AsyncSession: each execute() hands out the next prepared result."""

    def __init__(self, *results):
        self._results = list(results)

    async def execute(self, statement):
        return self._results.pop(0)


def one(row):
    return SimpleNamespace(scalar_one_or_none=lambda: row)


def count(total: int):
    return SimpleNamespace(scalar_one=lambda: total)


def rows(*records):
    return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: list(records)))


def stored(route, compound: str, positive: str, negative: str, neutral: str, source: str = "vader", **analysis):
    """A row; without `analysis` (sentiment_label, confidence, analyzer) one from before they were stored."""
    return route.Sentiment(
        product_id=uuid.uuid4(),
        source=source,
        raw_text="Love the new colour, shame about the price",
        compound_score=Decimal(compound),
        positive_score=Decimal(positive),
        negative_score=Decimal(negative),
        neutral_score=Decimal(neutral),
        **analysis,
    )


@pytest.fixture
async def get(route):
    """get(path, session) -> response: GET through the retrieval router, signed in as a merchant."""
    clients = []

    async def call(path: str, session: Session):
        app = FastAPI()
        app.include_router(route.retrieval.router, prefix="/api/v1/sentiment")
        app.dependency_overrides[route.retrieval.get_session] = lambda: session
        app.dependency_overrides[route.retrieval.get_current_user] = lambda: SimpleNamespace(id=uuid.uuid4())
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="https://api.actualprice.test"
        )
        clients.append(client)
        return await client.get(path)

    yield call
    for client in clients:
        await client.aclose()


@pytest.mark.asyncio
async def test_a_stored_record_is_read_back(route, get):
    record = stored(route, "0.637", "0.492", "0.000", "0.508")

    response = await get(f"/api/v1/sentiment/{record.id}", Session(one(record)))

    assert response.status_code == 200
    assert response.json() == {
        "sentiment_id": str(record.id),
        "text": "Love the new colour, shame about the price",
        "sentiment_score": 0.637,
        "sentiment_label": "very_positive",
        "confidence": 0.677,
        "emotions": {"positive": 0.492, "negative": 0.0, "neutral": 0.508},
        "topics": None,
        "is_sarcastic": None,
        "ai_powered": False,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("analyzer, by_ai", [("gemini", True), ("openai", True), ("vader", False)])
async def test_what_the_analysis_answered_is_read_back(route, get, analyzer, by_ai):
    """
    An ingested mention (its source is the platform) scored 0.07 and 0.094 by the hybrid analyzer, which
    labels at ±0.1: both were read back "positive", with another confidence and without the AI (BUG-392).
    """
    for compound, confidence in (("0.070", "0.744"), ("0.094", "0.000")):
        record = stored(
            route,
            compound,
            "0.547",
            "0.100",
            "0.353",
            source="reddit",
            sentiment_label="neutral",
            confidence=Decimal(confidence),
            analyzer=analyzer,
        )

        body = (await get(f"/api/v1/sentiment/{record.id}", Session(one(record)))).json()

        assert (body["sentiment_label"], body["confidence"], body["ai_powered"]) == (
            "neutral",
            float(confidence),
            by_ai,
        )


@pytest.mark.asyncio
async def test_a_missing_record_is_404(route, get):
    response = await get(f"/api/v1/sentiment/{uuid.uuid4()}", Session(one(None)))

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_a_products_history_is_read_back_with_its_pagination(route, get):
    product = SimpleNamespace(id=uuid.uuid4())
    newer = stored(route, "-0.680", "0.000", "0.420", "0.580", source="gemini")
    older = stored(route, "0.020", "0.100", "0.090", "0.810")

    response = await get(
        f"/api/v1/sentiment/product/{product.id}?page=1&page_size=2",
        Session(one(product), count(5), rows(newer, older)),
    )

    assert response.status_code == 200
    body = response.json()
    assert {key: body[key] for key in ("total", "page", "page_size", "total_pages")} == {
        "total": 5,
        "page": 1,
        "page_size": 2,
        "total_pages": 3,
    }
    assert [item["sentiment_id"] for item in body["items"]] == [str(newer.id), str(older.id)]
    assert [item["sentiment_label"] for item in body["items"]] == ["very_negative", "neutral"]
    assert [item["sentiment_score"] for item in body["items"]] == [-0.68, 0.02]
    assert [item["ai_powered"] for item in body["items"]] == [True, False]


@pytest.mark.asyncio
async def test_a_product_the_ownership_lookup_does_not_find_is_404(route, get):
    """
    The lookup finds nothing (the stand-in answers None whatever the query), and the history
    is not read. Which products the lookup finds for whom: test_sentiment_retrieval_ownership.py.
    """
    session = Session(one(None))

    response = await get(f"/api/v1/sentiment/product/{uuid.uuid4()}", session)

    assert (response.status_code, response.json()) == (404, {"detail": "Product not found"})
    assert session._results == []  # one query only: no count, no history


@pytest.mark.parametrize(
    "compound, positive, negative",
    [
        ("0.637", "0.492", "0.000"),
        ("0.500", "0.300", "0.000"),
        ("0.499", "0.300", "0.010"),
        ("0.050", "0.100", "0.050"),
        ("0.049", "0.000", "0.000"),
        ("-0.049", "0.000", "0.020"),
        ("-0.050", "0.050", "0.100"),
        ("-0.500", "0.000", "0.500"),
        ("-0.999", "0.000", "1.000"),
    ],
)
def test_an_older_row_gets_what_vader_gives_the_same_scores(route, compound, positive, negative):
    """
    A row older than the columns has no label or confidence: they must be the ones SentimentAnalyzer
    (VADER) computed when it wrote the row. The older rows of HybridSentimentAnalyzer, which labels at ±0.1
    and computes its confidence from scores the row does not keep, still read back wrong.
    """
    neutral = str(Decimal("1") - Decimal(positive) - Decimal(negative))
    response = route.retrieval._sentiment_response(stored(route, compound, positive, negative, neutral))

    scores = {"compound": float(compound), "pos": float(positive), "neg": float(negative)}
    assert response.sentiment_label == route.SentimentAnalyzer._get_label(None, float(compound))
    assert response.confidence == route.SentimentAnalyzer._calculate_confidence(None, scores)
