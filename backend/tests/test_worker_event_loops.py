"""
Event loops in the Celery worker processes (fixed 2026-12-10).

One worker serves every queue (start.sh: -Q sync,sentiment,celery), so a prefork process
runs tasks of every module, one after the other, on its main thread.
celery_app.setup_event_loop gives each process a persistent loop, and every task module
runs its coroutines on it through workers.event_loop.run_async:

  * No task module runs a loop of its own. Until 2026-12-10 five of them made a loop for
    each task, made it current and closed it afterwards: once one of those tasks had run
    in a process, every later ingestion and sync task there failed with "Event loop is
    closed" (BUG-388).
  * run_async runs on the current loop while it is open, never closes it, and replaces a
    closed or missing one.
  * Whatever ends a task - its result, its exception, or Celery's soft time limit, raised
    from a signal handler while the loop waits in select() - nothing it started is left
    pending on the loop. Before 2026-12-10 the coroutine a soft time limit had cut off
    stayed there and resumed inside the next task run on that loop. A leftover that will
    not stop within CANCEL_GRACE_SECONDS takes the loop with it (replaced, and closed once
    core.ws_bridge's publish client made on it has been closed).
  * core.ws_bridge makes its Redis publish client again for each event loop it publishes
    on; close_publish_client() closes it on its own loop. The client has connect and read
    timeouts.
  * Event data with Decimal, UUID, date and enum values is published as JSON, and the
    broadcast helpers of core.websocket give a publish that hangs up after
    PUBLISH_TIMEOUT_SECONDS, without raising.

Nothing here opens a connection: the Redis client is a stand-in.
"""

import ast
import asyncio
import contextlib
import gc
import importlib
import inspect
import json
import logging
import signal
import sys
import threading
import warnings
import weakref
from collections import Counter
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
from celery.exceptions import SoftTimeLimitExceeded

from workers import event_loop
from workers.tasks import ingestion_tasks

TASKS_DIR = Path(__file__).resolve().parents[1] / "workers" / "tasks"
TASK_MODULES = sorted(path.stem for path in TASKS_DIR.glob("*.py") if path.stem != "__init__")

# What a module calls if it runs a loop of its own.
LOOP_CALLS = {"new_event_loop", "set_event_loop", "get_event_loop", "run_until_complete", "run_forever"}


@pytest.fixture(scope="module", autouse=True)
def unload_modules_imported_by_tests():
    """Once this file has run, unload the core modules its tests imported.

    core.ws_bridge is imported under conftest's mocked core.config; left in sys.modules,
    that copy would reach the next test file.
    """
    loaded_before = set(sys.modules)
    yield
    for name in set(sys.modules) - loaded_before:
        if name.partition(".")[0] != "core":
            continue
        module = sys.modules.pop(name)
        parent_name, _, attribute = name.rpartition(".")
        if getattr(sys.modules.get(parent_name), attribute, None) is module:
            delattr(sys.modules[parent_name], attribute)


@pytest.fixture
def worker_thread():
    """
    The test's thread set up as a worker process is: a persistent current loop (what
    celery_app.setup_event_loop makes). Afterwards every loop made here is closed and the
    thread's current loop is put back.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        try:
            before = asyncio.get_event_loop()
        except RuntimeError:
            before = None
    persistent = asyncio.new_event_loop()
    asyncio.set_event_loop(persistent)
    try:
        yield persistent
    finally:
        try:
            current = asyncio.get_event_loop()
        except RuntimeError:
            current = persistent
        for loop in {persistent, current}:
            if not loop.is_closed():
                loop.close()
        asyncio.set_event_loop(before)


async def running_loop():
    return asyncio.get_running_loop()


async def answer(value):
    await asyncio.sleep(0)
    return value


def pending_tasks(loop):
    return {task for task in asyncio.all_tasks(loop) if not task.done()}


# =====================================================================
# The task modules
# =====================================================================


def parse(module_name: str) -> ast.Module:
    return ast.parse((TASKS_DIR / f"{module_name}.py").read_text(encoding="utf-8"))


def loop_calls(tree: ast.Module) -> list[str]:
    """The event loop calls in `tree` (asyncio.run among them), as "name:line"."""
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if name in LOOP_CALLS:
            found.append(f"{name}:{node.lineno}")
        if isinstance(func, ast.Attribute) and func.attr == "run" and getattr(func.value, "id", None) == "asyncio":
            found.append(f"asyncio.run:{node.lineno}")
    return found


def calls_run_async(tree: ast.Module) -> bool:
    return any(isinstance(node, ast.Call) and getattr(node.func, "id", None) == "run_async" for node in ast.walk(tree))


def imports_the_shared_run_async(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == "workers.event_loop"
        and any(alias.name == "run_async" and alias.asname is None for alias in node.names)
        for node in tree.body
    )


class TestTheTaskModules:
    def test_all_of_them_are_checked(self):
        assert {
            "audit_tasks",
            "benchmark_refresh_tasks",
            "ingestion_tasks",
            "intelligence_tasks",
            "notification_tasks",
            "outcome_measurement_tasks",
            "pricing_tasks",
            "sync_tasks",
            "sync_verification_tasks",
        } <= set(TASK_MODULES)

    @pytest.mark.parametrize("module_name", TASK_MODULES)
    def test_none_runs_a_loop_of_its_own(self, module_name):
        tree = parse(module_name)
        defined = {node.name for node in ast.walk(tree) if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)}

        assert not defined & {"run_async", "_run_async", "_worker_loop"}
        assert loop_calls(tree) == []

    @pytest.mark.parametrize("module_name", TASK_MODULES)
    def test_those_that_run_coroutines_use_the_shared_run_async(self, module_name):
        tree = parse(module_name)
        if not calls_run_async(tree):
            pytest.skip(f"{module_name} runs no coroutine")

        assert imports_the_shared_run_async(tree)

    def test_ingestion_tasks_hands_out_the_shared_one(self):
        assert ingestion_tasks.run_async is event_loop.run_async


# =====================================================================
# workers.event_loop.run_async
# =====================================================================


class TestTheWorkerLoop:
    def test_tasks_run_on_the_persistent_loop_and_leave_it_open(self, worker_thread):
        assert event_loop.run_async(running_loop()) is worker_thread
        assert event_loop.run_async(answer(42)) == 42
        assert event_loop.run_async(running_loop()) is worker_thread

        assert not worker_thread.is_closed()
        assert asyncio.get_event_loop() is worker_thread

    def test_a_closed_current_loop_is_replaced(self, worker_thread):
        worker_thread.close()  # as the task modules' own loops were left, until 2026-12-10

        loop = event_loop.run_async(running_loop())

        assert loop is not worker_thread
        assert not loop.is_closed()
        assert asyncio.get_event_loop() is loop  # made current: the next task runs on it too
        assert event_loop.run_async(running_loop()) is loop

    def test_a_thread_with_no_current_loop_gets_one(self, worker_thread):
        asyncio.set_event_loop(None)

        loop = event_loop.run_async(running_loop())

        assert not loop.is_closed()
        assert asyncio.get_event_loop() is loop

    def test_a_thread_other_than_the_main_one_gets_a_loop_of_its_own(self):
        outcome = {}

        def work():
            try:
                outcome["value"] = event_loop.run_async(answer(7))
                outcome["loop"] = asyncio.get_event_loop()
            except BaseException as e:  # reported below, in the test's thread
                outcome["error"] = e

        thread = threading.Thread(target=work)
        thread.start()
        thread.join(timeout=10)
        with contextlib.suppress(KeyError):
            outcome["loop"].close()

        assert "error" not in outcome
        assert outcome["value"] == 7

    def test_an_exception_reaches_the_caller_and_the_loop_stays(self, worker_thread):
        async def failing():
            await asyncio.sleep(0)
            raise ValueError("the store answered 500")

        with pytest.raises(ValueError, match="answered 500"):
            event_loop.run_async(failing())

        assert not worker_thread.is_closed()
        assert event_loop.run_async(answer(2)) == 2

    def test_what_a_task_leaves_running_is_cancelled_before_it_returns(self, worker_thread):
        steps = []

        async def forgotten():
            try:
                await asyncio.sleep(30)
                steps.append("ran on")
            finally:
                steps.append("cancelled")

        async def task():
            asyncio.get_running_loop().create_task(forgotten())
            await asyncio.sleep(0)  # started, never awaited
            return "done"

        assert event_loop.run_async(task()) == "done"

        assert steps == ["cancelled"]
        assert pending_tasks(worker_thread) == set()

    def test_it_refuses_to_run_inside_a_running_loop(self, worker_thread):
        inner = answer(1)

        async def task():
            with pytest.raises(RuntimeError, match="running event loop"):
                event_loop.run_async(inner)
            return "still running"

        assert event_loop.run_async(task()) == "still running"
        assert inspect.getcoroutinestate(inner) == inspect.CORO_CLOSED  # never started, nothing to warn about

    @pytest.mark.skipif(
        not (hasattr(signal, "pthread_kill") and hasattr(signal, "SIGUSR1")),
        reason="needs SIGUSR1 and signal.pthread_kill (POSIX)",
    )
    def test_a_soft_time_limit_in_select_leaves_nothing_to_resume_later(self, worker_thread):
        """
        Celery's soft time limit as billiard raises it: SoftTimeLimitExceeded from a SIGUSR1
        handler, here while the task waits on the loop (in select()). The signal goes to
        the main thread with pthread_kill, so it interrupts that wait; SIGALRM is left to
        pytest-timeout.
        """
        if threading.current_thread() is not threading.main_thread():
            pytest.skip("Python runs signal handlers in the main thread only")

        def soft_time_limit(signum, frame):
            raise SoftTimeLimitExceeded()

        steps = []
        store_answered = asyncio.Event()
        main_thread = threading.main_thread().ident
        timers = []

        async def sync_cut_off_by_the_limit():
            steps.append("started")
            try:
                # The limit is set off from inside the task (fixed 2026-12-11; a timer started
                # before run_async could fire before the task ran on a loaded machine). Should
                # the thread stall past 50 ms right here, the signal lands in this code instead:
                # the task still ends cleaned up, with SoftTimeLimitExceeded.
                timers.append(threading.Timer(0.05, signal.pthread_kill, (main_thread, signal.SIGUSR1)))
                timers[-1].start()
                await store_answered.wait()  # an API call in flight: the loop sits in select()
                steps.append("resumed")  # would write sync_status, close the sync log...
            finally:
                steps.append("cleaned up")  # an `async with` session closing

        async def next_task():
            store_answered.set()  # what the cut-off task was waiting for comes in now
            await asyncio.sleep(0.05)
            return "next"

        previous = signal.signal(signal.SIGUSR1, soft_time_limit)
        try:
            with pytest.raises(SoftTimeLimitExceeded):
                event_loop.run_async(sync_cut_off_by_the_limit())
        finally:
            for timer in timers:
                timer.cancel()
                timer.join()
            signal.signal(signal.SIGUSR1, previous)

        assert steps == ["started", "cleaned up"]
        assert pending_tasks(worker_thread) == set()

        assert event_loop.run_async(next_task()) == "next"
        assert steps == ["started", "cleaned up"]  # the cut-off task did not resume inside it
        assert asyncio.get_event_loop() is worker_thread
        assert not worker_thread.is_closed()

    def test_an_error_in_the_tasks_own_cleanup_after_an_interruption_is_logged(self, worker_thread, caplog):
        """
        Interrupted from outside while it waits, the task is cancelled and drained; when its
        own cleanup then fails (a connection reset while its session closes), that error is
        logged (fixed 2026-12-11: it was retrieved and dropped). The interruption here is a
        KeyboardInterrupt from a loop callback, which asyncio lets out of run_until_complete
        while the task is still pending, as it does Celery's SoftTimeLimitExceeded raised by
        the signal handler.
        """

        def interrupt():
            raise KeyboardInterrupt

        async def task():
            try:
                asyncio.get_running_loop().call_soon(interrupt)
                await asyncio.Event().wait()
            finally:
                raise ConnectionResetError("connection reset while closing the session")

        with caplog.at_level(logging.WARNING, logger=event_loop.__name__):
            with pytest.raises(KeyboardInterrupt):
                event_loop.run_async(task())

        assert any("connection reset while closing the session" in record.getMessage() for record in caplog.records)
        assert pending_tasks(worker_thread) == set()
        assert not worker_thread.is_closed()

    def test_a_task_that_will_not_stop_takes_the_loop_with_it(self, worker_thread, bridge, monkeypatch):
        monkeypatch.setattr(event_loop, "CANCEL_GRACE_SECONDS", 0.2)

        async def will_not_stop():
            while True:
                with contextlib.suppress(asyncio.CancelledError):
                    await asyncio.sleep(30)

        async def task():
            await bridge.publish({"event": 1})  # the publish client is made on this loop
            asyncio.get_running_loop().create_task(will_not_stop())
            await asyncio.sleep(0)
            return "done"

        assert event_loop.run_async(task()) == "done"

        assert worker_thread.is_closed()  # what is left on it never runs again
        replacement = asyncio.get_event_loop()
        assert replacement is not worker_thread
        assert not replacement.is_closed()
        (client,) = bridge.made
        assert client.closed  # on its own loop, before that loop was closed
        assert bridge.publish_client_loop() is None
        assert event_loop.run_async(running_loop()) is replacement


# =====================================================================
# The task modules' database engines (BUG-009, checked 2026-12-11)
# =====================================================================


class TestTheTaskEngines:
    """
    get_task_session_maker() makes a NullPool engine for each call. On the persistent loop
    nothing of it outlives the task: NullPool closes the connection when the session gives it
    back, and the engine is garbage once the task's coroutine is done. (A 2000-task run of the
    same check, with open file descriptors, threads and traced memory, stayed flat.)
    """

    def test_their_connections_close_with_the_session_and_the_engines_go(self, worker_thread, monkeypatch, tmp_path):
        pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
        from sqlalchemy import event, text

        engines = weakref.WeakSet()
        pool_events = Counter()
        make_engine = ingestion_tasks.create_async_engine

        def counted_engine(*args, **kwargs):
            engine = make_engine(*args, **kwargs)
            engines.add(engine)
            for name in ("connect", "close"):
                event.listen(engine.sync_engine.pool, name, lambda *_, name=name: pool_events.update([name]))
            return engine

        monkeypatch.setattr(ingestion_tasks, "create_async_engine", counted_engine)
        database_url = f"sqlite+aiosqlite:///{tmp_path / 'tasks.db'}"
        monkeypatch.setattr(ingestion_tasks, "settings", SimpleNamespace(DATABASE_URL=database_url))

        async def a_task():
            async with ingestion_tasks.get_task_session_maker()() as db:
                await db.execute(text("SELECT 1"))
                await db.commit()

        for _ in range(20):
            event_loop.run_async(a_task())
        gc.collect()

        assert pool_events == {"connect": 20, "close": 20}
        assert len(engines) == 0
        assert asyncio.get_event_loop() is worker_thread


# =====================================================================
# core.ws_bridge's publish client
# =====================================================================


class StandInRedis:
    """Stands in for redis.asyncio.Redis: records what it publishes, and on which loop."""

    def __init__(self, url, options):
        self.url = url
        self.options = options
        self.published: list[tuple[str, dict, asyncio.AbstractEventLoop]] = []
        self.closed = False

    async def publish(self, channel, payload):
        self.published.append((channel, json.loads(payload), asyncio.get_running_loop()))
        return 1

    async def aclose(self):
        self.closed = True


@pytest.fixture
def bridge(monkeypatch):
    """core.ws_bridge with no publish client yet, whose clients are stand-ins (in `bridge.made`)."""
    ws_bridge = importlib.import_module("core.ws_bridge")
    made: list[StandInRedis] = []

    def from_url(url, **options):
        made.append(StandInRedis(url, options))
        return made[-1]

    monkeypatch.setattr(ws_bridge.aioredis, "from_url", from_url)
    monkeypatch.setattr(ws_bridge, "_publish_client", None)
    monkeypatch.setattr(ws_bridge, "_publish_client_loop", None)
    monkeypatch.setattr(ws_bridge, "settings", SimpleNamespace(REDIS_URL="redis://redis.internal:6379/0"))
    ws_bridge.made = made
    yield ws_bridge
    del ws_bridge.made


class TestThePublishClient:
    def test_successive_tasks_publish_through_one_client(self, worker_thread, bridge):
        event_loop.run_async(bridge.publish({"event": 1}))
        event_loop.run_async(bridge.publish({"event": 2}))

        (client,) = bridge.made
        assert [envelope for _, envelope, _ in client.published] == [{"event": 1}, {"event": 2}]
        assert not client.closed

    def test_one_client_per_event_loop(self, bridge):
        task_loop, next_task_loop = asyncio.new_event_loop(), asyncio.new_event_loop()
        try:
            task_loop.run_until_complete(bridge.publish({"event": 1}))
            task_loop.run_until_complete(bridge.publish({"event": 2}))
            task_loop.close()  # a loop given up: its connection can never be used again
            next_task_loop.run_until_complete(bridge.publish({"event": 3}))
        finally:
            for loop in (task_loop, next_task_loop):
                if not loop.is_closed():
                    loop.close()

        first, second = bridge.made
        assert [(channel, envelope) for channel, envelope, _ in first.published] == [
            (bridge.WS_CHANNEL, {"event": 1}),
            (bridge.WS_CHANNEL, {"event": 2}),
        ]
        assert {loop for _, _, loop in first.published} == {task_loop}
        assert [(channel, envelope, loop) for channel, envelope, loop in second.published] == [
            (bridge.WS_CHANNEL, {"event": 3}, next_task_loop)
        ]

    def test_concurrent_publishes_on_one_loop_share_one_client(self, bridge):
        async def publish_many():
            await asyncio.gather(*(bridge.publish({"event": n}) for n in range(5)))

        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(publish_many())
        finally:
            loop.close()

        (client,) = bridge.made
        assert sorted(envelope["event"] for _, envelope, _ in client.published) == [0, 1, 2, 3, 4]

    def test_the_client_has_connect_and_read_timeouts(self, bridge):
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(bridge.publish({"event": 1}))
        finally:
            loop.close()

        (client,) = bridge.made
        assert client.url == "redis://redis.internal:6379/0"
        assert client.options == {
            "decode_responses": True,
            "socket_connect_timeout": bridge.PUBLISH_SOCKET_TIMEOUT_SECONDS,
            "socket_timeout": bridge.PUBLISH_SOCKET_TIMEOUT_SECONDS,
        }
        assert 0 < bridge.PUBLISH_SOCKET_TIMEOUT_SECONDS <= 10

    def test_close_publish_client_closes_the_client_of_its_loop(self, bridge):
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(bridge.publish({"event": 1}))
            assert bridge.publish_client_loop() is loop
            loop.run_until_complete(bridge.close_publish_client())
            assert bridge.publish_client_loop() is None
            loop.run_until_complete(bridge.publish({"event": 2}))  # the next publish makes a new one
        finally:
            loop.close()

        first, second = bridge.made
        assert first.closed
        assert not second.closed
        assert [envelope for _, envelope, _ in second.published] == [{"event": 2}]

    def test_close_publish_client_leaves_a_client_of_another_loop_alone(self, bridge):
        loop, other_loop = asyncio.new_event_loop(), asyncio.new_event_loop()
        try:
            loop.run_until_complete(bridge.publish({"event": 1}))
            other_loop.run_until_complete(bridge.close_publish_client())
        finally:
            loop.close()
            other_loop.close()

        (client,) = bridge.made
        assert not client.closed  # its connection can only be closed on its own loop
        assert bridge.publish_client_loop() is loop


class Channel(Enum):
    PRICES = 1


def run_on_a_new_loop(coroutine):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coroutine)
    finally:
        loop.close()


class TestThePublishedEvent:
    def test_decimals_uuids_dates_and_enums_are_sent_as_json(self, bridge):
        sentiment_id = UUID("6f1c2a52-8f0e-4a8e-9a7e-2f3d7c1b9e01")

        run_on_a_new_loop(
            bridge.publish(
                {
                    "price": Decimal("19.99"),
                    "sentiment_id": sentiment_id,
                    "at": datetime(2026, 12, 10, 9, 30, tzinfo=UTC),
                    "day": date(2026, 12, 10),
                    "channel": Channel.PRICES,
                }
            )
        )

        (client,) = bridge.made
        [(_, envelope, _)] = client.published
        assert envelope == {
            "price": 19.99,
            "sentiment_id": str(sentiment_id),
            "at": "2026-12-10T09:30:00+00:00",
            "day": "2026-12-10",
            "channel": 1,
        }

    def test_a_value_json_cannot_hold_still_raises_and_nothing_is_sent(self, bridge):
        with pytest.raises(TypeError):
            run_on_a_new_loop(bridge.publish({"data": object()}))

        assert all(not client.published for client in bridge.made)


class TestTheBroadcastHelpers:
    def test_a_publish_that_hangs_is_given_up_without_raising(self, bridge, monkeypatch):
        websocket = importlib.import_module("core.websocket")
        assert 0 < websocket.PUBLISH_TIMEOUT_SECONDS <= 5  # bounded, and short enough to keep a request waiting
        monkeypatch.setattr(websocket, "PUBLISH_TIMEOUT_SECONDS", 0.05)
        started = []

        async def publish_that_hangs(envelope):
            started.append(envelope)
            await asyncio.Event().wait()

        monkeypatch.setattr(bridge, "publish", publish_that_hangs)

        async def broadcast():
            # The outer bound only stops this test from hanging if the helper's own does not.
            await asyncio.wait_for(websocket.broadcast_alert({"id": "alert-1"}, "user-1"), timeout=5)

        run_on_a_new_loop(broadcast())

        assert [envelope["kwargs"]["message"]["type"] for envelope in started] == ["new_alert"]
