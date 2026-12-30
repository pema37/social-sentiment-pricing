# backend/core/ai_payer.py
"""
Who pays when one AI request becomes two paid ones (BUG-710).

A route counts one model call of the signed-in user (core/rate_limit.py) before it asks for an
answer, because the services do not know the user. When Gemini's answer cannot be used,
services/ai_generator.py asks OpenAI, and that is a second paid call. This module lets it count that
call for the same user. It is a module of its own because the worker uses ai_generator too, and
core/rate_limit.py connects to Redis when it is imported.
"""

from collections.abc import Callable
from contextvars import ContextVar

# Counts one more call for the user who was charged last in this request, and says whether the budget
# still had one. None where nobody pays by the call: background jobs and multi-agent runs.
_count_one_more: ContextVar[Callable[[], bool] | None] = ContextVar("count_one_more_ai_call", default=None)


def set_ai_payer(count_one_more: Callable[[], bool] | None) -> None:
    """From here on in this request, one_more_ai_call() asks `count_one_more`."""
    _count_one_more.set(count_one_more)


def one_more_ai_call() -> bool:
    """Count one more model call for the user of this request: False when the budget has none left.
    True, with nothing counted, where nobody pays by the call."""
    count_one_more = _count_one_more.get()
    return count_one_more is None or count_one_more()
