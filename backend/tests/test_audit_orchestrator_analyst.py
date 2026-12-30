"""
The Analyst step of the Price Check pipeline reads social mentions from Reddit
(services/audit/audit_orchestrator.py; BUG-389).

It imported RedditService from services.ingestion.reddit_service, which defines none (the
module has RedditCollector, made by get_reddit_collector()): the ImportError was caught,
the stream said "Social analysis unavailable — skipping", and no report ever had social
sentiment. It now asks the collector that exists, guarded:

  * only when the settings hold Reddit API credentials, a placeholder counting as none:
    without them the collector had no client and made mentions up (its mock data), which
    must never reach a report;
  * the blocking PRAW work in worker threads (BUG-250): building the client and each
    search;
  * a search that fails is logged by the collector, with its type and HTTP status only;
    when a search failed and none found a mention the stream says "Social scan
    encountered an issue", where it said "Found 0 social mentions" (pricecheck-r2rev-2,
    fixed 2026-12-11; until 2026-12-14 only when every search failed);
  * within a deadline of its own (SOCIAL_SEARCH_DEADLINE_SECONDS), one social search at a
    time in the process, and within a small budget of its own (_social_budget): anyone can
    start a scan, and the Reddit API allows the application's credentials, which the
    merchants' ingestion is meant to use too, 100 requests a minute;
  * at most MAX_SOCIAL_MENTIONS_ANALYSED mentions are analysed, each by the step's
    sentiment analyser (services/sentiment_analyzer.py, VADER: local, no AI call).

Nothing here reaches the network: scan_store is replaced by a fixed catalogue, the Scout
step's competitor search by one that finds nothing, and Reddit by a stand-in for the PRAW
client inside a real RedditCollector (get_reddit_collector is replaced).
"""

import asyncio
import importlib
import json
import logging
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import services.audit.audit_orchestrator as orchestrator
from services.audit.store_scanner import ScannedProduct, ScanResult
from services.competitor_matching.schemas import MatchSearchResponse, MatchStatus
from services.competitor_matching.service import CompetitorMatchingService

STORE_URL = "https://www.shop.example"
EMAIL = "lead@example.com"
SECRET = "SECRET-remote-text\r\nINFO forged"
UNAVAILABLE = "Social analysis unavailable — skipping"
BUSY = "Social search is busy right now — skipping social analysis"
DAY_SPENT = "Social search has reached its limit for today — skipping social analysis"
ISSUE = "Social scan encountered an issue — continuing"
NOW = 1_765_400_000.0  # created_utc of the newest stand-in submission


def product(title: str, price: float) -> ScannedProduct:
    return ScannedProduct(title=title, price=price, product_type="Widgets")


class Refused(Exception):
    """A search refused as prawcore says it: the HTTP response on `.response`; its text holds SECRET."""

    def __init__(self, status: int):
        super().__init__(f"{SECRET} received {status} HTTP response")
        self.response = SimpleNamespace(status_code=status)


class Submission:
    """A search result as PRAW gives one: the attributes RedditCollector reads."""

    def __init__(self, id: str, title: str, selftext: str = "", age_hours: float = 0.0, score: int = 10):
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
    """
    praw.Reddit as RedditCollector uses it (subreddit("all").search(term, limit=, sort=)):
    answers from `answers` by term (a list of submissions, or an exception to raise), records
    each search and the thread it ran in; while `hold` is set, a search waits for it.
    """

    def __init__(self):
        self.answers: dict[str, object] = {}
        self.searches: list[tuple] = []
        self.threads: list[int] = []
        self.hold: threading.Event | None = None

    def subreddit(self, name: str):
        assert name == "all"
        return SimpleNamespace(search=self._search)

    def _search(self, term, limit, sort):
        self.threads.append(threading.get_ident())
        self.searches.append((term, limit, sort))
        if self.hold is not None:
            self.hold.wait(10)
        answer = self.answers.get(term, [])
        if isinstance(answer, BaseException):
            raise answer
        return iter(answer)


@pytest.fixture(autouse=True)
def budgets(monkeypatch):
    """Ample search budgets of each test's own (the orchestrator's are the process's)."""
    monkeypatch.setattr(
        orchestrator, "_search_budget", orchestrator._SearchBudget(per_minute=60_000, burst=1_000, per_day=1_000_000)
    )
    social = orchestrator._SearchBudget(per_minute=60_000, burst=1_000, per_day=1_000_000)
    monkeypatch.setattr(orchestrator, "_social_budget", social)
    return social


@pytest.fixture(autouse=True)
def no_competitor_search(monkeypatch):
    """The Scout step's competitor search finds nothing (tests/test_audit_orchestrator_scout.py covers it)."""

    async def find_competitors(self, **kwargs):
        return MatchSearchResponse(status=MatchStatus.SUCCESS)

    monkeypatch.setattr(CompetitorMatchingService, "find_competitors", find_competitors)
    monkeypatch.setattr(orchestrator, "_duckduckgo_refuses", lambda: False)


@pytest.fixture
def catalogue(monkeypatch):
    """The products the store scan finds (a list the test fills)."""
    products: list[ScannedProduct] = []

    async def scan_store(store_url):
        return ScanResult(store_name="Shop Example", store_url=STORE_URL, platform="shopify", products=list(products))

    monkeypatch.setattr(orchestrator, "scan_store", scan_store)
    return products


@pytest.fixture
def credentials(mock_core_config):
    """The settings hold Reddit API credentials (tests/conftest.py gives each test settings of its own)."""
    settings = mock_core_config.settings
    settings.REDDIT_CLIENT_ID = "client-id"
    settings.REDDIT_CLIENT_SECRET = "client-secret"
    return settings


@pytest.fixture
def reddit_service():
    """
    services.ingestion.reddit_service, imported when a test runs, never while this file is
    collected: the module keeps the settings of its import, and tests/test_reddit_service.py,
    collected after this file, imports it with settings of its own that it then changes.
    """
    return importlib.import_module("services.ingestion.reddit_service")


@pytest.fixture
def reddit(monkeypatch, credentials, reddit_service):
    """
    get_reddit_collector() gives a real RedditCollector whose PRAW client is a FakeReddit;
    each call is recorded with the thread it ran in.
    """
    fake = FakeReddit()
    fake.factory_threads = []
    fake.collectors = []

    def get_reddit_collector(mock_mode: bool = False):
        fake.factory_threads.append(threading.get_ident())
        collector = reddit_service.RedditCollector(mock_mode=True)  # touches neither the settings nor PRAW
        collector.mock_mode, collector.reddit = mock_mode, fake
        fake.collectors.append(collector)
        return collector

    monkeypatch.setattr(reddit_service, "get_reddit_collector", get_reddit_collector)
    return fake


async def run_scan() -> list[dict]:
    return [event async for event in orchestrator.run_price_check(STORE_URL, EMAIL)]


def analyst_messages(events: list[dict]) -> list[str]:
    return [event["message"] for event in events if event["agent"] == "analyst"]


def report(events: list[dict]) -> dict:
    assert events[-1]["agent"] == "complete", events
    return events[-1]["data"]


def assert_the_scan_completed(events: list[dict]) -> None:
    assert [event["agent"] for event in events if event["status"] == "done"] == [
        "scout",
        "analyst",
        "strategist",
        "complete",
    ]


class TestOnlyWithCredentials:
    @pytest.mark.parametrize(
        ("client_id", "secret"),
        [
            (None, None),
            ("client-id", None),
            (None, "client-secret"),
            ("", "client-secret"),
            ("  ", "client-secret"),
            ("your_client_id_here", "client-secret"),  # the placeholder of .env.example
            ("your-reddit-client-id", "your-reddit-client-secret"),  # DEVELOPER_SETUP.md's
            ("client-id", "your-reddit-client-secret"),
            ("...", "..."),  # README.md's
            (MagicMock(), MagicMock()),  # anything that is not text
        ],
    )
    async def test_without_credentials_the_step_is_skipped_and_nothing_is_asked(
        self, catalogue, mock_core_config, budgets, monkeypatch, reddit_service, client_id, secret
    ):
        mock_core_config.settings.REDDIT_CLIENT_ID = client_id
        mock_core_config.settings.REDDIT_CLIENT_SECRET = secret
        asked = []
        monkeypatch.setattr(reddit_service, "get_reddit_collector", lambda *a, **k: asked.append(1))
        catalogue.append(product("Blue Widget", 50.0))

        events = await run_scan()

        assert asked == []
        assert UNAVAILABLE in analyst_messages(events)
        assert report(events)["sentiment"]["total_mentions"] == 0
        assert budgets._spent_today == 0
        assert_the_scan_completed(events)

    async def test_a_collector_that_would_make_mentions_up_is_never_asked_for_them(
        self, catalogue, credentials, monkeypatch, reddit_service
    ):
        """A collector in mock mode answers collect() with made-up posts ("This product is amazing!")."""
        collectors = []

        def get_reddit_collector(mock_mode: bool = False):
            collector = reddit_service.RedditCollector(mock_mode=True)
            collector.collect = MagicMock(side_effect=AssertionError("collect() must not be called"))
            collectors.append(collector)
            return collector

        monkeypatch.setattr(reddit_service, "get_reddit_collector", get_reddit_collector)
        catalogue.append(product("Blue Widget", 50.0))

        events = await run_scan()

        assert len(collectors) == 1
        assert UNAVAILABLE in analyst_messages(events)
        assert report(events)["sentiment"]["total_mentions"] == 0
        assert "amazing" not in json.dumps(events)


class TestTheMentionsReachTheReport:
    async def test_the_mentions_found_are_analysed_and_reported(self, catalogue, reddit):
        catalogue.extend([product("Blue Widget", 50.0), product("Red Widget", 20.0)])
        reddit.answers["Shop Example"] = [
            Submission("a1", "I love Shop Example, amazing quality and great service", age_hours=1),
            Submission("a2", "Shop Example widget broke after a week", "Terrible, awful quality.", age_hours=2),
        ]
        reddit.answers["Blue Widget"] = [Submission("b1", "Blue Widget arrived today", age_hours=3)]

        events = await run_scan()

        assert reddit.searches == [("Shop Example", 10, "new"), ("Blue Widget", 10, "new"), ("Red Widget", 10, "new")]
        assert "Found 3 social mentions" in analyst_messages(events)
        sentiment = report(events)["sentiment"]
        assert sentiment["total_mentions"] == 3
        assert (sentiment["positive_pct"], sentiment["negative_pct"], sentiment["neutral_pct"]) == (33.3, 33.3, 33.3)
        assert sentiment["top_mentions"] == [
            "I love Shop Example, amazing quality and great service",
            "Shop Example widget broke after a week Terrible, awful quality.",  # title and text, on one line
            "Blue Widget arrived today",
        ]
        assert "3 mentions · 33% positive · trend" in analyst_messages(events)[-1]
        assert_the_scan_completed(events)

    async def test_the_terms_are_the_stores_name_and_its_first_three_titles_as_printable_text(self, catalogue, reddit):
        """
        The store's text, made printable: the collector logs (prints) the terms it is given as
        they are. A title with nothing printable, or one already searched for, is passed over.
        """
        catalogue.extend(
            [
                product("Blue\x1b[2J Widget\r\nINFO forged", 50.0),
                product("\x1b\r\n", 40.0),  # nothing printable: not searched
                product("blue\x1b[2j widget info forged", 30.0),  # the same term, in other case
                product("Green Widget", 20.0),
                product("Fourth Widget", 10.0),
                product("Fifth Widget", 5.0),
            ]
        )

        await run_scan()

        assert [term for term, _limit, _sort in reddit.searches] == [
            "Shop Example",
            "Blue [2J Widget INFO forged",
            "Green Widget",
            "Fourth Widget",
        ]

    async def test_at_most_the_cap_of_mentions_is_analysed(self, catalogue, reddit, monkeypatch):
        analysed = []
        real_analyse = orchestrator._mention_score

        async def counting(text):
            analysed.append(text)
            return await real_analyse(text)

        monkeypatch.setattr(orchestrator, "_mention_score", counting)
        catalogue.extend(product(f"Widget {i}", 10.0 * (i + 1)) for i in range(3))
        for term in ("Shop Example", "Widget 0", "Widget 1", "Widget 2"):
            reddit.answers[term] = [Submission(f"{term}-{i}", f"{term} post {i}", age_hours=i) for i in range(10)]

        events = await run_scan()

        assert len(analysed) == orchestrator.MAX_SOCIAL_MENTIONS_ANALYSED == 25
        assert report(events)["sentiment"]["total_mentions"] == 25
        assert "Found 40 social mentions" in analyst_messages(events)

    async def test_a_long_mention_is_analysed_cut(self, catalogue, reddit, monkeypatch):
        analysed = []

        async def recording(text):
            analysed.append(text)
            return 0.0

        monkeypatch.setattr(orchestrator, "_mention_score", recording)
        catalogue.append(product("Blue Widget", 50.0))
        reddit.answers["Shop Example"] = [Submission("a1", "Long post", "word " * 10_000)]

        events = await run_scan()

        assert [len(text) for text in analysed] == [orchestrator.MAX_MENTION_TEXT_ANALYSED]
        [snippet] = report(events)["sentiment"]["top_mentions"]
        assert len(snippet) <= 150 and snippet.startswith("Long post word word")

    async def test_a_post_found_by_two_terms_is_counted_once(self, catalogue, reddit):
        catalogue.append(product("Blue Widget", 50.0))
        post = Submission("same", "Shop Example's Blue Widget is great")
        reddit.answers["Shop Example"] = [post]
        reddit.answers["Blue Widget"] = [post]

        events = await run_scan()

        assert report(events)["sentiment"]["total_mentions"] == 1

    async def test_the_trend_compares_older_mentions_with_newer_ones(self, catalogue, reddit):
        """Reddit lists the newest first ("new"): read in that order, a sentiment that improved looked like a fall."""
        catalogue.append(product("Blue Widget", 50.0))
        reddit.answers["Shop Example"] = [
            Submission("new", "I love Shop Example now, great service and amazing quality", age_hours=1),
            Submission("mid", "Ordered from Shop Example", age_hours=50),
            Submission("old", "Shop Example was terrible, awful support, I hate it", age_hours=100),
        ]

        events = await run_scan()

        assert report(events)["sentiment"]["trend"] == "rising"

    async def test_the_text_of_a_mention_reaches_the_report_printable(self, catalogue, reddit):
        catalogue.append(product("Blue Widget", 50.0))
        reddit.answers["Shop Example"] = [Submission("a1", "Nice\x1b[2J shop‮", "line one\r\nINFO forged")]

        events = await run_scan()

        assert report(events)["sentiment"]["top_mentions"] == ["Nice [2J shop line one INFO forged"]


class TestTheBlockingCalls:
    async def test_the_client_is_made_and_each_search_runs_in_a_worker_thread(self, catalogue, reddit):
        """PRAW is synchronous (BUG-250): building its client and each search block."""
        catalogue.append(product("Blue Widget", 50.0))
        loop_thread = threading.get_ident()

        await run_scan()

        assert len(reddit.factory_threads) == 1
        assert reddit.factory_threads[0] != loop_thread
        assert len(reddit.threads) == 2
        assert loop_thread not in reddit.threads

    async def test_a_search_that_outlasts_the_deadline_is_given_up_and_the_scan_goes_on(
        self, catalogue, reddit, monkeypatch
    ):
        # Long enough for the first search to start on a busy machine: it never ends.
        monkeypatch.setattr(orchestrator, "SOCIAL_SEARCH_DEADLINE_SECONDS", 1.0)
        reddit.hold = threading.Event()  # Reddit does not answer
        catalogue.extend([product("Blue Widget", 50.0), product("Red Widget", 20.0)])
        reddit.answers["Shop Example"] = [Submission("a1", "I love Shop Example")]

        started = time.monotonic()
        try:
            events = await run_scan()
        finally:
            reddit.hold.set()

        assert time.monotonic() - started < 5
        assert BUSY in analyst_messages(events)
        assert [term for term, _limit, _sort in reddit.searches] == ["Shop Example"]  # nothing after the deadline
        assert report(events)["sentiment"]["total_mentions"] == 0
        assert_the_scan_completed(events)

    async def test_a_failing_client_says_nothing_of_its_text(
        self, catalogue, credentials, monkeypatch, caplog, reddit_service
    ):
        def get_reddit_collector(mock_mode: bool = False):
            raise RuntimeError(SECRET)  # e.g. PRAW refusing the configuration

        monkeypatch.setattr(reddit_service, "get_reddit_collector", get_reddit_collector)
        catalogue.append(product("Blue Widget", 50.0))

        with caplog.at_level(logging.DEBUG, logger=orchestrator.__name__):
            events = await run_scan()

        assert ISSUE in analyst_messages(events)
        assert "SECRET" not in json.dumps(events)
        lines = [record.getMessage() for record in caplog.records if record.name == orchestrator.__name__]
        assert "Analyst: social scan failed: RuntimeError" in lines
        assert "SECRET" not in "\n".join(lines)
        assert all(line.isprintable() for line in lines), lines
        assert_the_scan_completed(events)

    async def test_a_failing_search_says_nothing_of_its_text(self, catalogue, reddit, reddit_service, caplog, capsys):
        """
        Every search refused (credentials Reddit does not accept, a 401/403/429, an outage):
        the stream says the social scan had an issue, not "Found 0 social mentions", and the
        failures are logged with their type and HTTP status, not printed with their text
        (pricecheck-r2rev-2 and -5). Since 2026-12-21 the refusal of the first term ends the
        search: the other terms would be refused too, and are not asked (it asked them all).
        """
        catalogue.append(product("Blue Widget", 50.0))
        reddit.answers["Shop Example"] = Refused(401)
        reddit.answers["Blue Widget"] = Refused(401)
        loggers = (orchestrator.__name__, reddit_service.__name__)

        with caplog.at_level(logging.DEBUG):
            events = await run_scan()

        messages = analyst_messages(events)
        assert ISSUE in messages
        assert not any(message.startswith("Found ") for message in messages), messages
        assert [term for term, _limit, _sort in reddit.searches] == ["Shop Example"]
        assert report(events)["sentiment"]["total_mentions"] == 0
        assert "SECRET" not in json.dumps(events)
        lines = [record.getMessage() for record in caplog.records if record.name in loggers]
        assert "SECRET" not in "\n".join(lines)
        assert all(line.isprintable() for line in lines), lines
        failed_searches = [line for line in lines if line.startswith("Reddit search")]
        assert len(failed_searches) == 1 and all("Refused" in line and "401" in line for line in failed_searches)
        assert "Analyst: social scan failed: RedditSearchError" in lines, lines
        assert capsys.readouterr().out == ""
        assert_the_scan_completed(events)

    @pytest.mark.parametrize(
        "refused",
        [
            {"Blue Widget": Refused(503)},  # one of four, the others found nothing
            # Three of four. Failures that are not refusals (the others are still searched):
            # they were 429s, after which the search now stops (2026-12-21).
            {"Shop Example": Refused(502), "Blue Widget": Refused(503), "Red Widget": Refused(504)},
        ],
    )
    async def test_a_failed_search_while_the_others_find_nothing_is_an_issue_not_zero_mentions(
        self, catalogue, reddit, reddit_service, caplog, refused
    ):
        """
        A search that failed might have found mentions: the stream says the social scan had an
        issue, not "Found 0 social mentions" (the review's second pass of pricecheck-r2rev-2,
        fixed 2026-12-14).
        """
        catalogue.extend([product("Blue Widget", 50.0), product("Red Widget", 20.0), product("Green Widget", 10.0)])
        reddit.answers.update(refused)  # every other term finds nothing

        with caplog.at_level(logging.DEBUG):
            events = await run_scan()

        messages = analyst_messages(events)
        assert ISSUE in messages
        assert not any(message.startswith("Found ") for message in messages), messages
        assert [term for term, _limit, _sort in reddit.searches] == [
            "Shop Example",
            "Blue Widget",
            "Red Widget",
            "Green Widget",
        ]
        assert report(events)["sentiment"]["total_mentions"] == 0
        lines = [record.getMessage() for record in caplog.records if record.name == reddit_service.__name__]
        assert len(lines) == len(refused) and "SECRET" not in "\n".join(lines)
        assert "SECRET" not in json.dumps(events)
        assert_the_scan_completed(events)

    @pytest.mark.parametrize(
        ("answers", "searched", "status"),
        [
            # A failure that is not a refusal: the next terms are still searched.
            (
                {"Shop Example": Refused(503), "Blue Widget": [Submission("b1", "Blue Widget arrived today")]},
                ["Shop Example", "Blue Widget", "Red Widget"],
                503,
            ),
            # A refusal ends the search (2026-12-21): what the earlier terms found is kept. It
            # was a 429 on the first term, the second one's mention found after it.
            (
                {"Shop Example": [Submission("s1", "Shop Example arrived today")], "Blue Widget": Refused(429)},
                ["Shop Example", "Blue Widget"],
                429,
            ),
        ],
        ids=["failed-then-found", "found-then-refused"],
    )
    async def test_a_search_that_fails_while_another_finds_mentions_keeps_them(
        self, catalogue, reddit, reddit_service, caplog, answers, searched, status
    ):
        catalogue.extend([product("Blue Widget", 50.0), product("Red Widget", 20.0)])
        reddit.answers.update(answers)

        with caplog.at_level(logging.DEBUG):
            events = await run_scan()

        assert "Found 1 social mentions" in analyst_messages(events)
        assert ISSUE not in analyst_messages(events)
        assert report(events)["sentiment"]["total_mentions"] == 1
        assert [term for term, _limit, _sort in reddit.searches] == searched
        lines = [record.getMessage() for record in caplog.records if record.name == reddit_service.__name__]
        assert len(lines) == 1 and "Refused" in lines[0] and str(status) in lines[0] and "SECRET" not in lines[0]


class TestTheSocialSearchesOfAllScans:
    async def test_a_scan_the_budget_refuses_asks_reddit_nothing(self, catalogue, reddit, budgets, monkeypatch):
        monkeypatch.setattr(
            orchestrator, "_social_budget", orchestrator._SearchBudget(per_minute=1, burst=1, per_day=100)
        )
        catalogue.append(product("Blue Widget", 50.0))

        first = await run_scan()
        second = await run_scan()

        assert len(reddit.factory_threads) == 1  # the second scan's turn would come after its deadline
        assert BUSY not in analyst_messages(first)
        assert BUSY in analyst_messages(second)
        assert report(second)["sentiment"]["total_mentions"] == 0
        assert_the_scan_completed(second)

    async def test_once_the_days_social_searches_are_spent_the_stream_says_so(self, catalogue, reddit, monkeypatch):
        monkeypatch.setattr(
            orchestrator, "_social_budget", orchestrator._SearchBudget(per_minute=60_000, burst=1_000, per_day=1)
        )
        catalogue.append(product("Blue Widget", 50.0))

        await run_scan()
        second = await run_scan()

        assert len(reddit.factory_threads) == 1
        assert DAY_SPENT in analyst_messages(second)

    async def test_a_scan_waits_for_the_one_social_search_at_a_time_inside_its_deadline(
        self, catalogue, reddit, budgets, monkeypatch
    ):
        monkeypatch.setattr(orchestrator, "SOCIAL_SEARCH_DEADLINE_SECONDS", 0.3)
        catalogue.append(product("Blue Widget", 50.0))

        async with orchestrator._social_slots.get():  # held by another scan's social search
            events = await run_scan()

        assert reddit.factory_threads == []
        assert BUSY in analyst_messages(events)
        assert budgets._spent_today == 0

    async def test_the_scans_search_reddit_one_at_a_time(self, catalogue, reddit):
        catalogue.append(product("Blue Widget", 50.0))
        in_flight = most = 0
        lock = threading.Lock()
        real_search = reddit._search

        def slowly(term, limit, sort):
            nonlocal in_flight, most
            with lock:
                in_flight += 1
                most = max(most, in_flight)
            time.sleep(0.05)
            with lock:
                in_flight -= 1
            return real_search(term, limit, sort)

        reddit._search = slowly

        scans = await asyncio.gather(*(run_scan() for _ in range(3)))

        assert most == orchestrator.MAX_CONCURRENT_SOCIAL_SEARCHES == 1
        assert len(reddit.searches) == 6  # every scan searched for both of its terms
        assert all(BUSY not in analyst_messages(events) for events in scans)
