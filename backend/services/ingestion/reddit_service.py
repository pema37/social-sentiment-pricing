# backend/services/ingestion/reddit_service.py
"""
Reddit mentions through PRAW: RedditCollector, made by get_reddit_collector().

FIXED (2026-12-11):
  * No mention is made up outside mock mode. Without a PRAW client (no credentials),
    collect() answered with its mock posts, and the merchants' social ingestion stored them
    as real mentions, which then fed the volume and viral signals of price recommendations
    (pricecheck-r2rev-1). collect() now raises RedditNotConfiguredError; the mock posts come
    only with mock_mode=True, which only tests ask for. reddit_configured() says whether the
    settings hold credentials: a placeholder (.env.example's, DEVELOPER_SETUP.md's,
    README's) is none.
  * A search that fails is logged (the error's type and HTTP status: never its text, never
    the term), where it was print()ed and dropped; when a search failed and none found a
    mention, collect() raises RedditSearchError, so refused credentials, a 401/403/429 or
    an outage no longer read as "no mentions" (pricecheck-r2rev-2; until 2026-12-14 only
    when every search failed). With all_or_nothing=True the first failed search raises.
  * The client is built with settings.REDDIT_USER_AGENT, which was ignored
    (pricecheck-r2rev-3), and without PRAW's update check, which sent a request to PyPI
    from the first client of each process (pricecheck-r2rev-4).

FIXED (2026-12-21, round 3b): a search no longer goes on into a wait inside PRAW. Reddit's
answers say how many requests the credentials have left in the current window and when it
resets; PRAW's limiter keeps that (reddit.auth.limits), and when nothing is left its next
request sleeps until the reset, up to 600 s, in the thread that asked: an asyncio.to_thread
thread of the API process for the public Price Check, whose scan gives up after 15 s while the
thread sleeps on (each later scan left another one, in the default pool the Gemini calls of
services/ai_generator.py use too). And after Reddit refused a term (401, 403, 429) the next
terms were asked all the same: a refused-credentials scan sent 4 requests where 1 says it all.
Now collect() stops at a refusal and before any term while the limiter reports nothing left
(rate_limit_reset_in), and returns what the earlier terms found; when they found nothing it
raises RedditSearchError as before, RedditRateLimitedError when no search failed.
"""

import asyncio
import logging
import math
import time
from datetime import UTC, datetime

from core.config import settings
from services.ingestion.base import BaseCollector, CollectedMention, SocialSource

logger = logging.getLogger(__name__)

# Reddit's refusals: credentials it does not accept (401), no permission (403), too many
# requests (429). After one, the other terms of a collect() are not searched: they would be
# refused too. (workers/tasks/ingestion_tasks.py pauses its process after one: the same set.)
REFUSED_STATUSES = frozenset({401, 403, 429})

# The user agent when neither the caller nor the settings (REDDIT_USER_AGENT) give one.
# Reddit's API rules ask for "<platform>:<app id>:<version> (by /u/<username>)": set
# REDDIT_USER_AGENT to that.
DEFAULT_USER_AGENT = "SocialSentimentPricing/1.0"
# A credential that stands for "not set": .env.example's client id is "your_client_id_here",
# DEVELOPER_SETUP.md's "your-reddit-client-id" and "your-reddit-client-secret", README's "...".
_PLACEHOLDER_PREFIXES = ("your_", "your-")


class RedditNotConfiguredError(RuntimeError):
    """collect() outside mock mode without a PRAW client: the settings hold no Reddit API credentials."""


class RedditSearchError(RuntimeError):
    """
    Reddit searches of a collect() failed and none of its searches found a mention (with
    all_or_nothing=True: one failed). Says how many failed, and the last one's error type
    and HTTP status (None without an HTTP answer); never an error's text, which may quote
    the request.
    """

    def __init__(self, failed: int, error_type: str, status: int | None, *, message: str | None = None) -> None:
        self.failed = failed
        self.error_type = error_type
        self.status = status
        answer = f"HTTP {status}" if status is not None else "no HTTP answer"
        super().__init__(message or f"{failed} Reddit search(es) failed, the last with {error_type} ({answer})")


class RedditRateLimitedError(RedditSearchError):
    """
    No search of a collect() failed, but `skipped` of them were not made because Reddit's last
    answer to the client said no request is left in its rate-limit window (PRAW would have
    slept until it resets), and the searches made found no mention (with all_or_nothing=True:
    whenever one was not made). `retry_in`: the seconds until the window resets (more than 0).
    The client is sound: a caller that keeps it may ask again once the window has reset.
    """

    def __init__(self, skipped: int, retry_in: float) -> None:
        self.skipped = skipped
        self.retry_in = retry_in
        super().__init__(
            0,
            "RateLimitUsedUp",
            None,
            message=(
                f"{skipped} Reddit search(es) not made: no request is left until Reddit's "
                f"rate-limit window resets in {math.ceil(retry_in)} s"
            ),
        )


def _finite_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # an int too large for a float
        return False


def _seconds_until_reset(reddit: object) -> float:
    """
    The seconds until Reddit's rate-limit window resets, when its last answer to this PRAW
    client said no request is left in it (x-ratelimit-remaining 0): PRAW's next request would
    sleep that long first. 0 when one is left, before any answer, once the window has reset,
    and when the client cannot say (reddit.auth.limits, PRAW's public reading of its limiter,
    missing or not numbers).
    """
    try:
        limits = reddit.auth.limits
        remaining, reset_at = limits.get("remaining"), limits.get("reset_timestamp")
    except Exception:
        return 0.0
    if not _finite_number(remaining) or not _finite_number(reset_at) or remaining > 0:
        return 0.0
    return max(0.0, reset_at - time.time())


def _usable_credential(value: object) -> bool:
    """True for text that may be a Reddit credential: not blank, not a placeholder."""
    if not isinstance(value, str):
        return False
    text = value.strip()
    return bool(text.strip(".")) and not text.lower().startswith(_PLACEHOLDER_PREFIXES)


def reddit_configured() -> bool:
    """
    True when the settings hold Reddit API credentials: REDDIT_CLIENT_ID and
    REDDIT_CLIENT_SECRET, neither blank nor a placeholder. Without them there is no PRAW
    client, and nothing is asked of Reddit.
    """
    # The settings as they are now, not as this module was imported with (tests give each
    # test settings of its own); in the application they are the same object.
    from core.config import settings as current

    return _usable_credential(getattr(current, "REDDIT_CLIENT_ID", None)) and _usable_credential(
        getattr(current, "REDDIT_CLIENT_SECRET", None)
    )


def _user_agent(given: str | None) -> str:
    """The user agent for PRAW: the one given, else settings.REDDIT_USER_AGENT, else DEFAULT_USER_AGENT."""
    for candidate in (given, getattr(settings, "REDDIT_USER_AGENT", None)):
        if isinstance(candidate, str) and candidate.strip():
            return candidate.strip()
    return DEFAULT_USER_AGENT


def _http_status(error: BaseException) -> int | None:
    """The HTTP status of the answer `error` is about (prawcore keeps the response on .response), or None."""
    status = getattr(getattr(error, "response", None), "status_code", None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


class RedditCollector(BaseCollector):
    """
    Reddit data collector using PRAW.
    Searches subreddits for mentions matching product keywords.
    """

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        user_agent: str | None = None,
        mock_mode: bool = False,
    ):
        self.mock_mode = mock_mode
        self.reddit = None

        if not mock_mode:
            cid = client_id or settings.REDDIT_CLIENT_ID
            secret = client_secret or settings.REDDIT_CLIENT_SECRET

            if _usable_credential(cid) and _usable_credential(secret):
                import praw

                self.reddit = praw.Reddit(
                    client_id=cid,
                    client_secret=secret,
                    user_agent=_user_agent(user_agent),
                    # Else the first client of each process asks PyPI for a newer PRAW.
                    check_for_updates=False,
                )

    @property
    def source(self) -> SocialSource:
        return SocialSource.REDDIT

    async def collect(
        self, keywords: list[str], limit: int = 100, *, all_or_nothing: bool = False
    ) -> list[CollectedMention]:
        """
        The newest posts on Reddit for each keyword, at most `limit` each, in the order found.

        A search that fails is logged and skipped. The search stops after Reddit refuses one
        (REFUSED_STATUSES), and before any keyword while Reddit's rate limit has no request
        left (rate_limit_reset_in): what the earlier keywords found is returned.
        RedditSearchError when a search failed and none found a mention (what failed might
        have: not "no mentions"), or, with all_or_nothing=True, at the first that fails (nothing
        is returned); RedditRateLimitedError, a kind of it, when the rate limit stopped the
        search, none failed and none found a mention (with all_or_nothing=True: whenever it
        stopped the search).
        RedditNotConfiguredError without a PRAW client: made-up posts come only in mock mode.
        """
        if self.mock_mode:
            return self._generate_mock_data(keywords, limit)
        if self.reddit is None:
            raise RedditNotConfiguredError("Reddit API credentials are not configured")
        return await self._collect_real_data(keywords, limit, all_or_nothing=all_or_nothing)

    def rate_limit_reset_in(self) -> float:
        """
        The seconds until Reddit's rate-limit window resets, while its last answer to this
        client said no request is left in it: a search now would wait that long inside PRAW,
        in the thread that asks. 0 when a request may go (see _seconds_until_reset), in mock
        mode and without a client.
        """
        if self.mock_mode or self.reddit is None:
            return 0.0
        return _seconds_until_reset(self.reddit)

    def _search_sync(self, keyword: str, limit: int):
        """Run synchronous PRAW search in a thread-safe way."""
        return list(self.reddit.subreddit("all").search(keyword, limit=limit, sort="new"))

    async def _collect_real_data(
        self, keywords: list[str], limit: int, all_or_nothing: bool = False
    ) -> list[CollectedMention]:
        mentions = []
        failed = 0
        error_type, status = "", None  # the last failed search's
        for number, keyword in enumerate(keywords, start=1):
            wait = self.rate_limit_reset_in()
            if wait > 0:
                # PRAW would sleep until the window resets (up to 600 s) in the thread that
                # asks, where nothing can stop it: this keyword and the rest are not searched.
                not_made = len(keywords) - number + 1
                logger.warning(
                    "Reddit searches %d to %d of %d not made: the rate limit has no request left for %d s",
                    number,
                    len(keywords),
                    len(keywords),
                    math.ceil(wait),
                )
                if all_or_nothing or not (mentions or failed):
                    raise RedditRateLimitedError(not_made, wait)
                break
            try:
                submissions = await asyncio.to_thread(self._search_sync, keyword, limit)
                for submission in submissions:
                    mention = CollectedMention(
                        source=SocialSource.REDDIT,
                        source_id=submission.id,
                        content=f"{submission.title}\n\n{submission.selftext}"
                        if submission.selftext
                        else submission.title,
                        author=str(submission.author) if submission.author else "[deleted]",
                        author_followers=None,
                        engagement_count=submission.score + submission.num_comments,
                        url=f"https://reddit.com{submission.permalink}",
                        published_at=datetime.fromtimestamp(submission.created_utc, tz=UTC),
                        language=None,
                        raw_data={
                            "subreddit": str(submission.subreddit),
                            "score": submission.score,
                            "num_comments": submission.num_comments,
                            "upvote_ratio": submission.upvote_ratio,
                        },
                    )
                    mentions.append(mention)
            except Exception as e:
                # The type and HTTP status only: an error's text can quote the request (the
                # term searched for), and the term comes from a merchant or a public scan.
                failed += 1
                error_type, status = type(e).__name__, _http_status(e)
                # Refused (credentials, permission, too many requests): the other keywords
                # would be refused too, and are not asked (one request, not one each).
                refused = status in REFUSED_STATUSES and not all_or_nothing
                not_made = len(keywords) - number if refused else 0
                logger.warning(
                    "Reddit search %d of %d failed: %s (HTTP status %s)%s",
                    number,
                    len(keywords),
                    error_type,
                    status,
                    f"; the other {not_made} not made" if not_made else "",
                )
                if all_or_nothing:
                    raise RedditSearchError(failed, error_type, status) from None
                if refused:
                    break
        if failed and not mentions:
            # The searches that failed might have found mentions: not "no mentions".
            raise RedditSearchError(failed, error_type, status)
        return mentions

    def _generate_mock_data(self, keywords: list[str], limit: int) -> list[CollectedMention]:
        mock_posts = [
            {"title": "This product is amazing!", "score": 150, "comments": 23},
            {"title": "Not worth the price, very disappointed", "score": 89, "comments": 45},
            {"title": "Just bought this, seems okay so far", "score": 34, "comments": 12},
            {"title": "Best purchase I've made this year!", "score": 230, "comments": 67},
            {"title": "Broke after 2 weeks, terrible quality", "score": 456, "comments": 123},
            {"title": "Exceeded my expectations, highly recommend", "score": 189, "comments": 34},
        ]

        mentions = []
        for keyword in keywords:
            for j, post in enumerate(mock_posts[:limit]):
                mentions.append(
                    CollectedMention(
                        source=SocialSource.REDDIT,
                        source_id=f"mock_{keyword}_{j}",
                        content=f"{post['title']} - discussing {keyword}",
                        author=f"reddit_user_{j}",
                        author_followers=None,
                        engagement_count=post["score"] + post["comments"],
                        url=f"https://reddit.com/r/test/comments/mock_{j}",
                        published_at=datetime.now(UTC),
                        language="en",
                        raw_data={
                            "subreddit": "test",
                            "score": post["score"],
                            "num_comments": post["comments"],
                            "mock": True,
                        },
                    )
                )
        return mentions

    async def health_check(self) -> bool:
        if self.mock_mode or self.reddit is None:
            return True
        try:
            await asyncio.to_thread(lambda: list(self.reddit.subreddit("test").hot(limit=1)))
            return True
        except Exception:
            return False


def get_reddit_collector(mock_mode: bool = False) -> RedditCollector:
    return RedditCollector(mock_mode=mock_mode)
