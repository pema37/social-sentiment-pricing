"""
FILE: backend/workers/event_loop.py

The event loop every Celery task module runs its coroutines on, and run_async(), the one
helper they all use to do it.

One worker serves every queue (workers/supervisor.py: -Q sync,sentiment,celery), so a prefork
process runs tasks of every module, one after the other, on its main thread. Each process gets one
persistent event loop when it starts (celery_app.setup_event_loop), and every task runs on
it: run_async() never closes that loop and replaces it only when it is missing or closed.

Each task still leaves nothing behind on the loop. run_async() runs the coroutine as a
task; once it has ended - returned, raised, or been interrupted from outside - every task
still pending on the loop is cancelled and given CANCEL_GRACE_SECONDS to finish its
cleanup (an `async with` session or HTTP client closing), and only then does run_async()
return or re-raise. A task that will not finish in that time takes the loop with it: the
loop is replaced by a new one and closed, so that what is left on it never runs again.

A task's soft time limit. Celery's pool sends the process a signal (SIGUSR1), whose handler,
billiard's, raises SoftTimeLimitExceeded in the line that runs. run_async() holds that
exception back: the line goes on, the loop stops at the coroutine's next wait, the coroutine
is cancelled and drained as above, and then the exception is raised, to the task function.
For the coroutine the end of its time is therefore always a cancellation
(asyncio.CancelledError out of an `await`), never an Exception out of a line of its own. One
that has ended by then, or ends by itself before its next wait, keeps its result. What this
asks of a coroutine is to wait every few seconds: one that computes on without an `await`
that really waits (asyncio.sleep(0) does) is killed by the hard limit, 30 s after the soft one.

Why (fixed 2026-12-10, the last one 2026-12-23):
  * BUG-388: five task modules (pricing, audit, benchmark_refresh, outcome_measurement,
    sync_verification) ran each task on a new loop, made it current and closed it
    afterwards. That dropped the persistent loop ingestion and sync tasks were using,
    without closing it, and left a closed loop current. Every module now runs on the
    persistent loop, and nothing closes it.
  * The soft time limit usually comes while the loop waits in select(), on the store's API
    or Postgres. Its exception left run_until_complete(), and the task's coroutine stayed
    pending on the loop, its database session open. The next run_until_complete() on that
    loop resumed it inside a later, unrelated task: a stale product sync writing sync_status
    and closing the next sync's log. It is cancelled and drained before the exception reaches
    Celery, within the 30 s Celery leaves between the soft and the hard time limit, so the
    task's on_failure hook still runs.
  * BUG-820, BUG-903: when it came while a line of the coroutine ran, the exception was
    raised in that line, and any `except Exception` around it could take it for an error of
    its own (a store that must reconnect, a product that failed; SQLAlchemy wraps it into
    StatementError) and go on until the hard limit.

The database engines the tasks make for each call (get_task_session_maker, NullPool) are
safe on a persistent loop: NullPool opens a connection for each checkout and closes it at
checkin, when the session closes, so no connection outlives the task's coroutine, and
dispose() would close nothing.
"""

import asyncio
import contextlib
import logging
import signal
import sys
import threading
import time
import warnings

logger = logging.getLogger(__name__)

# How long the tasks a coroutine leaves on the loop get, once cancelled, to finish their
# cleanup. The coroutine itself is cancelled again if it still runs then, and gets half as long
# once more. Together well under the 30 s between Celery's soft and hard time limits
# (task_soft_time_limit 270 s, task_time_limit 300 s; a chunk sync: 240 s / 270 s), which
# also have to cover the task's on_failure hook.
CANCEL_GRACE_SECONDS = 10.0

# How long a loop that is being abandoned gets to close core.ws_bridge's publish client,
# if that client was made on it (its Redis connection belongs to that loop).
_CLOSE_CLIENT_SECONDS = 1.0

# What Celery's pool sends a process whose task has passed its soft time limit. (Windows has
# no such signal, and Celery no soft time limits there.)
_SOFT_TIME_LIMIT_SIGNAL = getattr(signal, "SIGUSR1", None)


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
    async implementation. Whatever ends the coroutine - its result, its exception, Celery's
    soft time limit or another exception from outside - every task left on the loop is
    cancelled and drained first (see the module docstring), then the result is returned or
    the exception raised. Must not be called from a coroutine: raises RuntimeError, without
    running `coro`, when this thread's loop is running.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        coro.close()  # never started: no "coroutine was never awaited" warning
        raise RuntimeError("run_async() cannot be called from a running event loop")

    loop = worker_loop()
    with _SoftTimeLimit(loop) as limit:
        main = loop.create_task(coro)
        main.add_done_callback(limit.end)
        try:
            loop.run_until_complete(limit.over)
            cut_off = not main.done()
        finally:
            _leave_nothing_pending(loop, main)
    if cut_off:
        raise limit.error
    return main.result()


class _SoftTimeLimit:
    """
    The soft time limit of the task that runs on `loop` (see the module docstring).

    While entered, the worker's signal handler no longer raises in the line that runs: what it
    raises is kept in `error`. The future `over` is done as soon as the limit has passed, or by
    end(). (Not loop.stop(): when the coroutine ends in the same step, asyncio's own stop for it
    would stay on the loop and end the next task's run.) A handler that raises nothing ends
    nothing: Celery's cry_handler, in a worker without processes of its own. In a thread other
    than the main one, where Python runs no signal handlers, and without a handler written in
    Python, nothing is put in place.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self.error: BaseException | None = None
        self.over = loop.create_future()
        self._loop = loop
        self._workers_handler = None

    def end(self, _task: asyncio.Task | None = None) -> None:
        if not self.over.done():
            self.over.set_result(None)

    def __enter__(self) -> "_SoftTimeLimit":
        if _SOFT_TIME_LIMIT_SIGNAL is not None and threading.current_thread() is threading.main_thread():
            handler = signal.getsignal(_SOFT_TIME_LIMIT_SIGNAL)
            if callable(handler):
                self._workers_handler = handler
                signal.signal(_SOFT_TIME_LIMIT_SIGNAL, self._on_signal)
        return self

    def __exit__(self, *_) -> None:
        if self._workers_handler is not None:
            signal.signal(_SOFT_TIME_LIMIT_SIGNAL, self._workers_handler)

    def _on_signal(self, signum, frame) -> None:
        if self.error is not None:  # a second one: raised at once, as asyncio.run does with a second Ctrl-C
            self._workers_handler(signum, frame)
            return
        try:
            self._workers_handler(signum, frame)
        except BaseException as error:
            self.error = error
            if not self._loop.is_closed():  # it is when the cleanup had to abandon it
                self._loop.call_soon_threadsafe(self.end)  # also wakes the loop out of select()


def _leave_nothing_pending(loop: asyncio.AbstractEventLoop, main: asyncio.Task) -> None:
    """
    Cancel what is still pending on `loop` once `main` has ended or been interrupted, and
    wait at most CANCEL_GRACE_SECONDS for it to finish. `main` is cancelled first, on its
    own, so that it can wind down what it awaits (SQLAlchemy closes a session in a task of
    its own and waits for it). If it still runs after that time, it is cancelled again and
    gets half as long once more. Whatever is left then is cancelled next. If something is
    still pending at the deadline, or an exception (another signal) interrupts the wait, the
    loop is abandoned: replaced by a new current loop and closed.
    """
    deadline = time.monotonic() + CANCEL_GRACE_SECONDS
    interrupted = not main.done()
    try:
        if interrupted:
            main.cancel()
            _wait(loop, {main}, deadline)
            if not main.done():
                # Up to Python 3.11 asyncio.wait_for(), which redis-py's client uses, drops a cancellation
                # that comes just as the call it waits for ends, and `main` works on. Not repeated any
                # sooner: that would cut off a cleanup that is only slow, such as an apply giving back
                # its claim on a recommendation.
                logger.warning(
                    "worker event loop: the task still runs %.0f s after it was cancelled: cancelled again",
                    CANCEL_GRACE_SECONDS,
                )
                deadline += CANCEL_GRACE_SECONDS / 2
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
            logger.warning("worker event loop: %s: %s", what, type(error).__name__)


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
