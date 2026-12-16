"""
POST /api/v1/product-sync/sync/bulk (bulk_import_from_store, BUG-489) and DELETE
/api/v1/products/{id}/link/{integration_id} without link_id (BUG-473 follow-up), both in
api/v1/routes/product_sync.py.

The bulk import is the documented way to relink a store's products (the diagnostic panel's
"Fix Now" on BULK_PRODUCTS_UNLINKED). It took the caller's first active store in no defined
order, whatever store the merchant meant, and sent sync_integration_products with .delay():
no IntegrationSyncLog (recover_stuck_syncs had no anchor and the task could not close its
log), no refusal while a sync of that store ran (two full syncs of one store side by side),
no "syncing" for the UI, and not on the "sync" queue. Now:
  * the store: the one integration_id names (the caller's, active or in error), or the
    caller's only active store (400 when there are several, 404 when there is none);
  * the sync starts as POST /integrations/{id}/sync starts one (start_integration_sync):
    one conditional UPDATE claims the store, so of two starts at once only one goes
    through; the sync's log is written and its id goes to the task, on the "sync" queue;
  * a task the queue does not take leaves no store "syncing": the attempt is recorded as a
    failed sync, the answer is a 503 with a fixed text, and the next start goes ahead.

The sync it starts is the merchant's relink of the store's products (follow-up, 2026-12-14):
the task gets adopt_by_sku=True, so the sync links each item of the store to the merchant's
existing product with the same SKU (ProductSyncHandler._refuse_adoption). A routine sync never
does (round 2b, the owner's decision), and the products BULK_PRODUCTS_UNLINKED counts have no
link at all: the sync this route started linked none of them, while it answered "Products
will be linked in the background". start_integration_sync sends adopt_by_sku only when asked,
so the call POST /integrations/{id}/sync makes stays as it is.

Unlinking without link_id deleted whichever of the product's links to the store the database
returned first, which could be the active one next to a not-found one. With several links it
is refused now (409), and nothing is deleted.

Everything real but the queue: the route module loaded from its file, start_integration_sync,
an AsyncSession on SQLite (conftest.py). workers.tasks.sync_tasks is replaced by a recorder
(SyncQueue) that checks each task's arguments against the real task's parameters, read from
workers/tasks/sync_tasks.py (importing it would build the Celery application).
"""

import ast
import asyncio
import importlib
import importlib.util
import inspect
import logging
import sys
import types
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlmodel import select

BACKEND_DIR = Path(__file__).resolve().parents[2]
ROUTE_FILE = BACKEND_DIR / "api" / "v1" / "routes" / "product_sync.py"
SYNC_TASKS_FILE = BACKEND_DIR / "workers" / "tasks" / "sync_tasks.py"
BACKEND_URL = "https://api.actualprice.test"

BULK_IMPORT = "/api/v1/product-sync/sync/bulk"
QUEUED_MESSAGE = "Sync queued. The store's items will be linked to your products with the same SKU in the background."
NO_STORE = "No active integration found. Connect a store first."
SEVERAL_STORES = "Several stores are connected: choose the store to sync (integration_id)."
ALREADY_RUNNING = "Sync already in progress"
NOT_QUEUED = "The sync could not be started. Try again in a few minutes."
SEVERAL_LINKS = "The product has several links to this store: name one with link_id"

# A broker's error text with a secret in it: it must not reach the answer or the log.
BROKER_SECRET = "s3cr3t-broker-password"

# The class itself, kept before any fixture replaces httpx.AsyncClient.
_REAL_ASYNC_CLIENT = httpx.AsyncClient


# ---------------------------------------------------------------------------
# The queue
# ---------------------------------------------------------------------------


def real_task_signature() -> inspect.Signature:
    """
    The parameters of sync_integration_products as workers/tasks/sync_tasks.py declares them,
    without the task itself (bind=True: Celery passes it as `self`). Read from the file.
    """
    tree = ast.parse(SYNC_TASKS_FILE.read_text(encoding="utf-8"))
    [task] = [
        node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "sync_integration_products"
    ]
    arguments = task.args
    positional = arguments.posonlyargs + arguments.args
    first_default = len(positional) - len(arguments.defaults)
    parameters = [
        inspect.Parameter(
            argument.arg,
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            default=None if index >= first_default else inspect.Parameter.empty,
        )
        for index, argument in enumerate(positional)
    ][1:]  # self
    parameters += [
        inspect.Parameter(
            argument.arg,
            inspect.Parameter.KEYWORD_ONLY,
            default=inspect.Parameter.empty if default is None else None,
        )
        for argument, default in zip(arguments.kwonlyargs, arguments.kw_defaults)
    ]
    return inspect.Signature(parameters)


class SyncQueue:
    """
    Stands in for workers.tasks.sync_tasks.sync_integration_products. `attempts` lists every
    task handed to it, as (args, kwargs, options); `sent` the ones the queue took. Arguments
    the real task does not take raise TypeError, as Celery's argument check does. With
    `refuse` set to an exception, apply_async raises it instead of taking the task.
    """

    def __init__(self):
        self.attempts: list[tuple[list, dict, dict]] = []
        self.sent: list[tuple[list, dict, dict]] = []
        self.refuse: BaseException | None = None
        self._signature = real_task_signature()

    def apply_async(self, args=None, kwargs=None, **options):
        task = (list(args or ()), dict(kwargs or {}), options)
        self.attempts.append(task)
        self._signature.bind(*task[0], **task[1])
        if self.refuse is not None:
            raise self.refuse
        self.sent.append(task)

    def delay(self, *args, **kwargs):
        """Task.delay: apply_async with no options (what the route used before)."""
        return self.apply_async(args, kwargs)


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
    Once armed, holds the next request's session after its first statement (the route loads
    the store) until go(): that request then carries on from what it loaded, as a request
    that loses a race does. `loaded` is set when it is held.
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
# The routes
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def product_sync_routes(real_application_modules):
    """api/v1/routes/product_sync.py, loaded from its file (not through the routes package)."""
    spec = importlib.util.spec_from_file_location("integration_security_product_sync_import_routes", ROUTE_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest_asyncio.fixture
async def api(product_sync_routes, session_factory, user_id, hold):
    """A client for the two product-sync routers, mounted where main.py mounts them, logged in as `user_id`."""
    session_module = importlib.import_module("db.session")
    app = FastAPI()
    app.include_router(product_sync_routes.router, prefix="/api/v1")
    app.include_router(product_sync_routes.import_router, prefix="/api/v1")

    async def request_session():
        async with session_factory() as session:
            if hold.armed:
                hold.watch(session)
            yield session

    app.dependency_overrides[session_module.get_session] = request_session
    app.dependency_overrides[product_sync_routes.get_current_user] = lambda: SimpleNamespace(id=user_id)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url=BACKEND_URL) as client:
        yield client


# ---------------------------------------------------------------------------
# The merchant's rows, and reading them back
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def merchant(db, tables, user_id):
    """Adds stores, products and links (owned by `user_id` unless told otherwise)."""
    encrypt = importlib.import_module("core.encryption").encrypt_token

    async def add(row):
        db.add(row)
        await db.commit()
        return row

    async def store(platform="shopify", *, owner=user_id, status="ACTIVE", sync_status="idle"):
        shopify = platform == "shopify"
        return await add(
            tables.Integration(
                user_id=owner,
                platform=tables.EcommercePlatform.SHOPIFY if shopify else tables.EcommercePlatform.WOOCOMMERCE,
                store_url="my-store.myshopify.com" if shopify else "https://shop.example",
                status=getattr(tables.IntegrationStatus, status),
                sync_status=sync_status,
                access_token_encrypted=encrypt("the-store-token"),
            )
        )

    async def running_sync(integration):
        """The log of a sync of `integration` that is running (trigger_sync wrote it)."""
        return await add(
            tables.IntegrationSyncLog(integration_id=integration.id, sync_type="full", started_at=datetime.now(UTC))
        )

    async def product(owner=user_id):
        return await add(tables.Product(user_id=owner, name="Widget", sku=f"W-{uuid4().hex[:8]}"))

    async def link(product, integration, external_product_id, external_variant_id=None, *, enabled=True):
        return await add(
            tables.ProductIntegrationLink(
                product_id=product.id,
                integration_id=integration.id,
                external_product_id=external_product_id,
                external_variant_id=external_variant_id,
                sync_enabled=enabled,
            )
        )

    return SimpleNamespace(store=store, running_sync=running_sync, product=product, link=link)


@pytest.fixture
def stored(session_factory, tables):
    """What the database holds now, read in a fresh session: stored.store(x), stored.logs(x), stored.links(product)."""

    async def store(integration):
        async with session_factory() as session:
            return await session.get(tables.Integration, integration.id)

    async def logs(integration):
        async with session_factory() as session:
            stmt = select(tables.IntegrationSyncLog).where(tables.IntegrationSyncLog.integration_id == integration.id)
            return list((await session.execute(stmt)).scalars().all())

    async def links(product):
        async with session_factory() as session:
            stmt = select(tables.ProductIntegrationLink).where(tables.ProductIntegrationLink.product_id == product.id)
            return list((await session.execute(stmt)).scalars().all())

    return SimpleNamespace(store=store, logs=logs, links=links)


async def assert_untouched(stored, *integrations) -> None:
    """Each store is still idle, with no sync log."""
    for integration in integrations:
        assert (await stored.store(integration)).sync_status == "idle"
        assert await stored.logs(integration) == []


async def assert_nothing_started(stored, sync_queue, *integrations) -> None:
    assert sync_queue.attempts == []
    await assert_untouched(stored, *integrations)


async def import_from(api, integration=None) -> httpx.Response:
    """The bulk import, naming `integration` in the body when one is given (a POST without a body otherwise)."""
    if integration is None:
        return await api.post(BULK_IMPORT)
    return await api.post(BULK_IMPORT, json={"integration_id": str(integration.id)})


# ---------------------------------------------------------------------------
# Which store
# ---------------------------------------------------------------------------


class TestWhichStore:
    @pytest.mark.parametrize("stores", [[], ["ERROR"], ["DISCONNECTED", "PAUSED"]])
    async def test_without_an_active_store_nothing_is_started(self, api, merchant, stored, sync_queue, stores):
        integrations = [await merchant.store(status=status) for status in stores]

        response = await import_from(api)

        assert response.status_code == 404
        assert response.json() == {"detail": NO_STORE}
        await assert_nothing_started(stored, sync_queue, *integrations)

    @pytest.mark.parametrize(
        "body",
        ["none", "none-json-type", "empty", "null"],
        ids=["no-body", "no-body-json-content-type", "empty-object", "integration_id-null"],
    )
    async def test_the_only_active_store_is_synced_when_none_is_named(
        self, api, merchant, stored, sync_queue, user_id, body
    ):
        """
        A body-less POST, as the diagnostic panel sent it, keeps working for a merchant with one
        store; the frontend's client sends it with "Content-Type: application/json" all the same.
        """
        shopify = await merchant.store("shopify")
        disconnected = await merchant.store("woocommerce", status="DISCONNECTED")

        if body == "none":
            response = await api.post(BULK_IMPORT)
        elif body == "none-json-type":
            response = await api.post(BULK_IMPORT, headers={"Content-Type": "application/json"})
        else:
            response = await api.post(BULK_IMPORT, json={} if body == "empty" else {"integration_id": None})

        assert response.status_code == 200, response.text
        assert (response.json()["integration_id"], response.json()["platform"]) == (str(shopify.id), "shopify")
        [(args, _, _)] = sync_queue.sent
        assert args == [str(shopify.id), str(user_id)]
        assert (await stored.store(shopify)).sync_status == "syncing"
        assert (await stored.store(disconnected)).sync_status == "idle"

    async def test_several_active_stores_and_none_named_are_refused(self, api, merchant, stored, sync_queue):
        """It used to sync whichever active store the database returned first."""
        shopify = await merchant.store("shopify")
        woo = await merchant.store("woocommerce")

        response = await import_from(api)

        assert response.status_code == 400
        assert response.json() == {"detail": SEVERAL_STORES}
        await assert_nothing_started(stored, sync_queue, shopify, woo)

    @pytest.mark.parametrize("named", ["shopify", "woocommerce"])
    async def test_the_store_named_is_synced_and_no_other(self, api, merchant, stored, sync_queue, user_id, named):
        stores = {"shopify": await merchant.store("shopify"), "woocommerce": await merchant.store("woocommerce")}
        chosen = stores[named]
        [other] = [store for platform, store in stores.items() if platform != named]

        response = await import_from(api, chosen)

        assert response.status_code == 200, response.text
        assert (response.json()["integration_id"], response.json()["platform"]) == (str(chosen.id), named)
        [(args, _, _)] = sync_queue.sent
        assert args == [str(chosen.id), str(user_id)]
        assert (await stored.store(chosen)).sync_status == "syncing"
        assert len(await stored.logs(chosen)) == 1
        await assert_untouched(stored, other)

    async def test_another_users_store_is_not_found_and_nothing_is_started(self, api, merchant, stored, sync_queue):
        own = await merchant.store("woocommerce")
        someone_elses = await merchant.store("shopify", owner=uuid4())

        response = await import_from(api, someone_elses)

        assert response.status_code == 404
        assert response.json() == {"detail": "Integration not found"}
        await assert_nothing_started(stored, sync_queue, someone_elses, own)

    async def test_an_unknown_store_is_not_found(self, api, merchant, stored, sync_queue):
        own = await merchant.store("shopify")

        response = await api.post(BULK_IMPORT, json={"integration_id": str(uuid4())})

        assert response.status_code == 404
        assert response.json() == {"detail": "Integration not found"}
        await assert_nothing_started(stored, sync_queue, own)

    @pytest.mark.parametrize("status", ["PAUSED", "DISCONNECTED"])
    async def test_an_inactive_store_is_refused(self, api, merchant, stored, sync_queue, status):
        await merchant.store("woocommerce")
        inactive = await merchant.store("shopify", status=status)

        response = await import_from(api, inactive)

        assert response.status_code == 400
        assert response.json() == {"detail": "Integration is not active"}
        await assert_nothing_started(stored, sync_queue, inactive)

    async def test_a_store_in_error_can_be_named(self, api, merchant, stored, sync_queue):
        """As POST /integrations/{id}/sync: the sync itself checks the credentials again."""
        failing = await merchant.store("shopify", status="ERROR")

        response = await import_from(api, failing)

        assert response.status_code == 200, response.text
        assert len(sync_queue.sent) == 1
        assert (await stored.store(failing)).sync_status == "syncing"

    async def test_an_integration_id_that_is_not_a_uuid_is_refused(self, api, merchant, stored, sync_queue):
        own = await merchant.store("shopify")

        response = await api.post(BULK_IMPORT, json={"integration_id": "my-store"})

        assert response.status_code == 422
        await assert_nothing_started(stored, sync_queue, own)


# ---------------------------------------------------------------------------
# Starting the sync
# ---------------------------------------------------------------------------


class TestStartingTheSync:
    async def test_the_sync_is_started_as_a_relink_of_the_stores_products(
        self, api, merchant, stored, sync_queue, user_id
    ):
        """
        As POST /integrations/{id}/sync starts one: the log trigger_sync writes, its id to the
        task (the task closes that log, and recover_stuck_syncs has its anchor), "syncing" for
        the UI, the "sync" queue. And adopt_by_sku: without it the sync links none of the
        products BULK_PRODUCTS_UNLINKED counts, as a routine sync does not link an existing
        product by SKU.
        """
        shopify = await merchant.store("shopify")

        response = await import_from(api, shopify)

        assert response.status_code == 200, response.text
        [log] = await stored.logs(shopify)
        assert (log.sync_type, log.completed_at, log.success) == ("full", None, False)
        assert log.started_at is not None
        assert response.json() == {
            "queued": True,
            "integration_id": str(shopify.id),
            "platform": "shopify",
            "sync_log_id": str(log.id),
            "message": QUEUED_MESSAGE,
        }
        assert (await stored.store(shopify)).sync_status == "syncing"
        # SyncQueue checks the arguments against the real task's parameters.
        assert sync_queue.sent == [
            ([str(shopify.id), str(user_id)], {"sync_log_id": str(log.id), "adopt_by_sku": True}, {"queue": "sync"})
        ]

    @pytest.mark.parametrize("named", [True, False], ids=["named", "only-store"])
    async def test_a_store_already_syncing_is_refused_and_nothing_is_started(
        self, api, merchant, stored, sync_queue, named
    ):
        """Two full syncs of one store used to run side by side."""
        shopify = await merchant.store("shopify", sync_status="syncing")
        running = await merchant.running_sync(shopify)

        response = await import_from(api, shopify if named else None)

        assert response.status_code == 400
        assert response.json() == {"detail": ALREADY_RUNNING}
        assert sync_queue.attempts == []
        assert [log.id for log in await stored.logs(shopify)] == [running.id]
        assert (await stored.store(shopify)).sync_status == "syncing"

    @pytest.mark.parametrize("last_sync", ["idle", "error"])
    async def test_a_store_whose_last_sync_ended_can_be_synced(self, api, merchant, stored, sync_queue, last_sync):
        shopify = await merchant.store("shopify", sync_status=last_sync)

        response = await import_from(api, shopify)

        assert response.status_code == 200, response.text
        assert len(sync_queue.sent) == 1
        assert (await stored.store(shopify)).sync_status == "syncing"

    async def test_two_starts_at_once_start_one_sync(self, api, merchant, stored, sync_queue, hold):
        """
        The later request loaded the store while it was idle, and goes on only once the other
        one has started its sync. A check of the row it loaded would let it start a second one.
        """
        shopify = await merchant.store("shopify")

        hold.armed = True
        later = asyncio.create_task(import_from(api, shopify))
        await asyncio.wait_for(hold.loaded.wait(), timeout=30)
        first = await import_from(api, shopify)
        hold.go()
        second = await asyncio.wait_for(later, timeout=30)

        assert first.status_code == 200, first.text
        assert second.status_code == 400, second.text
        assert second.json() == {"detail": ALREADY_RUNNING}
        [log] = await stored.logs(shopify)
        assert first.json()["sync_log_id"] == str(log.id)
        assert [kwargs["sync_log_id"] for _, kwargs, _ in sync_queue.sent] == [str(log.id)]
        assert len(sync_queue.attempts) == 1
        assert (await stored.store(shopify)).sync_status == "syncing"

    async def test_a_task_the_queue_does_not_take_is_recorded_as_a_failed_sync(
        self, api, merchant, stored, sync_queue, user_id, caplog
    ):
        """
        The store is not left "syncing" for recover_stuck_syncs (15 minutes): the attempt is a
        failed sync, the answer a fixed text, and the next start goes ahead at once.
        """
        kombu_exceptions = pytest.importorskip("kombu.exceptions")
        shopify = await merchant.store("shopify")
        sync_queue.refuse = kombu_exceptions.OperationalError(
            f"Error connecting to redis://:{BROKER_SECRET}@broker.internal:6379/0"
        )

        with caplog.at_level(logging.INFO):
            response = await import_from(api, shopify)

        assert response.status_code == 503
        assert response.json() == {"detail": NOT_QUEUED}
        assert BROKER_SECRET not in response.text
        assert BROKER_SECRET not in caplog.text
        assert "could not be queued (OperationalError)" in caplog.text
        [(args, kwargs, options)] = sync_queue.attempts
        assert sync_queue.sent == []
        [log] = await stored.logs(shopify)
        assert (args, kwargs, options) == (
            [str(shopify.id), str(user_id)],
            {"sync_log_id": str(log.id), "adopt_by_sku": True},
            {"queue": "sync"},
        )
        assert (log.success, log.error_details) == (False, NOT_QUEUED)
        assert log.completed_at is not None
        store = await stored.store(shopify)
        assert (store.sync_status, store.error_message) == ("error", NOT_QUEUED)

        # The broker is back: nothing blocks the next start.
        sync_queue.refuse = None
        again = await import_from(api, shopify)

        assert again.status_code == 200, again.text
        assert len(sync_queue.sent) == 1
        assert len(await stored.logs(shopify)) == 2
        assert (await stored.store(shopify)).sync_status == "syncing"

    async def test_when_the_failure_cannot_be_recorded_the_answer_is_still_503(
        self, api, merchant, stored, sync_queue, monkeypatch, caplog
    ):
        """Then the open log stays as recover_stuck_syncs' anchor, which releases the store later."""
        sync_service = importlib.import_module("services.integration.sync_service")
        shopify = await merchant.store("shopify")
        sync_queue.refuse = ConnectionError("broker down")

        async def database_gone(*_args, **_kwargs):
            raise RuntimeError(f"the database went away ({BROKER_SECRET})")

        monkeypatch.setattr(sync_service, "_record_unqueued_sync", database_gone)

        with caplog.at_level(logging.INFO):
            response = await import_from(api, shopify)

        assert response.status_code == 503
        assert response.json() == {"detail": NOT_QUEUED}
        assert BROKER_SECRET not in caplog.text
        assert "could not be recorded (RuntimeError)" in caplog.text
        [log] = await stored.logs(shopify)
        assert log.completed_at is None  # recover_stuck_syncs' anchor
        assert (await stored.store(shopify)).sync_status == "syncing"


# ---------------------------------------------------------------------------
# start_integration_sync for the other starts: adopt_by_sku only when asked
# ---------------------------------------------------------------------------


async def start_with_the_helper(session_factory, tables, integration, user_id, **options) -> str:
    """start_integration_sync in a session of its own, as a route calls it."""
    sync_service = importlib.import_module("services.integration.sync_service")
    async with session_factory() as session:
        loaded = await session.get(tables.Integration, integration.id)
        return await sync_service.start_integration_sync(session, loaded, user_id, **options)


class TestWhatTheHelperSends:
    @pytest.mark.parametrize("options", [{}, {"adopt_by_sku": False}], ids=["not-asked", "asked-not-to"])
    async def test_a_routine_start_sends_the_task_as_post_integrations_sync_does(
        self, session_factory, tables, merchant, stored, sync_queue, user_id, options
    ):
        """No adopt_by_sku key at all: trigger_sync's call, for when it uses the helper (a routine sync)."""
        shopify = await merchant.store("shopify")

        sync_log_id = await start_with_the_helper(session_factory, tables, shopify, user_id, **options)

        [log] = await stored.logs(shopify)
        assert sync_log_id == str(log.id)
        assert sync_queue.sent == [([str(shopify.id), str(user_id)], {"sync_log_id": sync_log_id}, {"queue": "sync"})]

    async def test_a_relink_sends_adopt_by_sku(self, session_factory, tables, merchant, sync_queue, user_id):
        shopify = await merchant.store("shopify")

        sync_log_id = await start_with_the_helper(session_factory, tables, shopify, user_id, adopt_by_sku=True)

        assert sync_queue.sent == [
            ([str(shopify.id), str(user_id)], {"sync_log_id": sync_log_id, "adopt_by_sku": True}, {"queue": "sync"})
        ]

    async def test_adopt_by_sku_is_named_never_positional(self, session_factory, tables, merchant, stored, sync_queue):
        """A caller cannot turn adoption on by passing one argument too many."""
        sync_service = importlib.import_module("services.integration.sync_service")
        shopify = await merchant.store("shopify")

        async with session_factory() as session:
            loaded = await session.get(tables.Integration, shopify.id)
            with pytest.raises(TypeError):
                await sync_service.start_integration_sync(session, loaded, uuid4(), True)

        await assert_nothing_started(stored, sync_queue, shopify)


# ---------------------------------------------------------------------------
# DELETE /products/{id}/link/{integration_id} without link_id
# ---------------------------------------------------------------------------


async def unlink(api, product, integration, link=None) -> httpx.Response:
    params = {"link_id": str(link.id)} if link is not None else None
    return await api.delete(f"/api/v1/products/{product.id}/link/{integration.id}", params=params)


class TestUnlinkWithoutLinkId:
    @pytest.mark.parametrize(
        "enabled",
        [(True, False), (False, True), (True, True), (False, False)],
        ids=["active-then-not-found", "not-found-then-active", "two-active", "two-not-found"],
    )
    async def test_a_product_with_several_links_to_the_store_is_refused_and_nothing_is_deleted(
        self, api, merchant, stored, enabled
    ):
        """It deleted whichever link the database returned first: the active one, some of the time."""
        shopify = await merchant.store("shopify")
        product = await merchant.product()
        first = await merchant.link(product, shopify, "42", "7", enabled=enabled[0])
        second = await merchant.link(product, shopify, "42", "8", enabled=enabled[1])

        response = await unlink(api, product, shopify)

        assert response.status_code == 409
        assert response.json() == {"detail": SEVERAL_LINKS}
        assert {link.id for link in await stored.links(product)} == {first.id, second.id}

    async def test_the_only_link_to_the_store_is_deleted(self, api, merchant, stored):
        """As before: links to other stores do not count."""
        shopify = await merchant.store("shopify")
        woo = await merchant.store("woocommerce")
        product = await merchant.product()
        shopify_link = await merchant.link(product, shopify, "42", "7")
        woo_link = await merchant.link(product, woo, "5001")

        response = await unlink(api, product, shopify)

        assert response.status_code == 200, response.text
        assert response.json()["link_id"] == str(shopify_link.id)
        assert [link.id for link in await stored.links(product)] == [woo_link.id]

    async def test_the_link_named_is_deleted_among_several(self, api, merchant, stored):
        shopify = await merchant.store("shopify")
        product = await merchant.product()
        active = await merchant.link(product, shopify, "42", "7")
        gone = await merchant.link(product, shopify, "42", "8", enabled=False)

        response = await unlink(api, product, shopify, gone)

        assert response.status_code == 200, response.text
        assert response.json()["link_id"] == str(gone.id)
        assert [link.id for link in await stored.links(product)] == [active.id]

    async def test_a_product_without_a_link_to_the_store_is_not_found(self, api, merchant):
        shopify = await merchant.store("shopify")
        product = await merchant.product()

        response = await unlink(api, product, shopify)

        assert response.status_code == 404
        assert response.json() == {"detail": "Link not found"}
