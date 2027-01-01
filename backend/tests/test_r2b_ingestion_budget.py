"""
The Reddit traffic of the merchants' social ingestion (workers/tasks/ingestion_tasks.py), fixed
2026-12-14: the review's second pass of pricecheck-r2rev-1.

Without Reddit credentials the ingestion asks Reddit nothing (tests/test_r2b_ingestion_fetch_mentions.py).
With them, fetch_all_mentions (the beat's "fetch-social-mentions", every 30 minutes) queued
fetch_for_product for every active product at once, and each made a PRAW client of its own (a
token request, and a rate limiter that never saw one of Reddit's rate-limit headers) and
searched, whatever Reddit had answered the others: for about 490 products about 980 requests
within minutes, against the 100 a minute Reddit allows the application's credentials, which
the public Price Check uses too; with credentials Reddit refuses, about 490 refused requests
every 30 minutes. Now:

  * fetch_all_mentions searches once first (RUN_FIRST_SEARCH_TERM, a fixed term: no
    merchant's keyword can stop the run; one result): when that fails, no product is queued
    this run, and the result says why;
  * it spreads the fetches with countdowns, INGESTION_SEARCHES_PER_MINUTE searches a minute
    (the first search included), within INGESTION_RUN_WINDOW_SECONDS: shorter than the time
    between two of the beat's runs, so that runs never overlap. What does not fit waits for a
    later run (products_deferred), the products then taken in a random order, so that none
    always misses out;
  * a product's fetch searches at most MAX_KEYWORDS_PER_PRODUCT of its keywords;
  * each worker process makes one Reddit client and reuses it (one token, and PRAW's rate
    limiter sees Reddit's headers); a client that failed is not used again;
  * after Reddit refuses a request (401, 403 or 429) the process asks it nothing for
    REDDIT_REFUSAL_PAUSE_SECONDS: its fetches store nothing and say why (reason
    "reddit_paused"), and a run it would start queues nothing.

Nothing leaves the process: the PRAW client is a stand-in inside a real RedditCollector, and
the task's session a stand-in.
"""

import contextlib
import importlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import Insert

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.social_mention import SocialMention
from workers.celery_app import celery_app
from workers.tasks import ingestion_tasks

pytestmark = pytest.mark.timeout(60)

SECRET = "SECRET-remote-text\r\nINFO forged"
NOW = 1_765_400_000.0


# =====================================================================
# Stand-ins
# =====================================================================


def search_error() -> type[Exception]:
    """Imported when a test runs, never while this file is collected (see the fixture `reddit`)."""
    return importlib.import_module("services.ingestion.reddit_service").RedditSearchError


class Refused(Exception):
    """A request refused as prawcore says it: the HTTP response on `.response`; its text holds SECRET."""

    def __init__(self, status: int):
        super().__init__(f"{SECRET} received {status} HTTP response")
        self.response = SimpleNamespace(status_code=status)


class Submission:
    """A search result as PRAW gives one: the attributes RedditCollector reads."""

    def __init__(self, id: str, title: str):
        self.id = id
        self.title = title
        self.selftext = ""
        self.author = "someone"
        self.score = 10
        self.num_comments = 2
        self.permalink = f"/r/widgets/comments/{id}/"
        self.created_utc = NOW
        self.subreddit = "widgets"
        self.upvote_ratio = 0.9


class FakeReddit:
    """praw.Reddit as RedditCollector uses it: answers by term (submissions, or an exception to raise)."""

    def __init__(self):
        self.answers: dict[str, object] = {}
        self.searches: list[tuple] = []
        self.made = 0  # the collectors get_reddit_collector() made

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
def reddit(monkeypatch, mock_core_config):
    """
    The settings hold Reddit API credentials, and get_reddit_collector() gives a real
    RedditCollector whose PRAW client is a FakeReddit. reddit_service is imported when a
    test runs, never while this file is collected (see tests/test_audit_orchestrator_analyst.py).
    """
    reddit_service = importlib.import_module("services.ingestion.reddit_service")
    mock_core_config.settings.REDDIT_CLIENT_ID = "Xy3_kQ9-abcDEF"
    mock_core_config.settings.REDDIT_CLIENT_SECRET = "s3cr3t_VALUE-0123456789ab"
    fake = FakeReddit()

    def get_reddit_collector(mock_mode: bool = False):
        assert mock_mode is False
        fake.made += 1
        collector = reddit_service.RedditCollector(mock_mode=True)  # touches neither the settings nor PRAW
        collector.mock_mode, collector.reddit = False, fake
        return collector

    monkeypatch.setattr(reddit_service, "get_reddit_collector", get_reddit_collector)
    return fake


@pytest.fixture(autouse=True)
def a_process_of_its_own(monkeypatch):
    """Each test is a worker process of its own: no Reddit client made yet, no pause."""
    monkeypatch.setattr(ingestion_tasks, "_reddit_client", {}, raising=False)


class Clock:
    """time.monotonic() as the task module reads it: a value the test moves."""

    def __init__(self):
        self.now = 1_000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(ingestion_tasks, "time", clock, raising=False)
    return clock


class Session:
    """
    The task's session: the product queries get the world's products, the look for posts
    stored already gets those stored; what is added is stored on commit.
    """

    def __init__(self, world):
        self.world = world

    async def execute(self, statement, rows=()):
        if isinstance(statement, Insert):  # the mentions of fetch_for_product: each is stored
            self.world.added.extend(SocialMention(**row) for row in rows)
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [row["id"] for row in rows]))
        if any(column.get("name") == "source_id" for column in statement.column_descriptions):
            stored = [mention.source_id for mention in self.world.stored]
            posts = [(mention.id, mention.source_id, mention.engagement_count) for mention in self.world.stored]
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: stored), all=lambda: posts)
        products, wanted = list(self.world.products), self.world.wanted
        return SimpleNamespace(
            scalar_one_or_none=lambda: wanted,
            scalars=lambda: SimpleNamespace(all=lambda: products),
        )

    def add(self, obj) -> None:
        self.world.added.append(obj)

    async def commit(self) -> None:
        self.world.stored.extend(self.world.added)
        self.world.added.clear()

    async def rollback(self) -> None:
        self.world.added.clear()


class World:
    """The products the tasks find, the mentions stored, and what the tasks queued and logged."""

    def __init__(self, monkeypatch):
        self.products: list = []
        self.wanted = None  # the product fetch_for_product finds
        self.added: list = []
        self.stored: list = []
        self.logger = MagicMock(name="logger")
        self.queued = MagicMock(name="fetch_for_product.apply_async")
        self.delayed = MagicMock(name="fetch_for_product.delay")
        monkeypatch.setattr(ingestion_tasks, "get_task_session_maker", lambda: self._open)
        monkeypatch.setattr(ingestion_tasks, "logger", self.logger)
        monkeypatch.setattr(ingestion_tasks, "_broadcast_new_mentions", AsyncMock(name="_broadcast_new_mentions"))
        monkeypatch.setattr(ingestion_tasks.fetch_for_product, "apply_async", self.queued)
        monkeypatch.setattr(ingestion_tasks.fetch_for_product, "delay", self.delayed)

    @contextlib.asynccontextmanager
    async def _open(self):
        yield Session(self)

    def product(self, *keywords: str, name: str = "Blue Widget"):
        product = SimpleNamespace(id=uuid4(), user_id=uuid4(), name=name, keywords=list(keywords), is_active=True)
        self.products.append(product)
        return product

    async def fetch(self, product) -> dict:
        self.wanted = product
        return await ingestion_tasks._fetch_for_product(MagicMock(), str(product.id))

    async def run(self) -> dict:
        return await ingestion_tasks._fetch_all_mentions(MagicMock())

    def countdowns(self) -> list[tuple[str, float]]:
        """(product id, countdown) of each fetch queued, in the order queued."""
        return [(call.kwargs["args"][0], call.kwargs["countdown"]) for call in self.queued.call_args_list]

    def logged(self) -> str:
        return "\n".join(
            str(call.args[0])
            for level in ("debug", "info", "warning", "error", "exception")
            for call in getattr(self.logger, level).call_args_list
            if call.args
        )


@pytest.fixture
def world(monkeypatch):
    return World(monkeypatch)


def interval() -> float:
    """Seconds between two searches of a run."""
    return 60 / ingestion_tasks.INGESTION_SEARCHES_PER_MINUTE


def first_search() -> str:
    """What a run searches for first: a fixed term, never a merchant's keyword."""
    return ingestion_tasks.RUN_FIRST_SEARCH_TERM


# =====================================================================
# A run: one search first, then the fetches spread within the budget
# =====================================================================


class TestARun:
    async def test_the_fetches_are_queued_apart_within_the_per_minute_budget(self, world, reddit):
        first = world.product("blue widget")
        second = world.product("red widget", "widget shop", name="Red Widget")
        third = world.product(name="Green Widget")  # no keywords: its name is searched for

        result = await world.run()

        assert reddit.searches == [(first_search(), 1, "new")]  # the run's first search, before any fetch is queued
        assert world.countdowns() == [
            (str(first.id), 1 * interval()),  # the first search was the run's search 0
            (str(second.id), 2 * interval()),
            (str(third.id), 4 * interval()),  # after the second product's two searches
        ]
        world.delayed.assert_not_called()
        assert (result["status"], result["products_queued"], result["products_deferred"]) == ("success", 3, 0)

    async def test_what_does_not_fit_in_the_run_waits_for_a_later_one(self, world, reddit, monkeypatch):
        monkeypatch.setattr(ingestion_tasks, "INGESTION_SEARCHES_PER_MINUTE", 60)  # one a second
        monkeypatch.setattr(ingestion_tasks, "INGESTION_RUN_WINDOW_SECONDS", 5)  # five searches a run
        products = [world.product(f"widget {n}") for n in range(6)]
        # They do not all fit: the order is random (here: the last first).
        monkeypatch.setattr(ingestion_tasks, "_shuffled", lambda items: list(reversed(items)), raising=False)

        result = await world.run()

        assert world.countdowns() == [(str(p.id), float(n)) for n, p in enumerate(reversed(products[2:]), start=1)]
        assert all(countdown < 5 for _product, countdown in world.countdowns())
        assert (result["status"], result["products_queued"], result["products_deferred"]) == ("success", 4, 2)

    async def test_a_product_is_counted_at_the_cap_of_its_searches(self, world, reddit):
        many = world.product(*[f"widget {n}" for n in range(8)])
        after = world.product("red widget", name="Red Widget")

        await world.run()

        assert world.countdowns() == [(str(many.id), 1 * interval()), (str(after.id), 6 * interval())]

    async def test_without_products_nothing_is_asked(self, world, reddit):
        result = await world.run()

        assert reddit.searches == []
        world.queued.assert_not_called()
        assert (result["status"], result["products_queued"]) == ("success", 0)

    @pytest.mark.parametrize(
        ("error", "status"),
        [(Refused(401), 401), (Refused(403), 403), (Refused(429), 429), (Refused(503), 503), (OSError(SECRET), None)],
    )
    async def test_when_the_first_search_fails_no_fetch_is_queued(self, world, reddit, error, status):
        world.product("blue widget")
        world.product("red widget", name="Red Widget")
        reddit.answers[first_search()] = error

        with pytest.raises(search_error()):  # it ended as a success for whoever watches the schedule (BUG-940)
            await world.run()

        world.queued.assert_not_called()
        world.delayed.assert_not_called()
        assert reddit.searches == [(first_search(), 1, "new")]
        assert f"({type(error).__name__}, HTTP status {status})" in world.logged()
        assert "SECRET" not in world.logged()

    async def test_a_products_keywords_cannot_stop_the_run(self, world, reddit):
        """The first search is not a merchant's keyword: one Reddit cannot search stops no other product's fetch."""
        world.product("blue widget")
        world.product("red widget", name="Red Widget")
        reddit.answers["blue widget"] = Refused(400)

        result = await world.run()

        assert first_search() not in ("blue widget", "red widget")
        assert (result["status"], result["products_queued"]) == ("success", 2)


class TestAProductsSearches:
    async def test_at_most_the_cap_of_its_keywords_are_searched_for(self, world, reddit):
        keywords = [f"widget {n}" for n in range(8)]
        product = world.product(*keywords)

        result = await world.fetch(product)

        assert ingestion_tasks.MAX_KEYWORDS_PER_PRODUCT == 5
        assert [term for term, _limit, _sort in reddit.searches] == keywords[:5]
        assert result["keywords_used"] == keywords[:5]


# =====================================================================
# After Reddit refuses a request, the process asks it nothing for a while
# =====================================================================


class TestAfterARefusal:
    @pytest.mark.parametrize("status", [401, 403, 429])
    async def test_the_process_asks_reddit_nothing_more_for_a_while(self, world, reddit, clock, status):
        blue = world.product("blue widget")
        red = world.product("red widget", name="Red Widget")
        reddit.answers["blue widget"] = Refused(status)
        reddit.answers["red widget"] = [Submission("r1", "Red Widget arrived")]

        refused = await world.fetch(blue)
        clock.now += ingestion_tasks.REDDIT_REFUSAL_PAUSE_SECONDS - 1
        paused = await world.fetch(red)
        run = await world.run()

        assert (refused["status"], refused["http_status"]) == ("error", status)
        assert reddit.searches == [("blue widget", 10, "new")]  # nothing after the refusal
        assert (paused["status"], paused["reason"], paused["mentions_saved"]) == ("skipped", "reddit_paused", 0)
        assert world.stored == []
        assert (run["status"], run["reason"], run["products_queued"]) == ("skipped", "reddit_paused", 0)
        world.queued.assert_not_called()
        assert "SECRET" not in json.dumps([refused, paused, run]) and "SECRET" not in world.logged()

    async def test_the_pause_ends(self, world, reddit, clock):
        blue = world.product("blue widget")
        red = world.product("red widget", name="Red Widget")
        reddit.answers["blue widget"] = Refused(429)
        reddit.answers["red widget"] = [Submission("r1", "Red Widget arrived")]
        await world.fetch(blue)

        clock.now += ingestion_tasks.REDDIT_REFUSAL_PAUSE_SECONDS
        result = await world.fetch(red)

        assert reddit.searches[-1] == ("red widget", 10, "new")
        assert (result["status"], result["mentions_saved"]) == ("success", 1)
        assert [mention.source_id for mention in world.stored] == ["r1"]

    async def test_a_runs_refused_first_search_pauses_the_process_too(self, world, reddit, clock):
        world.product("blue widget")
        red = world.product("red widget", name="Red Widget")
        reddit.answers[first_search()] = Refused(401)
        with pytest.raises(search_error()):
            await world.run()

        result = await world.fetch(red)

        assert (result["status"], result["reason"]) == ("skipped", "reddit_paused")
        assert reddit.searches == [(first_search(), 1, "new")]

    @pytest.mark.parametrize("error", [Refused(503), Refused(500), OSError(SECRET)])
    async def test_a_failure_that_is_not_a_refusal_pauses_nothing(self, world, reddit, clock, error):
        blue = world.product("blue widget")
        red = world.product("red widget", name="Red Widget")
        reddit.answers["blue widget"] = error
        reddit.answers["red widget"] = [Submission("r1", "Red Widget arrived")]

        failed = await world.fetch(blue)
        result = await world.fetch(red)

        assert failed["status"] == "error"
        assert (result["status"], result["mentions_saved"]) == ("success", 1)


# =====================================================================
# One Reddit client per worker process
# =====================================================================


class TestOneClientPerProcess:
    async def test_the_run_and_the_fetches_of_a_process_share_one_client(self, world, reddit):
        blue = world.product("blue widget")
        red = world.product("red widget", name="Red Widget")

        await world.run()
        await world.fetch(blue)
        await world.fetch(red)

        assert reddit.made == 1
        assert [term for term, _limit, _sort in reddit.searches] == [first_search(), "blue widget", "red widget"]

    async def test_a_client_that_failed_is_not_used_again(self, world, reddit):
        blue = world.product("blue widget")
        red = world.product("red widget", name="Red Widget")
        reddit.answers["blue widget"] = Refused(503)

        await world.fetch(blue)
        await world.fetch(red)

        assert reddit.made == 2

    async def test_a_forked_process_makes_a_client_of_its_own(self, world, reddit, monkeypatch):
        blue = world.product("blue widget")
        await world.fetch(blue)
        monkeypatch.setattr(ingestion_tasks, "os", SimpleNamespace(getpid=lambda: -1), raising=False)

        await world.fetch(blue)

        assert reddit.made == 2


# =====================================================================
# The budget against the beat and against Reddit's allowance
# =====================================================================


class TestTheBudget:
    def test_a_run_ends_before_the_beat_starts_the_next(self):
        schedule = celery_app.conf.beat_schedule["fetch-social-mentions"]["schedule"]
        starts = sorted(hour * 60 + minute for hour in schedule.hour for minute in schedule.minute)
        gaps = [later - earlier for earlier, later in zip(starts, [*starts[1:], starts[0] + 24 * 60], strict=True)]

        assert ingestion_tasks.INGESTION_RUN_WINDOW_SECONDS < min(gaps) * 60

    def test_with_the_price_check_it_stays_well_under_reddits_allowance(self):
        """Reddit allows a client id 100 requests a minute; the Price Check's scans use the same credentials."""
        orchestrator = importlib.import_module("services.audit.audit_orchestrator")
        # Each scan's searches, and the token of a client of its own.
        price_check = orchestrator.SOCIAL_SEARCHES_PER_MINUTE * (orchestrator.SOCIAL_SEARCH_TERMS + 1)

        assert ingestion_tasks.INGESTION_SEARCHES_PER_MINUTE + price_check <= 60
