# backend/services/pricing/generation_runs.py
"""
What the runs that generate recommendations for a merchant's products share: which products they
cover, who is at work on them now, and the start of a run the merchant asks for (BUG-1004, BUG-1041,
2026-12-29). The runs themselves: workers/tasks/pricing_tasks.py, and generate-all in
api/v1/routes/pricing/_generation_endpoints.py.

Two marks per merchant, in Redis like the queue. A lock of the database would not last: a generation
commits before it asks the store (PriceSyncService.get_live_price).

  * AT_WORK: a job or a request goes through the merchant's products. A second one beside it would
    make the same recommendations, and could apply both.
  * ASKED: the merchant has asked for a run, which is queued or at work, in a job or in the request.

A mark names its holder, who alone renews it and gives it back, and it ends by itself: a worker that
dies leaves no merchant locked.
"""

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import UUID

import redis.asyncio as aioredis
from sqlalchemy import false
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.config import settings
from models.competitor_product import CompetitorProduct
from models.pricing_rule import PricingRule
from models.product import Product

logger = logging.getLogger(__name__)

AT_WORK = "at-work"
ASKED = "asked"

# How long the marks last, in seconds. At work: longer than Celery lets a job live, so that it never
# ends before the job does.
AT_WORK_SECONDS = settings.CELERY_TASK_TIME_LIMIT + 30
# The merchant's own run waits in the queue for this long at most, and its mark a little longer.
QUEUED_SECONDS = 3600
WAITING_SECONDS = QUEUED_SECONDS + 60

# A run the merchant asked for ends after this time, whatever it has not reached by then.
_OWN_RUN_LASTS = timedelta(hours=12)

# For one question to Redis, in seconds: each step of it, and all of it.
_STEP_LIMIT = 1
_TIME_LIMIT = 2

RUN_NOT_QUEUED_MESSAGE = "The recommendations could not be started. Try again in a few minutes."


class MarksUnavailableError(Exception):
    """Redis could not be asked for a mark. It is logged already."""


class RunNotQueuedError(Exception):
    """The merchant's own run could not be queued. It is logged already; RUN_NOT_QUEUED_MESSAGE is for the merchant."""


async def products_covered(db: AsyncSession, user_id: UUID, *, with_competitor_prices: bool) -> list[UUID]:
    """
    The ids of the merchant's active products that an active rule of theirs applies to. With
    `with_competitor_prices` also those that have an active competitor product with a price.
    """
    result = await db.execute(select(PricingRule).where(PricingRule.user_id == user_id, PricingRule.is_active))
    rules = result.scalars().all()
    # These only choose the products. Each generation reads the rules again, and one still in the
    # session would come back as it is now, whatever the merchant changes in the meantime.
    for rule in rules:
        db.expunge(rule)

    has_competitor_price = false()
    if with_competitor_prices:
        has_competitor_price = Product.id.in_(
            select(CompetitorProduct.product_id)
            .where(CompetitorProduct.is_active)
            .where(CompetitorProduct.current_price.is_not(None))
        )
    products = await db.execute(
        select(Product.id, Product.category, has_competitor_price)
        .where(Product.user_id == user_id)
        .where(Product.is_active)
    )
    return [
        product_id
        for product_id, category, competitor_price in products.all()
        if competitor_price or any(rule.applies_to_product(product_id, category) for rule in rules)
    ]


async def take(mark: str, user_id: UUID, holder: str, seconds: int) -> bool:
    """
    Take the merchant's mark for `seconds`, or renew it when `holder` has it. False when another has
    it. MarksUnavailableError when Redis cannot be asked.
    """
    key = _key(mark, user_id)
    async with _redis() as client:
        if await client.set(key, holder, nx=True, ex=seconds):
            return True
        return await client.get(key) == holder and bool(await client.expire(key, seconds))


async def is_taken(mark: str, user_id: UUID) -> bool:
    """Whether anybody has the merchant's mark. MarksUnavailableError when Redis cannot be asked."""
    async with _redis() as client:
        return bool(await client.exists(_key(mark, user_id)))


async def give_back(mark: str, user_id: UUID, holder: str) -> None:
    """Take the mark away if `holder` still has it. Never raises: without this it ends by itself."""
    key = _key(mark, user_id)
    with contextlib.suppress(MarksUnavailableError):
        async with _redis() as client, client.pipeline(transaction=True) as pipe:
            await pipe.watch(key)  # another may take it between the next two steps, once it has ended
            if await pipe.get(key) == holder:
                pipe.multi()
                pipe.delete(key)
                await pipe.execute()


async def begin_in_request(user_id: UUID, run_id: str) -> bool:
    """
    Whether the merchant's request may go through their products itself: it has both marks then. Asked
    again, it renews them.

    False while another run they asked for goes on, or a job is at work: start_own_run is left. True
    without Redis, as before there were marks: no job starts without it either.
    """
    try:
        return await take(ASKED, user_id, run_id, AT_WORK_SECONDS) and await take(
            AT_WORK, user_id, run_id, AT_WORK_SECONDS
        )
    except MarksUnavailableError:
        return True


async def start_own_run(user_id: UUID, run_id: str) -> None:
    """
    Queue a run over the merchant's products (products_covered, with_competitor_prices=True), at
    their own request. Nothing more when another one they asked for is queued or at work already.

    RunNotQueuedError when Redis or the queue cannot be reached. Nothing says then that a run is
    queued, so the merchant can ask again at once.
    """
    from workers.tasks.pricing_tasks import generate_recommendations_for_merchant

    queued = False
    try:
        if not await take(ASKED, user_id, run_id, WAITING_SECONDS):
            return
        # In a thread: it waits for Redis, and the API answers its other requests meanwhile.
        await asyncio.to_thread(
            generate_recommendations_for_merchant.apply_async,
            args=[str(user_id)],
            kwargs={
                "until": (datetime.now(UTC) + _OWN_RUN_LASTS).isoformat(),
                "requested_by_merchant": True,
                "run_id": run_id,
            },
            expires=QUEUED_SECONDS,
            ignore_result=True,
        )
        queued = True
    except MarksUnavailableError:
        pass
    except Exception as e:
        logger.error("The run merchant %s asked for could not be queued: %s", user_id, type(e).__name__)
        await give_back(ASKED, user_id, run_id)
    if not queued:
        # Out here, so that no exception of the queue hangs on it: its text can carry the queue's address.
        raise RunNotQueuedError


def _key(mark: str, user_id: UUID) -> str:
    return f"ssp:pricing:{mark}:{user_id}"


def _connect() -> aioredis.Redis:
    return aioredis.from_url(
        settings.REDIS_URL,
        socket_connect_timeout=_STEP_LIMIT,
        socket_timeout=_STEP_LIMIT,
        decode_responses=True,
    )


@contextlib.asynccontextmanager
async def _redis() -> AsyncIterator[aioredis.Redis]:
    """
    A connection for one question, closed again: a run asks rarely, and none is found dead after
    Redis has moved. MarksUnavailableError when anything fails; the log names its type only.
    """
    try:
        async with asyncio.timeout(_TIME_LIMIT), _connect() as client:
            yield client
    except Exception as e:
        logger.warning("The marks of the recommendation runs could not be asked for: %s", type(e).__name__)
        raise MarksUnavailableError from None
