"""
POST /api/v1/integrations/{id}/sync (trigger_sync) and POST /api/v1/integrations/{id}/push-prices
(push_prices_to_platform), in api/v1/routes/integrations/sync.py (sync-a, 2026-12-21).

trigger_sync checked the row it had loaded ("syncing"?), then wrote "syncing", its own
IntegrationSyncLog, and sent the task. Two requests at once both passed the check: two full syncs
of one store, each with a log. A task the queue did not take raised out of the route (a 500) and
left the store "syncing" until recover_stuck_syncs released it (15 minutes). The route now starts
the sync through start_integration_sync (services/integration/sync_service.py, BUG-489), as the
merchant's relink does: one conditional UPDATE claims the store, so the second of two requests
gets 400 "Sync already in progress"; the log and the task are what the route made and sent before
(a routine sync: no adopt_by_sku); a task the queue does not take is recorded as a failed sync and
answered 503 with a fixed text, chaining nothing to the broker's error.

push_prices_to_platform answered any ValueError with 404 and the exception's own text. The two
texts that can arrive (PricePushService._get_integration) are answered with fixed texts now; any
other ValueError is left to the application's handler (a 500 with a fixed text).

Everything real but the queue (conftest.py): the route module loaded from its file, the helper, the
price push service, an AsyncSession on SQLite. workers.tasks.sync_tasks is a stand-in module
(importing the real one builds the Celery application).
"""

import asyncio
import contextlib
import importlib.util
import logging
import sys
import threading
import traceback
import types
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlmodel import select

SYNC_ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "integrations" / "sync.py"

ALREADY_RUNNING = "Sync already in progress"
NOT_QUEUED = "The sync could not be started. Try again in a few minutes."
NOT_FOUND = "Integration not found"
NOT_ACTIVE = "Integration is not active"

# A broker's error text with a secret in it: it must reach neither the answer nor the log.
BROKER_SECRET = "s3cr3t-broker-password"
# How the task is sent: to the sync worker's queue, and without asking for its result (BUG-946).
SENT_WITH = {"queue": "sync", "ignore_result": True}
# What an exception might say: it must not reach the answer.
EXCEPTION_TEXT = "invalid literal for Decimal: 'REMOTE-qx9k-<script>'"


# ---------------------------------------------------------------------------
# The queue
# ---------------------------------------------------------------------------


class SyncQueue:
    """
    Stands in for workers.tasks.sync_tasks.sync_integration_products. `attempts` lists every task
    handed to it, as (args, kwargs, options); `sent` the ones the queue took. With `refuse` set to
    an exception, apply_async raises it instead of taking the task.
    """

    def __init__(self):
        self.attempts: list[tuple[list, dict, dict]] = []
        self.sent: list[tuple[list, dict, dict]] = []
        self.refuse: BaseException | None = None

    def apply_async(self, args=None, kwargs=None, **options):
        task = (list(args or ()), dict(kwargs or {}), options)
        self.attempts.append(task)
        if self.refuse is not None:
            raise self.refuse
        self.sent.append(task)


@pytest.fixture
def sync_queue(monkeypatch):
    queue = SyncQueue()
    module = types.ModuleType("workers.tasks.sync_tasks")
    module.sync_integration_products = queue
    monkeypatch.setitem(sys.modules, "workers.tasks.sync_tasks", module)
    return queue


# ---------------------------------------------------------------------------
# Two requests at once
# ---------------------------------------------------------------------------


class HoldAfterLoading:
    """
    Once armed, holds the next request's session after its first statement (the route loads the
    store) until go(): that request then carries on from what it loaded, as a request that loses a
    race does. `loaded` is set when it is held.
    """

    def __init__(self):
        self.armed = False
        self.loaded = asyncio.Event()
        self._go = asyncio.Event()

    def watch(self, session) -> None:
        self.armed = False
        execute = session.execute
        first = [True]

        async def execute_then_hold(*args, **kwargs):
            result = await execute(*args, **kwargs)
            if first[0]:
                first[0] = False
                self.loaded.set()
                await self._go.wait()
            return result

        session.execute = execute_then_hold

    def go(self) -> None:
        self._go.set()


@pytest.fixture
def hold():
    return HoldAfterLoading()


# ---------------------------------------------------------------------------
# The application, the merchant's rows
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def sync_routes(real_application_modules):
    """
    api/v1/routes/integrations/sync.py, loaded from its file as conftest's `routes` loads the
    others, but in sys.modules while it is loaded: its PaginatedResponse[SyncLogResponse] is a
    generic pydantic model, whose creation looks the defining module up there.
    """
    name = "integration_security_sync_routes"
    spec = importlib.util.spec_from_file_location(name, SYNC_ROUTES)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(name, None)


@pytest.fixture
def api(make_app, sync_routes, session_factory, user_id, hold):
    """A client for the integrations sync router, mounted where main.py mounts it, logged in as `user_id`."""

    @contextlib.asynccontextmanager
    async def request_session():
        async with session_factory() as session:
            if hold.armed:
                hold.watch(session)
            yield session

    return make_app(sync_routes, session=request_session, user=SimpleNamespace(id=user_id))


@pytest.fixture
def merchant(db, tables, user_id):
    """Adds stores (owned by `user_id` unless told otherwise)."""

    async def store(*, owner=None, status="ACTIVE", sync_status="idle", error_message=None):
        row = tables.Integration(
            user_id=owner or user_id,
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url="my-store.myshopify.com",
            status=getattr(tables.IntegrationStatus, status),
            sync_status=sync_status,
            error_message=error_message,
            access_token_encrypted=b"ciphertext",
        )
        db.add(row)
        await db.commit()
        return row

    return SimpleNamespace(store=store)


@pytest.fixture
def stored(session_factory, tables):
    """What the database holds now, read in a fresh session."""

    async def store(integration):
        async with session_factory() as session:
            return await session.get(tables.Integration, integration.id)

    async def logs(integration):
        async with session_factory() as session:
            stmt = select(tables.IntegrationSyncLog).where(tables.IntegrationSyncLog.integration_id == integration.id)
            return list((await session.execute(stmt)).scalars().all())

    return SimpleNamespace(store=store, logs=logs)


async def start(api, integration):
    return await api.post(f"/api/v1/integrations/{integration.id}/sync", json={"sync_type": "full"})


def every_linked_exception(exc: BaseException) -> list[BaseException]:
    """`exc` and every exception reachable from it through __cause__ and __context__ (suppressed ones too)."""
    found: list[BaseException] = []
    pending: list[BaseException | None] = [exc]
    while pending:
        current = pending.pop()
        if current is None or any(current is seen for seen in found):
            continue
        found.append(current)
        pending += [current.__cause__, current.__context__]
    return found


# ---------------------------------------------------------------------------
# trigger_sync
# ---------------------------------------------------------------------------


class TestStartingASync:
    async def test_the_sync_starts_with_its_log_and_the_task_it_always_sent(
        self, api, merchant, stored, sync_queue, user_id
    ):
        """A routine sync: the task gets the log's id and no adopt_by_sku (only the relink adopts by SKU)."""
        shop = await merchant.store()

        response = await start(api, shop)

        assert response.status_code == 200, response.text
        assert response.json() == {
            "integration_id": str(shop.id),
            "sync_status": "syncing",
            "last_sync_at": None,
            "products_synced": 0,
            "current_progress": None,
        }
        [log] = await stored.logs(shop)
        assert (log.sync_type, log.completed_at) == ("full", None)
        assert (await stored.store(shop)).sync_status == "syncing"
        assert sync_queue.sent == [([str(shop.id), str(user_id)], {"sync_log_id": str(log.id)}, SENT_WITH)]

    @pytest.mark.parametrize("last_sync", ["idle", "error"])
    async def test_a_store_in_error_or_whose_last_sync_ended_can_be_synced(
        self, api, merchant, stored, sync_queue, last_sync
    ):
        shop = await merchant.store(status="ERROR", sync_status=last_sync)

        response = await start(api, shop)

        assert response.status_code == 200, response.text
        assert len(sync_queue.sent) == 1
        assert (await stored.store(shop)).sync_status == "syncing"

    async def test_a_store_already_syncing_is_refused_and_nothing_is_started(self, api, merchant, stored, sync_queue):
        shop = await merchant.store(sync_status="syncing")

        response = await start(api, shop)

        assert (response.status_code, response.json()) == (400, {"detail": ALREADY_RUNNING})
        assert sync_queue.attempts == []
        assert await stored.logs(shop) == []
        assert (await stored.store(shop)).sync_status == "syncing"

    async def test_two_starts_at_once_start_one_sync(self, api, merchant, stored, sync_queue, hold):
        """
        The later request loaded the store while it was idle, and goes on only once the other one
        has started its sync. Its check of the row it had loaded let it start a second full sync
        of the store, with a second log.
        """
        shop = await merchant.store()

        hold.armed = True
        later = asyncio.create_task(start(api, shop))
        await asyncio.wait_for(hold.loaded.wait(), timeout=60)
        first = await start(api, shop)
        hold.go()
        second = await asyncio.wait_for(later, timeout=60)

        assert first.status_code == 200, first.text
        assert (second.status_code, second.json()) == (400, {"detail": ALREADY_RUNNING})
        [log] = await stored.logs(shop)
        assert [kwargs for _args, kwargs, _options in sync_queue.attempts] == [{"sync_log_id": str(log.id)}]
        assert (await stored.store(shop)).sync_status == "syncing"

    async def test_a_task_the_queue_does_not_take_is_a_failed_sync_answered_503(
        self, api, merchant, stored, sync_queue, user_id, caplog
    ):
        """
        It raised out of the route (a 500) and left the store "syncing" until recover_stuck_syncs.
        Now the attempt is a failed sync, the answer a fixed text, and the next start goes ahead.
        """
        shop = await merchant.store()
        sync_queue.refuse = ConnectionError(f"Error connecting to redis://:{BROKER_SECRET}@broker.internal:6379/0")

        with caplog.at_level(logging.INFO):
            response = await start(api, shop)

        assert (response.status_code, response.json()) == (503, {"detail": NOT_QUEUED})
        assert BROKER_SECRET not in response.text
        assert BROKER_SECRET not in caplog.text
        [log] = await stored.logs(shop)
        assert sync_queue.attempts == [([str(shop.id), str(user_id)], {"sync_log_id": str(log.id)}, SENT_WITH)]
        assert sync_queue.sent == []
        assert (log.success, log.error_details) == (False, NOT_QUEUED)
        assert log.completed_at is not None
        store = await stored.store(shop)
        assert (store.sync_status, store.error_message) == ("error", NOT_QUEUED)

        # The broker is back: nothing holds the next start.
        sync_queue.refuse = None
        again = await start(api, shop)

        assert again.status_code == 200, again.text
        assert len(sync_queue.sent) == 1
        assert len(await stored.logs(shop)) == 2
        assert (await stored.store(shop)).sync_status == "syncing"

    @pytest.mark.parametrize(
        ("status", "text"), [("DISCONNECTED", "App was uninstalled by the merchant."), ("PAUSED", None)]
    )
    async def test_a_store_that_is_no_longer_synced_by_then_keeps_its_text(
        self, api, merchant, stored, sync_queue, session_factory, tables, monkeypatch, status, text
    ):
        """BUG-1128: the queue can take half a minute to refuse, and its text took the place of the store's."""
        shop = await merchant.store()
        loop = asyncio.get_running_loop()

        async def change():
            async with session_factory() as session:
                store = await session.get(tables.Integration, shop.id)
                store.status, store.error_message = tables.IntegrationStatus[status], text
                await session.commit()

        def refuses_late(*_args, **_kwargs):
            asyncio.run_coroutine_threadsafe(change(), loop).result(timeout=30)
            raise ConnectionError("no broker")

        monkeypatch.setattr(sync_queue, "apply_async", refuses_late)

        response = await start(api, shop)

        assert (response.status_code, response.json()) == (503, {"detail": NOT_QUEUED})
        store = await stored.store(shop)
        assert (store.status.name, store.error_message, store.sync_status) == (status, text, "error")
        [log] = await stored.logs(shop)
        assert (log.success, log.error_details) == (False, NOT_QUEUED)

    async def test_other_requests_are_answered_while_the_queue_is_asked(self, api, merchant, sync_queue):
        """
        BUG-946 (2026-12-23): apply_async waits for Redis, 20 s when it is down and minutes when it
        takes the connection and never answers. It ran in the event loop, so one merchant's click
        held every request of every merchant for that long.
        """
        shop = await merchant.store()
        asked, answered = threading.Event(), threading.Event()
        answered_meanwhile = []
        take = sync_queue.apply_async

        def take_once_another_request_is_answered(*args, **kwargs):
            asked.set()
            answered_meanwhile.append(answered.wait(timeout=10))
            return take(*args, **kwargs)

        sync_queue.apply_async = take_once_another_request_is_answered
        first = asyncio.create_task(start(api, shop))
        while not asked.is_set():
            await asyncio.sleep(0.01)
        other = await start(api, shop)
        answered.set()
        response = await asyncio.wait_for(first, timeout=60)

        assert answered_meanwhile == [True]
        assert (other.status_code, other.json()) == (400, {"detail": ALREADY_RUNNING})
        assert response.status_code == 200, response.text
        assert len(sync_queue.sent) == 1

    async def test_the_503_chains_nothing_to_the_brokers_error(
        self, sync_routes, session_factory, merchant, sync_queue, user_id
    ):
        """Sentry's FastAPI integration reports a 5xx HTTPException with its chain: the broker's text has no place there."""
        from fastapi import HTTPException

        from schemas.integration import SyncTriggerRequest

        shop = await merchant.store()
        broker_error = ConnectionError(f"Error connecting to redis://:{BROKER_SECRET}@broker.internal:6379/0")
        sync_queue.refuse = broker_error
        trigger_sync = getattr(sync_routes.trigger_sync, "__wrapped__", sync_routes.trigger_sync)  # past the limiter

        async with session_factory() as session:
            with pytest.raises(HTTPException) as raised:
                await trigger_sync(
                    request=None,
                    integration_id=shop.id,
                    sync_request=SyncTriggerRequest(),
                    db=session,
                    current_user=SimpleNamespace(id=user_id),
                )

        assert (raised.value.status_code, raised.value.detail) == (503, NOT_QUEUED)
        assert raised.value.__cause__ is None
        assert raised.value.__suppress_context__ is True
        assert all(linked is not broker_error for linked in every_linked_exception(raised.value))
        assert BROKER_SECRET not in "".join(traceback.format_exception(raised.value))

    async def test_another_users_store_is_not_found_and_nothing_is_started(self, api, merchant, stored, sync_queue):
        theirs = await merchant.store(owner=uuid4())

        response = await start(api, theirs)

        assert (response.status_code, response.json()) == (404, {"detail": NOT_FOUND})
        assert sync_queue.attempts == []
        assert (await stored.store(theirs)).sync_status == "idle"

    @pytest.mark.parametrize("status", ["PAUSED", "DISCONNECTED"])
    async def test_a_store_that_is_not_active_is_refused(self, api, merchant, stored, sync_queue, status):
        shop = await merchant.store(status=status)

        response = await start(api, shop)

        assert (response.status_code, response.json()) == (400, {"detail": NOT_ACTIVE})
        assert sync_queue.attempts == []
        assert await stored.logs(shop) == []

    async def test_the_rate_limit_still_applies(self, api, merchant, sync_queue):
        """BULK_RATE_LIMIT, 10 a minute: the store is syncing, so no request starts anything."""
        shop = await merchant.store(sync_status="syncing")

        answers = [(await start(api, shop)).status_code for _ in range(11)]

        assert answers == [400] * 10 + [429]
        assert sync_queue.attempts == []


# ---------------------------------------------------------------------------
# push_prices_to_platform
# ---------------------------------------------------------------------------


async def push_all(api, integration_id):
    return await api.post(f"/api/v1/integrations/{integration_id}/push-prices")


class TestPushPricesAnswersFixedTexts:
    async def test_an_unknown_store_is_not_found(self, api):
        response = await push_all(api, uuid4())

        assert (response.status_code, response.json()) == (404, {"detail": NOT_FOUND})

    async def test_another_users_store_is_not_found(self, api, merchant):
        theirs = await merchant.store(owner=uuid4())

        response = await push_all(api, theirs.id)

        assert (response.status_code, response.json()) == (404, {"detail": NOT_FOUND})

    @pytest.mark.parametrize("status", ["ERROR", "PAUSED"])
    async def test_a_store_that_is_not_active_is_refused_with_a_fixed_text(self, api, merchant, status):
        shop = await merchant.store(status=status)

        response = await push_all(api, shop.id)

        assert (response.status_code, response.json()) == (404, {"detail": NOT_ACTIVE})

    async def test_an_active_store_with_nothing_to_push_answers_its_summary(self, api, merchant):
        shop = await merchant.store()

        response = await push_all(api, shop.id)

        assert response.status_code == 200, response.text
        assert response.json() == {"total": 0, "pushed": 0, "failed": 0, "skipped": 0, "errors": []}

    @pytest.mark.parametrize("text", [NOT_FOUND, NOT_ACTIVE])
    async def test_the_services_refusals_are_answered_with_fixed_texts(
        self, api, sync_routes, merchant, monkeypatch, text
    ):
        shop = await merchant.store()
        refusing = service_raising(ValueError(text))
        monkeypatch.setattr(sync_routes, "PricePushService", refusing)

        response = await push_all(api, shop.id)

        assert (response.status_code, response.json()) == (404, {"detail": text})

    async def test_no_other_text_of_a_value_error_is_sent(self, api, sync_routes, merchant, monkeypatch):
        """It was the 404's detail. Not an integration's refusal: the application's handler answers (a 500, a fixed text)."""
        shop = await merchant.store()
        monkeypatch.setattr(sync_routes, "PricePushService", service_raising(ValueError(EXCEPTION_TEXT)))

        response = await push_all(api, shop.id)

        assert response.status_code == 500
        assert "REMOTE-qx9k" not in response.text


def service_raising(exc: Exception):
    """A PricePushService whose push_all_pending_prices raises `exc`."""

    class Refusing:
        def __init__(self, db):
            self.db = db

        async def push_all_pending_prices(self, **_kwargs):
            raise exc

    return Refusing
