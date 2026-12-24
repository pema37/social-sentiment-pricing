"""
services/ingestion/reddit_service.py, fixed 2026-12-11 (pricecheck-r2rev-1 to -4).

  * No mention is made up outside mock mode. Without a PRAW client (no credentials),
    collect() answered with its mock posts ("This product is amazing!", engagement 46 to
    579), and the merchants' social ingestion stored them as real mentions. collect() now
    raises RedditNotConfiguredError; the mock posts come only with mock_mode=True, which
    only tests ask for.
  * reddit_configured() says whether the settings hold Reddit API credentials. A
    placeholder is none: .env.example's "your_client_id_here", DEVELOPER_SETUP.md's
    "your-reddit-client-id" / "your-reddit-client-secret", README's "...".
  * A search that fails is logged with the module's logger, with the error's type and HTTP
    status only (never its text, never the term searched for); it was print()ed to stdout
    and dropped. When a search failed and none found a mention (until 2026-12-14: only
    when every search failed), collect() raises RedditSearchError, so refused credentials,
    a 401/403/429 or an outage no longer read as "no mentions"; with all_or_nothing=True
    the first failed search raises.
  * The client is built with settings.REDDIT_USER_AGENT (ignored before: always
    "SocialSentimentPricing/1.0") and without PRAW's update check, which sent a request
    to PyPI from the first client of each process.

Nothing here reaches the network: the PRAW client is a stand-in, or real PRAW (no request
is made while a client is built) with its update check replaced by a recorder.

reddit_service is imported when a test runs, never while this file is collected: the
module keeps the settings of its import, and tests/test_reddit_service.py imports it
with settings of its own (see tests/test_audit_orchestrator_analyst.py).
"""

import importlib
import logging
import sys
from datetime import UTC, datetime
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest

SECRET = "SECRET-token-abc123\r\nINFO forged"
LOGGER = "services.ingestion.reddit_service"


@pytest.fixture
def reddit_service():
    return importlib.import_module("services.ingestion.reddit_service")


class Refused(Exception):
    """An error as prawcore raises one for an HTTP answer (the response on `.response`); its text holds a secret."""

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
        self.created_utc = 1_765_400_000.0
        self.subreddit = "widgets"
        self.upvote_ratio = 0.9


class FakeReddit:
    """praw.Reddit as RedditCollector uses it: answers by term (submissions, or an exception to raise)."""

    def __init__(self, answers: dict):
        self.answers = answers
        self.searches: list[str] = []

    def subreddit(self, name: str):
        assert name == "all"
        return SimpleNamespace(search=self._search)

    def _search(self, term, limit, sort):
        self.searches.append(term)
        answer = self.answers.get(term, [])
        if isinstance(answer, BaseException):
            raise answer
        return iter(answer)


def collector_with(reddit_service, client):
    """A real RedditCollector whose PRAW client is `client` (built in mock mode: it touches neither the settings nor PRAW)."""
    collector = reddit_service.RedditCollector(mock_mode=True)
    collector.mock_mode, collector.reddit = False, client
    return collector


def settings(client_id=None, secret=None, user_agent=None):
    return SimpleNamespace(REDDIT_CLIENT_ID=client_id, REDDIT_CLIENT_SECRET=secret, REDDIT_USER_AGENT=user_agent)


@pytest.fixture
def praw_stub(monkeypatch):
    """A stand-in `praw` module whose Reddit records how it was called."""
    module = ModuleType("praw")
    module.Reddit = MagicMock(name="praw.Reddit")
    monkeypatch.setitem(sys.modules, "praw", module)
    return module.Reddit


def messages(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == LOGGER]


# =====================================================================
# pricecheck-r2rev-1: no mention is made up outside mock mode
# =====================================================================


class TestNoMentionIsMadeUp:
    async def test_without_a_client_collect_raises_and_makes_nothing_up(self, reddit_service, monkeypatch, praw_stub):
        monkeypatch.setattr(reddit_service, "settings", settings())  # no credentials
        collector = reddit_service.get_reddit_collector()
        assert collector.reddit is None
        praw_stub.assert_not_called()

        with pytest.raises(Exception) as raised:  # the type is checked by name below
            await collector.collect(["widget"], limit=10)

        assert type(raised.value).__name__ == "RedditNotConfiguredError"

    async def test_mock_mode_still_makes_its_posts_up_for_the_tests_that_ask(self, reddit_service):
        collected = await reddit_service.RedditCollector(mock_mode=True).collect(["widget"], limit=10)

        assert len(collected) == 6
        assert all(mention.raw_data["mock"] is True for mention in collected)


class TestRedditConfigured:
    @pytest.mark.parametrize(
        ("client_id", "secret"),
        [
            ("Xy3_kQ9-abcDEF", "s3cr3t_VALUE-0123456789ab"),
            ("  Xy3_kQ9-abcDEF ", "s3cr3t"),  # spaces around a value are not a placeholder
        ],
    )
    def test_credentials_count(self, reddit_service, mock_core_config, client_id, secret):
        mock_core_config.settings.REDDIT_CLIENT_ID = client_id
        mock_core_config.settings.REDDIT_CLIENT_SECRET = secret

        assert reddit_service.reddit_configured() is True

    @pytest.mark.parametrize(
        ("client_id", "secret"),
        [
            (None, None),
            ("Xy3_kQ9-abcDEF", None),
            (None, "s3cr3t"),
            ("", "s3cr3t"),
            ("   ", "s3cr3t"),
            ("Xy3_kQ9-abcDEF", " \t"),
            (MagicMock(), MagicMock()),  # anything that is not text
            ("your_client_id_here", "s3cr3t"),  # .env.example
            ("your-reddit-client-id", "your-reddit-client-secret"),  # DEVELOPER_SETUP.md
            ("Xy3_kQ9-abcDEF", "your-reddit-client-secret"),
            ("YOUR_CLIENT_ID", "YOUR_CLIENT_SECRET"),
            ("...", "..."),  # README.md
            ("Xy3_kQ9-abcDEF", "..."),
        ],
    )
    def test_no_credentials_or_placeholders_do_not(self, reddit_service, mock_core_config, client_id, secret):
        mock_core_config.settings.REDDIT_CLIENT_ID = client_id
        mock_core_config.settings.REDDIT_CLIENT_SECRET = secret

        assert reddit_service.reddit_configured() is False

    def test_the_collector_takes_no_placeholder_for_credentials(self, reddit_service, monkeypatch, praw_stub):
        monkeypatch.setattr(reddit_service, "settings", settings("your-reddit-client-id", "your-reddit-client-secret"))

        collector = reddit_service.RedditCollector()

        assert collector.reddit is None
        praw_stub.assert_not_called()


# =====================================================================
# pricecheck-r2rev-2: a failed search is logged, and a failure is not "no mentions"
# =====================================================================


class TestAFailedSearch:
    # Since 2026-12-21 a refusal (401, 403, 429) ends the search: the other terms are not asked
    # (tests/test_r3b_small_a_reddit_limits.py). The failures here are not refusals (5xx), after
    # which the other terms are still searched; they were 401 and 429 before.
    async def test_it_is_logged_with_its_type_and_status_only_and_never_printed(self, reddit_service, caplog, capsys):
        client = FakeReddit({"bad term": Refused(503), "good term": [Submission("g1", "A good post")]})
        collector = collector_with(reddit_service, client)

        with caplog.at_level(logging.DEBUG, logger=LOGGER):
            collected = await collector.collect(["bad term", "good term"], limit=10)

        assert [mention.source_id for mention in collected] == ["g1"]  # the other search's mentions are kept
        assert capsys.readouterr().out == ""  # nothing on stdout
        [line] = messages(caplog)
        assert "Refused" in line and "503" in line
        assert "SECRET" not in line and "bad term" not in line
        assert [record.levelno for record in caplog.records if record.name == LOGGER] == [logging.WARNING]

    async def test_when_every_search_fails_collect_raises(self, reddit_service, caplog):
        client = FakeReddit({"first": Refused(503), "second": Refused(500)})
        collector = collector_with(reddit_service, client)

        with caplog.at_level(logging.DEBUG, logger=LOGGER), pytest.raises(Exception) as raised:
            await collector.collect(["first", "second"], limit=10)

        error = raised.value
        assert type(error).__name__ == "RedditSearchError"
        assert (error.failed, error.error_type, error.status) == (2, "Refused", 500)  # the last one's
        assert "SECRET" not in str(error) and "SECRET" not in repr(error)
        assert "Refused" in str(error) and "500" in str(error)
        assert client.searches == ["first", "second"]
        assert len(messages(caplog)) == 2

    @pytest.mark.parametrize(
        "answers",
        [
            {"quiet term": [], "bad term": Refused(503), "another quiet term": []},
            {"quiet term": Refused(502), "bad term": Refused(503), "another quiet term": []},
        ],
    )
    async def test_a_failed_search_while_the_others_find_nothing_raises(self, reddit_service, caplog, answers):
        """
        Not "no mentions" either: the failed search might have found some (the review's
        second pass of pricecheck-r2rev-2, fixed 2026-12-14). Every term is still searched
        after a failure that is not a refusal.
        """
        client = FakeReddit(answers)
        collector = collector_with(reddit_service, client)
        failed = [answer for answer in answers.values() if isinstance(answer, Exception)]

        with caplog.at_level(logging.DEBUG, logger=LOGGER), pytest.raises(Exception) as raised:
            await collector.collect(["quiet term", "bad term", "another quiet term"], limit=10)

        error, last = raised.value, failed[-1].response.status_code
        assert type(error).__name__ == "RedditSearchError"
        assert (error.failed, error.error_type, error.status) == (len(failed), "Refused", last)  # the last one's
        assert client.searches == ["quiet term", "bad term", "another quiet term"]
        assert len(messages(caplog)) == len(failed)
        assert "SECRET" not in str(error)

    async def test_an_error_without_an_http_answer_has_no_status(self, reddit_service):
        collector = collector_with(reddit_service, FakeReddit({"term": ConnectionError(SECRET)}))

        with pytest.raises(Exception) as raised:
            await collector.collect(["term"], limit=10)

        assert (raised.value.error_type, raised.value.status) == ("ConnectionError", None)
        assert "SECRET" not in str(raised.value)

    async def test_a_real_prawcore_error_gives_its_status(self, reddit_service):
        exceptions = pytest.importorskip("prawcore.exceptions")
        forbidden = exceptions.Forbidden(SimpleNamespace(status_code=403))
        collector = collector_with(reddit_service, FakeReddit({"term": forbidden}))

        with pytest.raises(Exception) as raised:
            await collector.collect(["term"], limit=10)

        assert (raised.value.error_type, raised.value.status) == ("Forbidden", 403)

    async def test_all_or_nothing_raises_at_the_first_failed_search(self, reddit_service):
        client = FakeReddit({"good term": [Submission("g1", "A good post")], "bad term": Refused(503)})
        collector = collector_with(reddit_service, client)

        with pytest.raises(Exception) as raised:
            await collector.collect(["good term", "bad term", "never searched"], limit=10, all_or_nothing=True)

        assert (type(raised.value).__name__, raised.value.failed, raised.value.status) == ("RedditSearchError", 1, 503)
        assert client.searches == ["good term", "bad term"]  # nothing after the failure

    async def test_all_or_nothing_returns_every_mention_when_every_search_worked(self, reddit_service):
        client = FakeReddit({"a": [Submission("a1", "First")], "b": [Submission("b1", "Second")]})

        collected = await collector_with(reddit_service, client).collect(["a", "b"], limit=10, all_or_nothing=True)

        assert [mention.source_id for mention in collected] == ["a1", "b1"]
        assert collected[0].published_at == datetime.fromtimestamp(1_765_400_000.0, tz=UTC)

    async def test_no_term_no_search_and_no_error(self, reddit_service):
        client = FakeReddit({})

        assert await collector_with(reddit_service, client).collect([], limit=10) == []
        assert client.searches == []


# =====================================================================
# pricecheck-r2rev-3 and -4: the client PRAW is given
# =====================================================================


@pytest.fixture
def real_praw(monkeypatch):
    """Real PRAW, its update check replaced by a recorder and marked not yet done in this process."""
    praw = pytest.importorskip("praw")
    praw_reddit = importlib.import_module("praw.reddit")
    checks = []
    monkeypatch.setattr(praw_reddit, "update_check", lambda package, version: checks.append((package, version)))
    monkeypatch.setattr(praw_reddit, "UPDATE_CHECKER_MISSING", False)
    monkeypatch.setattr(praw.Reddit, "update_checked", False)
    return checks


class TestTheClient:
    def test_it_does_not_ask_pypi_for_a_newer_praw(self, reddit_service, monkeypatch, real_praw):
        monkeypatch.setattr(reddit_service, "settings", settings("Xy3_kQ9-abcDEF", "s3cr3t", "web:example:v1"))

        collector = reddit_service.RedditCollector()

        assert collector.reddit is not None
        assert real_praw == []
        assert collector.reddit.config.check_for_updates is False

    def test_its_user_agent_is_the_settings(self, reddit_service, monkeypatch, real_praw):
        agent = "web:com.example.actualprice:v1.2 (by /u/someone)"
        monkeypatch.setattr(reddit_service, "settings", settings("Xy3_kQ9-abcDEF", "s3cr3t", agent))

        collector = reddit_service.get_reddit_collector()

        assert collector.reddit.config.user_agent == agent

    def test_a_user_agent_given_wins(self, reddit_service, monkeypatch, praw_stub):
        monkeypatch.setattr(reddit_service, "settings", settings("Xy3_kQ9-abcDEF", "s3cr3t", "from-settings/1.0"))

        reddit_service.RedditCollector(user_agent="given/2.0")

        assert praw_stub.call_args.kwargs["user_agent"] == "given/2.0"
        assert praw_stub.call_args.kwargs["check_for_updates"] is False

    @pytest.mark.parametrize("configured", ["", "   ", None, MagicMock()])
    def test_without_a_usable_setting_it_is_the_default(self, reddit_service, monkeypatch, praw_stub, configured):
        monkeypatch.setattr(reddit_service, "settings", settings("Xy3_kQ9-abcDEF", "s3cr3t", configured))

        reddit_service.RedditCollector()

        assert praw_stub.call_args.kwargs["user_agent"] == "SocialSentimentPricing/1.0"
