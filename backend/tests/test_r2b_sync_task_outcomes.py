"""
What the product sync's tasks record when a sync ends (round 2b, 2026-12-11).

workers-r2-2: a sync's terminal steps change the integration's sync_status only while the
sync's own IntegrationSyncLog is still the integration's newest. The chord's handlers did; the
single pass (WooCommerce, Shopify stores of one page), the orchestrator's error handler, its
credential path and the orchestrator's failure hooks (SyncBaseTask.on_failure / after_return)
did not: a late or redelivered sync set "idle" or "error" while a newer sync of the store was
running. The sync's own log is closed either way.

OQ5 / BUG-467: ShopifyService.fetch_product_cursors raises ProductCursorEnumerationError
instead of returning the cursors read so far. Any exception from the enumeration ends the sync
as failed: its log closed as failed, sync_status "error" (while the sync is the newest), no chunk
sent and nothing unlinked.

workers-r2-1 / missed-1 and OQ4: a sync adopts the merchant's products by SKU only when started
with adopt_by_sku=True, which the orchestrator passes to the single pass and to every chunk.
Store products the sync skipped are counted, by fixed reasons, in the sync's log.

What the merchant reads of a failure (integration.error_message, and the log's error_details
that GET /integrations/{id}/sync/logs returns) is the sync's own text or a fixed one, never an
exception's text.

The database is SQLite in memory (aiosqlite) on the worker loop; the store clients and
celery.chord are stand-ins. Nothing reaches a broker, a store or Postgres.
"""

import asyncio
import importlib
import sys
import types
import warnings
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import DateTime, event
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.integration import (
    EcommercePlatform,
    Integration,
    IntegrationStatus,
    IntegrationSyncLog,
    ProductIntegrationLink,
)
from models.product import Product
from models.user import User

# A text no merchant may read: what an exception says
SECRET_TEXT = "postgresql://ssp:hunter2@db.internal:5432/ssp failed"


@pytest.fixture(scope="module", autouse=True)
def unload_modules_imported_by_tests():
    """Once this file has run, unload the core/services modules its tests imported.

    sync_tasks imports core.encryption, which here means under conftest's mocked core.config;
    left in sys.modules, that copy would reach the next test file.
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
    # workers.celery_app takes its broker URL from core.config's settings: one Celery can parse.
    mock_core_config.settings.REDIS_URL = "redis://localhost:6379/15"
    tasks = importlib.import_module("workers.tasks.sync_tasks")
    monkeypatch.setattr(tasks, "decrypt_token", lambda ciphertext: "shpat_test")
    return tasks


@pytest.fixture
def handlers(sync_tasks, monkeypatch):
    """The store sync's handler module, as the tasks import it; decrypt_token a stand-in."""
    module = importlib.import_module("services.integration.handlers.product_sync_handler")
    monkeypatch.setattr(module, "decrypt_token", lambda ciphertext: "token")
    return module


@pytest.fixture
def schemas():
    return importlib.import_module("services.integration.schemas")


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


# =====================================================================
# A real AsyncSession: SQLite in memory (aiosqlite), on the worker loop
# =====================================================================


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    """SQLite has no JSONB; its JSON type stores the same documents."""
    return "JSON"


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
    """Users, products, integrations, their links and sync logs, used on the worker loop."""

    def __init__(self, engine, loop):
        self.engine = engine
        self.loop = loop
        self.sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    def run(self, coroutine):
        return self.loop.run_until_complete(coroutine)

    def add(self, *rows):
        async def store():
            async with self.sessions() as db:
                db.add_all(rows)
                await db.commit()

        self.run(store())
        return rows[0] if len(rows) == 1 else rows

    def a_store(self, platform=EcommercePlatform.SHOPIFY, sync_status="syncing", started_minutes_ago=2):
        """A store with `sync_status`, and (while syncing) the open sync log trigger_sync made."""
        user = User(
            id=uuid4(),
            email=f"owner-{uuid4().hex[:8]}@example.com",
            username=f"owner-{uuid4().hex[:8]}",
            hashed_password="x",
            is_active=True,
        )
        integration = Integration(
            id=uuid4(),
            user_id=user.id,
            platform=platform,
            store_url="widgets.myshopify.com" if platform == EcommercePlatform.SHOPIFY else "https://shop.example.com",
            access_token_encrypted=b"ciphertext",
            status=IntegrationStatus.ACTIVE,
            sync_status=sync_status,
        )
        self.add(user, integration)
        log = self.a_sync_log(integration.id, started_minutes_ago) if sync_status == "syncing" else None
        return SimpleNamespace(integration=str(integration.id), user=str(user.id), log=log, user_id=user.id)

    def a_sync_log(self, integration_id, started_minutes_ago=0):
        """An open sync log, as trigger_sync creates one; its id."""
        log = IntegrationSyncLog(
            integration_id=UUID(str(integration_id)),
            sync_type="full",
            started_at=datetime.now(UTC) - timedelta(minutes=started_minutes_ago),
        )
        self.add(log)
        return str(log.id)

    def a_linked_product(self, store, sku, external_product_id, external_variant_id=None, name="Mug"):
        product = Product(
            user_id=store.user_id, name=name, sku=sku, base_price=Decimal("10.00"), current_price=Decimal("10.00")
        )
        self.add(product)
        self.add(
            ProductIntegrationLink(
                product_id=product.id,
                integration_id=UUID(store.integration),
                external_product_id=external_product_id,
                external_variant_id=external_variant_id,
                external_price=10.0,
            )
        )
        return str(product.id)

    def a_product(self, store, sku, name="Added by hand"):
        product = Product(
            user_id=store.user_id, name=name, sku=sku, base_price=Decimal("9.00"), current_price=Decimal("9.00")
        )
        self.add(product)
        return str(product.id)

    def get(self, model, ident):
        async def load():
            async with self.sessions() as db:
                return await db.get(model, UUID(str(ident)))

        return self.run(load())

    def links(self, integration_id):
        async def load():
            async with self.sessions() as db:
                statement = select(ProductIntegrationLink).where(
                    ProductIntegrationLink.integration_id == UUID(str(integration_id))
                )
                return list((await db.execute(statement)).scalars().all())

        return self.run(load())

    def products(self, user_id):
        async def load():
            async with self.sessions() as db:
                statement = select(Product).where(Product.user_id == user_id)
                return {product.sku: product for product in (await db.execute(statement)).scalars().all()}

        return self.run(load())


@pytest.fixture
def database(worker_thread):
    pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}

    # SAVEPOINTs through the sqlite3 driver: SQLAlchemy's documented recipe
    @event.listens_for(engine.sync_engine, "connect")
    def _driver_leaves_transactions_alone(dbapi_connection, connection_record):
        dbapi_connection.isolation_level = None

    @event.listens_for(engine.sync_engine, "begin")
    def _begin(connection):
        connection.exec_driver_sql("BEGIN")

    tables = [
        User.__table__,
        Product.__table__,
        Integration.__table__,
        ProductIntegrationLink.__table__,
        IntegrationSyncLog.__table__,
    ]

    async def create():
        async with engine.begin() as connection:
            await connection.run_sync(SQLModel.metadata.create_all, tables=tables)
            await connection.exec_driver_sql(
                "CREATE TRIGGER refuse_a_product BEFORE INSERT ON products WHEN NEW.name = 'Refused' "
                "BEGIN SELECT RAISE(ABORT, 'refused by the test'); END"
            )

    worker_thread.run_until_complete(create())
    yield Database(engine, worker_thread)
    worker_thread.run_until_complete(engine.dispose())


@pytest.fixture
def tasks_use(sync_tasks, monkeypatch):
    """Point the sync tasks' get_task_session_maker at `database`."""

    def use(database):
        monkeypatch.setattr(sync_tasks, "get_task_session_maker", lambda: database.sessions)

    return use


@pytest.fixture
def woocommerce(handlers, schemas, monkeypatch):
    """The WooCommerce client the handler uses: its fetch_products answers `answer(...)`, one page."""

    def answer(*products, success=True, error=None):
        result = schemas.ProductSyncResult(success=success, products=list(products), has_more=False, error=error)

        class Store:
            fetch_products = AsyncMock(return_value=result)

        monkeypatch.setitem(handlers.ProductSyncHandler._services, EcommercePlatform.WOOCOMMERCE, Store())
        return Store

    return answer


def woocommerce_item(schemas, post_id, sku, title=None, price=10.0):
    return schemas.ExternalProduct(id=post_id, title=title or f"Item {post_id}", price=price, sku=sku, variants=None)


class RecordedChord:
    """Stands in for celery.chord: records the header and the body."""

    sent: list = []

    def __init__(self, header):
        self.header = header

    def __call__(self, body):
        RecordedChord.sent.append((self.header, body))
        return SimpleNamespace(id=str(uuid4()))


@pytest.fixture
def shopify(sync_tasks, monkeypatch):
    """A Shopify store with three pages of products; celery.chord replaced by RecordedChord."""
    shopify = types.ModuleType("services.integration.shopify_service")

    class ShopifyService:
        validate_token_or_raise = AsyncMock(return_value=None)
        fetch_product_cursors = AsyncMock(return_value=[None, "cursor-2", "cursor-3"])
        fetch_products = AsyncMock()

    shopify.ShopifyService = ShopifyService
    monkeypatch.setitem(sys.modules, "services.integration.shopify_service", shopify)
    monkeypatch.setattr(sync_tasks, "chord", RecordedChord)
    RecordedChord.sent = []
    return ShopifyService


def single_pass(sync_tasks, database, store, **kwargs):
    """_sync_single_pass, as _orchestrate_sync_inner runs it: in a session that loaded the integration."""

    async def run():
        async with database.sessions() as db:
            integration = await db.get(Integration, UUID(store.integration))
            return await sync_tasks._sync_single_pass(
                db, integration, store.integration, store.user, sync_log_id=store.log, **kwargs
            )

    return database.run(run())


def orchestrate(sync_tasks, database, store, **kwargs):
    return database.run(
        sync_tasks._orchestrate_sync_inner(
            SimpleNamespace(), store.integration, store.user, database.sessions, sync_log_id=store.log, **kwargs
        )
    )


# =====================================================================
# workers-r2-2: the newest-log check
# =====================================================================


class TestTheSinglePass:
    def test_its_success_is_recorded(self, sync_tasks, database, tasks_use, woocommerce, schemas):
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        woocommerce(woocommerce_item(schemas, "1", "A-1"), woocommerce_item(schemas, "2", "B-1"))

        result = single_pass(sync_tasks, database, store)

        assert (result["success"], result["created"]) == (True, 2)
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.products_synced, integration.error_message) == ("idle", 2, None)
        assert integration.last_sync_at is not None
        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.products_created, log.error_details) == (True, 2, None)
        assert log.completed_at is not None

    def test_its_success_after_a_newer_sync_started_leaves_the_status_to_that_sync(
        self, sync_tasks, database, tasks_use, woocommerce, schemas
    ):
        store = database.a_store(EcommercePlatform.WOOCOMMERCE, started_minutes_ago=20)
        newer_log = database.a_sync_log(store.integration)
        woocommerce(woocommerce_item(schemas, "1", "A-1"))

        result = single_pass(sync_tasks, database, store)

        assert result["success"] is True
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.last_sync_at, integration.products_synced) == ("syncing", None, 0)
        own = database.get(IntegrationSyncLog, store.log)
        assert (own.success, own.products_created) == (True, 1)
        assert database.get(IntegrationSyncLog, newer_log).completed_at is None

    def test_its_failure_is_recorded_and_returned(self, sync_tasks, database, tasks_use, woocommerce):
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        woocommerce(success=False, error="The store could not be reached")

        result = single_pass(sync_tasks, database, store)

        # The sync's own text, a fixed one since 2026-12-21 (sync-a): it ended with the client's error
        text = "Could not fetch products from your store. Try again in a few minutes."
        assert result == {"success": False, "mode": "single_pass", "integration_id": store.integration, "error": text}
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.error_message) == ("error", text)
        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.error_details) == (False, text)
        assert log.completed_at is not None

    def test_its_failure_after_a_newer_sync_started_leaves_the_status_to_that_sync(
        self, sync_tasks, database, tasks_use, woocommerce
    ):
        store = database.a_store(EcommercePlatform.WOOCOMMERCE, started_minutes_ago=20)
        newer_log = database.a_sync_log(store.integration)
        woocommerce(success=False, error="The store could not be reached")

        result = single_pass(sync_tasks, database, store)

        assert result["success"] is False
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.error_message) == ("syncing", None)
        own = database.get(IntegrationSyncLog, store.log)
        assert own.success is False and own.completed_at is not None
        assert database.get(IntegrationSyncLog, newer_log).completed_at is None

    def test_an_unexpected_error_is_recorded_without_its_text(
        self, sync_tasks, handlers, database, tasks_use, woocommerce, monkeypatch
    ):
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        woocommerce()
        monkeypatch.setattr(
            handlers.ProductSyncHandler, "sync_all_products", AsyncMock(side_effect=RuntimeError(SECRET_TEXT))
        )

        result = single_pass(sync_tasks, database, store)

        assert result["error"] == sync_tasks.SYNC_FAILED_MESSAGE
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.error_message) == ("error", sync_tasks.SYNC_FAILED_MESSAGE)
        log = database.get(IntegrationSyncLog, store.log)
        assert "hunter2" not in log.error_details
        assert log.success is False


class TestTheOrchestratorsErrorHandler:
    def test_a_failure_after_a_newer_sync_started_leaves_the_status_to_that_sync(
        self, sync_tasks, database, tasks_use, monkeypatch
    ):
        store = database.a_store(started_minutes_ago=20)
        newer_log = database.a_sync_log(store.integration)
        tasks_use(database)
        monkeypatch.setattr(sync_tasks, "_orchestrate_sync_inner", AsyncMock(side_effect=RuntimeError("boom")))

        with pytest.raises(RuntimeError):
            database.run(sync_tasks._orchestrate_sync(SimpleNamespace(), store.integration, store.user, store.log))

        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.error_message) == ("syncing", None)
        own = database.get(IntegrationSyncLog, store.log)
        assert own.success is False and own.completed_at is not None
        assert database.get(IntegrationSyncLog, newer_log).completed_at is None

    def test_a_failure_is_recorded_without_the_exceptions_text(self, sync_tasks, database, tasks_use, monkeypatch):
        store = database.a_store()
        tasks_use(database)
        monkeypatch.setattr(sync_tasks, "_orchestrate_sync_inner", AsyncMock(side_effect=RuntimeError(SECRET_TEXT)))

        with pytest.raises(RuntimeError):
            database.run(sync_tasks._orchestrate_sync(SimpleNamespace(), store.integration, store.user, store.log))

        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.error_message) == ("error", sync_tasks.SYNC_FAILED_MESSAGE)
        log = database.get(IntegrationSyncLog, store.log)
        assert log.error_details == f"Orchestrator error: {sync_tasks.SYNC_FAILED_MESSAGE}"


class TestTheOrchestratorsOtherEnds:
    def test_invalid_credentials_after_a_newer_sync_started_leave_its_status_alone(
        self, sync_tasks, shopify, database, tasks_use, monkeypatch
    ):
        credentials = sync_tasks.CredentialsInvalidError  # the class the orchestrator catches
        store = database.a_store(started_minutes_ago=20)
        newer_log = database.a_sync_log(store.integration)
        tasks_use(database)
        shopify.validate_token_or_raise = AsyncMock(side_effect=credentials("widgets.myshopify.com"))

        result = orchestrate(sync_tasks, database, store)

        assert result["requires_reconnect"] is True
        integration = database.get(Integration, store.integration)
        assert integration.sync_status == "syncing"  # the newer sync's
        assert (integration.status, integration.error_message) == (
            IntegrationStatus.ERROR,
            credentials.DEFAULT_MESSAGE,
        )
        own = database.get(IntegrationSyncLog, store.log)
        assert own.success is False and own.completed_at is not None
        assert database.get(IntegrationSyncLog, newer_log).completed_at is None

    def test_invalid_credentials_end_the_newest_sync(self, sync_tasks, shopify, database, tasks_use):
        credentials = sync_tasks.CredentialsInvalidError  # the class the orchestrator catches
        store = database.a_store()
        tasks_use(database)
        shopify.validate_token_or_raise = AsyncMock(side_effect=credentials("widgets.myshopify.com"))

        orchestrate(sync_tasks, database, store)

        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.status) == ("idle", IntegrationStatus.ERROR)

    def test_an_integration_gone_after_a_newer_sync_started_leaves_its_status_alone(
        self, sync_tasks, database, tasks_use
    ):
        store = database.a_store(started_minutes_ago=20)
        newer_log = database.a_sync_log(store.integration)
        tasks_use(database)

        result = database.run(
            sync_tasks._orchestrate_sync_inner(
                SimpleNamespace(), store.integration, str(uuid4()), database.sessions, sync_log_id=store.log
            )
        )  # another user's id: not found

        assert result["success"] is False
        assert database.get(Integration, store.integration).sync_status == "syncing"
        assert database.get(IntegrationSyncLog, store.log).completed_at is not None
        assert database.get(IntegrationSyncLog, newer_log).completed_at is None


class TestTheFailureHooks:
    """SyncBaseTask.on_failure / after_return of the orchestrator task."""

    def test_on_failure_leaves_a_newer_syncs_status_alone(self, sync_tasks, database, tasks_use):
        """An overtaken orchestrator failed without recording it (its handler could not): its own log is closed."""
        store = database.a_store(started_minutes_ago=20)
        newer_log = database.a_sync_log(store.integration)
        tasks_use(database)
        task = sync_tasks.sync_integration_products

        task.on_failure(
            RuntimeError("boom"), "task-id", (store.integration, store.user), {"sync_log_id": store.log}, None
        )
        task.after_return("FAILURE", None, "task-id", (store.integration, store.user), {"sync_log_id": store.log}, None)

        assert database.get(Integration, store.integration).sync_status == "syncing"
        own = database.get(IntegrationSyncLog, store.log)
        assert (own.success, own.error_details) == (False, sync_tasks.SYNC_FAILED_MESSAGE)
        assert database.get(IntegrationSyncLog, newer_log).completed_at is None

    def test_a_hook_leaves_a_log_the_sync_closed_itself_as_it_was(self, sync_tasks, database, tasks_use, monkeypatch):
        """The orchestrator's handler recorded the failure, then re-raised: on_failure finds it done."""
        store = database.a_store()
        tasks_use(database)
        monkeypatch.setattr(sync_tasks, "_orchestrate_sync_inner", AsyncMock(side_effect=RuntimeError("boom")))
        with pytest.raises(RuntimeError) as raised:
            database.run(sync_tasks._orchestrate_sync(SimpleNamespace(), store.integration, store.user, store.log))

        sync_tasks.sync_integration_products.on_failure(
            raised.value, "task-id", (store.integration, store.user), {"sync_log_id": store.log}, None
        )

        log = database.get(IntegrationSyncLog, store.log)
        assert log.error_details == f"Orchestrator error: {sync_tasks.SYNC_FAILED_MESSAGE}"

    def test_on_failure_records_the_newest_syncs_failure_without_the_exceptions_text(
        self, sync_tasks, database, tasks_use
    ):
        store = database.a_store()
        tasks_use(database)
        task = sync_tasks.sync_integration_products

        task.on_failure(
            RuntimeError(SECRET_TEXT), "task-id", (store.integration, store.user), {"sync_log_id": store.log}, None
        )

        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.error_message) == ("error", sync_tasks.SYNC_FAILED_MESSAGE)
        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.error_details) == (False, sync_tasks.SYNC_FAILED_MESSAGE)
        assert log.completed_at is not None

    def test_a_hook_leaves_a_text_that_asks_for_a_reconnect(self, sync_tasks, database, tasks_use):
        """A failure says nothing about the store's credentials (2026-12-29)."""
        store = database.a_store()

        async def refused():
            async with database.sessions() as db:
                integration = await db.get(Integration, UUID(store.integration))
                integration.status = IntegrationStatus.ERROR
                integration.error_message = "CREDENTIALS_INVALID_RECONNECT_REQUIRED"
                await db.commit()

        database.run(refused())
        tasks_use(database)

        sync_tasks.sync_integration_products.on_failure(
            RuntimeError("boom"), "task-id", (store.integration, store.user), {"sync_log_id": store.log}, None
        )

        integration = database.get(Integration, store.integration)
        assert (integration.status, integration.sync_status) == (IntegrationStatus.ERROR, "error")
        assert integration.error_message == "CREDENTIALS_INVALID_RECONNECT_REQUIRED"
        assert database.get(IntegrationSyncLog, store.log).error_details == sync_tasks.SYNC_FAILED_MESSAGE


# =====================================================================
# OQ5: the cursor enumeration fails
# =====================================================================


class TestTheCursorEnumerationFails:
    @pytest.fixture
    def enumeration_error(self):
        return importlib.import_module("services.integration.shopify_products").ProductCursorEnumerationError

    def test_a_product_cursor_enumeration_error_fails_the_sync_and_unlinks_nothing(
        self, sync_tasks, shopify, database, tasks_use, enumeration_error, monkeypatch
    ):
        store = database.a_store()
        product_id = database.a_linked_product(store, "MUG-1", "gid-mug", "gid-mug-v1")
        tasks_use(database)
        single = AsyncMock()
        monkeypatch.setattr(sync_tasks, "_sync_single_pass", single)
        shopify.fetch_product_cursors = AsyncMock(
            side_effect=enumeration_error(
                "Shopify product pages could not be listed (page 3): GraphQL error: Throttled",
                reason=enumeration_error.GRAPHQL_ERROR,
                pages_read=2,
            )
        )

        result = orchestrate(sync_tasks, database, store)

        assert result == {
            "success": False,
            "error": sync_tasks.CURSOR_ENUMERATION_FAILED_MESSAGE,
            "integration_id": store.integration,
        }
        assert RecordedChord.sent == []
        single.assert_not_awaited()
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.error_message) == (
            "error",
            sync_tasks.CURSOR_ENUMERATION_FAILED_MESSAGE,
        )
        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.error_details) == (
            False,
            f"{sync_tasks.CURSOR_ENUMERATION_FAILED_MESSAGE} (graphql_error)",
        )
        assert log.completed_at is not None
        [link] = database.links(store.integration)
        assert (str(link.product_id), link.sync_enabled) == (product_id, True)

    def test_a_store_with_too_many_pages_is_told_so(self, sync_tasks, shopify, database, tasks_use, enumeration_error):
        store = database.a_store()
        tasks_use(database)
        shopify.fetch_product_cursors = AsyncMock(
            side_effect=enumeration_error("too many", reason=enumeration_error.TOO_MANY_PAGES, pages_read=10_000)
        )

        result = orchestrate(sync_tasks, database, store)

        assert result["error"] == sync_tasks.TOO_MANY_PAGES_MESSAGE
        assert database.get(Integration, store.integration).error_message == sync_tasks.TOO_MANY_PAGES_MESSAGE

    def test_any_other_exception_from_the_enumeration_fails_the_sync_and_unlinks_nothing(
        self, sync_tasks, shopify, database, tasks_use, monkeypatch
    ):
        store = database.a_store()
        database.a_linked_product(store, "MUG-1", "gid-mug", "gid-mug-v1")
        tasks_use(database)
        single = AsyncMock()
        monkeypatch.setattr(sync_tasks, "_sync_single_pass", single)
        shopify.fetch_product_cursors = AsyncMock(side_effect=RuntimeError(SECRET_TEXT))

        with pytest.raises(RuntimeError):
            database.run(sync_tasks._orchestrate_sync(SimpleNamespace(), store.integration, store.user, store.log))

        assert RecordedChord.sent == []
        single.assert_not_awaited()
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.error_message) == ("error", sync_tasks.SYNC_FAILED_MESSAGE)
        log = database.get(IntegrationSyncLog, store.log)
        assert log.success is False and log.completed_at is not None
        assert "hunter2" not in log.error_details
        assert [link.sync_enabled for link in database.links(store.integration)] == [True]


# =====================================================================
# adopt_by_sku: passed on to the single pass and the chunks
# =====================================================================


class TestAdoptBySkuIsPassedOn:
    def test_the_task_takes_it(self, sync_tasks, worker_thread, monkeypatch):
        seen = []

        async def orchestrate_sync(task_self, integration_id, user_id, sync_log_id, *, adopt_by_sku, confirm_missing):
            seen.append((integration_id, user_id, sync_log_id, adopt_by_sku, confirm_missing))
            return {"success": True}

        monkeypatch.setattr(sync_tasks, "_orchestrate_sync", orchestrate_sync)

        sync_tasks.sync_integration_products("integration-id", "user-id", sync_log_id="log-id", adopt_by_sku=True)
        sync_tasks.sync_integration_products("integration-id", "user-id")
        sync_tasks.sync_integration_products("integration-id", "user-id", sync_log_id="log-id", confirm_missing=12)

        assert seen == [
            ("integration-id", "user-id", "log-id", True, None),
            ("integration-id", "user-id", None, False, None),
            ("integration-id", "user-id", "log-id", False, 12),
        ]

    def test_every_chunk_gets_it(self, sync_tasks, shopify, database, tasks_use):
        store = database.a_store()
        tasks_use(database)

        orchestrate(sync_tasks, database, store, adopt_by_sku=True)

        [(header, _body)] = RecordedChord.sent
        assert [signature.kwargs.get("adopt_by_sku") for signature in header.tasks] == [True, True, True]

    def test_a_routine_syncs_chunks_are_sent_as_before(self, sync_tasks, shopify, database, tasks_use):
        """No adopt_by_sku key: a worker still running the code before it takes these chunks too."""
        store = database.a_store()
        tasks_use(database)

        orchestrate(sync_tasks, database, store)

        [(header, _body)] = RecordedChord.sent
        assert [sorted(signature.kwargs) for signature in header.tasks] == [
            ["cursor", "integration_id", "limit", "user_id"]
        ] * 3

    def test_the_single_pass_gets_it(self, sync_tasks, shopify, database, tasks_use, monkeypatch):
        store = database.a_store()
        tasks_use(database)
        shopify.fetch_product_cursors = AsyncMock(return_value=[None])
        single = AsyncMock(return_value={"success": True})
        monkeypatch.setattr(sync_tasks, "_sync_single_pass", single)

        orchestrate(sync_tasks, database, store, adopt_by_sku=True)

        assert single.await_args.kwargs["adopt_by_sku"] is True

    def test_a_woocommerce_single_pass_adopts_only_when_asked(
        self, sync_tasks, database, tasks_use, woocommerce, schemas
    ):
        routine = database.a_store(EcommercePlatform.WOOCOMMERCE)
        database.a_product(routine, "MUG-1")
        woocommerce(woocommerce_item(schemas, "7", "MUG-1", title="Mug"), woocommerce_item(schemas, "8", "B-1"))

        result = single_pass(sync_tasks, database, routine)

        assert (result["success"], result["created"], result["updated"]) == (True, 1, 0)
        assert result["skipped"] == {"sku_taken": 1}
        assert [link.external_product_id for link in database.links(routine.integration)] == ["8"]
        log = database.get(IntegrationSyncLog, routine.log)
        assert log.success is True
        assert log.error_details.startswith("Skipped 1 store product")

        asked = database.a_store(EcommercePlatform.WOOCOMMERCE)
        mine = database.a_product(asked, "MUG-1")
        woocommerce(woocommerce_item(schemas, "7", "MUG-1", title="Mug"))

        result = single_pass(sync_tasks, database, asked, adopt_by_sku=True)

        assert (result["success"], result["updated"], result["skipped"]) == (True, 1, {})
        [link] = database.links(asked.integration)
        assert (str(link.product_id), link.external_product_id) == (mine, "7")
        assert database.get(IntegrationSyncLog, asked.log).error_details is None

    def test_a_chunk_adopts_only_when_asked_and_reports_what_it_skipped(
        self, sync_tasks, handlers, shopify, database, tasks_use, schemas
    ):
        store = database.a_store()
        mine = database.a_product(store, "MUG-1")
        tasks_use(database)
        variant = schemas.ExternalProductVariant(id="gid-mug-v1", title="Default", price=12.0, sku="MUG-1")
        page = schemas.ProductSyncResult(
            success=True, products=[schemas.ExternalProduct(id="gid-mug", title="Mug", price=12.0, variants=[variant])]
        )
        shopify.fetch_products = AsyncMock(return_value=page)

        def chunk(adopt_by_sku):
            return database.run(
                sync_tasks._sync_chunk(SimpleNamespace(), store.integration, store.user, None, 100, adopt_by_sku)
            )

        routine = chunk(adopt_by_sku=False)
        assert (routine["success"], routine["created"], routine["updated"]) == (True, 0, 0)
        assert routine["skipped"] == {"sku_taken": 1}
        assert database.links(store.integration) == []

        asked = chunk(adopt_by_sku=True)
        assert (asked["success"], asked["updated"], asked["skipped"]) == (True, 1, {})
        [link] = database.links(store.integration)
        assert str(link.product_id) == mine


# =====================================================================
# What the sync skipped, in its log
# =====================================================================


class TestSkippedProductsInTheLog:
    def test_the_chord_body_records_what_the_chunks_skipped(self, sync_tasks, database, tasks_use):
        store = database.a_store()
        tasks_use(database)

        summary = database.run(
            sync_tasks._mark_sync_complete(
                [
                    {"success": True, "created": 90, "updated": 5, "skipped": {"sku_taken": 2, "not_saved": 1}},
                    {"success": True, "created": 4, "updated": 0, "skipped": {"sku_taken": 1}},
                ],
                store.integration,
                store.user,
                2,
                store.log,
            )
        )

        assert summary["success"] is True
        assert summary["total_skipped"] == 4
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.products_synced) == ("idle", 99)
        log = database.get(IntegrationSyncLog, store.log)
        assert log.success is True
        assert log.error_details.startswith("Skipped 4 store products")
        assert ": 3" in log.error_details and ": 1" in log.error_details

    def test_a_product_the_database_refuses_costs_the_single_pass_that_product_only(
        self, sync_tasks, database, tasks_use, woocommerce, schemas
    ):
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        woocommerce(
            woocommerce_item(schemas, "1", "A-1"),
            woocommerce_item(schemas, "2", "R-1", title="Refused"),
            woocommerce_item(schemas, "3", "B-1"),
        )

        result = single_pass(sync_tasks, database, store)

        assert (result["success"], result["created"], result["skipped"]) == (True, 2, {"not_saved": 1})
        assert set(database.products(store.user_id)) == {"A-1", "B-1"}
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.products_synced) == ("idle", 2)
        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.products_created) == (True, 2)
        assert log.error_details.startswith("Skipped 1 store product")
