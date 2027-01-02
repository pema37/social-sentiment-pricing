"""
The product sync orchestrator's chord, its terminal handlers, and the sync tasks' failure hooks.

A Shopify store with more than one page of products is synced by a chord: one chunk task
per page, then sync_integration_products_complete (the body), with
sync_integration_products_error linked to the body as its errback.

Fixed 2026-12-10:
  * The errback is linked to the chord's body before the chord is sent. It was linked
    afterwards, on what chord(...)(body) returns - the body's AsyncResult, which has no
    link_error - so every such sync raised AttributeError once its chunks were queued.
  * SyncBaseTask._reset_sync_status (on_failure / after_return) runs through
    workers.event_loop.run_async: it works on a closed current loop, and from inside a
    running loop.

Fixed 2026-12-11:
  * The body is a mutable signature (.s). Celery's result backend calls it with the chunk
    results (RedisBackend.on_chord_part_return: callback.delay(results)); an immutable .si
    drops them, so Celery's argument check raised TypeError (chunk_results missing), the
    backend reported "Callback error" to the errback, and every multi-page sync whose chunks
    had all stored their products ended as failed, with 0 products.
  * The errback only queues mark_sync_failed: Celery calls it in the process that records the
    chord's last part, which can be the worker's main process (a chunk killed by its hard
    time limit is recorded there). No event loop and no database work belongs there.
  * A sync's terminal handlers are scoped to its own IntegrationSyncLog, the one trigger_sync
    creates and passes on: they close that log by id, and change the integration's sync
    status only while that log is still the integration's newest. A chunk task never resets
    the status; the chord's handlers own the outcome. Before, a chord that finished after a
    newer sync had started overwrote that sync's status and closed its log.
  * The orchestrator closes its log when the soft time limit cuts it off (run_async cancels
    the coroutine: asyncio.CancelledError, which is not an Exception).
  * A chunk cut off by its soft time limit while waiting on I/O is retried.

Fixed 2026-12-21 (BUG-577): the chord's failure path records fixed texts. mark_sync_failed stored
the chord error's text in integration.error_message ("Dependency ... raised ...") and in the log's
error_details ("Chord error: ChordError: ..."); it now stores SYNC_FAILED_MESSAGE and "Chord error:
ChordError", and the errback queues SYNC_FAILED_MESSAGE (tests/test_r3b_sync_b_sync_ends.py).

The database is SQLite in memory (aiosqlite) on the worker loop, or a stand-in session; the
Shopify client and celery.chord are stand-ins. Nothing reaches a broker, a store or Postgres.
"""

import asyncio
import importlib
import importlib.util
import json
import signal
import sys
import types
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from billiard.pool import soft_timeout_sighandler
from celery.app.task import Context
from celery.backends.base import Backend
from celery.canvas import Signature, maybe_signature
from celery.exceptions import ChordError, Retry, SoftTimeLimitExceeded
from celery.result import AsyncResult
from sqlalchemy import DateTime
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.integration import EcommercePlatform, Integration, IntegrationStatus, IntegrationSyncLog
from models.user import User

BACKEND = Path(__file__).resolve().parents[1]
INTEGRATION_ID = str(uuid4())
USER_ID = str(uuid4())
LOG_ID = str(uuid4())


@pytest.fixture(scope="module", autouse=True)
def unload_modules_imported_by_tests():
    """Once this file has run, unload the core/services modules its tests imported.

    sync_tasks imports core.encryption, which here means under conftest's mocked
    core.config; left in sys.modules, that copy would reach the next test file.
    """
    loaded_before = set(sys.modules)
    yield
    for name in set(sys.modules) - loaded_before:
        if name.partition(".")[0] not in ("core", "services"):
            continue
        module = sys.modules.pop(name)
        parent_name, _, attribute = name.rpartition(".")
        if getattr(sys.modules.get(parent_name), attribute, None) is module:
            delattr(sys.modules[parent_name], attribute)


@pytest.fixture
def sync_tasks(mock_core_config, monkeypatch):
    # workers.celery_app takes its broker URL from core.config's settings (BUG-008). When this
    # is the first import of it in the run, conftest's stand-in settings are the ones it reads:
    # give them a URL Celery can parse. Nothing connects to it.
    mock_core_config.settings.REDIS_URL = "redis://localhost:6379/15"
    module = importlib.import_module("workers.tasks.sync_tasks")
    # What a sync that ended well queues (its tests are in integration_security/test_costs_from_the_stores.py)
    monkeypatch.setattr(module.fill_costs_from_store, "apply_async", lambda **_: None)
    return module


@pytest.fixture
def celery_app(sync_tasks):
    return importlib.import_module("workers.celery_app").celery_app


@pytest.fixture
def worker_thread():
    """A persistent current loop, as in a worker process; closed afterwards, and the thread's loop put back."""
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


@pytest.fixture
def eager(celery_app, monkeypatch):
    """Celery runs what is sent at once, in this process, and raises what the task raises.

    In this mode apply_async still serialises the arguments with the app's serializer
    (json) and loads them back before the task runs, as a worker would receive them. It
    also takes a producer from the app's pool, though it publishes nothing: kombu's
    in-memory transport, whatever broker URL the app was made with.
    """
    monkeypatch.setitem(celery_app.conf, "task_always_eager", True)
    monkeypatch.setitem(celery_app.conf, "task_eager_propagates", True)
    monkeypatch.setitem(celery_app.conf, "broker_url", "memory://")
    monkeypatch.delenv("CELERY_BROKER_URL", raising=False)  # it would take precedence


class StandInSession:
    """Stands in for the tasks' AsyncSession: every query for a row finds `integration`, one for a value nothing."""

    def __init__(self, integration):
        self.integration = integration
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def execute(self, statement):
        return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: self.integration), scalar=lambda: None)

    async def commit(self):
        self.commits += 1


def session_maker_for(session):
    """Stands in for get_task_session_maker()'s result: every session it opens is `session`."""
    return lambda: session


# =====================================================================
# A real AsyncSession: SQLite in memory (aiosqlite), on the worker loop
# =====================================================================


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    """Uuids in a text column (a column declared UUID has NUMERIC affinity in SQLite)."""
    return "CHAR(32)"


class _TimestampTZ(SQLITE_DATETIME):
    """DateTime(timezone=True) as Postgres timestamptz behaves: stored in UTC, read back aware."""

    def bind_processor(self, dialect):
        process = super().bind_processor(dialect)

        def to_utc(value):
            if isinstance(value, datetime) and value.tzinfo is not None:
                value = value.astimezone(UTC)
            return process(value)

        return to_utc if self.timezone else process

    def result_processor(self, dialect, coltype):
        process = super().result_processor(dialect, coltype)

        def as_utc(value):
            value = process(value)
            return value if value is None else value.replace(tzinfo=UTC)

        return as_utc if self.timezone else process


class Database:
    """The users, integrations and integration_sync_logs tables, used on the worker loop."""

    def __init__(self, engine, loop):
        self.engine = engine
        self.loop = loop
        self.sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    def run(self, coroutine):
        return self.loop.run_until_complete(coroutine)

    def a_store(self, sync_status="syncing", started_minutes_ago=2):
        """A Shopify integration with `sync_status` and the open sync log trigger_sync made; their ids."""
        user_id, integration_id = uuid4(), uuid4()

        async def store():
            async with self.sessions() as db:
                db.add(
                    User(
                        id=user_id,
                        email=f"owner-{user_id.hex[:8]}@example.com",
                        username=f"owner-{user_id.hex[:8]}",
                        hashed_password="x",
                        is_active=True,
                    )
                )
                db.add(
                    Integration(
                        id=integration_id,
                        user_id=user_id,
                        platform=EcommercePlatform.SHOPIFY,
                        store_url="widgets.myshopify.com",
                        access_token_encrypted=b"ciphertext",
                        status=IntegrationStatus.ACTIVE,
                        sync_status=sync_status,
                    )
                )
                await db.commit()

        self.run(store())
        log_id = self.a_sync_log(integration_id, started_minutes_ago) if sync_status == "syncing" else None
        return SimpleNamespace(integration=str(integration_id), user=str(user_id), log=log_id)

    def a_sync_log(self, integration_id, started_minutes_ago=0):
        """An open sync log, as trigger_sync creates one; its id."""
        log = IntegrationSyncLog(
            integration_id=UUID(str(integration_id)),
            sync_type="full",
            started_at=datetime.now(UTC) - timedelta(minutes=started_minutes_ago),
        )

        async def store():
            async with self.sessions() as db:
                db.add(log)
                await db.commit()

        self.run(store())
        return str(log.id)

    def get(self, model, ident):
        async def load():
            async with self.sessions() as db:
                return await db.get(model, UUID(str(ident)))

        return self.run(load())

    def logs(self, integration_id):
        async def load():
            async with self.sessions() as db:
                statement = select(IntegrationSyncLog).where(
                    IntegrationSyncLog.integration_id == UUID(str(integration_id))
                )
                return list((await db.execute(statement)).scalars().all())

        return self.run(load())


@pytest.fixture
def database(worker_thread):
    pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    tables = [User.__table__, Integration.__table__, IntegrationSyncLog.__table__]

    async def create():
        async with engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.create_all, tables=tables)

    worker_thread.run_until_complete(create())
    yield Database(engine, worker_thread)
    worker_thread.run_until_complete(engine.dispose())


@pytest.fixture
def tasks_use(sync_tasks, monkeypatch):
    """Point the sync tasks' get_task_session_maker at `database`."""

    def use(database):
        monkeypatch.setattr(sync_tasks, "get_task_session_maker", lambda: database.sessions)

    return use


# =====================================================================
# The chord
# =====================================================================


class RecordedChord:
    """Stands in for celery.chord: records the header and the body, returns what Celery returns."""

    sent: list = []

    def __init__(self, header):
        self.header = header

    def __call__(self, body):
        RecordedChord.sent.append((self.header, body))
        from workers.celery_app import celery_app

        return AsyncResult(str(uuid4()), app=celery_app)  # the body's result: no link_error


@pytest.fixture
def shopify(sync_tasks, monkeypatch):
    """A Shopify store with three pages of products; celery.chord replaced by RecordedChord."""
    shopify = types.ModuleType("services.integration.shopify_service")

    class ShopifyService:
        validate_token_or_raise = AsyncMock(return_value=None)
        fetch_product_cursors = AsyncMock(return_value=[None, "cursor-2", "cursor-3"])

    shopify.ShopifyService = ShopifyService
    monkeypatch.setitem(sys.modules, "services.integration.shopify_service", shopify)
    monkeypatch.setattr(sync_tasks, "decrypt_token", lambda ciphertext: "shpat_test")
    monkeypatch.setattr(sync_tasks, "chord", RecordedChord)
    RecordedChord.sent = []
    return ShopifyService


@pytest.fixture
def shopify_store(shopify):
    """The stand-in store's integration, behind a stand-in session."""
    integration = SimpleNamespace(
        platform="shopify",
        store_url="widgets.myshopify.com",
        access_token_encrypted="ciphertext",
        sync_status="syncing",
    )
    return session_maker_for(StandInSession(integration))


async def orchestrate(sync_tasks, session_maker, integration_id=INTEGRATION_ID, user_id=USER_ID, sync_log_id=LOG_ID):
    return await sync_tasks._orchestrate_sync_inner(
        SimpleNamespace(), integration_id, user_id, session_maker, sync_log_id=sync_log_id
    )


def as_sent(signature, celery_app):
    """`signature` as a worker gets it: through JSON (task_serializer="json"), then rebuilt."""
    return maybe_signature(json.loads(json.dumps(dict(signature))), app=celery_app)


class TestTheChord:
    async def test_a_store_with_several_pages_is_synced_by_a_chord(self, sync_tasks, shopify_store):
        result = await orchestrate(sync_tasks, shopify_store)

        assert result == {
            "success": True,
            "mode": "parallel",
            "integration_id": INTEGRATION_ID,
            "chunks_dispatched": 3,
        }
        [(header, body)] = RecordedChord.sent
        assert [signature.task for signature in header.tasks] == [
            "workers.tasks.sync_tasks.sync_integration_products_chunk"
        ] * 3
        assert [signature.kwargs["cursor"] for signature in header.tasks] == [None, "cursor-2", "cursor-3"]
        assert body.task == "workers.tasks.sync_tasks.sync_integration_products_complete"
        assert body.kwargs == {
            "integration_id": INTEGRATION_ID,
            "user_id": USER_ID,
            "total_chunks": 3,
            "sync_log_id": LOG_ID,
        }

    async def test_the_body_takes_the_chunk_results(self, sync_tasks, shopify_store):
        """Mutable: the result backend's callback.delay(results) reaches the task as its first argument."""
        await orchestrate(sync_tasks, shopify_store)

        [(_, body)] = RecordedChord.sent
        assert not body.immutable
        assert body.clone(args=([{"success": True}],)).args == ([{"success": True}],)

    async def test_the_errback_is_on_the_body_before_the_chord_is_sent(self, sync_tasks, shopify_store):
        await orchestrate(sync_tasks, shopify_store)

        [(_, body)] = RecordedChord.sent
        [errback] = body.options["link_error"]
        assert errback["task"] == "workers.tasks.sync_tasks.sync_integration_products_error"
        assert errback["kwargs"] == {"integration_id": INTEGRATION_ID, "user_id": USER_ID, "sync_log_id": LOG_ID}

    async def test_a_store_with_one_page_is_synced_in_one_pass(self, sync_tasks, shopify, shopify_store, monkeypatch):
        shopify.fetch_product_cursors = AsyncMock(return_value=[None])
        single_pass = AsyncMock(return_value={"success": True, "mode": "single"})
        monkeypatch.setattr(sync_tasks, "_sync_single_pass", single_pass)

        result = await orchestrate(sync_tasks, shopify_store)

        assert result == {"success": True, "mode": "single"}
        assert RecordedChord.sent == []
        assert single_pass.await_args.kwargs["sync_log_id"] == LOG_ID


class TestTheChordEnds:
    """What Celery does with the body once every chunk has reported, on a real session."""

    def test_the_body_sent_as_json_gets_the_chunk_results_and_records_the_success(
        self, sync_tasks, celery_app, shopify, database, tasks_use, eager
    ):
        shopify.fetch_product_cursors = AsyncMock(return_value=[None, "cursor-2"])
        store = database.a_store()
        tasks_use(database)
        database.run(orchestrate(sync_tasks, database.sessions, store.integration, store.user, store.log))
        [(_, body)] = RecordedChord.sent
        chunk_results = [
            {"success": True, "integration_id": store.integration, "cursor": None, "created": 60, "updated": 40},
            {"success": True, "integration_id": store.integration, "cursor": "cursor-2", "created": 5, "updated": 3},
        ]

        # RedisBackend.on_chord_part_return, once the last chunk has reported: callback.delay(results)
        summary = as_sent(body, celery_app).delay(chunk_results).get()

        assert summary["success"] is True
        assert (summary["total_created"], summary["total_updated"]) == (65, 43)
        integration = database.get(Integration, store.integration)
        assert integration.sync_status == "idle"
        assert integration.products_synced == 108
        assert integration.last_sync_at is not None
        assert integration.error_message is None
        log = database.get(IntegrationSyncLog, store.log)
        assert log.completed_at is not None
        assert log.success is True
        assert (log.products_created, log.products_updated) == (65, 43)

    def test_a_chunk_that_failed_for_good_still_reaches_the_failure_path(
        self, sync_tasks, celery_app, shopify, database, tasks_use, eager
    ):
        store = database.a_store()
        tasks_use(database)
        database.run(orchestrate(sync_tasks, database.sessions, store.integration, store.user, store.log))
        [(_, body)] = RecordedChord.sent
        received = as_sent(body, celery_app)
        failure = ChordError("Dependency 9f1c raised RuntimeError('fetch_products failed: 502')")

        # Backend.chord_error_from_stack: the body's errbacks, called as errback(request, exc, traceback)
        request = Context(id="chord-body-id", errbacks=received.options["link_error"], delivery_info={})
        Backend._call_task_errbacks(SimpleNamespace(app=celery_app), request, failure, None)

        # Fixed texts since 2026-12-21 (BUG-577): the chord error's own text was stored in both
        integration = database.get(Integration, store.integration)
        assert integration.sync_status == "error"
        assert integration.error_message == sync_tasks.SYNC_FAILED_MESSAGE
        log = database.get(IntegrationSyncLog, store.log)
        assert log.completed_at is not None
        assert log.success is False
        assert log.error_details == "Chord error: ChordError"
        assert "fetch_products failed" not in integration.error_message + log.error_details


class TestTheErrback:
    def test_it_only_queues_mark_sync_failed(self, sync_tasks, monkeypatch):
        """It can run in the worker's main process: no event loop, no database there."""
        queued = []

        def nothing_here(*args, **kwargs):
            raise AssertionError("the errback must not run a coroutine or open a session")

        monkeypatch.setattr(sync_tasks, "run_async", nothing_here)
        monkeypatch.setattr(sync_tasks, "get_task_session_maker", nothing_here)
        monkeypatch.setattr(sync_tasks.mark_sync_failed, "apply_async", lambda *a, **kw: queued.append((a, kw)))
        failure = ChordError("Dependency 9f1c raised SoftTimeLimitExceeded()")

        sync_tasks.sync_integration_products_error(
            Context(id="chord-body-id"),
            failure,
            None,
            integration_id=INTEGRATION_ID,
            user_id=USER_ID,
            sync_log_id=LOG_ID,
        )

        assert queued == [
            (
                (),
                {
                    "kwargs": {
                        "integration_id": INTEGRATION_ID,
                        "user_id": USER_ID,
                        "sync_log_id": LOG_ID,
                        "error_type": "ChordError",
                        "error_message": sync_tasks.SYNC_FAILED_MESSAGE,  # not str(failure), since 2026-12-21
                        "chord_id": "chord-body-id",
                    },
                    "queue": "sync",
                },
            )
        ]

    def test_what_it_queues_can_be_sent_as_json(self, sync_tasks, monkeypatch):
        queued = []
        monkeypatch.setattr(sync_tasks.mark_sync_failed, "apply_async", lambda *a, **kw: queued.append(kw))

        sync_tasks.sync_integration_products_error(
            Context(id=None), RuntimeError("x" * 2000), None, integration_id=INTEGRATION_ID, user_id=USER_ID
        )

        [options] = queued
        assert json.loads(json.dumps(options["kwargs"])) == options["kwargs"]
        assert options["kwargs"]["sync_log_id"] is None  # queued without a log of its own (bulk import)
        assert options["kwargs"]["error_message"] == sync_tasks.SYNC_FAILED_MESSAGE  # no exception's text (2026-12-21)


class TestASyncThatAnotherHasOvertaken:
    """A chord that ends after a newer sync of the same store has started (fixed 2026-12-11)."""

    def test_its_success_closes_its_own_log_and_leaves_the_newer_sync_alone(self, sync_tasks, database, tasks_use):
        store = database.a_store(started_minutes_ago=20)
        newer_log = database.a_sync_log(store.integration)
        tasks_use(database)

        sync_tasks.sync_integration_products_complete(
            [{"success": True, "created": 3, "updated": 2}],
            integration_id=store.integration,
            user_id=store.user,
            total_chunks=1,
            sync_log_id=store.log,
        )

        own = database.get(IntegrationSyncLog, store.log)
        assert (own.success, own.products_created, own.products_updated) == (True, 3, 2)
        assert own.completed_at is not None
        assert database.get(IntegrationSyncLog, newer_log).completed_at is None
        integration = database.get(Integration, store.integration)
        assert integration.sync_status == "syncing"  # the newer sync's
        assert integration.last_sync_at is None
        assert integration.products_synced == 0

    def test_its_failure_closes_its_own_log_and_leaves_the_newer_sync_alone(self, sync_tasks, database, tasks_use):
        store = database.a_store(started_minutes_ago=20)
        newer_log = database.a_sync_log(store.integration)
        tasks_use(database)

        sync_tasks.mark_sync_failed(
            integration_id=store.integration,
            user_id=store.user,
            error_type="ChordError",
            error_message="Dependency 9f1c raised RuntimeError('boom')",
            sync_log_id=store.log,
            chord_id="chord-body-id",
        )

        own = database.get(IntegrationSyncLog, store.log)
        assert own.success is False
        assert own.completed_at is not None
        assert own.error_details == "Chord error: ChordError"  # the type only (2026-12-21, BUG-577)
        assert database.get(IntegrationSyncLog, newer_log).completed_at is None
        integration = database.get(Integration, store.integration)
        assert integration.sync_status == "syncing"
        assert integration.error_message is None

    def test_a_log_the_stuck_sync_cleanup_closed_gets_the_real_outcome(self, sync_tasks, database, tasks_use):
        """recover_stuck_syncs closed it as timed out after 15 minutes; the chord then finished."""
        store = database.a_store(started_minutes_ago=20)
        tasks_use(database)

        async def recovered():
            async with database.sessions() as db:
                log = await db.get(IntegrationSyncLog, UUID(store.log))
                log.success, log.completed_at, log.error_details = False, datetime.now(UTC), "Sync timed out"
                integration = await db.get(Integration, UUID(store.integration))
                integration.sync_status, integration.error_message = "error", "Sync was interrupted."
                await db.commit()

        database.run(recovered())

        sync_tasks.sync_integration_products_complete(
            [{"success": True, "created": 0, "updated": 7}],
            integration_id=store.integration,
            user_id=store.user,
            total_chunks=1,
            sync_log_id=store.log,
        )

        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.products_updated, log.error_details) == (True, 7, None)
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.error_message) == ("idle", None)


class TestTheChunks:
    def test_a_failed_chunk_leaves_the_status_to_the_chord(self, sync_tasks, worker_thread, monkeypatch):
        opened = []

        def get_task_session_maker():
            opened.append("session")
            return session_maker_for(
                StandInSession(
                    SimpleNamespace(status=IntegrationStatus.ACTIVE, sync_status="syncing", error_message=None)
                )
            )

        monkeypatch.setattr(sync_tasks, "get_task_session_maker", get_task_session_maker)
        chunk = sync_tasks.sync_integration_products_chunk
        kwargs = {"integration_id": INTEGRATION_ID, "user_id": USER_ID, "cursor": "cursor-2", "limit": 100}
        failure = RuntimeError("the store answered 502")

        chunk.on_failure(failure, "chunk-task-id", (), kwargs, None)
        chunk.after_return("FAILURE", failure, "chunk-task-id", (), kwargs, None)

        assert opened == []

    def test_a_chunk_cut_off_by_its_soft_time_limit_is_retried(self, sync_tasks, monkeypatch):
        """The limit lands while the loop waits on the store: run_async drains the coroutine, then re-raises."""
        attempts, countdowns = [], []

        def cut_off(coroutine):
            coroutine.close()
            attempts.append("attempt")
            raise SoftTimeLimitExceeded()

        chunk = sync_tasks.sync_integration_products_chunk
        real_retry = chunk.retry

        def retry(*args, **kwargs):
            countdowns.append(kwargs.get("countdown"))
            return real_retry(*args, **kwargs)

        monkeypatch.setattr(sync_tasks, "run_async", cut_off)
        monkeypatch.setattr(chunk, "retry", retry)

        result = chunk.apply(
            kwargs={"integration_id": INTEGRATION_ID, "user_id": USER_ID, "cursor": "cursor-2", "limit": 100}
        )

        assert len(attempts) == sync_tasks.MAX_RETRIES + 1  # retried, within its max_retries
        assert set(countdowns) == {30}
        assert result.failed()
        assert isinstance(result.result, SoftTimeLimitExceeded)  # then it fails, and the chord's errback runs

    @pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="needs SIGUSR1 (POSIX)")
    @pytest.mark.parametrize("time_is_up", ["before", "while it is queued", "while its session closes", "never"])
    def test_a_failed_chunk_is_queued_once_when_its_time_runs_out(
        self, sync_tasks, worker_thread, monkeypatch, time_is_up
    ):
        """BUG-829: queued twice, it reports to the chord twice, which then ends before its last chunk has."""
        queued, moments = [], [time_is_up]

        def the_limit(moment):
            if moment in moments:
                moments.remove(moment)
                signal.raise_signal(signal.SIGUSR1)  # what the worker's main process sends, once

        class Session(StandInSession):
            async def __aexit__(self, *exc_info):
                the_limit("while its session closes")
                await asyncio.sleep(0.01)

        async def refused(_db, _integration):
            the_limit("before")
            await asyncio.sleep(0.01)
            raise RuntimeError("the store answered 502")

        def apply_async(signature, *args, **kwargs):
            queued.append(signature.options["countdown"])
            the_limit("while it is queued")

        integration = SimpleNamespace(status=IntegrationStatus.ACTIVE, sync_status="syncing", error_message=None)
        monkeypatch.setattr(sync_tasks, "get_task_session_maker", lambda: session_maker_for(Session(integration)))
        monkeypatch.setattr(sync_tasks, "_access_token", refused)
        monkeypatch.setattr(Signature, "apply_async", apply_async)
        kwargs = {"integration_id": INTEGRATION_ID, "user_id": USER_ID, "cursor": "cursor-2", "limit": 100}
        chunk = sync_tasks.sync_integration_products_chunk
        chunk.push_request(id="chunk-task-id", args=(), kwargs=kwargs, retries=0, called_directly=False)
        workers_handler = signal.signal(signal.SIGUSR1, soft_timeout_sighandler)
        try:
            with pytest.raises(Retry) as raised:  # so Celery tells the chord nothing yet
                chunk.run(**kwargs)
        finally:
            signal.signal(signal.SIGUSR1, workers_handler)
            chunk.pop_request()

        assert len(queued) == 1
        cause = SoftTimeLimitExceeded if time_is_up == "before" else RuntimeError
        assert isinstance(raised.value.exc, cause)


# =====================================================================
# The orchestrator, and trigger_sync
# =====================================================================


class TestTheOrchestrator:
    def test_a_sync_cut_off_by_the_soft_time_limit_still_closes_its_log(
        self, sync_tasks, database, tasks_use, monkeypatch
    ):
        store = database.a_store()
        tasks_use(database)
        waiting = asyncio.Event()

        async def waits_on_the_store(*args, **kwargs):
            waiting.set()
            await asyncio.Event().wait()  # fetch_product_cursors in flight

        monkeypatch.setattr(sync_tasks, "_orchestrate_sync_inner", waits_on_the_store)

        async def cut_off():
            sync = asyncio.ensure_future(sync_tasks._orchestrate_sync(SimpleNamespace(), store.integration, store.user))
            await waiting.wait()
            # What run_async does once SoftTimeLimitExceeded has interrupted the loop's wait
            sync.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sync

        database.run(cut_off())

        integration = database.get(Integration, store.integration)
        assert integration.sync_status == "error"
        assert integration.error_message == "Cancelled (soft time limit)"
        log = database.get(IntegrationSyncLog, store.log)
        assert log.completed_at is not None
        assert log.success is False
        assert log.error_details == "Orchestrator error: Cancelled (soft time limit)"

    def test_a_failure_before_the_chord_closes_the_syncs_own_log(self, sync_tasks, database, tasks_use, monkeypatch):
        store = database.a_store(started_minutes_ago=3)
        later_open_log = database.a_sync_log(store.integration)  # a newer open log, not this sync's
        tasks_use(database)

        async def fails(*args, **kwargs):
            raise RuntimeError("cursor enumeration failed")

        monkeypatch.setattr(sync_tasks, "_orchestrate_sync_inner", fails)

        with pytest.raises(RuntimeError):
            database.run(sync_tasks._orchestrate_sync(SimpleNamespace(), store.integration, store.user, store.log))

        assert database.get(IntegrationSyncLog, store.log).completed_at is not None
        assert database.get(IntegrationSyncLog, later_open_log).completed_at is None


@pytest.fixture
def sync_routes(sync_tasks, monkeypatch):
    """
    api/v1/routes/integrations/sync.py, loaded from its file. The modules it imports that
    reach out at import (core.rate_limit, db.session's engine) or that are not needed here
    (core.deps, the price push and sync services) are stand-ins.

    The route starts the sync through sync_service.start_integration_sync, which must be the
    real one, on the real models: tests/test_sync_service.py imports the module while
    models.integration holds stand-ins, and in a run of the whole suite that copy is still in
    sys.modules (2026-12-23). Without it here, loading the route imports the module afresh.
    """
    monkeypatch.delitem(sys.modules, "services.integration.sync_service", raising=False)
    package = importlib.import_module("services.integration")  # its exports are lazy
    monkeypatch.setattr(package, "PricePushService", object, raising=False)
    monkeypatch.setattr(package, "SyncService", object, raising=False)
    rate_limit = types.ModuleType("core.rate_limit")
    rate_limit.BULK_RATE_LIMIT = rate_limit.WRITE_RATE_LIMIT = "1000/minute"
    rate_limit.limiter = SimpleNamespace(
        limit=lambda *args, **kwargs: lambda function: function, exempt=lambda function: function
    )
    deps = types.ModuleType("core.deps")
    deps.get_current_user = lambda: None
    session = types.ModuleType("db.session")
    session.get_session = lambda: None
    for name, module in (("core.rate_limit", rate_limit), ("core.deps", deps), ("db.session", session)):
        monkeypatch.setitem(sys.modules, name, module)
    path = BACKEND / "api" / "v1" / "routes" / "integrations" / "sync.py"
    spec = importlib.util.spec_from_file_location("integration_sync_routes_under_test", path)
    routes = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, routes)  # pydantic looks generic models' module up there
    spec.loader.exec_module(routes)
    return routes


class TestTriggerSync:
    def test_it_passes_the_log_it_created_to_the_orchestrator(self, sync_tasks, sync_routes, database, monkeypatch):
        from schemas.integration import SyncTriggerRequest

        store = database.a_store(sync_status="idle")
        sent = []
        monkeypatch.setattr(sync_tasks.sync_integration_products, "apply_async", lambda *a, **kw: sent.append(kw))

        async def trigger():
            async with database.sessions() as db:
                return await sync_routes.trigger_sync(
                    request=None,
                    integration_id=UUID(store.integration),
                    sync_request=SyncTriggerRequest(),
                    db=db,
                    current_user=SimpleNamespace(id=UUID(store.user)),
                )

        response = database.run(trigger())

        assert response.sync_status == "syncing"
        [log] = database.logs(store.integration)
        assert log.completed_at is None
        assert sent == [
            {
                "args": [store.integration, store.user],
                "kwargs": {"sync_log_id": str(log.id)},
                "queue": "sync",
                "ignore_result": True,
            }
        ]


# =====================================================================
# SyncBaseTask._reset_sync_status
# =====================================================================


@pytest.fixture
def syncing_integration(sync_tasks, monkeypatch):
    integration = SimpleNamespace(status=IntegrationStatus.ACTIVE, sync_status="syncing", error_message=None)
    session = StandInSession(integration)
    monkeypatch.setattr(sync_tasks, "get_task_session_maker", lambda: session_maker_for(session))
    return integration


class TestTheFailureHook:
    def test_it_resets_sync_status_with_a_closed_current_loop(self, sync_tasks, syncing_integration, worker_thread):
        worker_thread.close()  # what a task module that closed its own loop left current

        sync_tasks.sync_integration_products._reset_sync_status(INTEGRATION_ID, "SoftTimeLimitExceeded()")

        assert syncing_integration.sync_status == "error"
        assert syncing_integration.error_message == "SoftTimeLimitExceeded()"
        assert not asyncio.get_event_loop().is_closed()  # replaced, for the next task

    def test_it_resets_sync_status_on_the_worker_loop(self, sync_tasks, syncing_integration, worker_thread):
        sync_tasks.sync_integration_products._reset_sync_status(INTEGRATION_ID, "boom")

        assert syncing_integration.sync_status == "error"
        assert asyncio.get_event_loop() is worker_thread
        assert not worker_thread.is_closed()

    def test_it_resets_sync_status_from_inside_a_running_loop(self, sync_tasks, syncing_integration, worker_thread):
        async def hook_called_from_a_coroutine():
            sync_tasks.sync_integration_products._reset_sync_status(INTEGRATION_ID, "boom")

        worker_thread.run_until_complete(hook_called_from_a_coroutine())

        assert syncing_integration.sync_status == "error"
