"""
Reddit's rate limit and refusals, in the Price Check's social search and in the merchants'
social ingestion. Round 3b, step small-a (2026-12-21).

Reddit answers each request with how many the application's credentials have left in the
current window and when it resets (x-ratelimit-remaining, x-ratelimit-reset), and PRAW's rate
limiter keeps them (reddit.auth.limits). When nothing is left, PRAW's next request sleeps
until the window resets, up to 600 s, inside the thread that asked: no 401, 403 or 429 is
seen.

services/ingestion/reddit_service.py, RedditCollector._collect_real_data (the public Price
Check asks with all_or_nothing=False):
  * after Reddit refuses a term (401, 403, 429) the other terms are not searched: they would
    be refused too, and a refused-credentials scan sent four requests where one says it all;
  * nor once the limiter reports nothing left: the next term would sleep until the window
    resets in a thread of the API's default pool (the scan's 15 s deadline gives up on it,
    the thread keeps sleeping, and each later scan left another one);
  * what the earlier terms found is returned; when they found nothing it raises
    RedditSearchError as before (RedditRateLimitedError, a kind of it, when no search failed
    and the limit stopped it), so that an untried term never reads as "no mentions".

workers/tasks/ingestion_tasks.py, which keeps one Reddit client per worker process:
  * a search that did not finish, cancelled included (the soft time limit cancels the fetch
    while its search thread runs), drops the client: the next fetch makes a new one instead
    of using the old one from a second thread while the first is still inside it;
  * before the kept client is used again its limiter is read: while it reports nothing left,
    a fetch or a run asks Reddit nothing and says why (status "skipped", reason
    "reddit_rate_limited"), as after a refusal; the client is kept, and asked again once the
    window has reset;
  * a fetch whose allowance runs out between its keywords stores nothing (all or nothing)
    and says the same, the client kept and the process not paused.

PRAW's client is a stand-in, or real PRAW with its HTTP layer (prawcore's Requestor.request)
replaced by a recorder and its sleeps recorded instead of slept. Nothing leaves the process.
"""

import asyncio
import contextlib
import importlib
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import Insert

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.social_mention import SocialMention
from workers.tasks import ingestion_tasks

pytestmark = pytest.mark.timeout(60)

SECRET = "SECRET-remote-text\r\nINFO forged"
NOW = 1_765_400_000.0
WINDOW_RESET_SECONDS = 590


# =====================================================================
# Stand-ins
# =====================================================================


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


def used_up(reset_in: float = WINDOW_RESET_SECONDS) -> dict:
    """reddit.auth.limits after an answer that said: nothing left, the window resets in `reset_in` seconds."""
    return {"remaining": 0.0, "reset_timestamp": time.time() + reset_in, "used": 1000}


def within_the_window(wait: float, took: float) -> bool:
    """
    `wait`, the seconds until the reset that the code read, is what an answer that said
    WINDOW_RESET_SECONDS had left when it was read: less by at most `took`, the wall-clock time
    from before that answer was set up to after `wait` was read (whatever the machine's load),
    give or take a float rounding.
    """
    return WINDOW_RESET_SECONDS - took - 1e-3 <= wait <= WINDOW_RESET_SECONDS + 1e-3


def plenty() -> dict:
    return {"remaining": 990.0, "reset_timestamp": time.time() + 300, "used": 10}


class FakeReddit:
    """
    praw.Reddit as RedditCollector uses it: subreddit("all").search(term, limit=, sort=) answers
    by term (submissions, or an exception to raise), and auth.limits says what PRAW's limiter
    read from the last answer; `limits_after` sets them as a term's answer would.
    """

    def __init__(self, answers: dict | None = None):
        self.answers = dict(answers or {})
        self.limits_after: dict[str, dict] = {}
        self.searches: list[str] = []
        self.auth = SimpleNamespace(limits={"remaining": None, "reset_timestamp": None, "used": None})

    def subreddit(self, name: str):
        assert name == "all"
        return SimpleNamespace(search=self._search)

    def _search(self, term, limit, sort):
        self.searches.append(term)
        if term in self.limits_after:
            self.auth.limits = self.limits_after[term]
        answer = self.answers.get(term, [])
        if isinstance(answer, BaseException):
            raise answer
        return iter(answer)


@pytest.fixture
def reddit_service():
    """Imported when a test runs, never while this file is collected (see tests/test_audit_orchestrator_analyst.py)."""
    return importlib.import_module("services.ingestion.reddit_service")


def collector_with(reddit_service, client):
    """A real RedditCollector whose PRAW client is `client` (built in mock mode: it touches neither the settings nor PRAW)."""
    collector = reddit_service.RedditCollector(mock_mode=True)
    collector.mock_mode, collector.reddit = False, client
    return collector


TERMS = ["Shop Example", "Blue Widget", "Red Widget", "Green Widget"]


# =====================================================================
# The Price Check's social search (all_or_nothing=False)
# =====================================================================


class TestAfterARefusal:
    @pytest.mark.parametrize("status", [401, 403, 429])
    async def test_a_refused_scan_sends_one_request_not_four(self, reddit_service, caplog, status):
        client = FakeReddit({term: Refused(status) for term in TERMS})

        with pytest.raises(reddit_service.RedditSearchError) as raised:
            await collector_with(reddit_service, client).collect(TERMS, limit=10)

        assert client.searches == ["Shop Example"]
        error = raised.value
        assert type(error) is reddit_service.RedditSearchError
        assert (error.failed, error.error_type, error.status) == (1, "Refused", status)
        assert "SECRET" not in str(error) and "Shop Example" not in str(error)
        lines = [record.getMessage() for record in caplog.records if record.name == reddit_service.__name__]
        assert len(lines) == 1 and "Refused" in lines[0] and str(status) in lines[0]
        assert "SECRET" not in lines[0] and "Shop Example" not in lines[0]

    async def test_what_the_earlier_terms_found_is_kept(self, reddit_service):
        client = FakeReddit(
            {
                "Shop Example": [Submission("s1", "Shop Example shipped fast")],
                "Blue Widget": Refused(429),
                "Red Widget": [Submission("r1", "Red Widget review")],
            }
        )

        collected = await collector_with(reddit_service, client).collect(TERMS, limit=10)

        assert [mention.source_id for mention in collected] == ["s1"]
        assert client.searches == ["Shop Example", "Blue Widget"]

    @pytest.mark.parametrize("error", [Refused(503), Refused(500), Refused(400), ConnectionError(SECRET)])
    async def test_a_failure_that_is_not_a_refusal_goes_on_to_the_next_term(self, reddit_service, error):
        client = FakeReddit({"Shop Example": error, "Blue Widget": [Submission("b1", "Blue Widget arrived")]})

        collected = await collector_with(reddit_service, client).collect(TERMS, limit=10)

        assert [mention.source_id for mention in collected] == ["b1"]
        assert client.searches == TERMS


class TestOnceNothingIsLeft:
    async def test_the_other_terms_are_not_searched_and_what_was_found_is_kept(self, reddit_service, caplog):
        client = FakeReddit({"Shop Example": [Submission("s1", "Shop Example shipped fast")]})
        client.limits_after["Shop Example"] = used_up()

        collected = await collector_with(reddit_service, client).collect(TERMS, limit=10)

        assert [mention.source_id for mention in collected] == ["s1"]
        assert client.searches == ["Shop Example"]
        lines = [record.getMessage() for record in caplog.records if record.name == reddit_service.__name__]
        assert len(lines) == 1 and "rate limit" in lines[0] and "Blue Widget" not in lines[0]

    async def test_when_nothing_was_found_it_raises_a_rate_limited_search_error(self, reddit_service):
        client = FakeReddit()
        started = time.time()
        client.limits_after["Shop Example"] = used_up()

        with pytest.raises(reddit_service.RedditSearchError) as raised:
            await collector_with(reddit_service, client).collect(TERMS, limit=10)
        took = time.time() - started

        error = raised.value
        assert type(error).__name__ == "RedditRateLimitedError"
        assert isinstance(error, reddit_service.RedditRateLimitedError)
        assert (error.failed, error.status, error.skipped) == (0, None, 3)
        assert within_the_window(error.retry_in, took)
        assert client.searches == ["Shop Example"]

    async def test_a_failed_search_before_the_stop_is_what_is_raised(self, reddit_service):
        client = FakeReddit({"Shop Example": Refused(503)})
        client.limits_after["Shop Example"] = used_up()

        with pytest.raises(reddit_service.RedditSearchError) as raised:
            await collector_with(reddit_service, client).collect(TERMS, limit=10)

        assert type(raised.value) is reddit_service.RedditSearchError
        assert (raised.value.failed, raised.value.status) == (1, 503)
        assert client.searches == ["Shop Example"]

    async def test_a_client_with_nothing_left_is_not_asked_at_all(self, reddit_service):
        client = FakeReddit()
        client.auth.limits = used_up()

        with pytest.raises(reddit_service.RedditRateLimitedError) as raised:
            await collector_with(reddit_service, client).collect(TERMS, limit=10)

        assert client.searches == []
        assert raised.value.skipped == 4

    async def test_all_or_nothing_returns_nothing_when_the_limit_stops_it(self, reddit_service):
        client = FakeReddit({"Shop Example": [Submission("s1", "Shop Example shipped fast")]})
        client.limits_after["Shop Example"] = used_up()

        with pytest.raises(reddit_service.RedditRateLimitedError):
            await collector_with(reddit_service, client).collect(TERMS, limit=10, all_or_nothing=True)

        assert client.searches == ["Shop Example"]

    @pytest.mark.parametrize(
        "limits",
        [
            pytest.param({"remaining": 0.0, "reset_timestamp": time.time() - 1, "used": 1000}, id="window-reset"),
            pytest.param({"remaining": 3.0, "reset_timestamp": time.time() + 300, "used": 997}, id="some-left"),
            pytest.param({"remaining": None, "reset_timestamp": None, "used": None}, id="no-answer-yet"),
            pytest.param({"remaining": "0", "reset_timestamp": "soon"}, id="not-numbers"),
            pytest.param({}, id="empty"),
        ],
    )
    async def test_otherwise_every_term_is_searched(self, reddit_service, limits):
        client = FakeReddit()
        client.auth.limits = limits

        assert await collector_with(reddit_service, client).collect(TERMS, limit=10) == []
        assert client.searches == TERMS

    @pytest.mark.parametrize("auth", [None, SimpleNamespace(), MagicMock(), "limits"])
    async def test_a_client_that_cannot_say_is_asked_as_before(self, reddit_service, auth):
        client = FakeReddit()
        if auth is None:
            del client.auth
        else:
            client.auth = auth

        await collector_with(reddit_service, client).collect(TERMS, limit=10)

        assert client.searches == TERMS

    def test_the_wait_is_zero_in_mock_mode_and_without_a_client(self, reddit_service):
        assert reddit_service.RedditCollector(mock_mode=True).rate_limit_reset_in() == 0.0
        collector = collector_with(reddit_service, None)
        assert collector.rate_limit_reset_in() == 0.0


# =====================================================================
# With real PRAW: its limiter, and no sleep
# =====================================================================


class FakeResponse:
    def __init__(self, status, payload, headers=None):
        from requests.structures import CaseInsensitiveDict

        self.status_code = status
        self._payload = payload
        self.headers = CaseInsensitiveDict(headers or {})
        self.text = json.dumps(payload)
        self.content = self.text.encode()

    def json(self):
        return self._payload


def listing(children):
    return {"kind": "Listing", "data": {"after": None, "before": None, "dist": len(children), "children": children}}


def t3(post_id, title):
    return {
        "kind": "t3",
        "data": {
            "id": post_id,
            "name": f"t3_{post_id}",
            "title": title,
            "selftext": "",
            "author": "someone",
            "score": 3,
            "num_comments": 1,
            "permalink": f"/r/widgets/comments/{post_id}/x/",
            "created_utc": NOW,
            "subreddit": "widgets",
            "upvote_ratio": 0.9,
        },
    }


class FakeHTTP:
    """Reddit's HTTP answers: a token, and searches that find one post and say nothing is left in the window."""

    TOKEN_URL_END = "/api/v1/access_token"

    def __init__(self):
        self.calls: list[tuple] = []
        self.rate_headers = {
            "x-ratelimit-remaining": "0",
            "x-ratelimit-used": "1000",
            "x-ratelimit-reset": str(WINDOW_RESET_SECONDS),
        }

    def request(self, method, url, **kwargs):
        query = dict(kwargs.get("params") or {}).get("q")
        self.calls.append((method.upper(), url.split("?")[0], query))
        if url.endswith(self.TOKEN_URL_END):
            return FakeResponse(200, {"access_token": "tok", "expires_in": 86400, "scope": "*", "token_type": "bearer"})
        return FakeResponse(200, listing([t3(f"p{len(self.calls)}", f"{query} arrived")]), self.rate_headers)

    def searches(self) -> list:
        return [query for _method, url, query in self.calls if not url.endswith(self.TOKEN_URL_END)]


@pytest.fixture
def real_reddit(monkeypatch, mock_core_config, reddit_service):
    """Real PRAW behind get_reddit_collector(), its HTTP layer a FakeHTTP and its sleeps recorded."""
    pytest.importorskip("praw")
    requestor = importlib.import_module("prawcore.requestor")
    sessions = importlib.import_module("prawcore.sessions")
    rate_limit = importlib.import_module("prawcore.rate_limit")
    http = FakeHTTP()
    http.slept = []
    monkeypatch.setattr(requestor.Requestor, "request", lambda self, *args, **kwargs: http.request(*args, **kwargs))
    monkeypatch.setattr(sessions.FiniteRetryStrategy, "_sleep_seconds", lambda self: None)
    monkeypatch.setattr(rate_limit, "time", SimpleNamespace(time=time.time, sleep=http.slept.append))
    mock_core_config.settings.REDDIT_CLIENT_ID = "Xy3_kQ9-abcDEF"
    mock_core_config.settings.REDDIT_CLIENT_SECRET = "s3cr3t_VALUE-0123456789ab"
    monkeypatch.setattr(
        reddit_service,
        "settings",
        SimpleNamespace(
            REDDIT_CLIENT_ID="Xy3_kQ9-abcDEF",
            REDDIT_CLIENT_SECRET="s3cr3t_VALUE-0123456789ab",
            REDDIT_USER_AGENT="web:tests:v1 (by /u/tests)",
        ),
    )
    return http


class TestWithRealPraw:
    async def test_the_price_check_stops_where_praw_would_sleep(self, reddit_service, real_reddit):
        started = time.time()
        collector = reddit_service.get_reddit_collector()

        collected = await collector.collect(["Blue Widget", "Red Widget"], limit=10)
        wait = collector.rate_limit_reset_in()
        took = time.time() - started

        assert [mention.content for mention in collected] == ["Blue Widget arrived"]
        assert real_reddit.searches() == ["Blue Widget"]  # one token, one search
        assert len(real_reddit.calls) == 2
        assert real_reddit.slept == []
        assert collector.reddit.auth.limits["remaining"] == 0
        assert within_the_window(wait, took)

    async def test_the_ingestion_asks_a_used_up_client_nothing(self, world, real_reddit):
        blue = world.product("blue widget")

        run = await world.run()  # its first search's answer: nothing left in this window
        fetched = await world.fetch(blue)

        assert run["status"] == "success"
        assert (fetched["status"], fetched["reason"], fetched["mentions_saved"]) == (
            "skipped",
            "reddit_rate_limited",
            0,
        )
        assert real_reddit.searches() == [ingestion_tasks.RUN_FIRST_SEARCH_TERM]
        assert real_reddit.slept == []


# =====================================================================
# The ingestion's one client per worker process
# =====================================================================


class Session:
    """The task's session: the product queries get the world's products; what is added is stored on commit."""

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
        self.wanted = None
        self.added: list = []
        self.stored: list = []
        self.logger = MagicMock(name="logger")
        self.queued = MagicMock(name="fetch_for_product.apply_async")
        monkeypatch.setattr(ingestion_tasks, "get_task_session_maker", lambda: self._open)
        monkeypatch.setattr(ingestion_tasks, "logger", self.logger)
        monkeypatch.setattr(ingestion_tasks, "_broadcast_new_mentions", AsyncMock(name="_broadcast_new_mentions"))
        monkeypatch.setattr(ingestion_tasks.fetch_for_product, "apply_async", self.queued)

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


@pytest.fixture(autouse=True)
def a_process_of_its_own(monkeypatch):
    """Each test is a worker process of its own: no Reddit client made yet, no pause."""
    monkeypatch.setattr(ingestion_tasks, "_reddit_client", {}, raising=False)


class Clients(list):
    """The PRAW clients get_reddit_collector() made, in order; `make` makes the next one."""

    make = FakeReddit


@pytest.fixture
def made(monkeypatch, mock_core_config, reddit_service):
    """
    The settings hold Reddit API credentials, and get_reddit_collector() gives a real
    RedditCollector with a PRAW client of its own (made by `made.make`), each kept in `made`.
    """
    mock_core_config.settings.REDDIT_CLIENT_ID = "Xy3_kQ9-abcDEF"
    mock_core_config.settings.REDDIT_CLIENT_SECRET = "s3cr3t_VALUE-0123456789ab"
    clients = Clients()

    def get_reddit_collector(mock_mode: bool = False):
        assert mock_mode is False
        client = clients.make()
        clients.append(client)
        return collector_with(reddit_service, client)

    monkeypatch.setattr(reddit_service, "get_reddit_collector", get_reddit_collector)
    return clients


class BlockingReddit(FakeReddit):
    """A FakeReddit whose search for "blue widget" waits for `gate`; counts the threads inside it at once."""

    def __init__(self):
        super().__init__()
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.inside = 0
        self.most_inside = 0
        self.lock = threading.Lock()

    def _search(self, term, limit, sort):
        with self.lock:
            self.inside += 1
            self.most_inside = max(self.most_inside, self.inside)
        self.entered.set()
        try:
            if term == "blue widget":
                self.gate.wait(10)
            return super()._search(term, limit, sort)
        finally:
            with self.lock:
                self.inside -= 1


class TestASearchThatDidNotFinish:
    async def test_a_cancelled_fetch_drops_its_client(self, world, monkeypatch, mock_core_config, reddit_service):
        mock_core_config.settings.REDDIT_CLIENT_ID = "Xy3_kQ9-abcDEF"
        mock_core_config.settings.REDDIT_CLIENT_SECRET = "s3cr3t_VALUE-0123456789ab"
        made: list[BlockingReddit] = []
        gate = threading.Event()

        def get_reddit_collector(mock_mode: bool = False):
            client = BlockingReddit()
            client.gate = gate
            made.append(client)
            return collector_with(reddit_service, client)

        monkeypatch.setattr(reddit_service, "get_reddit_collector", get_reddit_collector)
        blue = world.product("blue widget")
        red = world.product("red widget", name="Red Widget")

        fetch = asyncio.create_task(world.fetch(blue))
        try:
            await asyncio.wait_for(asyncio.to_thread(_wait_for_first_client, made), 6)
            fetch.cancel()  # what run_async does once the soft time limit interrupts the task
            with pytest.raises(asyncio.CancelledError):
                await fetch

            assert ingestion_tasks._reddit_client["collector"] is None
            result = await world.fetch(red)  # the first search's thread is still inside its client
        finally:
            gate.set()

        assert result["status"] == "success"
        assert len(made) == 2
        assert [client.most_inside for client in made] == [1, 1]
        assert made[1].searches == ["red widget"]
        # A cancellation is no refusal: the process is not paused.
        assert ingestion_tasks._reddit_client["paused_until"] == 0.0


def _wait_for_first_client(made: list) -> None:
    """Block (in a thread) until the first client was made and its search has started."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if made and made[0].entered.wait(0.05):
            return
    raise AssertionError("the first search never started")


class TestAKeptClientWithNothingLeft:
    async def test_it_is_not_asked_and_the_fetch_and_the_run_say_why(self, world, made):
        blue = world.product("blue widget")
        red = world.product("red widget", name="Red Widget")

        def make():
            client = FakeReddit({"blue widget": [Submission("b1", "Blue Widget arrived")]})
            client.limits_after["blue widget"] = used_up()
            return client

        made.make = make
        first = await world.fetch(blue)
        second = await world.fetch(red)
        run = await world.run()

        assert (first["status"], first["mentions_saved"]) == ("success", 1)
        assert (second["status"], second["reason"], second["mentions_saved"]) == (
            "skipped",
            "reddit_rate_limited",
            0,
        )
        assert second["message"] == ingestion_tasks._REASON_MESSAGES["reddit_rate_limited"]
        assert (run["status"], run["reason"], run["products_queued"]) == ("skipped", "reddit_rate_limited", 0)
        world.queued.assert_not_called()
        assert len(made) == 1 and made[0].searches == ["blue widget"]  # kept, and asked nothing more
        assert ingestion_tasks._reddit_client["collector"] is not None
        assert ingestion_tasks._reddit_client["paused_until"] == 0.0
        assert "SECRET" not in json.dumps([first, second, run]) and "SECRET" not in world.logged()

    async def test_once_the_window_has_reset_it_is_asked_again(self, world, made):
        blue = world.product("blue widget")
        red = world.product("red widget", name="Red Widget")

        def make():
            client = FakeReddit({"red widget": [Submission("r1", "Red Widget arrived")]})
            client.limits_after["blue widget"] = used_up(reset_in=-1)  # the window reset a moment ago
            return client

        made.make = make
        await world.fetch(blue)
        result = await world.fetch(red)

        assert (result["status"], result["mentions_saved"]) == ("success", 1)
        assert len(made) == 1 and made[0].searches == ["blue widget", "red widget"]

    async def test_a_fetch_whose_allowance_runs_out_between_its_keywords_stores_nothing(self, world, made):
        product = world.product("blue widget", "widget shop")

        def make():
            client = FakeReddit({"blue widget": [Submission("b1", "Blue Widget arrived")]})
            client.limits_after["blue widget"] = used_up()
            return client

        made.make = make
        result = await world.fetch(product)

        assert (result["status"], result["reason"], result["mentions_saved"]) == ("skipped", "reddit_rate_limited", 0)
        assert world.stored == []
        assert made[0].searches == ["blue widget"]
        assert ingestion_tasks._reddit_client["collector"] is not None  # the client is sound: kept
        assert ingestion_tasks._reddit_client["paused_until"] == 0.0

    async def test_a_refusal_still_drops_the_client_and_pauses(self, world, made):
        blue = world.product("blue widget")

        def make():
            return FakeReddit({"blue widget": Refused(429)})

        made.make = make
        result = await world.fetch(blue)

        assert (result["status"], result["reason"], result["http_status"]) == ("error", "reddit_search_failed", 429)
        assert ingestion_tasks._reddit_client["collector"] is None
        assert ingestion_tasks._reddit_client["paused_until"] > 0
