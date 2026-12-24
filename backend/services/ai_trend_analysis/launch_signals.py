"""
The posts the launch detector reads: what people wrote on Reddit about a competitor (BUG-545).

Until 2026-12-23 both launch routes (api/v1/routes/launch_detection.py) gave the agents posts
that were made up from the competitor's name, whatever the merchant asked for, and the answer
read like an analysis of the competitor. find_launch_posts() asks Reddit. The made-up posts,
sample_launch_signals(), are only for a run with "Simulate Launch", which the pages label as
sample data.

A post names the competitor or it is left out: Reddit is asked for the name in quotation marks,
and what it answers is checked here (names_the_competitor). Boolean words (AND, OR) are not
used: how the search treats them is not reliable.
"""

import asyncio
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from core.logging import get_logger
from core.safe_fetch import FetchSlots
from services.ai_trend_analysis.launch_detector import LaunchSignal
from services.ingestion import reddit_service
from services.ingestion.base import CollectedMention

logger = get_logger(__name__)

# A launch is news. Reddit lists the newest posts first, and the newest posts about a small shop
# can be years old: they are no sign of a launch.
POSTS_MAX_AGE_DAYS = 30
POSTS_ASKED = 25  # of Reddit, in the run's one search
# The newest that are read (as many as LaunchDetector._prepare_signal_summary lists), each up to
# so many characters: a post can have 40,000.
MAX_POSTS = 20
MAX_POST_LENGTH = 1_000
MAX_NAME_LENGTH = 100  # of the competitor's name, in the search

# The merchant waits for the search. PRAW runs in a thread, which nothing can stop: a search that
# is given up ends there on its own. The two places are the process's, so that slow answers from
# Reddit cannot fill the pool of threads that other requests use too.
SEARCH_DEADLINE_SECONDS = 15.0
_search_slots = FetchSlots(2)

NOT_CONNECTED = "Reddit is not connected to this app, so there are no posts to read."
SEARCH_FAILED = "Reddit could not be searched just now."

_APOSTROPHES = "'’ʼ`´"  # noqa: RUF001 (the signs people type for one)


@dataclass(frozen=True)
class LaunchPosts:
    """What find_launch_posts found, newest first; or, in `problem`, the text that says why Reddit could not be read."""

    signals: list[LaunchSignal] = field(default_factory=list)
    problem: str = ""


def sample_launch_signals(competitor: str) -> list[LaunchSignal]:
    """Three made-up posts that announce a launch: for "Simulate Launch" only."""
    return [
        LaunchSignal(
            source="twitter",
            content=f"{competitor} just announced their new product line! Exciting features coming soon. #newlaunch",
        ),
        LaunchSignal(
            source="reddit",
            content=f"Anyone else see the {competitor} announcement? Looks like they're releasing a competitor to our favorite product.",
        ),
        LaunchSignal(
            source="news",
            content=f"{competitor} unveils next-generation product with AI features, targeting premium market segment.",
        ),
    ]


async def find_launch_posts(competitor: str) -> LaunchPosts:
    """
    The posts on Reddit of the last POSTS_MAX_AGE_DAYS days that name `competitor`: at most
    MAX_POSTS, the newest first, without their authors. One search. Nothing is raised but a
    cancellation: a search that is refused, fails or takes longer than SEARCH_DEADLINE_SECONDS
    is a `problem`, never "no posts".
    """
    name = _search_name(competitor)
    if not name:
        return LaunchPosts()  # signs only: there is nothing to search for
    if not reddit_service.reddit_configured():
        return LaunchPosts(problem=NOT_CONNECTED)
    try:
        async with asyncio.timeout(SEARCH_DEADLINE_SECONDS), _search_slots.get():
            collector = await asyncio.to_thread(reddit_service.get_reddit_collector)
            if collector.mock_mode or collector.reddit is None:  # it would make its posts up, or has no client
                return LaunchPosts(problem=NOT_CONNECTED)
            mentions = await collector.collect([f'"{name}"'], limit=POSTS_ASKED)
    except Exception as e:
        # The type only: the collector logs the HTTP status of a refused search, and an error's
        # text can quote the request.
        logger.warning("Launch detection: Reddit could not be searched: %s", type(e).__name__)
        return LaunchPosts(problem=SEARCH_FAILED)

    oldest = datetime.now(UTC) - timedelta(days=POSTS_MAX_AGE_DAYS)
    recent = [m for m in mentions if _is_recent(m, oldest) and names_the_competitor(m.content, name)]
    return LaunchPosts(signals=[_signal(m) for m in recent[:MAX_POSTS]])


def _is_recent(mention: CollectedMention, oldest: datetime) -> bool:
    published_at = mention.published_at
    return isinstance(published_at, datetime) and published_at >= oldest


def _signal(mention: CollectedMention) -> LaunchSignal:
    """The post without its author: the agents do not need to know who wrote it."""
    return LaunchSignal(
        source=mention.source.value,
        content=mention.content[:MAX_POST_LENGTH],
        url=mention.url,
        timestamp=mention.published_at,
        engagement=mention.engagement_count,
    )


def _search_name(competitor: str) -> str:
    """`competitor` as one line that can stand between quotation marks; "" when it has no letter or digit."""
    text = "".join(c if c.isprintable() and c not in '"\\“”' else " " for c in competitor)
    name = " ".join(text.split())[:MAX_NAME_LENGTH].strip()
    return name if any(c.isalnum() for c in name) else ""


def names_the_competitor(text: str, name: str) -> bool:
    """
    True when `text` has `name` in it as whole words, whatever the case, the accents and the
    signs between the words. An apostrophe counts as a space or as nothing: "Acme's" names
    Acme, and "Levis" names Levi's. A name in a script that puts no space between words
    (Chinese, Japanese) is found anywhere in the text.
    """
    if any(unicodedata.east_asian_width(c) in "WF" for c in name):
        return _words(name, " ") in _words(text, " ")
    return any(f" {_words(name, gap)} " in f" {_words(text, gap)} " for gap in (" ", ""))


def _words(text: str, apostrophe: str) -> str:
    """The letters and digits of `text`, lower case and without accents, with one space between the words."""
    for sign in _APOSTROPHES:
        text = text.replace(sign, apostrophe)
    decomposed = unicodedata.normalize("NFKD", text).casefold()
    plain = "".join(c for c in decomposed if not unicodedata.combining(c))
    return " ".join("".join(c if c.isalnum() else " " for c in plain).split())
