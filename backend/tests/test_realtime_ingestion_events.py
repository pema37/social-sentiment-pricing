"""
Realtime WebSocket events from the ingestion tasks.

  * fetch_for_product sends one new_mention per run, on the product's sentiment channel,
    scoped to the product's owner, after the commit: the newest mention stored and how
    many were stored, not one event per mention. A run that stores nothing, or whose
    commit fails, sends none.
  * process_pending_mentions sends one sentiment_update per product scored in the batch,
    scoped to that product's owner, after the rows are committed: the product's newest row
    and how many rows it got. A row whose commit failed is left out.
  * A row that fails at flush does not end the batch (fixed 2026-12-10): the failed
    commit rolled the session back and expired every instance, and the error handler,
    reading the mention's id, raised again; the task failed, sent nothing, and the
    mention was never marked. Now the rest of the batch is scored, the events go out for
    the committed rows, and the failed mention is marked processed with its
    sentiment_error. Shown on a real AsyncSession (SQLite in memory, aiosqlite).
  * A publish that fails or hangs never fails the task; the first timeout skips the rest
    of the run's events.

The task bodies (_fetch_for_product, _process_pending_mentions) run on the test's event
loop, with a stand-in session except where a real one is said to be used. The collector,
the analyzer and the rate-limit manager are stand-in modules;
core.websocket._publish_best_effort (or core.ws_bridge.publish) is replaced. Nothing
leaves the process.
"""

import asyncio
import contextlib
import importlib
import json
import sys
import time
import types
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import Insert
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.sentiment import Sentiment
from models.social_mention import SocialMention
from models.user import User
from workers.tasks import ingestion_tasks

pytestmark = pytest.mark.timeout(60)


@pytest.fixture(scope="module", autouse=True)
def unload_modules_imported_by_tests():
    """Once this file has run, unload the core/services modules its tests imported.

    core.ws_bridge is imported under conftest's mocked core.config; left in sys.modules,
    that copy would reach the next test file.
    """
    loaded_before = set(sys.modules)
    yield
    for name in set(sys.modules) - loaded_before:
        if name.partition(".")[0] not in ("core", "services"):
            continue
        module = sys.modules.pop(name)
        parent_name, _, attribute = name.rpartition(".")
        if getattr(sys.modules.get(parent_name), attribute, None) is module:
            delattr(sys.modules[parent_name], attribute)


# =====================================================================
# Stand-ins
# =====================================================================


class Session:
    """Stands in for the task's AsyncSession: every query gets `rows`; commits go in `log`."""

    def __init__(self, rows, log, failing_commits=()):
        self.rows = rows
        self.log = log
        self.failing_commits = set(failing_commits)
        self.added: list = []
        self.commits = 0

    async def execute(self, statement, rows=()):
        if isinstance(statement, Insert):  # the mentions of fetch_for_product: each is stored
            self.added.extend(SocialMention(**row) for row in rows)
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [row["id"] for row in rows]))
        if any(column.get("name") == "source_id" for column in statement.column_descriptions):
            # fetch_for_product's looks for posts stored already (2026-12-11): none is.
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: []), all=lambda: [])
        return SimpleNamespace(
            scalar_one_or_none=lambda: self.rows,
            scalars=lambda: SimpleNamespace(all=lambda: self.rows),
        )

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1
        if self.commits in self.failing_commits:
            raise RuntimeError("the database refused the commit")
        self.log.append("commit")

    async def rollback(self) -> None:
        self.log.append("rollback")

    async def get(self, model, ident):
        return next((row for row in self.rows if getattr(row, "id", None) == ident), None)


def opening(session):
    """Stands in for get_task_session_maker(): a factory whose sessions are `session`."""

    @contextlib.asynccontextmanager
    async def open_session():
        yield session

    return patch.object(ingestion_tasks, "get_task_session_maker", lambda: open_session)


@pytest.fixture
def log():
    """What happened, in order: "commit" for each commit, "publish" for each envelope."""
    return []


@pytest.fixture
def sent(log):
    """The envelopes the broadcast helpers hand to the Redis bridge."""
    envelopes = []

    async def publish(envelope):
        envelopes.append(envelope)
        log.append("publish")

    with patch.object(importlib.import_module("core.websocket"), "_publish_best_effort", publish):
        yield envelopes


def failing_redis():
    return patch("core.ws_bridge.publish", AsyncMock(side_effect=ConnectionError("Redis is down")))


def hanging_redis(attempts):
    """A core.ws_bridge.publish that never returns, like a Redis that stopped answering."""

    async def publish(envelope):
        attempts.append(envelope)
        await asyncio.Event().wait()

    return patch("core.ws_bridge.publish", publish)


def sentiment_channel_event(kind, product_id, owner_id, data):
    return {
        "method": "broadcast_sentiment",
        "kwargs": {
            "product_id": str(product_id),
            "message": {"type": kind, "product_id": str(product_id), "data": data},
            "user_id": str(owner_id),
        },
    }


# =====================================================================
# fetch_for_product -> new_mention
# =====================================================================


def at(hour):
    return datetime(2026, 12, 10, hour, 0, tzinfo=UTC)


def collected(source_id, content, published_at):
    """An item as the Reddit collector returns it."""
    return SimpleNamespace(
        source=SimpleNamespace(value="reddit"),
        source_id=source_id,
        content=content,
        author=f"user_{source_id}",
        author_followers=120,
        engagement_count=42,
        url=f"https://www.reddit.com/r/widgets/comments/{source_id}",
        published_at=published_at,
        language="en",
        raw_data={"subreddit": "widgets"},
    )


@pytest.fixture
def collector(monkeypatch):
    """collector(items): the Reddit collector (services.ingestion.reddit_service) collects `items`."""

    def install(items):
        module = types.ModuleType("services.ingestion.reddit_service")
        module.get_reddit_collector = lambda mock_mode=False: SimpleNamespace(collect=AsyncMock(return_value=items))
        module.reddit_configured = lambda: True  # the task asks nothing without credentials (2026-12-11)
        monkeypatch.setitem(sys.modules, "services.ingestion.reddit_service", module)

    return install


def make_product():
    return SimpleNamespace(id=uuid4(), user_id=uuid4(), name="Widget", keywords=["widget"])


async def fetch(product, session):
    with opening(session):
        return await ingestion_tasks._fetch_for_product(MagicMock(), str(product.id))


class TestFetchForProduct:
    async def test_sends_one_new_mention_with_the_newest_mention_and_the_count(self, collector, sent, log):
        product = make_product()
        session = Session(product, log)
        collector([collected("a", "first", at(9)), collected("b", "newest", at(11)), collected("c", "third", at(10))])

        result = await fetch(product, session)

        assert result["status"] == "success"
        assert result["mentions_saved"] == 3
        newest = next(m for m in session.added if m.content == "newest")
        assert isinstance(newest, SocialMention)
        assert sent == [
            sentiment_channel_event(
                "new_mention",
                product.id,
                product.user_id,
                {
                    "id": str(newest.id),
                    "source": "reddit",
                    "content": "newest",
                    "author": "user_b",
                    "author_followers": 120,
                    "engagement_count": 42,
                    "url": "https://www.reddit.com/r/widgets/comments/b",
                    "published_at": "2026-12-10T11:00:00+00:00",
                    "sentiment_score": None,
                    "sentiment_label": None,
                    "count": 3,
                },
            )
        ]
        assert json.loads(json.dumps(sent[0])) == sent[0]
        assert log == ["commit", "publish"]

    async def test_a_run_that_stores_nothing_sends_nothing(self, collector, sent):
        product = make_product()
        session = Session(product, [])
        collector([])

        result = await fetch(product, session)

        assert result["mentions_saved"] == 0
        assert session.commits == 0
        assert sent == []

    async def test_a_failed_commit_sends_nothing(self, collector, sent):
        product = make_product()
        collector([collected("a", "first", at(9))])

        with pytest.raises(RuntimeError, match="refused the commit"):
            await fetch(product, Session(product, [], failing_commits={1}))

        assert sent == []

    async def test_a_failing_redis_does_not_fail_the_task(self, collector):
        product = make_product()
        session = Session(product, [])
        collector([collected("a", "first", at(9)), collected("b", "second", at(10))])

        with failing_redis() as publish:
            result = await fetch(product, session)

        publish.assert_awaited_once()
        assert result["status"] == "success"
        assert session.commits == 1

    async def test_a_hung_redis_holds_the_task_up_for_the_bound_at_most(self, collector):
        product = make_product()
        collector([collected("a", "first", at(9))])
        attempts = []

        with patch.object(ingestion_tasks, "_BROADCAST_TIMEOUT_SECONDS", 0.05), hanging_redis(attempts):
            started = time.monotonic()
            result = await fetch(product, Session(product, []))
            elapsed = time.monotonic() - started

        assert result["status"] == "success"
        assert len(attempts) == 1
        assert elapsed < 1.0


# =====================================================================
# process_pending_mentions -> sentiment_update
# =====================================================================


class RateLimitError(Exception):
    def __init__(self, api_name="gemini", retry_after=60):
        super().__init__(api_name)
        self.api_name = api_name
        self.retry_after = retry_after


def analysis(compound, label, positive, negative, neutral, topics=()):
    """A HybridSentimentResult as the analyzer returns it."""
    return SimpleNamespace(
        compound=compound,
        label=label,
        confidence=0.8,
        positive=positive,
        negative=negative,
        neutral=neutral,
        sources_used=["vader", "gemini"],
        individual_scores={},
        emotions={"joy": 0.4},
        topics=list(topics),
        is_sarcastic=False,
    )


SCORES = {
    "good": analysis(0.6, "positive", 0.5, 0.1, 0.4, topics=["price"]),
    "bad": analysis(-0.7, "very_negative", 0.0, 0.7, 0.3),
    "great": analysis(0.9, "very_positive", 0.8, 0.0, 0.2, topics=["battery"]),
}


@pytest.fixture
def analyzer(monkeypatch):
    """The analyzer and rate-limit manager modules the task imports, as stand-ins scoring from SCORES."""

    class HybridSentimentAnalyzer:
        pauses = types.MappingProxyType({})

        def can_ask_ai(self):
            return True

        def get_available_sources(self):
            return ["vader", "gemini"]

        async def analyze(self, text, use_ai=True):
            return SCORES[text]

    hybrid = types.ModuleType("services.hybrid_sentiment_analyzer")
    hybrid.HybridSentimentAnalyzer = HybridSentimentAnalyzer
    hybrid.RateLimitError = RateLimitError
    monkeypatch.setitem(sys.modules, "services.hybrid_sentiment_analyzer", hybrid)

    limits = types.ModuleType("services.rate_limit_manager")
    limits.get_rate_limit_manager = lambda: SimpleNamespace(get_all_status=lambda: {})
    limits.is_api_available = lambda api_name: True
    limits.record_api_rate_limit = lambda api_name, retry_after=None: None
    limits.record_api_success = lambda api_name: None
    monkeypatch.setitem(sys.modules, "services.rate_limit_manager", limits)


def pending(owner_id, product_id, content, collected_at):
    return SocialMention(
        user_id=owner_id,
        product_id=product_id,
        source="reddit",
        source_id=uuid4().hex[:8],
        content=content,
        author="someone",
        raw_data={"subreddit": "widgets"},  # as the collectors store it
        processed=False,
        collected_at=collected_at,
    )


@pytest.fixture
def batch():
    """Three pending mentions, collected in this order: product A (owner U) gets "good" then "great", product B (owner V) gets "bad"."""
    a, b, u, v = uuid4(), uuid4(), uuid4(), uuid4()
    mentions = [pending(u, a, "good", at(9)), pending(v, b, "bad", at(10)), pending(u, a, "great", at(11))]
    return SimpleNamespace(product_a=a, product_b=b, owner_a=u, owner_b=v, mentions=mentions)


# A real AsyncSession: SQLite in memory, through aiosqlite.


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    """Uuids in a text column (a column declared UUID has NUMERIC affinity in SQLite)."""
    return "CHAR(32)"


class Database:
    """The mentions with their owners, and their scores, in SQLite, and sessions on it configured like the task's."""

    def __init__(self, engine):
        self.engine = engine
        self.sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def add(self, rows):
        owners = {row.user_id for row in rows}
        async with self.sessions() as session:
            session.add_all(User(id=owner, email=f"{owner}@example.com", hashed_password="x") for owner in owners)
            session.add_all(rows)
            await session.commit()

    async def refuse_sentiment_rows_for(self, text):
        """The database refuses to insert a sentiments row for `text`: the flush that sends it fails."""
        async with self.engine.begin() as connection:
            await connection.exec_driver_sql(
                "CREATE TRIGGER refuse_row BEFORE INSERT ON sentiments "
                f"WHEN NEW.raw_text = '{text}' BEGIN SELECT RAISE(ABORT, 'the database refused the row'); END"
            )

    async def contents(self):
        """The mentions by content, and the sentiments rows, as stored."""
        async with self.sessions() as session:
            mentions = (await session.execute(select(SocialMention))).scalars().all()
            rows = (await session.execute(select(Sentiment))).scalars().all()
        return {mention.content: mention for mention in mentions}, rows


@pytest_asyncio.fixture
async def database():
    pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as connection:
        tables = [User.__table__, SocialMention.__table__, Sentiment.__table__]
        await connection.run_sync(SQLModel.metadata.create_all, tables=tables)
    yield Database(engine)
    await engine.dispose()


async def process(session):
    with opening(session):
        return await ingestion_tasks._process_pending_mentions(MagicMock(), 50)


def row_for(session, content):
    return next(row for row in session.added if row.raw_text == content)


@pytest.mark.usefixtures("analyzer")
class TestProcessPendingMentions:
    async def test_sends_one_sentiment_update_per_product_after_the_commits(self, batch, sent, log):
        session = Session(batch.mentions, log)

        result = await process(session)

        assert result["processed_count"] == 3
        assert len(sent) == 2
        assert {envelope["kwargs"]["product_id"]: envelope for envelope in sent} == {
            str(batch.product_a): sentiment_channel_event(
                "sentiment_update",
                batch.product_a,
                batch.owner_a,
                {
                    "sentiment_id": str(row_for(session, "great").id),
                    "sentiment_score": 0.9,
                    "sentiment_label": "very_positive",
                    "confidence": 0.8,
                    "emotions": {"positive": 0.8, "negative": 0.0, "neutral": 0.2},
                    "topics": ["battery"],
                    "count": 2,
                },
            ),
            str(batch.product_b): sentiment_channel_event(
                "sentiment_update",
                batch.product_b,
                batch.owner_b,
                {
                    "sentiment_id": str(row_for(session, "bad").id),
                    "sentiment_score": -0.7,
                    "sentiment_label": "very_negative",
                    "confidence": 0.8,
                    "emotions": {"positive": 0.0, "negative": 0.7, "neutral": 0.3},
                    "topics": [],
                    "count": 1,
                },
            ),
        }
        for envelope in sent:
            assert json.loads(json.dumps(envelope)) == envelope
        # Two for each mention: one ends its read, so that no connection is held while a model works.
        assert log == [*["commit"] * 6, "publish", "publish"]

    async def test_a_row_that_fails_at_flush_is_left_out_and_marked(self, batch, sent, database):
        """The "great" row (the third) fails at flush, as a database error would, on a real session."""
        await database.add(batch.mentions)
        await database.refuse_sentiment_rows_for("great")

        with patch.object(ingestion_tasks, "get_task_session_maker", lambda: database.sessions):
            result = await ingestion_tasks._process_pending_mentions(MagicMock(), 50)

        assert result["status"] == "success"
        assert result["processed_count"] == 2
        assert result["error_count"] == 1
        mentions, rows = await database.contents()
        assert sorted(row.raw_text for row in rows) == ["bad", "good"]
        # What the analysis answered is kept with the scores (BUG-392).
        assert {(row.raw_text, row.sentiment_label, row.confidence, row.analyzer) for row in rows} == {
            ("good", "positive", Decimal("0.8"), "gemini"),
            ("bad", "very_negative", Decimal("0.8"), "gemini"),
        }
        assert all(mention.processed for mention in mentions.values())
        assert "refused" in mentions["great"].raw_data["sentiment_error"]
        assert "sentiment" not in mentions["great"].raw_data
        # Stored next to what the collector stored (a dict changed in place was not saved).
        assert mentions["good"].raw_data["sentiment"]["label"] == "positive"
        assert mentions["bad"].raw_data["sentiment"]["label"] == "very_negative"
        assert {mention.raw_data["subreddit"] for mention in mentions.values()} == {"widgets"}
        # The events: from the committed rows only.
        good = next(row for row in rows if row.raw_text == "good")
        by_product = {envelope["kwargs"]["product_id"]: envelope["kwargs"]["message"]["data"] for envelope in sent}
        assert set(by_product) == {str(batch.product_a), str(batch.product_b)}
        assert by_product[str(batch.product_a)]["sentiment_id"] == str(good.id)
        assert by_product[str(batch.product_a)]["sentiment_score"] == 0.6
        assert by_product[str(batch.product_a)]["count"] == 1
        assert by_product[str(batch.product_b)]["sentiment_label"] == "very_negative"
        assert by_product[str(batch.product_b)]["count"] == 1

    @pytest.mark.parametrize(
        "failure, expected",
        [
            (RuntimeError("the analyzer broke " * 100), ("RuntimeError: " + "the analyzer broke " * 100)[:500]),
            (TimeoutError(), "TimeoutError: "),  # str() of it is empty
        ],
    )
    async def test_a_mention_the_analyzer_fails_on_is_marked_with_the_error_type(
        self, batch, sent, database, monkeypatch, failure, expected
    ):
        """
        sentiment_error names the exception's type, cut at 500 characters (fixed 2026-12-11);
        the task's errors name its type only: the result is served by GET
        /api/v1/sentiment/tasks/{task_id}, and a text sent to a client never carries an
        exception's text (fixed 2026-12-14).
        """
        analyzer_class = sys.modules["services.hybrid_sentiment_analyzer"].HybridSentimentAnalyzer
        score = analyzer_class.analyze

        async def analyze(self, text, use_ai=True):
            if text == "great":  # with AI, and again without
                raise failure
            return await score(self, text, use_ai)

        monkeypatch.setattr(analyzer_class, "analyze", analyze)
        await database.add(batch.mentions)

        with patch.object(ingestion_tasks, "get_task_session_maker", lambda: database.sessions):
            result = await ingestion_tasks._process_pending_mentions(MagicMock(), 50)

        mentions, _rows = await database.contents()
        assert mentions["great"].raw_data["sentiment_error"] == expected
        assert result["errors"] == [{"mention_id": str(mentions["great"].id), "error": type(failure).__name__}]
        assert "analyzer broke" not in json.dumps(result)

    async def test_the_scores_are_stored_with_what_the_collector_stored(self, batch, sent, database):
        """On a real session: raw_data keeps the collector's keys and gets the scores (fixed 2026-12-10)."""
        await database.add(batch.mentions)

        with patch.object(ingestion_tasks, "get_task_session_maker", lambda: database.sessions):
            result = await ingestion_tasks._process_pending_mentions(MagicMock(), 50)

        assert (result["processed_count"], result["error_count"]) == (3, 0)
        mentions, rows = await database.contents()
        assert len(rows) == 3
        for content, label in (("good", "positive"), ("bad", "very_negative"), ("great", "very_positive")):
            assert mentions[content].processed
            assert mentions[content].raw_data["subreddit"] == "widgets"
            assert mentions[content].raw_data["sentiment"]["label"] == label

    async def test_an_empty_batch_sends_nothing(self, sent):
        result = await process(Session([], []))

        assert result["processed_count"] == 0
        assert sent == []

    async def test_a_failing_redis_does_not_fail_the_task(self, batch):
        session = Session(batch.mentions, [])

        with failing_redis() as publish:
            result = await process(session)

        assert publish.await_count == 2
        assert result["status"] == "success"
        assert result["processed_count"] == 3
        assert result["error_count"] == 0

    async def test_a_hung_redis_skips_the_rest_of_the_batch_after_one_bound(self, batch):
        attempts = []

        with patch.object(ingestion_tasks, "_BROADCAST_TIMEOUT_SECONDS", 0.05), hanging_redis(attempts):
            started = time.monotonic()
            result = await process(Session(batch.mentions, []))
            elapsed = time.monotonic() - started

        assert result["processed_count"] == 3
        assert len(attempts) == 1
        assert elapsed < 1.0
