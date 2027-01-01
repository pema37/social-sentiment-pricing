# backend/core/ai_spend.py
"""
What the AI providers may cost in a day, all accounts together (BUG-709).

The budgets in core/rate_limit.py bound what one account asks for, and anybody can open another one. So
services/ai_generator.py counts here what each answer cost, whoever it was for: the tokens that the provider
says it read and wrote, at its price. When DOLLARS_PER_DAY is spent, no provider is asked until midnight UTC:
the pages answer as while no provider can be reached, or go on without the model.

No single account can use up all of it, but two can:
  * an account's budgets refuse more until midnight when its requests have cost half of it (core/rate_limit.py);
  * the job that scores posts in the background asks only while less than a quarter is spent, by whomever
    (workers/tasks/ingestion_tasks.py). What it costs counts for no account, whosever posts they are.

The owner hears of it from Sentry: one error line when half is spent, and one when all of it is. What the
requests that are refused then log makes no event there (core/sentry.py). The log also has a line for each full
dollar.

The count is no bill. Requests that run at the same time can pass the total together. A request that got no
answer counts nothing, although the provider may charge for it. Around a failure of Redis a part can be spent
twice, and a process that starts while Redis is away counts for itself alone until it is started again
(core.rate_limit). What holds whatever happens here is a limit at the provider: for Google, the project's
monthly spend cap in AI Studio.
"""

import logging
import time
from contextvars import ContextVar
from datetime import UTC, datetime
from uuid import UUID

from core.config import settings

logger = logging.getLogger(__name__)

# Google stops an account of its first paid tier at 250 dollars a month, until the next month begins, and adds up
# all projects that it bills together. Staging and production count here apart, each in its own Redis: a month of
# 31 days at 5 and 2 dollars is 217. The rest is for what the count misses, so that bad days do not take the AI
# away for weeks.
DOLLARS_PER_DAY = 5 if settings.ENVIRONMENT == "production" else 2

_DOLLAR = 1_000_000  # the counts are in millionths of a dollar: whole numbers
_DAY_SECONDS = 24 * 60 * 60
_ALL = "all"

# The account that the requests of this task are made for. None in background jobs.
_account: ContextVar[str | None] = ContextVar("ai_account", default=None)


def set_ai_account(user_id: UUID | str) -> None:
    """From here on in this request, what the AI answers cost counts for this account too."""
    _account.set(str(user_id))


def seconds_left_today() -> int:
    """Until midnight UTC, when a new total begins: at least 1."""
    return _DAY_SECONDS - int(time.time()) % _DAY_SECONDS


def _limiter():
    """Imported on use: core.rate_limit looks for Redis when it is imported, and imports this module."""
    from core.rate_limit import limiter

    return limiter


def _key(who: str) -> str:
    return f"ai-spend/{datetime.fromtimestamp(time.time(), UTC).date()}/{who}"


def _spent(who: str) -> int:
    """
    What the answers for `who` have cost today, in millionths of a dollar; 0 while the limiter is switched
    off, as for the budgets. Raises what the storage raises: not when Redis fails, it counts in memory then.
    """
    limiter = _limiter()
    return int(limiter.limiter.storage.get(_key(who))) if limiter.enabled else 0


def _less_is_spent_than(dollars: float) -> bool:
    try:
        return _spent(_ALL) < dollars * _DOLLAR
    except Exception as exc:
        # The type only: the text of a storage error may hold its URL, password included.
        logger.warning("The day's AI spend could not be read (%s): no provider is asked", type(exc).__name__)
        return False


def ai_spend_left() -> bool:
    """Whether a provider may be asked: something of the day's total is left."""
    return _less_is_spent_than(DOLLARS_PER_DAY)


def background_ai_spend_left() -> bool:
    """Whether a background job may ask a provider: less than a quarter of the day's total is spent."""
    return _less_is_spent_than(DOLLARS_PER_DAY / 4)


def ai_day_is_spent() -> bool:
    """Whether the day's total is known to be spent: the owner has been told of it."""
    try:
        return _spent(_ALL) >= DOLLARS_PER_DAY * _DOLLAR
    except Exception:
        return False


def account_ai_spend_left(user_id: UUID | str) -> bool:
    """Whether the account has used less than half of the day's total. Raises as _spent does."""
    return _spent(str(user_id)) < DOLLARS_PER_DAY / 2 * _DOLLAR


def count_ai_spend(millionths: float) -> None:
    """Count what one answer cost, in millionths of a dollar: for all, and for the account it was made for."""
    cost = round(millionths)
    limiter = _limiter()
    if cost <= 0 or not limiter.enabled:
        return
    account = _account.get()
    half, total = DOLLARS_PER_DAY / 2 * _DOLLAR, DOLLARS_PER_DAY * _DOLLAR
    try:
        storage = limiter.limiter.storage
        spent = int(storage.incr(_key(_ALL), _DAY_SECONDS, cost))
        own = int(storage.incr(_key(account), _DAY_SECONDS, cost)) if account else 0
    except Exception as exc:
        logger.warning("The cost of an AI answer could not be counted (%s)", type(exc).__name__)
        return

    # Each count passes a mark once a day, in the one request whose answer took it there.
    if spent - cost < total <= spent:
        logger.error(
            "The day's total for AI is spent (%s dollars, all accounts together): no provider is asked until "
            "midnight UTC",
            DOLLARS_PER_DAY,
        )
    elif spent - cost < half <= spent:
        logger.error("Half of the day's total for AI is spent (%s dollars, all accounts together)", DOLLARS_PER_DAY)
    elif (spent - cost) // _DOLLAR < spent // _DOLLAR:
        logger.info("AI answers have cost %d dollars today", spent // _DOLLAR)
    if own - cost < half <= own:
        logger.warning("User %s has used half of the day's total for AI: no more until midnight UTC", account)
