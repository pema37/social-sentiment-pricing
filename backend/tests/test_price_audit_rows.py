"""
PriceHistory rows for changes of a product's price that do not come from a recommendation
(fixed 2026-12-11: BUG-338, BUG-327 and PATCH /products/{id}).

The audit rule wants a record (user_id, product_id, old_price, new_price, reason, timestamp)
of every pricing mutation. Only an applied recommendation wrote one (ApprovalService, reason
recommendation_applied). Now every other writer of Product.current_price adds its PriceHistory
row through services.pricing.price_audit.record_price_change, in the transaction that changes
the price, before its commit, and only when the price changed (to the cent the column keeps):

  ProductService.update (PATCH /products/{id})                manual
  PriceSyncService.sync_product_price (the store's price)     sync     BUG-338
  ProductRepository.update (the store sync's repository)      sync
  ProductImportService.import_products(update_existing=True)  import   BUG-327
  PricePushService.push_price_to_platform                     manual

For each writer: the row and its fields; no row when the price is the one it was; nothing left
when the database refuses the change and it is rolled back, the row having been part of that
change. Also BUG-327's counter: an import row whose SKU only matches a product the same import
created is skipped, not counted as updated.

On a real AsyncSession (in-memory SQLite through aiosqlite) configured like the app's
(expire_on_commit=False); the database refuses any product price of 13.13 (a trigger). No store
is called: the live store price and the store client are stand-ins, and the price_update
broadcast goes nowhere.
"""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import DateTime, delete, event, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_history import ChangeReason, PriceHistory
from models.product import Product
from models.user import User
from schemas.product import ProductUpdate

pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")

pytestmark = pytest.mark.timeout(120)

TABLES = (User, Product, PriceHistory, Integration, ProductIntegrationLink)

# The database refuses this price for any product (the trigger in `engine`).
REFUSED_PRICE = Decimal("13.13")


# ---------------------------------------------------------------------------
# SQLite stand-ins for what the models get from Postgres
# (as in tests/test_product_sync_real_session.py)
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    # A column declared UUID has NUMERIC affinity in SQLite: text keeps the hex characters.
    return "CHAR(32)"


class _TimestampTZ(SQLITE_DATETIME):
    """DateTime(timezone=True) the way Postgres timestamptz behaves: store UTC, return aware UTC."""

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


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def unload_modules_imported_by_tests():
    """Once this file has run, unload the core/services modules its tests imported.

    They were imported under conftest's mocked core.config; left in sys.modules, those copies
    would reach the next test file. models.* stay loaded: importing a SQLModel table module
    twice redefines its table.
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


@pytest.fixture(autouse=True)
def no_broadcast():
    """The price_update event some writers send after their commit goes nowhere (no Redis)."""
    with patch.object(importlib.import_module("core.websocket"), "broadcast_price_update", AsyncMock()) as sent:
        yield sent


@pytest.fixture
def fresh(monkeypatch):
    """
    fresh(name): the module imported anew, the cached copy put back afterwards. Other test files
    import these services under stand-ins (tests/test_product_service.py, test_import_service.py,
    test_product_repo.py, test_price_push_service.py); a copy bound to those must not run here.
    """

    def load(name: str):
        parent_name, _, attribute = name.rpartition(".")
        parent = importlib.import_module(parent_name)
        monkeypatch.delitem(sys.modules, name, raising=False)
        monkeypatch.setattr(parent, attribute, getattr(parent, attribute, None), raising=False)
        return importlib.import_module(name)

    return load


@pytest.fixture
def audit():
    """The helper every writer calls (imported per test: before the fix it did not exist)."""
    return importlib.import_module("services.pricing.price_audit")


@pytest_asyncio.fixture
async def engine():
    """
    A fresh in-memory database. SAVEPOINT through the sqlite3 driver needs SQLAlchemy's recipe
    (the driver leaves transactions alone, SQLAlchemy emits BEGIN). The trigger refuses a
    product price of 13.13, the way Postgres refuses a row it cannot store.
    """
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}

    @event.listens_for(engine.sync_engine, "connect")
    def _driver_leaves_transactions_alone(dbapi_connection, connection_record):
        dbapi_connection.isolation_level = None

    @event.listens_for(engine.sync_engine, "begin")
    def _begin(connection):
        connection.exec_driver_sql("BEGIN")

    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=[model.__table__ for model in TABLES])
        await connection.exec_driver_sql(
            "CREATE TRIGGER refuse_a_price BEFORE UPDATE OF current_price ON products "
            "WHEN NEW.current_price = 13.13 BEGIN SELECT RAISE(ABORT, 'refused by the test'); END"
        )
    yield engine
    await engine.dispose()


@pytest.fixture
def sessions(engine):
    """Sessions configured like the app's (expire_on_commit=False)."""
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@dataclass(frozen=True)
class Shop:
    user_id: UUID
    product_id: UUID  # SKU-1 at 40.00, linked to the store
    other_id: UUID  # SKU-2 at 20.00
    integration_id: UUID  # an active Shopify store


@pytest_asyncio.fixture
async def shop(sessions) -> Shop:
    """A merchant with two products and an active Shopify store; SKU-1 is linked to the store."""
    now = datetime.now(UTC)
    user = User(id=uuid4(), email="merchant@example.com", username="merchant", hashed_password="x", is_active=True)
    product = Product(
        id=uuid4(),
        user_id=user.id,
        name="Serum",
        sku="SKU-1",
        base_price=Decimal("40.00"),
        current_price=Decimal("40.00"),
        created_at=now,
        updated_at=now,
    )
    other = Product(
        id=uuid4(),
        user_id=user.id,
        name="Toner",
        sku="SKU-2",
        base_price=Decimal("20.00"),
        current_price=Decimal("20.00"),
        created_at=now,
        updated_at=now,
    )
    integration = Integration(
        id=uuid4(),
        user_id=user.id,
        platform=EcommercePlatform.SHOPIFY,
        store_url="test-store.myshopify.com",
        status=IntegrationStatus.ACTIVE,
        access_token_encrypted=b"fake-encrypted-token",
        created_at=now,
        updated_at=now,
    )
    link = ProductIntegrationLink(
        id=uuid4(),
        product_id=product.id,
        integration_id=integration.id,
        external_product_id="gid://shopify/Product/1",
        external_variant_id="gid://shopify/ProductVariant/1",
        external_price=40.0,
        sync_enabled=True,
        created_at=now,
        updated_at=now,
    )
    async with sessions() as db:
        for row in (user, product, other, integration, link):
            db.add(row)
            await db.flush()
        await db.commit()
    return Shop(user_id=user.id, product_id=product.id, other_id=other.id, integration_id=integration.id)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def history(sessions) -> list[PriceHistory]:
    """Every PriceHistory row the database holds (read in a session of its own)."""
    async with sessions() as db:
        return list((await db.execute(select(PriceHistory).order_by(PriceHistory.created_at))).scalars().all())


async def price_of(sessions, product_id: UUID) -> Decimal:
    async with sessions() as db:
        return (await db.get(Product, product_id)).current_price


def flushed_history_rows(db: AsyncSession) -> list[PriceHistory]:
    """The PriceHistory rows each flush of `db` sends to the database, in order (a flush that then fails included)."""
    rows: list[PriceHistory] = []

    @event.listens_for(db.sync_session, "before_flush")
    def _collect(session, flush_context, instances):
        rows.extend(obj for obj in session.new if isinstance(obj, PriceHistory))

    return rows


def assert_row(row: PriceHistory, *, user_id, product_id, old, new, change, reason, since):
    assert row.user_id == user_id
    assert row.product_id == product_id
    assert (row.old_price, row.new_price, row.change_percent) == (Decimal(old), Decimal(new), Decimal(change))
    assert row.change_reason == reason
    assert row.recommendation_id is None
    assert since <= row.created_at <= datetime.now(UTC)


# =====================================================================
# The helper: services.pricing.price_audit
# =====================================================================


class TestHelper:
    @pytest.mark.parametrize(
        ("old", "new", "expected"),
        [
            ("40.00", "35.50", "-11.25"),
            ("19.99", "17.99", "-10.01"),
            ("10.00", "25.00", "150.00"),
            ("1.00", "50.00", "999.99"),  # +4900 %: the most NUMERIC(5,2) holds
            ("0.00", "25.00", "0.00"),  # no percentage from a price of zero
            (None, "25.00", "0.00"),  # nor from no price
        ],
    )
    def test_change_percent_fits_the_column(self, audit, old, new, expected):
        assert audit.history_change_percent(None if old is None else Decimal(old), Decimal(new)) == Decimal(expected)

    def test_a_changed_price_adds_one_row_to_the_session(self, audit):
        session = MagicMock()
        product_id, user_id = uuid4(), uuid4()
        since = datetime.now(UTC)

        row = audit.record_price_change(
            session,
            product_id=product_id,
            user_id=user_id,
            old_price=Decimal("40.00"),
            new_price=35.5,  # a float, as PricePushService has it
            reason=ChangeReason.MANUAL,
        )

        session.add.assert_called_once_with(row)
        assert isinstance(row, PriceHistory)
        assert_row(
            row,
            user_id=user_id,
            product_id=product_id,
            old="40.00",
            new="35.50",
            change="-11.25",
            reason="manual",
            since=since,
        )

    @pytest.mark.parametrize(
        ("old", "new"),
        [
            (Decimal("40.00"), Decimal("40.00")),
            (Decimal("40.00"), Decimal("40.000")),
            (Decimal("17.99"), 17.99),  # a float
            (Decimal("20.00"), Decimal("19.999")),  # NUMERIC(10,2) stores 20.00: the price stays
            (Decimal("40.00"), None),  # no new price
        ],
    )
    def test_no_row_when_the_price_did_not_change(self, audit, old, new):
        session = MagicMock()

        row = audit.record_price_change(
            session, product_id=uuid4(), user_id=uuid4(), old_price=old, new_price=new, reason=ChangeReason.SYNC
        )

        assert row is None
        session.add.assert_not_called()

    def test_a_product_without_a_price_had_zero(self, audit):
        row = audit.record_price_change(
            MagicMock(),
            product_id=uuid4(),
            user_id=uuid4(),
            old_price=None,
            new_price=Decimal("25"),
            reason=ChangeReason.SYNC,
        )

        assert (row.old_price, row.new_price, row.change_percent) == (
            Decimal("0.00"),
            Decimal("25.00"),
            Decimal("0.00"),
        )

    def test_an_applied_recommendation_is_not_recorded_here(self, audit):
        """ApprovalService writes that row, with its recommendation_id."""
        session = MagicMock()

        with pytest.raises(ValueError):
            audit.record_price_change(
                session,
                product_id=uuid4(),
                user_id=uuid4(),
                old_price=Decimal("40.00"),
                new_price=Decimal("39.20"),
                reason=ChangeReason.RECOMMENDATION_APPLIED,
            )
        session.add.assert_not_called()

    def test_an_import_has_a_reason_of_its_own(self):
        assert ChangeReason("import").value == "import"


# =====================================================================
# ProductService.update (PATCH /products/{id}): manual
# =====================================================================


class TestProductServiceUpdate:
    """
    The price changes on SKU-2, which has no store link: since audit-v-1 (2026-12-11) update()
    refuses to change the price of SKU-1, whose price comes from the store (last test).
    """

    async def test_a_new_price_writes_one_manual_row(self, sessions, shop, fresh):
        module = fresh("services.products.product_service")
        since = datetime.now(UTC)

        async with sessions() as db:
            await module.ProductService(db).update(
                shop.other_id, shop.user_id, ProductUpdate(current_price=Decimal("18.00"))
            )

        (row,) = await history(sessions)
        assert_row(
            row,
            user_id=shop.user_id,
            product_id=shop.other_id,
            old="20.00",
            new="18.00",
            change="-10.00",
            reason="manual",
            since=since,
        )
        assert await price_of(sessions, shop.other_id) == Decimal("18.00")

    @pytest.mark.parametrize("change", [{"current_price": Decimal("40.00")}, {"name": "Serum 50 ml"}])
    async def test_no_row_when_the_price_stays(self, sessions, shop, fresh, change):
        module = fresh("services.products.product_service")

        async with sessions() as db:
            await module.ProductService(db).update(shop.product_id, shop.user_id, ProductUpdate(**change))

        assert await history(sessions) == []

    async def test_a_refused_change_leaves_no_row(self, sessions, shop, fresh):
        module = fresh("services.products.product_service")

        async with sessions() as db:
            flushed = flushed_history_rows(db)
            with pytest.raises(IntegrityError):
                await module.ProductService(db).update(
                    shop.other_id, shop.user_id, ProductUpdate(current_price=REFUSED_PRICE)
                )
            await db.rollback()  # what closing the request's session does

        assert [row.product_id for row in flushed] == [shop.other_id]  # the row was part of the change
        assert await history(sessions) == []
        assert await price_of(sessions, shop.other_id) == Decimal("20.00")

    async def test_a_price_from_the_store_is_refused_and_leaves_no_row(self, sessions, shop, fresh):
        """SKU-1 is linked to the active store with sync enabled: the store owns its price (audit-v-1)."""
        module = fresh("services.products.product_service")

        async with sessions() as db:
            flushed = flushed_history_rows(db)
            with pytest.raises(module.StoreManagedPriceError):
                await module.ProductService(db).update(
                    shop.product_id, shop.user_id, ProductUpdate(current_price=Decimal("35.50"))
                )

        assert flushed == []
        assert await history(sessions) == []
        assert await price_of(sessions, shop.product_id) == Decimal("40.00")


# =====================================================================
# PriceSyncService.sync_product_price (BUG-338): sync
# =====================================================================


class TestPriceSyncService:
    @staticmethod
    def service(fresh, db, live_price):
        module = fresh("services.pricing.price_sync_service")
        service = module.PriceSyncService(db)
        service.get_live_price = AsyncMock(return_value=live_price)  # the store's price, no store called
        return service

    async def test_the_stores_price_writes_one_sync_row(self, sessions, shop, fresh):
        since = datetime.now(UTC)

        async with sessions() as db:
            product = await db.get(Product, shop.product_id)
            assert await self.service(fresh, db, Decimal("42.00")).sync_product_price(product, shop.user_id) is True

        (row,) = await history(sessions)
        assert_row(
            row,
            user_id=shop.user_id,
            product_id=shop.product_id,
            old="40.00",
            new="42.00",
            change="5.00",
            reason="sync",
            since=since,
        )
        assert await price_of(sessions, shop.product_id) == Decimal("42.00")

    @pytest.mark.parametrize("live_price", [Decimal("40.00"), None])
    async def test_no_row_when_the_store_has_the_same_price_or_none(self, sessions, shop, fresh, live_price):
        async with sessions() as db:
            product = await db.get(Product, shop.product_id)
            assert await self.service(fresh, db, live_price).sync_product_price(product, shop.user_id) is False

        assert await history(sessions) == []

    @pytest.mark.parametrize("changed_to", [Decimal("42.00"), Decimal("44.00")])
    async def test_a_price_changed_here_while_the_store_answered_is_kept(self, sessions, shop, fresh, changed_to):
        """By an apply, or by the merchant (BUG-1065): the store has the price of an apply at once."""
        async with sessions() as db:
            service = self.service(fresh, db, None)

            async def the_store_answers(product, user_id):
                await db.commit()  # as get_live_price does before it asks
                async with sessions() as other:
                    (await other.get(Product, shop.product_id)).current_price = changed_to
                    await other.commit()
                return Decimal("42.00")

            service.get_live_price = the_store_answers
            product = await db.get(Product, shop.product_id)
            assert await service.sync_product_price(product, shop.user_id) is False
            assert product.current_price == changed_to  # what the generation goes on with

        assert await history(sessions) == []
        assert await price_of(sessions, shop.product_id) == changed_to

    async def test_a_product_deleted_while_the_store_answered_is_left_alone(self, sessions, shop, fresh):
        async with sessions() as db:
            service = self.service(fresh, db, None)

            async def the_store_answers(product, user_id):
                await db.commit()
                async with sessions() as other:
                    await other.execute(delete(ProductIntegrationLink))
                    await other.execute(delete(Product).where(Product.id == shop.product_id))
                    await other.commit()
                return Decimal("42.00")

            service.get_live_price = the_store_answers
            product = await db.get(Product, shop.product_id)
            assert await service.sync_product_price(product, shop.user_id) is False

        assert await history(sessions) == []

    async def test_a_refused_change_leaves_no_row(self, sessions, shop, fresh):
        async with sessions() as db:
            flushed = flushed_history_rows(db)
            product = await db.get(Product, shop.product_id)
            with pytest.raises(IntegrityError):
                await self.service(fresh, db, REFUSED_PRICE).sync_product_price(product, shop.user_id)
            await db.rollback()

        assert [row.product_id for row in flushed] == [shop.product_id]
        assert await history(sessions) == []
        assert await price_of(sessions, shop.product_id) == Decimal("40.00")


# =====================================================================
# ProductRepository.update (the store sync's repository): sync
# =====================================================================


class TestProductRepositoryUpdate:
    async def test_a_price_writes_one_sync_row_with_the_callers_commit(self, sessions, shop, fresh):
        module = fresh("services.integration.repositories.product_repo")
        since = datetime.now(UTC)

        async with sessions() as db:
            product = await db.get(Product, shop.product_id)
            await module.ProductRepository(db).update(product, current_price=45.0)  # a float, as the sync has prices
            await db.commit()  # the caller's (one per page)

        (row,) = await history(sessions)
        assert_row(
            row,
            user_id=shop.user_id,
            product_id=shop.product_id,
            old="40.00",
            new="45.00",
            change="12.50",
            reason="sync",
            since=since,
        )

    @pytest.mark.parametrize("change", [{"current_price": 40.0}, {"name": "Serum 50 ml", "base_price": 42.0}])
    async def test_no_row_when_the_price_stays(self, sessions, shop, fresh, change):
        module = fresh("services.integration.repositories.product_repo")

        async with sessions() as db:
            product = await db.get(Product, shop.product_id)
            await module.ProductRepository(db).update(product, **change)
            await db.commit()

        assert await history(sessions) == []

    async def test_a_refused_product_leaves_no_row_and_the_next_one_keeps_its_own(self, sessions, shop, fresh):
        """Each product in a SAVEPOINT of its own, as ProductSyncHandler.upsert_products runs them."""
        module = fresh("services.integration.repositories.product_repo")
        since = datetime.now(UTC)

        async with sessions() as db:
            repo = module.ProductRepository(db)
            flushed = flushed_history_rows(db)
            product = await db.get(Product, shop.product_id)
            other = await db.get(Product, shop.other_id)
            with pytest.raises(IntegrityError):
                async with db.begin_nested():
                    await repo.update(product, current_price=float(REFUSED_PRICE))
            async with db.begin_nested():
                await repo.update(other, current_price=21.0)
            await db.commit()

        assert [row.product_id for row in flushed] == [shop.product_id, shop.other_id]
        (row,) = await history(sessions)
        assert_row(
            row,
            user_id=shop.user_id,
            product_id=shop.other_id,
            old="20.00",
            new="21.00",
            change="5.00",
            reason="sync",
            since=since,
        )
        assert await price_of(sessions, shop.product_id) == Decimal("40.00")


# =====================================================================
# ProductImportService, update_existing (BUG-327): import
# =====================================================================


class TestImportUpdate:
    @staticmethod
    async def run_import(fresh, db, user_id, *rows):
        module = fresh("services.products.import_service")
        return await module.ProductImportService(db).import_products(
            user_id=user_id,
            products=[module.ImportProductRow(**row) for row in rows],
            update_existing=True,
        )

    async def test_an_imported_price_writes_one_import_row(self, sessions, shop, fresh):
        since = datetime.now(UTC)

        async with sessions() as db:
            result = await self.run_import(
                fresh, db, shop.user_id, {"name": "Serum", "sku": "SKU-1", "base_price": Decimal("44.00")}
            )

        assert (result.updated, result.created, result.skipped, result.failed) == (1, 0, 0, 0)
        (row,) = await history(sessions)
        assert_row(
            row,
            user_id=shop.user_id,
            product_id=shop.product_id,
            old="40.00",
            new="44.00",
            change="10.00",
            reason="import",
            since=since,
        )
        assert await price_of(sessions, shop.product_id) == Decimal("44.00")

    async def test_no_row_when_the_import_keeps_the_price(self, sessions, shop, fresh):
        async with sessions() as db:
            result = await self.run_import(
                fresh, db, shop.user_id, {"name": "Serum 50 ml", "sku": "SKU-1", "base_price": Decimal("40.00")}
            )

        assert result.updated == 1
        assert await history(sessions) == []

    async def test_a_refused_import_leaves_no_row(self, sessions, shop, fresh):
        async with sessions() as db:
            flushed = flushed_history_rows(db)
            with pytest.raises(IntegrityError):  # the service rolls back and raises
                await self.run_import(
                    fresh, db, shop.user_id, {"name": "Serum", "sku": "SKU-1", "base_price": REFUSED_PRICE}
                )

        assert [row.product_id for row in flushed] == [shop.product_id]
        assert await history(sessions) == []
        assert await price_of(sessions, shop.product_id) == Decimal("40.00")

    async def test_a_row_for_a_product_this_import_created_is_skipped_not_updated(self, sessions, shop, fresh):
        """BUG-327: such a row was counted as updated, with nothing updated."""
        async with sessions() as db:
            result = await self.run_import(
                fresh,
                db,
                shop.user_id,
                {"name": "Mask", "sku": "SKU-NEW", "base_price": Decimal("12.00")},
                {"name": "Mask", "sku": "SKU-NEW", "base_price": Decimal("14.00")},
            )

        assert (result.created, result.updated, result.skipped, result.failed) == (1, 0, 1, 0)
        assert await history(sessions) == []  # a new product's first price is not a change


# =====================================================================
# PricePushService.push_price_to_platform: manual
# =====================================================================


class TestPricePushService:
    @pytest.fixture
    def push(self, fresh):
        """push(db, shop, new_price): PricePushService.push_price_to_platform with the store a stand-in that takes the price."""
        module = fresh("services.integration.price_push_service")
        schemas = importlib.import_module("services.integration.schemas")
        store = MagicMock()
        store.update_price = AsyncMock(
            return_value=schemas.PriceUpdateResponse(
                result=schemas.PriceUpdateResult.SUCCESS, external_product_id="gid://shopify/Product/1"
            )
        )

        async def call(db, shop, new_price):
            return await module.PricePushService(db).push_price_to_platform(
                shop.integration_id, shop.product_id, new_price, user_id=shop.user_id
            )

        with (
            patch.object(module.SyncService, "get_service", MagicMock(return_value=store)),
            patch.object(module, "decrypt_token", MagicMock(return_value="shpua_fake_token")),
        ):
            yield SimpleNamespace(call=call, store=store, schemas=schemas)

    async def test_a_pushed_price_writes_one_manual_row(self, sessions, shop, push):
        since = datetime.now(UTC)

        async with sessions() as db:
            outcome = await push.call(db, shop, 37.5)

        assert outcome["success"] is True
        (row,) = await history(sessions)
        assert_row(
            row,
            user_id=shop.user_id,
            product_id=shop.product_id,
            old="40.00",
            new="37.50",
            change="-6.25",
            reason="manual",
            since=since,
        )
        assert await price_of(sessions, shop.product_id) == Decimal("37.50")

    async def test_pushing_the_products_own_price_writes_no_row(self, sessions, shop, push):
        """What push_all_pending_prices pushes: the product's current price."""
        async with sessions() as db:
            outcome = await push.call(db, shop, 40.0)

        assert outcome["success"] is True
        assert await history(sessions) == []

    async def test_a_price_the_store_refused_writes_no_row(self, sessions, shop, push):
        push.store.update_price.return_value = push.schemas.PriceUpdateResponse(
            result=push.schemas.PriceUpdateResult.FAILED, external_product_id="gid://shopify/Product/1", error="no"
        )

        async with sessions() as db:
            outcome = await push.call(db, shop, 37.5)

        assert outcome["success"] is False
        assert await history(sessions) == []
        assert await price_of(sessions, shop.product_id) == Decimal("40.00")

    async def test_a_refused_commit_leaves_no_row(self, sessions, shop, push):
        async with sessions() as db:
            flushed = flushed_history_rows(db)
            with pytest.raises(IntegrityError):
                await push.call(db, shop, float(REFUSED_PRICE))
            await db.rollback()

        assert [row.product_id for row in flushed] == [shop.product_id]
        assert await history(sessions) == []
        assert await price_of(sessions, shop.product_id) == Decimal("40.00")
