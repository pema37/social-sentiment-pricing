"""
A merchant cannot read or delete another merchant's sentiment rows.

The routes of api/v1/routes/sentiment/retrieval.py run on a real AsyncSession (SQLite), so
the filters of their queries are evaluated: a sentiment record is found only through a
product of the signed-in user, and a product's history, summary and mentions only for such
a product. Each of two merchants has a product, a Sentiment row and a SocialMention row.
Signed in as one of them, every route answers 404 for the other's record or product and
leaves the other's rows as they were; the merchant's own record and product answer 200.

tests/test_sentiment_retrieval_routes.py drives the same routes on a stand-in session that
hands out prepared results whatever the statement: it cannot tell whose rows a query selects.

Also here: POST /sentiment/analyze and /sentiment/analyze/{product_id} refuse an analyzer's
name as the text's source ("gemini", "openai", "vader"). The route stores the caller's
source when no AI model analyzed the text, and the reads reported a row whose source is
"gemini" or "openai" as ai_powered: until 2026-12-10, {"source": "gemini"} made a VADER
analysis read back as AI-powered. And what an analysis answered is what its row reads back
(BUG-392): the label, the confidence and whether an AI was asked.

Real routes (sentiment analysis and retrieval, loaded from their files and mounted the way
api/v1/routes/sentiment/__init__.py mounts them), real sign-in (the bearer token
core.deps.get_current_user reads), SQLite for the database (conftest.py). VADER analyzes for
real; the analysis route's realtime event (sent through Redis) is replaced.
"""

import importlib
import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from fastapi import APIRouter, FastAPI
from pydantic import ValidationError
from slowapi.errors import RateLimitExceeded
from sqlalchemy import event
from sqlmodel import select

# The class itself, kept before any test could replace httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

SENTIMENT_ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "sentiment"
BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL

# Every route of retrieval.py, for the rows of `merchant` (a namespace from `merchants`).
ROUTES = {
    "record": lambda merchant: ("GET", f"/api/v1/sentiment/{merchant.sentiment}"),
    "history": lambda merchant: ("GET", f"/api/v1/sentiment/product/{merchant.product}"),
    "summary": lambda merchant: ("GET", f"/api/v1/sentiment/product/{merchant.product}/summary"),
    "mentions": lambda merchant: ("GET", f"/api/v1/sentiment/mentions/{merchant.product}"),
    "delete": lambda merchant: ("DELETE", f"/api/v1/sentiment/{merchant.sentiment}"),
}


# ---------------------------------------------------------------------------
# The application
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def sentiment_routes(real_application_modules):
    """
    analysis.py and retrieval.py, each loaded from its file: importing them as
    api.v1.routes.sentiment.* would run api/v1/routes/__init__.py, which imports every
    router. Each stays registered under its own name while this file's tests run: pydantic
    resolves PaginatedResponse[...] in the module that names it.
    """
    loaded = {}
    try:
        for name in ("analysis", "retrieval"):
            module_name = f"integration_security_sentiment_{name}_routes"
            spec = importlib.util.spec_from_file_location(module_name, SENTIMENT_ROUTES / f"{name}.py")
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            loaded[name] = module
            spec.loader.exec_module(module)
        yield SimpleNamespace(**loaded)
    finally:
        for module in loaded.values():
            sys.modules.pop(module.__name__, None)


@pytest_asyncio.fixture
async def signed_in(sentiment_routes, session_factory, monkeypatch):
    """
    signed_in(merchant) -> an API client of the sentiment routes, signed in as that merchant
    with a bearer token. One application for every client of a test; a database session per
    request, like the application's.
    """
    rate_limit = importlib.import_module("core.rate_limit")
    security = importlib.import_module("core.security")
    monkeypatch.setattr(sentiment_routes.analysis, "broadcast_sentiment_update", AsyncMock())

    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    sentiment = APIRouter(prefix="/sentiment")  # as api/v1/routes/sentiment/__init__.py, mounted at /api/v1
    sentiment.include_router(sentiment_routes.analysis.router)
    sentiment.include_router(sentiment_routes.retrieval.router)
    app.include_router(sentiment, prefix="/api/v1")

    async def _get_session():
        async with session_factory() as session:
            yield session

    # The routes and core.deps.get_current_user ask for the same dependency (db.session.get_session).
    app.dependency_overrides[sentiment_routes.retrieval.get_session] = _get_session
    app.dependency_overrides[sentiment_routes.analysis.get_session] = _get_session
    clients = []

    def client(merchant) -> httpx.AsyncClient:
        token = security.create_access_token({"sub": str(merchant.id)})
        api = _REAL_ASYNC_CLIENT(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url=BACKEND,
            headers={"Authorization": f"Bearer {token}"},
        )
        clients.append(api)
        return api

    rate_limit.limiter.reset()
    yield client
    for api in clients:
        await api.aclose()
    rate_limit.limiter.reset()


@pytest_asyncio.fixture
async def merchants(db, tables):
    """Two merchants, `alice` and `bob`: each has a product, and a Sentiment and a SocialMention row of it."""

    async def merchant(name: str, compound: str):
        user = tables.User(email=f"{name}@example.com", hashed_password="not-used-here", is_active=True)
        db.add(user)
        await db.flush()
        product = tables.Product(user_id=user.id, name=f"{name}'s widget", sku=f"{name}-1")
        db.add(product)
        await db.flush()
        record = tables.Sentiment(
            product_id=product.id,
            source="reddit",
            raw_text=f"{name}'s customer: love the colour",
            compound_score=Decimal(compound),
            positive_score=Decimal("0.400"),
            negative_score=Decimal("0.100"),
            neutral_score=Decimal("0.500"),
        )
        mention = tables.SocialMention(
            user_id=user.id,
            product_id=product.id,
            source="reddit",
            source_id=f"{name}-post-1",
            content=f"{name}'s customer: love the colour",
            author=f"{name}-fan",
        )
        db.add_all([record, mention])
        await db.commit()
        return SimpleNamespace(
            id=user.id, product=product.id, sentiment=record.id, mention=mention.id, text=record.raw_text
        )

    return SimpleNamespace(alice=await merchant("alice", "0.700"), bob=await merchant("bob", "-0.300"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def rows_of(db, tables, merchant) -> SimpleNamespace:
    """What the database holds for the merchant's product, read afresh."""
    db.expire_all()
    sentiments = (
        await db.execute(select(tables.Sentiment).where(tables.Sentiment.product_id == merchant.product))
    ).scalars()
    mentions = (
        await db.execute(select(tables.SocialMention).where(tables.SocialMention.product_id == merchant.product))
    ).scalars()
    return SimpleNamespace(
        sentiments=[(row.id, row.source, row.raw_text, row.compound_score) for row in sentiments.all()],
        mentions=[(row.id, row.user_id, row.content) for row in mentions.all()],
    )


async def test_the_lists_begin_with_the_newest_post(signed_in, merchants, db, tables):
    """Not with the one that was found or scored last (BUG-739)."""
    alice, now = merchants.alice, datetime.now(UTC)
    for text, age in {"an hour old": 1 / 24, "a year old": 365, "a week old": 7}.items():
        written = now - timedelta(days=age)
        db.add(
            tables.Sentiment(
                product_id=alice.product,
                source="reddit",
                raw_text=text,
                compound_score=0,
                positive_score=0,
                negative_score=0,
                neutral_score=1,
                published_at=written,
            )
        )
        db.add(
            tables.SocialMention(
                user_id=alice.id,
                product_id=alice.product,
                source="reddit",
                source_id=text,
                content=text,
                author="a fan",
                published_at=written,
            )
        )
        await db.commit()
    client = signed_in(alice)

    history = (await client.get(f"/api/v1/sentiment/product/{alice.product}")).json()
    mentions = (await client.get(f"/api/v1/sentiment/mentions/{alice.product}")).json()

    newest_first = [alice.text, "an hour old", "a week old", "a year old"]  # hers has no time but that of its scoring
    assert [item["text"] for item in history["items"]] == newest_first
    assert [item["content"] for item in mentions["items"]] == newest_first


# ---------------------------------------------------------------------------
# Ownership
# ---------------------------------------------------------------------------


class TestAnotherMerchantsRows:
    @pytest.mark.parametrize("route", ROUTES)
    async def test_are_not_found_and_stay_as_they_were(self, signed_in, merchants, db, tables, route):
        before = await rows_of(db, tables, merchants.bob)
        method, path = ROUTES[route](merchants.bob)

        response = await signed_in(merchants.alice).request(method, path)

        assert response.status_code == 404, response.text
        assert merchants.bob.text not in response.text
        assert await rows_of(db, tables, merchants.bob) == before
        assert len(before.sentiments) == len(before.mentions) == 1

    @pytest.mark.parametrize("route", ROUTES)
    async def test_are_found_by_their_owner(self, signed_in, merchants, route):
        """The same requests as above, sent by the owner: the 404 is the ownership check's, not the request's."""
        method, path = ROUTES[route](merchants.bob)

        response = await signed_in(merchants.bob).request(method, path)

        assert response.status_code == (204 if method == "DELETE" else 200), response.text


class TestOwnRows:
    async def test_a_merchant_reads_their_own_record_and_product(self, signed_in, merchants):
        alice = merchants.alice
        api = signed_in(alice)

        record = await api.get(f"/api/v1/sentiment/{alice.sentiment}")
        history = await api.get(f"/api/v1/sentiment/product/{alice.product}")
        summary = await api.get(f"/api/v1/sentiment/product/{alice.product}/summary")
        mentions = await api.get(f"/api/v1/sentiment/mentions/{alice.product}")

        assert [r.status_code for r in (record, history, summary, mentions)] == [200] * 4
        assert (record.json()["sentiment_id"], record.json()["text"], record.json()["sentiment_score"]) == (
            str(alice.sentiment),
            alice.text,
            0.7,
        )
        assert [item["sentiment_id"] for item in history.json()["items"]] == [str(alice.sentiment)]
        assert history.json()["total"] == 1
        said = summary.json()
        assert (said["product_id"], said["total_records"], said["total_mentions"]) == (str(alice.product), 1, 1)
        assert [item["id"] for item in mentions.json()["items"]] == [str(alice.mention)]

    async def test_the_summary_counts_the_labels_the_analyses_gave(self, signed_in, merchants, db, tables):
        """
        In the database, also the labels that _record_label derives for a record from before they were
        stored: ±0.05 is a mood, ±0.049 is not (BUG-838). Alice's record from above has 0.700 and no label.
        """
        labels = [("0.070", "neutral"), ("0.800", "very_positive"), ("0.020", "positive"), ("0.300", "negative")]
        labels += [("-0.600", "very_negative")]
        older = [(score, None) for score in ("0.050", "0.049", "0.000", "-0.049", "-0.050", "-0.900")]
        for score, label in [*labels, *older, ("-0.800", "")]:
            db.add(
                tables.Sentiment(
                    product_id=merchants.alice.product,
                    source="reddit",
                    raw_text="A text that nobody needs for a count",
                    compound_score=Decimal(score),
                    positive_score=Decimal("0.400"),
                    negative_score=Decimal("0.100"),
                    neutral_score=Decimal("0.500"),
                    sentiment_label=label,
                )
            )
        await db.commit()
        asked = []
        engine = db.bind.sync_engine
        event.listen(engine, "before_cursor_execute", lambda *call: asked.append(call[2]))

        path = f"/api/v1/sentiment/product/{merchants.alice.product}/summary"
        said = (await signed_in(merchants.alice).get(path)).json()

        assert said["label_distribution"] == {"positive": 4, "negative": 5, "neutral": 4}
        assert (said["positive_count"], said["negative_count"], said["neutral_count"]) == (4, 5, 4)
        assert said["total_records"] == said["total_mentions"] == 13
        assert float(said["average_score"]) == float(said["average_compound"]) == pytest.approx(-0.41 / 13)
        assert [statement for statement in asked if "FROM sentiments" in statement]
        assert not [statement for statement in asked if "raw_text" in statement]

    async def test_a_product_without_an_analysis_has_no_summary(self, signed_in, merchants, db, tables):
        await db.delete(await db.get(tables.Sentiment, merchants.alice.sentiment))
        await db.commit()

        response = await signed_in(merchants.alice).get(f"/api/v1/sentiment/product/{merchants.alice.product}/summary")

        assert (response.status_code, response.json()["detail"]) == (404, "No sentiment data found")

    async def test_a_merchant_deletes_their_own_record_only(self, signed_in, merchants, db, tables):
        bobs = await rows_of(db, tables, merchants.bob)

        response = await signed_in(merchants.alice).delete(f"/api/v1/sentiment/{merchants.alice.sentiment}")

        assert response.status_code == 204, response.text
        assert (await rows_of(db, tables, merchants.alice)).sentiments == []
        assert await rows_of(db, tables, merchants.bob) == bobs


# ---------------------------------------------------------------------------
# What an analysis answered is what its row reads back
# ---------------------------------------------------------------------------


class TestAnAnalysisReadsBackAsAnswered:
    """
    VADER 0.0 and Gemini 0.15 give 0.094, which the hybrid analyzer calls "neutral" with a confidence of
    0.744. The row's four scores alone would read back "positive" with 0.445, by VADER's rules.
    """

    @pytest.fixture
    def by_gemini(self, sentiment_routes, monkeypatch):
        answer = SimpleNamespace(
            compound=0.094,
            label="neutral",
            confidence=0.744,
            positive=0.547,
            negative=0.1,
            neutral=0.353,
            topics=[],
            is_sarcastic=False,
            sources_used=["vader", "gemini"],
        )
        analyzer = sentiment_routes.analysis.hybrid_sentiment_analyzer
        monkeypatch.setattr(analyzer, "analyze", AsyncMock(return_value=answer))

    @pytest.mark.parametrize("bulk", [False, True], ids=["one-text", "bulk"])
    async def test_by_an_ai(self, signed_in, merchants, by_gemini, bulk):
        api = signed_in(merchants.alice)
        path = f"/api/v1/sentiment/analyze/{merchants.alice.product}"
        if bulk:
            sent = await api.post(
                f"{path}/bulk", params={"use_ai": "true"}, json={"items": [{"text": "It is a widget"}]}
            )
            [said] = sent.json()["results"]
        else:
            sent = await api.post(path, params={"use_ai": "true"}, json={"text": "It is a widget"})
            said = sent.json()

        read = (await api.get(f"/api/v1/sentiment/{said['sentiment_id']}")).json()

        answered = ("sentiment_score", "sentiment_label", "confidence", "ai_powered")
        assert [said[name] for name in answered] == [0.094, "neutral", 0.744, True]
        assert [read[name] for name in answered] == [said[name] for name in answered]
        summary = await api.get(f"/api/v1/sentiment/product/{merchants.alice.product}/summary")
        assert summary.json()["label_distribution"] == {"positive": 1, "negative": 0, "neutral": 1}

    async def test_by_vader(self, signed_in, merchants):
        api = signed_in(merchants.alice)
        for text in ("Love it, great value", "It broke after two days, awful", "It is a widget"):
            said = (await api.post(f"/api/v1/sentiment/analyze/{merchants.alice.product}", json={"text": text})).json()

            read = (await api.get(f"/api/v1/sentiment/{said['sentiment_id']}")).json()

            assert {name: read[name] for name in ("sentiment_label", "confidence", "ai_powered")} == {
                "sentiment_label": said["sentiment_label"],
                "confidence": said["confidence"],
                "ai_powered": False,
            }


# ---------------------------------------------------------------------------
# The source of an analysis: where the text came from, never an analyzer
# ---------------------------------------------------------------------------

ANALYZER_NAMES = ["gemini", "openai", "vader", "Gemini", " OPENAI "]


class TestTheSourceOfAnAnalysis:
    @pytest.mark.parametrize("source", ANALYZER_NAMES)
    @pytest.mark.parametrize("saved", [True, False], ids=["analyze-and-save", "analyze-only"])
    async def test_an_analyzer_name_is_refused(self, signed_in, merchants, db, tables, source, saved):
        alice = merchants.alice
        before = await rows_of(db, tables, alice)
        path = f"/api/v1/sentiment/analyze/{alice.product}" if saved else "/api/v1/sentiment/analyze"

        response = await signed_in(alice).post(path, json={"text": "Love it, great value", "source": source})

        assert response.status_code == 422, response.text
        assert [error["loc"] for error in response.json()["detail"]] == [["body", "source"]]
        assert await rows_of(db, tables, alice) == before

    @pytest.mark.parametrize("source", ["reddit", "manual", "news", None], ids=["reddit", "manual", "news", "default"])
    async def test_where_the_text_came_from_is_kept_and_reads_back_without_ai(
        self, signed_in, merchants, db, tables, source
    ):
        """The frontend's sources (types/sentiment.ts SentimentSource); "manual" when none is sent. VADER analyzes."""
        alice = merchants.alice
        api = signed_in(alice)
        sent = {"text": "Love it, great value"} | ({"source": source} if source else {})

        analyzed = await api.post(f"/api/v1/sentiment/analyze/{alice.product}", json=sent)

        assert analyzed.status_code == 200, analyzed.text
        assert analyzed.json()["ai_powered"] is False
        new = UUID(analyzed.json()["sentiment_id"])
        stored = {row_id: stored_source for row_id, stored_source, *_ in (await rows_of(db, tables, alice)).sentiments}
        assert stored == {alice.sentiment: "reddit", new: source or "manual"}
        read = await api.get(f"/api/v1/sentiment/{new}")
        assert (read.status_code, read.json()["ai_powered"]) == (200, False)

    @pytest.mark.parametrize("source", ANALYZER_NAMES)
    def test_the_request_schema_refuses_an_analyzer_name(self, source):
        schemas = importlib.import_module("schemas.sentiment")

        with pytest.raises(ValidationError, match="not an analyzer"):
            schemas.SentimentAnalyzeRequest(text="Love it", source=source)

    @pytest.mark.parametrize("source", ["manual", "twitter", "reddit", "instagram", "facebook", "youtube", "news", ""])
    def test_the_request_schema_keeps_other_sources(self, source):
        schemas = importlib.import_module("schemas.sentiment")

        assert schemas.SentimentAnalyzeRequest(text="Love it", source=source).source == source
