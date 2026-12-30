"""
FILE: backend/workers/heartbeat.py

Two marks in Redis that show whether the Celery worker takes jobs and beat sends them
(BUG-939, 2026-12-23).

On staging the worker took no job for 42 days while its process, beat and the API ran on: that a
process exists says nothing. So the worker's processes note the time whenever a job starts or ends,
and beat whenever it has sent one (the receivers are in workers/celery_app.py). workers/supervisor.py
starts the one whose mark stands still again; GET /health/detailed shows how old both are.

workers/schedule_watch.py keeps the scheduled tasks' successes and failures the same way (BUG-940).

A mark is worth less than the job it is written around: a write that fails does not raise, is tried
once, and takes 2 s to connect and 2 s for an answer at most. Each one opens a connection and closes
it again (one every 15 s in a process, at most), so that no pool child inherits one through fork, and
none is found dead after Redis has moved.
"""

import logging
import math
import os
import time
from typing import NamedTuple

import redis

from core.config import settings

logger = logging.getLogger(__name__)

WORKER_MARK = "ssp:worker:last_job_at"
BEAT_MARK = "ssp:beat:last_sent_at"

# All in seconds
KEEP_FOR = 7 * 24 * 3600
WRITE_EVERY = 15  # each mark, in each process
LOG_EVERY = 300  # a failure, in each process
TIME_LIMIT = 2  # to connect to Redis, and for each answer

_leaves: dict[str, int] = {}  # mark -> the id of the process that leaves it
_last: dict[tuple[int, str], float] = {}  # (process id, what) -> when this process last did it


class Marks(NamedTuple):
    """The marks as they are in Redis: seconds since 1970 as text, None for one that is not there."""

    worker: str | None
    beat: str | None


def this_process_leaves(mark: str) -> None:
    """
    A process of the worker's pool, or beat, has started. Nothing counts elsewhere: the API and the
    tasks send jobs too, and a task can run without a worker (Celery's .apply(), in a test for one).
    """
    _leaves[mark] = os.getpid()


def is_left_here(mark: str) -> bool:
    """Whether this is the process that leaves this mark, and not one it was forked from."""
    return _leaves.get(mark) == os.getpid()


def leave(mark: str) -> None:
    """The time, in the process that leaves this mark. Never raises."""
    if not is_left_here(mark) or not is_due(mark, WRITE_EVERY):
        return
    try:
        with connect() as client:
            client.set(mark, str(int(time.time())), ex=KEEP_FOR)
    except Exception as error:
        _log_failure("written to", error)


def read_marks() -> Marks | None:
    """Both marks, or None when Redis did not answer."""
    try:
        with connect() as client:
            return Marks(*client.mget(WORKER_MARK, BEAT_MARK))
    except Exception as error:
        _log_failure("read from", error)
        return None


def seconds_since(mark: str | None) -> int | None:
    """How old a mark is; None when there is none. Never negative: another machine's clock may be ahead."""
    try:
        return max(0, int(time.time()) - int(mark or ""))
    except ValueError:
        return None


def connect() -> redis.Redis:
    # Without a retry policy redis-py tries once; its Redis() class would try four times
    return redis.Redis.from_url(
        settings.REDIS_URL,
        socket_connect_timeout=TIME_LIMIT,
        socket_timeout=TIME_LIMIT,
        decode_responses=True,
    )


def _log_failure(done: str, error: Exception) -> None:
    """The type only: the text of a connection error can name the host."""
    if is_due("log", LOG_EVERY):
        logger.warning("The Celery marks could not be %s Redis (%s)", done, type(error).__name__)


def is_due(what: str, every: float) -> bool:
    """
    True at most once every `every` seconds in this process, whatever comes of it: after a write that
    failed, the next job does not wait for Redis again. A forked process counts for itself.
    """
    now, key = time.monotonic(), (os.getpid(), what)
    if now - _last.get(key, -math.inf) < every:
        return False
    _last[key] = now
    return True
