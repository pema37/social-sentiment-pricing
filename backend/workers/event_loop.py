"""
FILE: backend/workers/event_loop.py

The event loop every Celery task module runs its coroutines on, and run_async(), the one
helper they all use to do it.

One worker serves every queue (start.sh: -Q sync,sentiment,celery), so a prefork process
runs tasks of every module, one after the other, on its main thread. Each process gets one
persistent event loop when it starts (celery_app.setup_event_loop), and every task runs on
it: run_async() never closes that loop and replaces it only when it is missing or closed.

Each task still leaves nothing behind on the loop. run_async() runs the coroutine as a
task; once it has ended - returned, raised, or been interrupted from outside - every task
still pending on the loop is cancelled and given CANCEL_GRACE_SECONDS to finish its
cleanup (an `async with` session or HTTP client closing), and only then does run_async()
return or re-raise. A task that will not finish in that time takes the loop with it: the
loop is replaced by a new one and closed, so that what is left on it never runs again.

Why (fixed 2026-12-10):
  * BUG-388: five task modules (pricing, audit, benchmark_refresh, outcome_measurement,
    sync_verification) ran each task on a new loop, made it current and closed it
    afterwards. That dropped the persistent loop ingestion and sync tasks were using,
    without closing it, and left a closed loop current. Every module now runs on the
    persistent loop, and nothing closes it.
  * Celery enforces a task's soft time limit by raising SoftTimeLimitExceeded from a
    signal handler (billiard, SIGUSR1). While the loop waits in select() - the usual case,
    awaiting the store's API or Postgres - that exception leaves run_until_complete() and
    the task's coroutine stays pending on the loop, its database session open. The next
    run_until_complete() on that loop resumed it inside a later, unrelated task: a stale
    product sync writing sync_status and closing the next sync's log. It is now cancelled
    and drained before the exception reaches Celery, within the 30 s Celery leaves between
    the soft and the hard time limit, so the task's on_failure hook still runs.

The database engines the tasks make for each call (get_task_session_maker, NullPool) are
safe on a persistent loop: NullPool opens a connection for each checkout and closes it at
checkin, when the session closes, so no connection outlives the task's coroutine, and
dispose() would close nothing.
"""

import asyncio
import contextlib
import logging
import sys
import time
import warnings

logger = logging.getLogger(__name__)

# How long the tasks a coroutine leaves on the loop get, once cancelled, to finish their
# cleanup. Well under the 30 s between Celery's soft and hard time limits
# (task_soft_time_limit 270 s, task_time_limit 300 s; a chunk sync: 240 s / 270 s), which
# also have to cover the task's on_failure hook.
CANCEL_GRACE_SECONDS = 10.0

# How long a loop that is being abandoned gets to close core.ws_bridge's publish client,
# if that client was made on it (its Redis connection belongs to that loop).
_CLOSE_CLIENT_SECONDS = 1.0


def worker_loop() -> asyncio.AbstractEventLoop:
    """This thread's current event loop while it is open; otherwise a new one, made current."""
    try:
        with warnings.catch_warnings():
            # Python 3.10-3.13 warn when get_event_loop() has to make the loop itself (none
            # set yet in the main thread); it is made current, as here below.
            warnings.simplefilter("ignore", DeprecationWarning)
            loop = asyncio.get_event_loop()
    except RuntimeError:  # none set: set_event_loop(None), a thread other than the main one, Python 3.14+
        loop = None
    if loop is None or loop.is_closed():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
    return loop


def run_async(coro):
    """
    Run the coroutine `coro` to completion on this thread's worker loop and return its result.

    The task modules' Celery tasks are plain functions: each one calls run_async() on its
    async implementation. Whatever ends the coroutine - its result, its exception, or an
    exception raised from outside while the loop waits (Celery's soft time limit) - every
    task left on the loop is cancelled and drained first (see the module docstring), then
    the result is returned or the exception re-raised. Must not be called from a coroutine:
    raises RuntimeError, without running `coro`, when this thread's loop is running.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        coro.close()  # never started: no "coroutine was never awaited" warning
        raise RuntimeError("run_async() cannot be called from a running event loop")

    loop = worker_loop()
    main = loop.create_task(coro)
    try:
        return loop.run_until_complete(main)
    finally:
        _leave_nothing_pending(loop, main)


def _leave_nothing_pending(loop: asyncio.AbstractEventLoop, main: asyncio.Task) -> None:
    """
    Cancel what is still pending on `loop` once `main` has ended or been interrupted, and
    wait at most CANCEL_GRACE_SECONDS for it to finish. `main` is cancelled first, on its
    own, so that it can wind down what it awaits (SQLAlchemy closes a session in a task of
    its own and waits for it); whatever is left after that is cancelled next. If something
    is still pending at the deadline, or an exception (another signal) interrupts the
    wait, the loop is abandoned: replaced by a new current loop and closed.
    """
    deadline = time.monotonic() + CANCEL_GRACE_SECONDS
    interrupted = not main.done()
    try:
        if interrupted:
            main.cancel()
            _wait(loop, {main}, deadline)
            # The caller gets the exception that interrupted `main`; one that `main`'s own
            # cleanup raised on the way out would be lost here (fixed 2026-12-11).
            _report_failure(main, "the task's own cleanup failed after it was interrupted")
        while True:
            pending = {task for task in asyncio.all_tasks(loop) if not task.done()}
            if not pending or time.monotonic() >= deadline:
                break
            for task in pending:
                task.cancel()
            _wait(loop, pending, deadline)
            for task in pending:
                _report_failure(task)
    except BaseException:
        _abandon(loop, "interrupted while cancelling the tasks left on it")
        raise
    finally:
        if main.done() and not main.cancelled():
            main.exception()  # retrieved: the caller has its result or its exception already
    still_pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
    if still_pending:
        _abandon(loop, f"{len(still_pending)} task(s) still running {CANCEL_GRACE_SECONDS:.0f} s after being cancelled")


def _wait(loop: asyncio.AbstractEventLoop, tasks: set, deadline: float) -> None:
    loop.run_until_complete(asyncio.wait(tasks, timeout=max(deadline - time.monotonic(), 0)))


def _report_failure(task: asyncio.Task, what: str = "a task left behind failed while being cancelled") -> None:
    """Log the error a cancelled task ended with instead of the CancelledError (and mark it retrieved)."""
    if task.done() and not task.cancelled():
        error = task.exception()
        if error is not None:
            logger.warning("worker event loop: %s: %r", what, error)


def _abandon(loop: asyncio.AbstractEventLoop, reason: str) -> None:
    """Replace `loop` by a new current loop and close it: nothing still pending on it ever runs again."""
    logger.error("worker event loop: replacing the loop (%s)", reason)
    try:
        _close_bridge_client(loop)
    finally:
        asyncio.set_event_loop(asyncio.new_event_loop())
        with contextlib.suppress(Exception):
            loop.close()


def _close_bridge_client(loop: asyncio.AbstractEventLoop) -> None:
    """
    Close core.ws_bridge's publish client if it was made on `loop`, while `loop` can still
    run its close: once the loop is closed, its Redis connection can no longer be closed
    and stays open until garbage collection. (Not imported here: a process that never
    published has no client.)
    """
    bridge = sys.modules.get("core.ws_bridge")
    if bridge is None or loop.is_closed() or bridge.publish_client_loop() is not loop:
        return
    with contextlib.suppress(Exception):
        loop.run_until_complete(asyncio.wait_for(bridge.close_publish_client(), _CLOSE_CLIENT_SECONDS))
