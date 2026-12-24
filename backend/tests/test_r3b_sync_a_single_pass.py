"""
What the merchant reads when the one-pass sync (workers/tasks/sync_tasks._sync_single_pass:
WooCommerce, Shopify stores of one page) cannot fetch the store's products (sync-a, 2026-12-21).

The handler ended such a sync with SyncError("Failed to fetch products: <the store client's
error>"), which the task stores as the integration's error_message (shown on the store's card)
and on the sync's log. Now:
  * a failed fetch is recorded with one fixed text, whatever the client said;
  * a fetch the store refused for its credentials (HTTP 401) and WooCommerce keys that cannot be
    read are recorded as the reconnect state, as a token that cannot be decrypted is: the
    integration ERROR with CREDENTIALS_INVALID_RECONNECT_REQUIRED, which the integrations page
    turns into its reconnect sentence and button.

The database is SQLite in memory (aiosqlite) on the worker loop; the store client is a stand-in.
Nothing reaches a broker, a store or Postgres.
"""

import asyncio
import importlib
import sys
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

FETCH_FAILED = "Could not fetch products from your store. Try again in a few minutes."
RECONNECT = "CREDENTIALS_INVALID_RECONNECT_REQUIRED"
# A text no merchant may read: what a store client's error could say
REMOTE_TEXT = "REMOTE-qx9k GraphQL error: Access denied for products field"


@pytest.fixture(scope="module", autouse=True)
def unload_modules_imported_by_tests():
    """Once this file has run, unload the core/services modules its tests imported (see test_r2b_sync_task_outcomes)."""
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
    return importlib.import_module("workers.tasks.sync_tasks")


@pytest.fixture
def handlers(sync_tasks, monkeypatch):
    """The store sync's handler module, as the tasks import it; decrypt_token a stand-in.

    sync_tasks stays loaded between test files while the services modules are unloaded after
    each (the fixture above, in every such file), so a sync_tasks loaded by an earlier file can
    hold another copy of CredentialsInvalidError than the handler imported here. The single pass
    catches the class it imports with the handler (sync-b, 2026-12-21), so nothing is set here.
    """
    module = importlib.import_module("services.integration.handlers.product_sync_handler")
    monkeypatch.setattr(module, "decrypt_token", lambda ciphertext: "ck_key:cs_secret")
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


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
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

    def a_store(self, platform):
        """A store being synced: sync_status "syncing", and the open sync log trigger_sync made."""
        user = User(id=uuid4(), email="owner@example.com", username="owner", hashed_password="x", is_active=True)
        integration = Integration(
            id=uuid4(),
            user_id=user.id,
            platform=platform,
            store_url="widgets.myshopify.com" if platform == EcommercePlatform.SHOPIFY else "https://shop.example.com",
            access_token_encrypted=b"ciphertext",
            status=IntegrationStatus.ACTIVE,
            sync_status="syncing",
        )
        log = IntegrationSyncLog(
            integration_id=integration.id, sync_type="full", started_at=datetime.now(UTC) - timedelta(minutes=2)
        )
        product = Product(
            user_id=user.id, name="Mug", sku="MUG-1", base_price=Decimal("10.00"), current_price=Decimal("10.00")
        )
        self.add(user, integration, log, product)
        self.add(
            ProductIntegrationLink(
                product_id=product.id, integration_id=integration.id, external_product_id="7", external_price=10.0
            )
        )
        return SimpleNamespace(integration=str(integration.id), user=str(user.id), log=str(log.id))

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


@pytest.fixture
def database(worker_thread):
    pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}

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

    worker_thread.run_until_complete(create())
    yield Database(engine, worker_thread)
    worker_thread.run_until_complete(engine.dispose())


@pytest.fixture
def store_answers(handlers, schemas, monkeypatch):
    """The client of `platform` answers a failed fetch with `error`."""

    def answer(platform, error):
        result = schemas.ProductSyncResult(success=False, error=error)

        class Store:
            fetch_products = AsyncMock(return_value=result)

        monkeypatch.setitem(handlers.ProductSyncHandler._services, platform, Store())
        return Store

    return answer


def single_pass(sync_tasks, database, store):
    """_sync_single_pass, as _orchestrate_sync_inner runs it: in a session that loaded the integration."""

    async def run():
        async with database.sessions() as db:
            integration = await db.get(Integration, UUID(store.integration))
            return await sync_tasks._sync_single_pass(
                db, integration, store.integration, store.user, sync_log_id=store.log
            )

    return database.run(run())


class TestAFailedFetch:
    @pytest.mark.parametrize("platform", [EcommercePlatform.WOOCOMMERCE, EcommercePlatform.SHOPIFY])
    def test_it_is_recorded_with_a_fixed_text(self, sync_tasks, handlers, database, store_answers, platform):
        store = database.a_store(platform)
        store_answers(platform, REMOTE_TEXT)

        result = single_pass(sync_tasks, database, store)

        assert result == {
            "success": False,
            "mode": "single_pass",
            "integration_id": store.integration,
            "error": FETCH_FAILED,
        }
        integration = database.get(Integration, store.integration)
        assert (integration.status, integration.sync_status, integration.error_message) == (
            IntegrationStatus.ACTIVE,
            "error",
            FETCH_FAILED,
        )
        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.error_details) == (False, FETCH_FAILED)
        assert [link.sync_enabled for link in database.links(store.integration)] == [True]


class TestCredentialsTheStoreRefuses:
    @pytest.mark.parametrize("platform", [EcommercePlatform.WOOCOMMERCE, EcommercePlatform.SHOPIFY])
    def test_a_401_asks_for_a_reconnect(self, sync_tasks, handlers, database, store_answers, platform):
        """It was "Failed to fetch products: Unauthorized" on a store left ACTIVE: no reconnect offered."""
        store = database.a_store(platform)
        store_answers(platform, "Unauthorized")

        result = single_pass(sync_tasks, database, store)

        assert_a_reconnect_is_asked_for(database, store, result)

    def test_woocommerce_keys_that_cannot_be_read_ask_for_a_reconnect(
        self, sync_tasks, handlers, database, store_answers
    ):
        woocommerce = importlib.import_module("services.integration.woocommerce_service")
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        store_answers(EcommercePlatform.WOOCOMMERCE, woocommerce.ERROR_CREDENTIALS_UNREADABLE)

        result = single_pass(sync_tasks, database, store)

        assert_a_reconnect_is_asked_for(database, store, result)


def assert_a_reconnect_is_asked_for(database, store, result):
    assert result == {
        "success": False,
        "error": RECONNECT,
        "integration_id": store.integration,
        "requires_reconnect": True,
        "mode": "single_pass",
    }
    integration = database.get(Integration, store.integration)
    assert (integration.status, integration.error_message, integration.sync_status) == (
        IntegrationStatus.ERROR,
        RECONNECT,
        "idle",
    )
    log = database.get(IntegrationSyncLog, store.log)
    assert (log.success, log.error_details) == (False, RECONNECT)
    assert log.completed_at is not None
    assert [link.sync_enabled for link in database.links(store.integration)] == [True]  # nothing unlinked
