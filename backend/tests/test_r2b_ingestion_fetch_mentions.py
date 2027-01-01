"""
The merchants' social ingestion (workers/tasks/ingestion_tasks.py): fetch_all_mentions, which
the beat entry "fetch-social-mentions" runs every 30 minutes, and fetch_for_product, which
it queues for every active product (and which POST /api/v1/sentiment/fetch/{id} queues).
Fixed 2026-12-11 (pricecheck-r2rev-1).

It asked for the Reddit collector in mock mode (get_reddit_collector(mock_mode=True)) and
stored the made-up posts as real SocialMention rows, every run: six per keyword, published
"now", with engagement summing to 1,452 (the viral threshold is 1,000), so every product
looked viral (+5%) and had a volume surge in its price recommendations. Now:

  * without Reddit API credentials (reddit_service.reddit_configured(); a placeholder counts
    as none), nothing is asked and nothing is stored: the task's result says why (status
    "skipped", reason "reddit_not_configured"), and fetch_all_mentions queues no product;
  * with them, the collector is the real one (not mock mode). When a search fails (refused
    credentials, a 401/403/429, an outage) or the client cannot be made, nothing is stored
    for the product; the reason is logged and returned (status "error", reason
    "reddit_search_failed", the error's type and HTTP status), never an error's text (the
    result is served by GET /api/v1/sentiment/tasks/{task_id});
  * the mentions found are stored as before, each once per product: a post already stored
    for the product (a search for the newest posts finds the same ones run after run, and
    each copy counted again in the volume and viral signals) or found twice in one run is
    not stored again, and a made-up mention (raw_data["mock"]) never is.

The task bodies run on the test's event loop. Their rows go to a real AsyncSession (SQLite in
memory, through aiosqlite); the product query is answered with stand-in products. The
collector is the real RedditCollector with a stand-in PRAW client. Nothing leaves the process.
"""

import contextlib
import importlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.product import Product
from models.social_mention import SocialMention
from workers.tasks import ingestion_tasks

pytestmark = pytest.mark.timeout(60)

SECRET = "SECRET-remote-text\r\nINFO forged"
CLIENT_ID = "Xy3_kQ9-abcDEF"
CLIENT_SECRET = "s3cr3t_VALUE-0123456789ab"
NOW = 1_765_400_000.0


# =====================================================================
# Stand-ins
# =====================================================================


class Refused(Exception):
    """A search refused as prawcore says it: the HTTP response on `.response`; its text holds SECRET."""

    def __init__(self, status: int):
        super().__init__(f"{SECRET} received {status} HTTP response")
        self.response = SimpleNamespace(status_code=status)


class Submission:
    """A search result as PRAW gives one: the attributes RedditCollector reads."""

    def __init__(self, id: str, title: str, selftext: str = "", score: int = 40, age_hours: float = 1.0):
        self.id = id
        self.title = title
        self.selftext = selftext
        self.author = "someone"
        self.score = score
        self.num_comments = 2
        self.permalink = f"/r/widgets/comments/{id}/"
        self.created_utc = NOW - age_hours * 3600
        self.subreddit = "widgets"
        self.upvote_ratio = 0.9


class FakeReddit:
    """praw.Reddit as RedditCollector uses it: answers by term (submissions, or an exception to raise)."""

    def __init__(self):
        self.answers: dict[str, object] = {}
        self.searches: list[tuple] = []
        self.modes: list[bool] = []  # the mock_mode each collector was asked for with

    def subreddit(self, name: str):
        assert name == "all"
        return SimpleNamespace(search=self._search)

    def _search(self, term, limit, sort):
        self.searches.append((term, limit, sort))
        answer = self.answers.get(term, [])
        if isinstance(answer, BaseException):
            raise answer
        return iter(answer)


@pytest.fixture
def reddit_service():
    """Imported when a test runs, never while this file is collected (see tests/test_audit_orchestrator_analyst.py)."""
    return importlib.import_module("services.ingestion.reddit_service")


@pytest.fixture
def reddit(monkeypatch, reddit_service):
    """get_reddit_collector() gives a real RedditCollector whose PRAW client is a FakeReddit."""
    fake = FakeReddit()

    def get_reddit_collector(mock_mode: bool = False):
        fake.modes.append(mock_mode)
        collector = reddit_service.RedditCollector(mock_mode=True)  # touches neither the settings nor PRAW
        collector.mock_mode, collector.reddit = mock_mode, fake
        return collector

    monkeypatch.setattr(reddit_service, "get_reddit_collector", get_reddit_collector)
    return fake


@pytest.fixture
def credentials(mock_core_config):
    """The settings hold Reddit API credentials (tests/conftest.py gives each test settings of its own)."""
    settings = mock_core_config.settings
    settings.REDDIT_CLIENT_ID = CLIENT_ID
    settings.REDDIT_CLIENT_SECRET = CLIENT_SECRET
    return settings


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    """Uuids in a text column (a column declared UUID has NUMERIC affinity in SQLite)."""
    return "CHAR(32)"


class TaskSession:
    """The task's session: a query for products gets `products`; everything else goes to a real session."""

    def __init__(self, real: AsyncSession, products: list):
        self.real = real
        self.products = products

    async def execute(self, statement, *rows):
        if any(column.get("entity") is Product for column in getattr(statement, "column_descriptions", ())):
            products = self.products
            return SimpleNamespace(
                scalar_one_or_none=lambda: products[0] if products else None,
                scalars=lambda: SimpleNamespace(all=lambda: list(products)),
            )
        return await self.real.execute(statement, *rows)

    def add(self, obj) -> None:
        self.real.add(obj)

    async def commit(self) -> None:
        await self.real.commit()

    async def rollback(self) -> None:
        await self.real.rollback()


class Store:
    """The social_mentions table in SQLite, the products the task finds, and what the task logged and sent."""

    def __init__(self, engine, monkeypatch):
        self.engine = engine
        self.sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        self.products: list = []
        self.sessions_opened = 0
        self.logger = MagicMock(name="logger")
        self.broadcast = AsyncMock(name="_broadcast_new_mentions")
        monkeypatch.setattr(ingestion_tasks, "get_task_session_maker", lambda: self._open)
        monkeypatch.setattr(ingestion_tasks, "logger", self.logger)
        monkeypatch.setattr(ingestion_tasks, "_broadcast_new_mentions", self.broadcast)

    @contextlib.asynccontextmanager
    async def _open(self):
        self.sessions_opened += 1
        async with self.sessions() as real:
            yield TaskSession(real, self.products)

    def product(self, keywords=("blue widget",), name="Blue Widget"):
        product = SimpleNamespace(id=uuid4(), user_id=uuid4(), name=name, keywords=list(keywords), is_active=True)
        self.products.append(product)
        return product

    async def mentions(self) -> list[SocialMention]:
        async with self.sessions() as session:
            result = await session.execute(select(SocialMention).order_by(SocialMention.source_id))
            return list(result.scalars().all())

    def logged(self) -> list[str]:
        """Every line the task logged, at any level."""
        return [
            str(call.args[0]) if call.args else ""
            for level in ("debug", "info", "warning", "error", "exception")
            for call in getattr(self.logger, level).call_args_list
        ]

    def warnings(self) -> list[str]:
        return [str(call.args[0]) for call in self.logger.warning.call_args_list]


@pytest_asyncio.fixture
async def store(monkeypatch):
    pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=[SocialMention.__table__])
    yield Store(engine, monkeypatch)
    await engine.dispose()


async def fetch(product) -> dict:
    return await ingestion_tasks._fetch_for_product(MagicMock(), str(product.id))


# =====================================================================
# Without Reddit credentials: nothing is asked, nothing is stored
# =====================================================================


class TestWithoutRedditCredentials:
    @pytest.mark.parametrize(
        ("client_id", "secret"),
        [
            (None, None),
            ("", "   "),
            ("your_client_id_here", CLIENT_SECRET),  # .env.example
            ("your-reddit-client-id", "your-reddit-client-secret"),  # DEVELOPER_SETUP.md
            ("...", "..."),  # README.md
        ],
    )
    async def test_fetch_for_product_stores_nothing_and_says_why(
        self, store, reddit, mock_core_config, client_id, secret
    ):
        mock_core_config.settings.REDDIT_CLIENT_ID = client_id
        mock_core_config.settings.REDDIT_CLIENT_SECRET = secret
        product = store.product()

        result = await fetch(product)

        assert await store.mentions() == []
        assert reddit.modes == []  # no collector was made, mock or real
        assert reddit.searches == []
        assert (result["status"], result["reason"]) == ("skipped", "reddit_not_configured")
        assert (result["mentions_fetched"], result["mentions_saved"]) == (0, 0)
        assert result["product_id"] == str(product.id)
        store.broadcast.assert_not_awaited()
        assert any("not configured" in line for line in store.warnings()), store.logged()
        for value in (client_id, secret):
            if value and value.strip(" ."):
                assert value not in json.dumps(result) and value not in "\n".join(store.logged())

    async def test_fetch_all_mentions_queues_no_product(self, store, reddit, monkeypatch):
        store.product()
        queued = MagicMock(name="fetch_for_product.apply_async")
        monkeypatch.setattr(ingestion_tasks.fetch_for_product, "apply_async", queued)
        monkeypatch.setattr(ingestion_tasks.fetch_for_product, "delay", queued)

        result = await ingestion_tasks._fetch_all_mentions(MagicMock())

        queued.assert_not_called()
        assert reddit.searches == []
        assert store.sessions_opened == 0  # not even the products are loaded
        assert (result["status"], result["reason"], result["products_queued"]) == (
            "skipped",
            "reddit_not_configured",
            0,
        )

    async def test_with_credentials_fetch_all_mentions_queues_every_product_as_before(
        self, store, reddit, credentials, monkeypatch
    ):
        """Queued apart, after one search first (2026-12-14: tests/test_r2b_ingestion_budget.py)."""
        first, second = store.product(), store.product(name="Red Widget")
        queued = MagicMock(name="fetch_for_product.apply_async")
        monkeypatch.setattr(ingestion_tasks.fetch_for_product, "apply_async", queued)

        result = await ingestion_tasks._fetch_all_mentions(MagicMock())

        assert [call.kwargs["args"] for call in queued.call_args_list] == [[str(first.id)], [str(second.id)]]
        assert reddit.searches == [(ingestion_tasks.RUN_FIRST_SEARCH_TERM, 1, "new")]
        assert (result["status"], result["products_queued"]) == ("success", 2)


# =====================================================================
# A failed search: nothing is stored for the product, and the result says so
# =====================================================================


class TestWhenTheSearchFails:
    @pytest.mark.parametrize(("status", "error"), [(401, Refused(401)), (429, Refused(429)), (None, OSError(SECRET))])
    async def test_nothing_is_stored_and_the_result_names_the_failure(self, store, reddit, credentials, status, error):
        product = store.product()
        reddit.answers["blue widget"] = error

        result = await fetch(product)

        assert await store.mentions() == []
        assert reddit.modes == [False]  # the real collector, not mock mode
        assert (result["status"], result["reason"]) == ("error", "reddit_search_failed")
        assert (result["error_type"], result["http_status"]) == (type(error).__name__, status)
        answer = f" (HTTP {status})" if status else ""
        assert result["providers_failed"] == [f"reddit: {type(error).__name__}{answer}"]
        assert (result["mentions_fetched"], result["mentions_saved"]) == (0, 0)
        store.broadcast.assert_not_awaited()
        assert "SECRET" not in json.dumps(result)
        assert "SECRET" not in "\n".join(store.logged())
        assert any(type(error).__name__ in line for line in store.warnings()), store.logged()
        assert CLIENT_SECRET not in "\n".join(store.logged())

    async def test_one_failed_search_of_several_stores_nothing(self, store, reddit, credentials):
        product = store.product(keywords=["blue widget", "widget shop", "third term"])
        reddit.answers["blue widget"] = [Submission("b1", "Blue Widget arrived today")]
        reddit.answers["widget shop"] = Refused(503)
        reddit.answers["third term"] = [Submission("t1", "Third")]

        result = await fetch(product)

        assert await store.mentions() == []  # not even the first search's post
        assert [term for term, _limit, _sort in reddit.searches] == ["blue widget", "widget shop"]  # none after it
        assert (result["status"], result["http_status"]) == ("error", 503)

    async def test_a_client_that_cannot_be_made_stores_nothing(self, store, reddit_service, credentials, monkeypatch):
        def get_reddit_collector(mock_mode: bool = False):
            raise RuntimeError(SECRET)  # e.g. PRAW refusing the configuration

        monkeypatch.setattr(reddit_service, "get_reddit_collector", get_reddit_collector)
        product = store.product()

        result = await fetch(product)

        assert await store.mentions() == []
        assert (result["status"], result["error_type"], result["http_status"]) == ("error", "RuntimeError", None)
        assert "SECRET" not in json.dumps(result) and "SECRET" not in "\n".join(store.logged())


# =====================================================================
# The mentions found: stored as before, each once
# =====================================================================


class TestTheMentionsFound:
    async def test_are_stored_as_before(self, store, reddit, credentials):
        product = store.product()
        reddit.answers["blue widget"] = [
            Submission("p1", "Blue Widget arrived today", age_hours=2),
            Submission("p2", "Blue Widget broke", "Terrible quality.", score=7, age_hours=5),
        ]

        result = await fetch(product)

        assert reddit.modes == [False]
        assert reddit.searches == [("blue widget", 10, "new")]
        first, second = await store.mentions()
        assert (first.user_id, first.product_id, first.source, first.source_id) == (
            product.user_id,
            product.id,
            "reddit",
            "p1",
        )
        assert (first.content, first.author, first.author_followers, first.engagement_count) == (
            "Blue Widget arrived today",
            "someone",
            None,
            42,
        )
        assert first.url == "https://reddit.com/r/widgets/comments/p1/"
        assert first.published_at.replace(tzinfo=UTC) == datetime.fromtimestamp(NOW - 2 * 3600, tz=UTC)
        assert first.raw_data == {"subreddit": "widgets", "score": 40, "num_comments": 2, "upvote_ratio": 0.9}
        assert first.processed is False and first.language is None
        assert (second.content, second.engagement_count) == ("Blue Widget broke\n\nTerrible quality.", 9)
        assert result["status"] == "success"
        assert (result["mentions_fetched"], result["mentions_saved"]) == (2, 2)
        assert result["keywords_used"] == ["blue widget"]
        store.broadcast.assert_awaited_once()
        assert [mention.source_id for mention in store.broadcast.await_args.args[1]] == ["p1", "p2"]

    async def test_a_character_the_database_refuses_does_not_lose_the_posts(self, store, reddit, credentials):
        """A NUL character and halves of a surrogate pair are left out of the text (BUG-839)."""
        reddit.answers["blue widget"] = [
            Submission("p1", "Blue Widget arrived \U0001f600"),
            Submission("p2", "Blue\x00 Widget \ud83d broke", "Terrible\udc00 quality, naïve \U0001f600."),
        ]
        reddit.answers["blue widget"][1].author = "some\x00one\ud83d"

        result = await fetch(store.product())

        assert [(mention.content, mention.author) for mention in await store.mentions()] == [
            ("Blue Widget arrived \U0001f600", "someone"),
            ("Blue Widget  broke\n\nTerrible quality, naïve \U0001f600.", "someone"),
        ]
        assert (result["status"], result["mentions_saved"]) == ("success", 2)

    async def test_a_post_stored_already_is_not_stored_again(self, store, reddit, credentials):
        product = store.product()
        reddit.answers["blue widget"] = [Submission("p1", "Blue Widget arrived today")]
        await fetch(product)
        reddit.answers["blue widget"] = [Submission("p1", "Blue Widget arrived today"), Submission("p2", "New post")]

        again = await fetch(product)

        assert [mention.source_id for mention in await store.mentions()] == ["p1", "p2"]
        assert (again["mentions_fetched"], again["mentions_saved"], again["mentions_skipped"]) == (2, 1, 1)
        assert store.broadcast.await_count == 2
        assert [mention.source_id for mention in store.broadcast.await_args.args[1]] == ["p2"]

    async def test_a_run_that_finds_only_stored_posts_stores_and_sends_nothing(self, store, reddit, credentials):
        product = store.product()
        reddit.answers["blue widget"] = [Submission("p1", "Blue Widget arrived today")]
        await fetch(product)

        again = await fetch(product)

        assert len(await store.mentions()) == 1
        assert (again["status"], again["mentions_saved"], again["mentions_skipped"]) == ("success", 0, 1)
        store.broadcast.assert_awaited_once()  # the first run's

    async def test_the_votes_of_a_post_stored_already_follow_what_a_fetch_finds(self, store, reddit, credentials):
        """BUG-735: a post is stored within the half hour, with the few votes it has then, and kept that number."""
        blue, red = store.product(), store.product(name="Red Widget")
        reddit.answers["blue widget"] = [Submission("p1", "Blue Widget arrived", score=1), Submission("p2", "Broke")]
        await fetch(blue)
        store.products.reverse()  # the product query now finds `red`, which gets copies of its own
        await fetch(red)
        reddit.answers["blue widget"][0].score = 2400
        reddit.answers["blue widget"][0].title = "Another title"

        again = await fetch(red)

        votes = {(m.product_id, m.source_id): m.engagement_count for m in await store.mentions()}
        assert votes == {(blue.id, "p1"): 3, (blue.id, "p2"): 42, (red.id, "p1"): 2402, (red.id, "p2"): 42}
        assert {m.content for m in await store.mentions()} == {"Blue Widget arrived", "Broke"}
        assert (again["status"], again["mentions_saved"], again["mentions_skipped"]) == ("success", 0, 2)
        assert store.broadcast.await_count == 2  # the first run of each

    async def test_new_posts_are_stored_before_the_votes_are_noted(self, store, reddit, credentials):
        """
        A new post takes its product's row, and so does the product's deletion, before it takes the posts. A fetch that
        had locked a post before it stored a new one could wait for the deletion while that waits for the fetch.
        """
        product = store.product()
        reddit.answers["blue widget"] = [Submission("p1", "Blue Widget arrived", score=1)]
        await fetch(product)
        reddit.answers["blue widget"] = [Submission("p1", "Blue Widget arrived", score=9), Submission("p2", "Broke")]
        written = []

        def note(_connection, _cursor, statement, *_rest):
            written.extend(word for word in ("INSERT", "UPDATE") if statement.startswith(word))

        event.listen(store.engine.sync_engine, "before_cursor_execute", note)
        await fetch(product)

        assert written == ["INSERT", "UPDATE"]

    async def test_a_post_another_fetch_stores_at_the_same_moment_is_passed_over(
        self, store, reddit, credentials, monkeypatch
    ):
        """
        Two fetches of a product at once (one started by hand while the beat's runs): both look, then both
        store. The database takes a post once (BUG-546), and the second fetch keeps its other posts.
        """
        product = store.product()
        reddit.answers["blue widget"] = [
            Submission("p1", "First"),
            Submission("both", "Both"),
            Submission("p2", "Last"),
        ]
        look = ingestion_tasks._new_mentions

        async def look_and_be_overtaken(session, product_id, collected):
            found = await look(session, product_id, collected)
            async with store.sessions() as other:
                other.add(
                    SocialMention(
                        user_id=product.user_id,
                        product_id=product_id,
                        source="reddit",
                        source_id="both",
                        content="by the other fetch",
                        author="someone",
                    )
                )
                await other.commit()
            return found

        monkeypatch.setattr(ingestion_tasks, "_new_mentions", look_and_be_overtaken)

        result = await fetch(product)

        assert [(mention.source_id, mention.content) for mention in await store.mentions()] == [
            ("both", "by the other fetch"),
            ("p1", "First"),
            ("p2", "Last"),
        ]
        assert (result["status"], result["mentions_saved"], result["mentions_skipped"]) == ("success", 2, 1)
        assert [mention.source_id for mention in store.broadcast.await_args.args[1]] == ["p1", "p2"]

    async def test_a_post_found_by_two_keywords_is_stored_once(self, store, reddit, credentials):
        product = store.product(keywords=["blue widget", "widget shop"])
        post = Submission("same", "The widget shop's Blue Widget is great")
        reddit.answers["blue widget"] = [post]
        reddit.answers["widget shop"] = [post]

        result = await fetch(product)

        assert [mention.source_id for mention in await store.mentions()] == ["same"]
        assert (result["mentions_fetched"], result["mentions_saved"]) == (2, 1)

    async def test_another_products_copy_of_a_post_does_not_count(self, store, reddit, credentials):
        blue, red = store.product(), store.product(name="Red Widget")
        reddit.answers["blue widget"] = [Submission("same", "Blue and Red Widgets")]
        await fetch(blue)
        store.products.reverse()  # the product query now finds `red`

        result = await fetch(red)

        owners = {mention.product_id for mention in await store.mentions()}
        assert owners == {blue.id, red.id}
        assert result["mentions_saved"] == 1

    async def test_a_made_up_mention_is_never_stored(self, store, reddit_service, credentials, monkeypatch):
        made_up = reddit_service.RedditCollector(mock_mode=True)._generate_mock_data(["blue widget"], 2)
        real = made_up[0].__class__(
            source=made_up[0].source,
            source_id="real1",
            content="A real post",
            author="someone",
            engagement_count=3,
            published_at=datetime.fromtimestamp(NOW, tz=UTC),
            raw_data={"subreddit": "widgets"},
        )
        collector = SimpleNamespace(collect=AsyncMock(return_value=[*made_up, real]))
        monkeypatch.setattr(reddit_service, "get_reddit_collector", lambda mock_mode=False: collector)
        product = store.product()

        result = await fetch(product)

        assert [mention.source_id for mention in await store.mentions()] == ["real1"]
        assert (result["mentions_fetched"], result["mentions_saved"]) == (3, 1)
