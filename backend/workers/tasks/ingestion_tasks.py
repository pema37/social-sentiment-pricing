"""
FILE: backend/workers/tasks/ingestion_tasks.py
SURGICAL PATCH — only the task decorators and run_async changed.

What changed vs original:
  - fetch_all_mentions:       added queue="sentiment"
  - fetch_for_product:        added queue="sentiment"
  - process_pending_mentions: added queue="sentiment"
  - run_async:                uses persistent event loop from worker_process_init
                              signal (set in celery_app.py) instead of creating
                              and destroying a new loop on every task call.
                              New loop per call breaks httpx/aiohttp connection
                              pool reuse and adds GC overhead.

Why queue isolation: isolates ingestion work to its own Celery queue so a
Reddit spike / Gemini quota burst can never block a merchant's product sync.

All other code (get_task_session_maker, all async implementations) is
100% identical to the original file.

CHANGED (2026-12-10): fetch_for_product and process_pending_mentions send realtime
WebSocket events (new_mention / sentiment_update) after their commits, best effort.

CHANGED (2026-12-10): run_async is workers/event_loop.run_async, shared by every task
module. It also cancels and drains what a task leaves on the loop, so a task cut off by
its soft time limit no longer resumes inside a later one.

FIXED (2026-12-11): pricecheck-r2rev-1. fetch_for_product asked for the Reddit collector in
mock mode and stored its made-up posts as real mentions, every run, for every active
product: six per keyword, published "now", engagement summing to 1,452, so every product
looked viral (+5% in the signals of its price recommendations) and, in its first week of
ingestion, had a surge in mention volume. Now nothing made up is ever stored:
  * without Reddit API credentials (reddit_configured(); a placeholder counts as none)
    nothing is asked or stored, and the result says why (REDDIT_NOT_CONFIGURED);
    fetch_all_mentions then queues no product at all;
  * with them the collector is the real one, all or nothing: when a search fails, or the
    client cannot be made, nothing is stored for the product, and the result and the log
    say so (REDDIT_SEARCH_FAILED, the error's type and HTTP status, never its text: the
    result is served by GET /api/v1/sentiment/tasks/{task_id});
  * a mention marked made up (raw_data["mock"]) is never stored, and each post is stored
    once per product: a search for the newest posts finds the same ones run after run,
    and each copy was counted again in the volume and viral signals.

FIXED (2026-12-14): the review's second pass of pricecheck-r2rev-1. With Reddit credentials,
a run queued every product's fetch at once, and each fetch made a PRAW client of its own (a
token request each, and a rate limiter that never saw Reddit's headers) and searched
whatever Reddit had answered the others: for about 490 products, about 980 requests within
minutes against the 100 a minute Reddit allows the credentials, which the public Price
Check uses too, and with credentials Reddit refuses, about 490 refused requests every 30
minutes. The run now searches once first and queues nothing when that fails; it spreads the
fetches within a budget of its own; a fetch searches at most MAX_KEYWORDS_PER_PRODUCT
keywords; each worker process reuses one client; and after a refusal (401, 403, 429) the
process asks Reddit nothing for a while (see REDDIT TRAFFIC below).
"""

import asyncio
import contextlib
import os
import random
import re
import time
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from sqlmodel import select

from core.config import settings
from core.logging import get_logger
from workers.celery_app import celery_app
from workers.event_loop import run_async

logger = get_logger(__name__)


def get_task_session_maker():
    """
    Create a fresh async session maker for Celery tasks.

    Uses NullPool to prevent connection reuse across forked processes,
    which would cause "Future attached to a different loop" errors.
    """
    db_url = settings.DATABASE_URL
    if db_url.startswith("postgresql://"):
        db_url = db_url.replace("postgresql://", "postgresql+asyncpg://", 1)

    if "sslmode=" in db_url:
        db_url = re.sub(r"[\?&]sslmode=[^&]*", "", db_url)
        db_url = db_url.replace("?&", "?").replace("&&", "&").rstrip("?&")

    use_ssl = "neon.tech" in db_url or "railway" in db_url

    engine = create_async_engine(
        db_url,
        echo=False,
        poolclass=NullPool,
        connect_args={"ssl": True} if use_ssl else {},
    )
    return sessionmaker(
        engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )


# =============================================================================
# REALTIME EVENTS
# =============================================================================
#
# Sent through core.websocket's helpers (Redis pub/sub to the API processes) once the
# rows are committed: one event per product per run, not one per row. The frontend only
# refetches its sentiment queries when an event arrives, so one event does the job of
# many without a burst of refetches. They are awaited inside the task's coroutine, so
# they run on the loop run_async() uses. Best effort: a failed publish is logged and
# skipped, never fails the task, and each event waits at most _BROADCAST_TIMEOUT_SECONDS
# (the first timeout skips the rest of the run's events).

_BROADCAST_TIMEOUT_SECONDS = 1.0


async def _broadcast_new_mentions(product, mentions: list) -> None:
    """new_mention for `product`: the newest of the mentions stored this run, and how many."""
    from core.websocket import broadcast_mention_received

    try:
        newest = max(mentions, key=lambda m: m.published_at.timestamp() if m.published_at else 0.0)
        data = {
            "id": str(newest.id),
            "source": newest.source,
            "content": newest.content,
            "author": newest.author,
            "author_followers": newest.author_followers,
            "engagement_count": newest.engagement_count,
            "url": newest.url,
            "published_at": newest.published_at.isoformat() if newest.published_at else None,
            "sentiment_score": None,  # scored later, by process_pending_mentions
            "sentiment_label": None,
            "count": len(mentions),
        }
        async with asyncio.timeout(_BROADCAST_TIMEOUT_SECONDS):
            await broadcast_mention_received(str(product.id), data, str(product.user_id))
    except Exception as e:
        logger.warning(f"new_mention event not sent for product {product.id}: {e!r}")


@dataclass(frozen=True)
class _PendingMention:
    """What process_pending_mentions reads of a mention, copied before any commit or rollback."""

    id: UUID
    product_id: UUID | None
    user_id: UUID
    source: str
    content: str
    author: str | None
    url: str | None


@dataclass(frozen=True)
class _ScoredRow:
    """A committed Sentiment row, as the sentiment_update event reports it: plain values only."""

    product_id: UUID
    user_id: UUID
    sentiment_id: UUID
    compound: Decimal
    positive: Decimal
    negative: Decimal
    neutral: Decimal
    label: str
    confidence: float
    topics: list


async def _broadcast_sentiment_updates(scored: list[_ScoredRow]) -> None:
    """sentiment_update for each product scored this run: its newest score, and how many rows.

    `scored` holds one _ScoredRow per committed row, oldest first. Plain values, not ORM
    instances: a later row's failed commit rolls the session back, which expires every
    instance it holds, and reading one then raises.
    """
    from core.websocket import broadcast_sentiment_update

    try:
        newest: dict[UUID, _ScoredRow] = {}
        counts = Counter()
        for row in scored:
            newest[row.product_id] = row
            counts[row.product_id] += 1
        for product_id, row in newest.items():
            data = {
                "sentiment_id": str(row.sentiment_id),
                "sentiment_score": float(row.compound),
                "sentiment_label": row.label,
                "confidence": float(row.confidence),
                "emotions": {
                    "positive": float(row.positive),
                    "negative": float(row.negative),
                    "neutral": float(row.neutral),
                },
                "topics": list(row.topics or []),
                "count": counts[product_id],
            }
            async with asyncio.timeout(_BROADCAST_TIMEOUT_SECONDS):
                await broadcast_sentiment_update(str(product_id), data, str(row.user_id))
    except Exception as e:
        logger.warning(f"sentiment_update events not sent: {e!r}")


# =============================================================================
# WHY NOTHING WAS STORED
# =============================================================================
#
# In the results of fetch_all_mentions and fetch_for_product: fixed texts only (the results
# are served by GET /api/v1/sentiment/tasks/{task_id}), never an exception's text.

REDDIT_NOT_CONFIGURED = "reddit_not_configured"
REDDIT_SEARCH_FAILED = "reddit_search_failed"
REDDIT_PAUSED = "reddit_paused"
_REASON_MESSAGES = {
    REDDIT_NOT_CONFIGURED: "Reddit API credentials are not configured: no social mentions were fetched",
    REDDIT_SEARCH_FAILED: "The Reddit search failed: no social mentions were stored",
    REDDIT_PAUSED: "Reddit refused a request a moment ago: no social mentions were fetched",
}


def _failure_of(error: Exception) -> tuple[str, int | None]:
    """
    The type and HTTP status of what stopped a fetch: for a failed search
    (reddit_service.RedditSearchError) the search's own, else the exception's type.
    """
    error_type = getattr(error, "error_type", None)
    status = getattr(error, "status", None)
    if not isinstance(error_type, str):
        error_type = type(error).__name__
    if not isinstance(status, int) or isinstance(status, bool):
        status = None
    return error_type, status


def _failure_details(error: Exception) -> dict:
    """A result's account of what stopped a fetch: the error's type and HTTP status, never its text."""
    error_type, status = _failure_of(error)
    answer = f" (HTTP {status})" if status is not None else ""
    return {"error_type": error_type, "http_status": status, "providers_failed": [f"reddit: {error_type}{answer}"]}


# =============================================================================
# REDDIT TRAFFIC
# =============================================================================
#
# Reddit allows one client id (the application's credentials) 100 requests a minute,
# averaged over 10 minutes, for everything that uses it: these tasks, and the public Price
# Check's social search (services/audit/audit_orchestrator.py: at most
# SOCIAL_SEARCHES_PER_MINUTE scans a minute, each up to 4 searches and a token). So
# (fixed 2026-12-14):
#   * a run of fetch_all_mentions searches once first, and queues nothing when that fails;
#     then it spreads its products' fetches with countdowns, at INGESTION_SEARCHES_PER_MINUTE
#     searches a minute, within INGESTION_RUN_WINDOW_SECONDS: shorter than the 30 minutes
#     between two of the beat's runs ("fetch-social-mentions", workers/celery_app.py), so
#     that runs never overlap. A product that does not fit waits for a later run;
#   * a fetch searches at most MAX_KEYWORDS_PER_PRODUCT of the product's keywords;
#   * each worker process makes one Reddit client and reuses it: one token, where each fetch
#     asked for its own, and PRAW's rate limiter, which reads Reddit's rate-limit headers,
#     sees them (each fetch's client of its own never saw any). The worker pool is prefork:
#     one task at a time in a process, and PRAW's clients are not thread-safe;
#   * after Reddit refuses a request (401, 403, 429), the process asks it nothing for
#     REDDIT_REFUSAL_PAUSE_SECONDS: its fetches store nothing and say why (REDDIT_PAUSED).

INGESTION_SEARCHES_PER_MINUTE = 30  # with the Price Check's (about 20 requests), half of Reddit's 100
INGESTION_RUN_WINDOW_SECONDS = 25 * 60
MAX_KEYWORDS_PER_PRODUCT = 5
REDDIT_REFUSAL_PAUSE_SECONDS = 15 * 60
_REFUSED_STATUSES = frozenset({401, 403, 429})
# A run's first search: a fixed term, not a merchant's keyword, so that no product's
# keywords can stop the other products' fetches (and no merchant's text is sent for it).
RUN_FIRST_SEARCH_TERM = "reddit"

# This worker process's Reddit client: "key" (the process, and the factory that makes its
# collector), "collector" (None until made, and after it failed), "paused_until" (a
# time.monotonic() value: no request to Reddit before it).
_reddit_client: dict = {}


def _reddit_state(factory) -> dict:
    """This process's Reddit client, for collectors made by `factory`: a forked process, or another factory, starts afresh."""
    key = (os.getpid(), factory)
    if _reddit_client.get("key") != key:
        _reddit_client.clear()
        _reddit_client.update(key=key, collector=None, paused_until=0.0)
    return _reddit_client


def _reddit_paused(factory) -> bool:
    """True while this process asks Reddit nothing: Reddit refused one of its requests a moment ago."""
    return time.monotonic() < _reddit_state(factory)["paused_until"]


async def _search_reddit(factory, keywords: list, limit: int) -> list:
    """
    The Reddit mentions of `keywords` (at most `limit` each), all or nothing, by this
    process's collector, made by `factory` on first use. A failure is raised: the collector
    is dropped, and after a refusal (401, 403, 429) the process pauses.
    """
    state = _reddit_state(factory)
    try:
        if state["collector"] is None:
            state["collector"] = factory()
        return await state["collector"].collect(keywords, limit=limit, all_or_nothing=True)
    except Exception as e:
        state["collector"] = None  # a client that failed is not used again
        if _failure_of(e)[1] in _REFUSED_STATUSES:
            state["paused_until"] = time.monotonic() + REDDIT_REFUSAL_PAUSE_SECONDS
        raise


def _keywords_of(product) -> list:
    """What a fetch searches Reddit for: the product's keywords, else its name; at most MAX_KEYWORDS_PER_PRODUCT."""
    keywords = product.keywords if isinstance(product.keywords, list) else None
    return list(keywords or [product.name])[:MAX_KEYWORDS_PER_PRODUCT]


def _shuffled(items: list) -> list:
    """`items` in a random order."""
    return random.sample(items, len(items))


def _queue_fetches(products: list) -> tuple[int, int]:
    """
    Queue fetch_for_product for `products`: the run's n-th search (its first, made already,
    is search 0) n * 60 / INGESTION_SEARCHES_PER_MINUTE seconds after the run started, a
    product counting as many searches as the keywords searched for it. A product whose
    searches would not all start within INGESTION_RUN_WINDOW_SECONDS waits for a later run;
    when they do not all fit, the products are taken in a random order, so that none always
    waits. Returns how many were queued, and how many wait.
    """
    interval = 60.0 / INGESTION_SEARCHES_PER_MINUTE
    budget = int(INGESTION_RUN_WINDOW_SECONDS / interval)  # the run's searches, its first included
    if 1 + sum(len(_keywords_of(product)) for product in products) > budget:
        products = _shuffled(products)
    spent, queued, waiting = 1, 0, 0
    for product in products:
        cost = len(_keywords_of(product))
        if spent + cost > budget:
            waiting += 1
            continue
        try:
            fetch_for_product.apply_async(args=[str(product.id)], countdown=spent * interval)
        except Exception as e:
            logger.error(f"Failed to queue fetch for product {product.id}: {e}")
            continue
        spent += cost
        queued += 1
    return queued, waiting


# =============================================================================
# FETCH ALL MENTIONS
# =============================================================================


@celery_app.task(
    bind=True,
    name="ingestion.fetch_all_mentions",
    track_started=True,
    queue="sentiment",
)
def fetch_all_mentions(self):
    """
    Fetch social mentions for ALL products with keywords.
    Runs every 30 minutes on the sentiment queue; the fetches it queues are spread within
    the run's Reddit budget (see REDDIT TRAFFIC).
    """
    return run_async(_fetch_all_mentions(self))


async def _fetch_all_mentions(task_self):
    from models.product import Product
    from services.ingestion.reddit_service import get_reddit_collector, reddit_configured

    # Without Reddit credentials every product's fetch would store nothing: none is queued.
    if not reddit_configured():
        logger.info("Social mention fetching skipped: Reddit API credentials are not configured")
        return {
            "status": "skipped",
            "reason": REDDIT_NOT_CONFIGURED,
            "message": _REASON_MESSAGES[REDDIT_NOT_CONFIGURED],
            "products_queued": 0,
            "timestamp": datetime.now(UTC).isoformat(),
        }
    if _reddit_paused(get_reddit_collector):
        logger.warning("Social mention fetching skipped: Reddit refused a request a moment ago")
        return {
            "status": "skipped",
            "reason": REDDIT_PAUSED,
            "message": _REASON_MESSAGES[REDDIT_PAUSED],
            "products_queued": 0,
            "timestamp": datetime.now(UTC).isoformat(),
        }

    session_maker = get_task_session_maker()

    async with session_maker() as session:
        task_self.update_state(state="LOADING_PRODUCTS", meta={})

        stmt = select(Product).where(Product.keywords.is_not(None), Product.is_active)
        result = await session.execute(stmt)
        products = list(result.scalars().all())

    if not products:
        logger.info("No products with keywords found for social mention fetching")
        return {
            "status": "success",
            "message": "No products with keywords configured",
            "products_queued": 0,
            "timestamp": datetime.now(UTC).isoformat(),
        }

    # One search first (RUN_FIRST_SEARCH_TERM, one result): when Reddit refuses it, or it
    # fails, every fetch would too, and none is queued this run.
    try:
        await _search_reddit(get_reddit_collector, [RUN_FIRST_SEARCH_TERM], limit=1)
    except Exception as e:
        details = _failure_details(e)  # never the error's text
        logger.warning(
            "Social mention fetching skipped this run: the first Reddit search failed "
            f"({details['error_type']}, HTTP status {details['http_status']})"
        )
        return {
            "status": "error",
            "reason": REDDIT_SEARCH_FAILED,
            "message": _REASON_MESSAGES[REDDIT_SEARCH_FAILED],
            "products_queued": 0,
            **details,
            "timestamp": datetime.now(UTC).isoformat(),
        }

    task_self.update_state(state="QUEUEING", meta={"total_products": len(products)})

    queued_count, waiting = _queue_fetches(products)

    logger.info(f"Queued social mention fetching for {queued_count} products ({waiting} wait for a later run)")

    return {
        "status": "success",
        "products_queued": queued_count,
        "products_deferred": waiting,
        "timestamp": datetime.now(UTC).isoformat(),
    }


# =============================================================================
# FETCH FOR PRODUCT
# =============================================================================


@celery_app.task(
    bind=True,
    name="ingestion.fetch_for_product",
    track_started=True,
    queue="sentiment",
)
def fetch_for_product(self, product_id: str):
    """
    Fetch social mentions for a specific product using its keywords.
    """
    return run_async(_fetch_for_product(self, product_id))


async def _new_mentions(session, product_id, collected: list) -> list:
    """
    What of `collected` to store for the product: never a mention marked made up
    (raw_data["mock"]: a collector's mock mode), and each post once, neither one stored for
    the product already nor a second copy found this run (a post two keywords find).
    """
    from models.social_mention import SocialMention

    made_up = 0
    fresh: dict[tuple[str, str], object] = {}
    for item in collected:
        if isinstance(item.raw_data, dict) and item.raw_data.get("mock"):
            made_up += 1
            continue
        fresh.setdefault((item.source.value, item.source_id), item)
    if made_up:
        logger.error(f"{made_up} made-up social mentions not stored for product {product_id}")

    stored: set[tuple[str, str]] = set()
    for source in {source for source, _source_id in fresh}:
        result = await session.execute(
            select(SocialMention.source_id).where(
                SocialMention.product_id == product_id,
                SocialMention.source == source,
                SocialMention.source_id.in_([source_id for s, source_id in fresh if s == source]),
            )
        )
        stored.update((source, source_id) for source_id in result.scalars().all())
    return [item for key, item in fresh.items() if key not in stored]


async def _fetch_for_product(task_self, product_id: str):
    from models.product import Product
    from models.social_mention import SocialMention
    from services.ingestion.reddit_service import get_reddit_collector, reddit_configured

    session_maker = get_task_session_maker()

    async with session_maker() as session:
        task_self.update_state(state="LOADING_PRODUCT", meta={"product_id": product_id})

        stmt = select(Product).where(Product.id == product_id)
        result = await session.execute(stmt)
        product = result.scalar_one_or_none()

        if not product:
            logger.error(f"Product not found: {product_id}")
            return {"status": "error", "message": "Product not found"}

        keywords = _keywords_of(product)

        def nothing_stored(status: str, reason: str, **details) -> dict:
            return {
                "status": status,
                "reason": reason,
                "message": _REASON_MESSAGES[reason],
                "product_id": product_id,
                "product_name": product.name,
                "keywords_used": keywords,
                "mentions_fetched": 0,
                "mentions_saved": 0,
                **details,
                "timestamp": datetime.now(UTC).isoformat(),
            }

        if not reddit_configured():
            logger.warning(
                f"No social mentions fetched for product {product.id}: Reddit API credentials are not configured"
            )
            return nothing_stored("skipped", REDDIT_NOT_CONFIGURED)
        if _reddit_paused(get_reddit_collector):
            logger.info(f"No social mentions fetched for product {product.id}: Reddit refused a request a moment ago")
            return nothing_stored("skipped", REDDIT_PAUSED)

        task_self.update_state(state="FETCHING", meta={"keywords": keywords})

        logger.info(f"Fetching mentions for product '{product.name}' with keywords: {keywords}")

        # The real collector (this process's: see REDDIT TRAFFIC), never its mock mode. All
        # or nothing: when one search fails, nothing is stored for the product this run (some
        # keywords' mentions without the others' would read as a drop in volume).
        try:
            collected = await _search_reddit(get_reddit_collector, keywords, limit=10)
        except Exception as e:
            details = _failure_details(e)  # never the error's text
            logger.warning(
                f"No social mentions stored for product {product.id}: the Reddit search failed "
                f"({details['error_type']}, HTTP status {details['http_status']})"
            )
            return nothing_stored("error", REDDIT_SEARCH_FAILED, **details)

        mentions = []
        for item in await _new_mentions(session, product.id, collected):
            mention = SocialMention(
                user_id=product.user_id,
                product_id=product.id,
                source=item.source.value,
                source_id=item.source_id,
                content=item.content[:2000],
                author=item.author,
                author_followers=item.author_followers,
                engagement_count=item.engagement_count,
                url=item.url,
                collected_at=datetime.now(UTC),
                published_at=item.published_at,
                language=item.language,
                raw_data=item.raw_data,
                processed=False,
            )
            mentions.append(mention)

        task_self.update_state(state="SAVING", meta={"count": len(mentions)})

        saved_count = 0
        for mention in mentions:
            try:
                session.add(mention)
                saved_count += 1
            except Exception as e:
                logger.error(f"Failed to save mention: {e}")

        if mentions:
            await session.commit()
            await _broadcast_new_mentions(product, mentions)

        logger.info(f"Saved {saved_count} mentions for product '{product.name}'")

        return {
            "status": "success",
            "product_id": product_id,
            "product_name": product.name,
            "keywords_used": keywords,
            "mentions_fetched": len(collected),
            "mentions_saved": saved_count,
            "mentions_skipped": len(collected) - saved_count,  # stored already, found twice, or made up
            "timestamp": datetime.now(UTC).isoformat(),
        }


# =============================================================================
# PROCESS PENDING MENTIONS
# =============================================================================


@celery_app.task(
    bind=True,
    name="ingestion.process_pending_mentions",
    track_started=True,
    soft_time_limit=270,
    time_limit=300,
    queue="sentiment",
)
def process_pending_mentions(self, batch_size: int = 50, user_id: str | None = None):
    """
    Process unprocessed social mentions through sentiment analysis.
    Runs every 5 minutes on the sentiment queue.

    Args:
        batch_size: Number of mentions to process per batch.
        user_id: If provided, only process mentions belonging to this user.
    """
    return run_async(_process_pending_mentions(self, batch_size, user_id=user_id))


async def _process_pending_mentions(task_self, batch_size: int, user_id: str | None = None):
    """
    Score a batch of unprocessed mentions, oldest first, committing after each one.

    FIXED (2026-12-10): a row whose commit failed no longer ends the batch. A failed flush
    or commit rolls the session back, which expires every instance loaded in it, and the
    session refuses further use until rollback() is called: the error handler read
    `mention.id` and raised again (PendingRollbackError / MissingGreenlet), so the task
    failed, the failed mention was never marked processed (the next run stopped on it
    again) and no sentiment_update went out, not even for the rows committed before. The
    loop now works from plain values copied up front (_PendingMention), loads each mention
    again by id before changing it (session.get reloads an expired instance), and on an
    error rolls back first, then marks the mention processed with its sentiment_error.
    The events are built from plain values too (_ScoredRow). raw_data is written as a new
    dict: the column is plain JSON, so a dict changed in place and assigned back is not
    seen as a change, and the scores were not saved for a mention whose raw_data was
    already set.
    """
    from models.sentiment import Sentiment
    from models.social_mention import SocialMention
    from services.hybrid_sentiment_analyzer import HybridSentimentAnalyzer, RateLimitError
    from services.rate_limit_manager import (
        get_rate_limit_manager,
        is_api_available,
        record_api_rate_limit,
        record_api_success,
    )

    session_maker = get_task_session_maker()
    rate_manager = get_rate_limit_manager()

    async with session_maker() as session:
        task_self.update_state(state="LOADING", meta={"batch_size": batch_size})

        stmt = select(SocialMention).where(SocialMention.processed.is_(False))
        if user_id:
            stmt = stmt.where(SocialMention.user_id == UUID(user_id))
        stmt = stmt.order_by(SocialMention.collected_at.asc()).limit(batch_size)
        result = await session.execute(stmt)
        mentions = result.scalars().all()

        if not mentions:
            logger.debug("No pending mentions to process")
            return {
                "status": "success",
                "message": "No pending mentions to process",
                "processed_count": 0,
                "timestamp": datetime.now(UTC).isoformat(),
            }

        logger.info(f"Processing {len(mentions)} pending mentions")
        task_self.update_state(state="PROCESSING", meta={"total": len(mentions)})

        openai_available = is_api_available("openai")
        gemini_available = is_api_available("gemini")

        if not gemini_available:
            logger.warning("Gemini circuit OPEN - will use OpenAI or VADER")
        if not openai_available:
            logger.warning("OpenAI circuit OPEN - will use Gemini or VADER")
        if not gemini_available and not openai_available:
            logger.warning("Both AI circuits OPEN - using VADER-only for this batch")

        analyzer = HybridSentimentAnalyzer()
        available_sources = analyzer.get_available_sources()
        logger.info(f"Sentiment analyzers available: {available_sources}")

        processed_count = 0
        degraded_count = 0
        errors = []
        rate_limited_this_batch = False
        scored: list[_ScoredRow] = []  # one per committed row, for the realtime events

        # Plain values, read before the first commit: see the docstring.
        pending = [
            _PendingMention(
                id=m.id,
                product_id=m.product_id,
                user_id=m.user_id,
                source=m.source,
                content=m.content,
                author=m.author,
                url=m.url,
            )
            for m in mentions
        ]

        for i, item in enumerate(pending):
            try:
                task_self.update_state(
                    state="PROCESSING",
                    meta={"current": i + 1, "total": len(pending), "degraded": degraded_count},
                )

                # Loaded again by id: after an earlier row's rollback the instance is expired.
                mention = await session.get(SocialMention, item.id)
                if mention is None:  # deleted since the batch was read
                    continue

                use_ai = not rate_limited_this_batch and (gemini_available or openai_available)

                try:
                    sentiment_result = await analyzer.analyze(item.content, use_ai=use_ai)

                    if "gemini" in sentiment_result.sources_used:
                        record_api_success("gemini")
                    if "openai" in sentiment_result.sources_used:
                        record_api_success("openai")

                except RateLimitError as e:
                    logger.warning(f"Rate limit hit: {e}")
                    rate_limited_this_batch = True
                    record_api_rate_limit(e.api_name, e.retry_after)
                    sentiment_result = await analyzer.analyze(item.content, use_ai=False)
                    degraded_count += 1

                except Exception as e:
                    error_str = str(e).lower()
                    if "429" in str(e) or "rate" in error_str or "too many" in error_str:
                        rate_limited_this_batch = True
                        record_api_rate_limit("openai", 60)
                    logger.warning(f"AI analysis failed, using VADER: {e}")
                    sentiment_result = await analyzer.analyze(item.content, use_ai=False)
                    degraded_count += 1

                is_degraded = (
                    "gemini" not in sentiment_result.sources_used and "openai" not in sentiment_result.sources_used
                )

                mention.raw_data = {
                    **(mention.raw_data or {}),
                    "sentiment": {
                        "compound": sentiment_result.compound,
                        "label": sentiment_result.label,
                        "confidence": sentiment_result.confidence,
                        "positive": sentiment_result.positive,
                        "negative": sentiment_result.negative,
                        "neutral": sentiment_result.neutral,
                        "sources_used": sentiment_result.sources_used,
                        "individual_scores": sentiment_result.individual_scores,
                        "emotions": sentiment_result.emotions,
                        "topics": sentiment_result.topics,
                        "is_sarcastic": sentiment_result.is_sarcastic,
                        "is_degraded": is_degraded,
                    },
                }

                scores = {
                    "compound": Decimal(str(round(sentiment_result.compound, 3))),
                    "positive": Decimal(str(round(sentiment_result.positive, 3))),
                    "negative": Decimal(str(round(sentiment_result.negative, 3))),
                    "neutral": Decimal(str(round(sentiment_result.neutral, 3))),
                }
                sentiment_record = Sentiment(
                    product_id=item.product_id,
                    source=item.source,
                    raw_text=item.content[:1000],
                    compound_score=scores["compound"],
                    positive_score=scores["positive"],
                    negative_score=scores["negative"],
                    neutral_score=scores["neutral"],
                    author=item.author,
                    url=item.url,
                    analyzed_at=datetime.now(UTC),
                )
                session.add(sentiment_record)
                row = _ScoredRow(
                    product_id=item.product_id,
                    user_id=item.user_id,
                    sentiment_id=sentiment_record.id,  # set on construction (uuid4), not by the database
                    label=sentiment_result.label,
                    confidence=sentiment_result.confidence,
                    topics=list(sentiment_result.topics or []),
                    **scores,
                )

                mention.processed = True

                # Commit after each mention to survive task timeouts
                await session.commit()
                processed_count += 1
                scored.append(row)

                logger.debug(
                    f"Analyzed mention {item.id}: "
                    f"score={sentiment_result.compound:.3f}, "
                    f"label={sentiment_result.label}, "
                    f"sources={sentiment_result.sources_used}"
                    f"{' (DEGRADED)' if is_degraded else ''}"
                )

            except Exception as e:
                # With its type: str() of many errors is empty (TimeoutError()) or says
                # nothing on its own (fixed 2026-12-11). Cut to fit the mention's raw_data.
                error_text = f"{type(e).__name__}: {e}"[:500]
                logger.error(f"Error processing mention {item.id}: {error_text}")
                # The type only in the task's result: GET /api/v1/sentiment/tasks/{task_id}
                # serves it, and no text sent to a client carries an exception's text (fixed
                # 2026-12-14). The log and the mention's raw_data (served by no route) keep it.
                errors.append({"mention_id": str(item.id), "error": type(e).__name__})

                # Roll back first (a failed flush or commit leaves the session unusable until
                # then), then mark the mention processed, with the error, so that the next
                # run does not stop on it again.
                try:
                    await session.rollback()
                    failed = await session.get(SocialMention, item.id)
                    if failed is not None:
                        failed.processed = True
                        failed.raw_data = {**(failed.raw_data or {}), "sentiment_error": error_text}
                        await session.commit()
                except Exception as mark_error:
                    logger.error(f"Could not mark mention {item.id} as failed: {mark_error}")
                    with contextlib.suppress(Exception):
                        await session.rollback()

        await _broadcast_sentiment_updates(scored)

        circuit_status = rate_manager.get_all_status()
        logger.info(
            f"Processed {processed_count} mentions "
            f"({degraded_count} degraded/VADER-only), "
            f"{len(errors)} errors. "
            f"Circuits: {circuit_status}"
        )

        return {
            "status": "success",
            "processed_count": processed_count,
            "degraded_count": degraded_count,
            "error_count": len(errors),
            "analyzers_used": available_sources,
            "circuit_breakers": circuit_status,
            "errors": errors[:10],
            "timestamp": datetime.now(UTC).isoformat(),
        }
