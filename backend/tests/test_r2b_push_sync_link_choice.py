"""
Which store link PriceSyncService reads a product's price from (fixed 2026-12-11, audit-r2-2,
area push).

_get_active_link took the first row of a query without ORDER BY. For a product with two active
links whose store prices differ (two variants at 20.00 and 25.00, or two stores), Postgres
returns the rows in physical order, and an update of a link row can move it: one hourly sync
copied 25.00 into current_price, a later one 20.00 back. No store price changed, yet each flip
changed the price recommendations are made from and wrote a SYNC PriceHistory row (BUG-338).

The link is chosen deterministically now: the oldest by created_at, then by id. That is the
link whose price the store sync gave the product when it created it (ProductSyncHandler.
_create_or_link: the product takes the price of the first variant, whose link it creates
first; later variants are linked to that product). Repeated syncs read the same variant and
write nothing while the store prices stay as they are.

On a real AsyncSession (in-memory SQLite through aiosqlite); SQLite returns rows without ORDER
BY in insertion (rowid) order, so inserting the links in either order, and moving one by
deleting and re-inserting it, stands in for Postgres' physical order. The store is a stand-in:
PriceSyncService._fetch_from_platform answers each variant's store price.
"""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import DateTime, delete, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_history import PriceHistory
from models.product import Product
from models.user import User

pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")

pytestmark = pytest.mark.timeout(120)

TABLES = (User, Product, PriceHistory, Integration, ProductIntegrationLink)

# The store's price of each variant: they stay as they are in every test.
STORE_PRICES = {"variant-20": Decimal("20.00"), "variant-25": Decimal("25.00")}


# ---------------------------------------------------------------------------
# SQLite stand-ins for what the models get from Postgres
# (as in tests/test_price_audit_rows.py)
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
    """Once this file has run, unload the core/services modules its tests imported (they were
    imported under conftest's mocked core.config). models.* stay loaded."""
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
    """The price_update event of a synced price goes nowhere (no Redis)."""
    with patch.object(importlib.import_module("core.websocket"), "broadcast_price_update", AsyncMock()) as sent:
        yield sent


@pytest_asyncio.fixture
async def sessions():
    """A fresh in-memory database; sessions configured like the app's (expire_on_commit=False)."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=[model.__table__ for model in TABLES])
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def sync_service(monkeypatch):
    """
    sync(sessions, shop) -> whether sync_product_price changed the price; .read lists the
    variants the store was asked for, in order. PriceSyncService from a fresh import (other
    test files import it under stand-ins); the cached copy is put back afterwards.
    """
    name = "services.pricing.price_sync_service"
    parent = importlib.import_module("services.pricing")
    monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setattr(parent, "price_sync_service", getattr(parent, "price_sync_service", None), raising=False)
    module = importlib.import_module(name)
    read: list = []

    async def fetch_from_platform(self, link, integration):
        read.append(link.external_variant_id)
        return STORE_PRICES[link.external_variant_id]

    async def sync(sessions, shop: Shop) -> bool:
        async with sessions() as db:
            product = await db.get(Product, shop.product_id)
            return await module.PriceSyncService(db).sync_product_price(product, shop.user_id)

    async def chosen_link(sessions, shop: Shop):
        async with sessions() as db:
            link, _integration = await module.PriceSyncService(db)._get_active_link(shop.product_id, shop.user_id)
            return link.id

    with patch.object(module.PriceSyncService, "_fetch_from_platform", fetch_from_platform):
        yield SimpleNamespace(sync=sync, chosen_link=chosen_link, read=read)


@dataclass(frozen=True)
class Shop:
    user_id: UUID
    product_id: UUID
    integration_id: UUID
    links: dict  # variant id -> link id


T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def make_link(shop_ids, variant, *, created_at, link_id=None):
    _user_id, product_id, integration_id = shop_ids
    return ProductIntegrationLink(
        id=link_id or uuid4(),
        product_id=product_id,
        integration_id=integration_id,
        external_product_id="gid://shopify/Product/1",
        external_variant_id=variant,
        external_price=float(STORE_PRICES[variant]),
        sync_enabled=True,
        created_at=created_at,
        updated_at=created_at,
    )


async def seed(sessions, links_in_insert_order, *, current_price="20.00") -> Shop:
    """
    A merchant's product at current_price, on an active Shopify store, with the links given:
    (variant, created_at offset in seconds[, link id]), inserted in the order given.
    """
    user = User(id=uuid4(), email="merchant@example.com", username="merchant", hashed_password="x", is_active=True)
    product = Product(
        id=uuid4(),
        user_id=user.id,
        name="Serum",
        sku="SERUM",
        base_price=Decimal(current_price),
        current_price=Decimal(current_price),
        created_at=T0,
        updated_at=T0,
    )
    integration = Integration(
        id=uuid4(),
        user_id=user.id,
        platform=EcommercePlatform.SHOPIFY,
        store_url="test-store.myshopify.com",
        status=IntegrationStatus.ACTIVE,
        access_token_encrypted=b"fake-encrypted-token",
        created_at=T0,
        updated_at=T0,
    )
    shop_ids = (user.id, product.id, integration.id)
    links = [
        make_link(shop_ids, variant, created_at=T0 + timedelta(seconds=offset), link_id=(rest[0] if rest else None))
        for variant, offset, *rest in links_in_insert_order
    ]
    async with sessions() as db:
        for row in (user, product, integration, *links):
            db.add(row)
            await db.flush()
        await db.commit()
    return Shop(
        user_id=user.id,
        product_id=product.id,
        integration_id=integration.id,
        links={link.external_variant_id: link.id for link in links},
    )


async def history(sessions) -> list:
    async with sessions() as db:
        rows = (await db.execute(select(PriceHistory).order_by(PriceHistory.created_at))).scalars().all()
        return [(row.old_price, row.new_price, row.change_reason) for row in rows]


async def price_of(sessions, product_id) -> Decimal:
    async with sessions() as db:
        return (await db.get(Product, product_id)).current_price


async def move_to_the_end(sessions, link_id):
    """Delete the link row and insert it again, unchanged: it comes last in the table now, as
    a non-HOT update can move a row in Postgres."""
    async with sessions() as db:
        link = await db.get(ProductIntegrationLink, link_id)
        copy = {column.key: getattr(link, column.key) for column in ProductIntegrationLink.__table__.columns}
        await db.execute(delete(ProductIntegrationLink).where(ProductIntegrationLink.id == link_id))
        await db.commit()
    async with sessions() as db:
        db.add(ProductIntegrationLink(**copy))
        await db.commit()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "insert_order",
    [
        [("variant-20", 0), ("variant-25", 60)],  # the oldest link stored first
        [("variant-25", 60), ("variant-20", 0)],  # the oldest link stored last
    ],
    ids=["oldest stored first", "oldest stored last"],
)
async def test_repeated_syncs_read_the_oldest_link_and_write_nothing(sessions, sync_service, insert_order):
    shop = await seed(sessions, insert_order, current_price="20.00")

    changed = [await sync_service.sync(sessions, shop) for _ in range(3)]

    assert changed == [False, False, False]
    assert sync_service.read == ["variant-20"] * 3
    assert await history(sessions) == []
    assert await price_of(sessions, shop.product_id) == Decimal("20.00")


async def test_a_link_row_that_moves_does_not_flip_the_price(sessions, sync_service):
    """The reviewer's probe: before the fix the links read went 20, 25, 20 and each flip wrote a SYNC row."""
    shop = await seed(sessions, [("variant-20", 0), ("variant-25", 60)], current_price="20.00")

    assert await sync_service.sync(sessions, shop) is False
    await move_to_the_end(sessions, shop.links["variant-20"])
    assert await sync_service.sync(sessions, shop) is False
    await move_to_the_end(sessions, shop.links["variant-25"])
    assert await sync_service.sync(sessions, shop) is False

    assert sync_service.read == ["variant-20"] * 3
    assert await history(sessions) == []
    assert await price_of(sessions, shop.product_id) == Decimal("20.00")


async def test_a_product_at_another_price_takes_the_oldest_links_price_once(sessions, sync_service):
    """One SYNC row for the one real difference, then nothing."""
    shop = await seed(sessions, [("variant-25", 60), ("variant-20", 0)], current_price="22.00")

    changed = [await sync_service.sync(sessions, shop) for _ in range(3)]

    assert changed == [True, False, False]
    assert await history(sessions) == [(Decimal("22.00"), Decimal("20.00"), "sync")]
    assert await price_of(sessions, shop.product_id) == Decimal("20.00")


async def test_links_created_at_the_same_time_are_told_apart_by_id(sessions, sync_service):
    low, high = UUID(int=1), UUID(int=2)
    shop = await seed(sessions, [("variant-25", 0, high), ("variant-20", 0, low)], current_price="20.00")

    assert await sync_service.chosen_link(sessions, shop) == low
    assert await sync_service.sync(sessions, shop) is False
    assert await history(sessions) == []
