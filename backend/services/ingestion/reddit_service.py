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
"""

import asyncio
import logging
from datetime import UTC, datetime

from core.config import settings
from services.ingestion.base import BaseCollector, CollectedMention, SocialSource

logger = logging.getLogger(__name__)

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

    def __init__(self, failed: int, error_type: str, status: int | None) -> None:
        self.failed = failed
        self.error_type = error_type
        self.status = status
        answer = f"HTTP {status}" if status is not None else "no HTTP answer"
        super().__init__(f"{failed} Reddit search(es) failed, the last with {error_type} ({answer})")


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

        A search that fails is logged and skipped; RedditSearchError when a search failed and
        none found a mention (what failed might have: not "no mentions"), or, with
        all_or_nothing=True, at the first that fails (nothing is returned).
        RedditNotConfiguredError without a PRAW client: made-up posts come only in mock mode.
        """
        if self.mock_mode:
            return self._generate_mock_data(keywords, limit)
        if self.reddit is None:
            raise RedditNotConfiguredError("Reddit API credentials are not configured")
        return await self._collect_real_data(keywords, limit, all_or_nothing=all_or_nothing)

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
                logger.warning(
                    "Reddit search %d of %d failed: %s (HTTP status %s)", number, len(keywords), error_type, status
                )
                if all_or_nothing:
                    raise RedditSearchError(failed, error_type, status) from None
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
