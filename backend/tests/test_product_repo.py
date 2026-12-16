"""
Tests for services.integration.repositories.product_repo

PATCHED (2026-02-22): Updated assertions to match repo changes:
  - create(): now uses flush() instead of commit()/refresh()
  - update(): no longer commits (caller batches)
  - update(): added base_price parameter test
"""

import sys
import types
from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

# ---------------------------------------------------------------------------
# Stub heavy external deps before importing the module under test
# ---------------------------------------------------------------------------
_stubs: dict[str, types.ModuleType] = {}

for _mod_name in (
    "sqlalchemy",
    "sqlalchemy.ext",
    "sqlalchemy.ext.asyncio",
    "sqlmodel",
    "models",
    "models.product",
):
    if _mod_name not in sys.modules:
        _stubs[_mod_name] = types.ModuleType(_mod_name)
        sys.modules[_mod_name] = _stubs[_mod_name]

# Provide select & AsyncSession
_sqlmodel = sys.modules["sqlmodel"]
_sqlmodel.select = MagicMock()

_async_mod = sys.modules["sqlalchemy.ext.asyncio"]
_async_mod.AsyncSession = MagicMock()


# Provide Product model
class _FakeProduct:
    # Class-level attrs for SQLAlchemy-style column comparisons
    # (e.g. Product.user_id == some_value in .where() clauses)
    user_id = MagicMock()
    sku = MagicMock()

    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


sys.modules["models.product"].Product = _FakeProduct

# --- import under test ---
from services.integration.repositories.product_repo import ProductRepository, utc_now

# Restore
for _name, _mod in _stubs.items():
    if _name in sys.modules and sys.modules[_name] is _mod:
        del sys.modules[_name]

# Forget the repository module just imported (2026-12-11): it is bound to the stand-ins above
# (select, Product). Left cached, it was what a later test file got when it imported the
# repository for real (tests/test_product_sync_real_session.py: ArgumentError, "Executable SQL
# or text() construct expected"). ProductRepository above keeps its own module.
_repo_module = sys.modules.pop("services.integration.repositories.product_repo", None)
_repo_package = sys.modules.get("services.integration.repositories")
if _repo_module is not None and getattr(_repo_package, "product_repo", None) is _repo_module:
    delattr(_repo_package, "product_repo")


# ═══════════════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════════════


def _make_db():
    db = AsyncMock()
    return db


def _make_repo(db=None):
    db = db or _make_db()
    return ProductRepository(db), db


# ═══════════════════════════════════════════════════════════════════════════
# Tests
# ═══════════════════════════════════════════════════════════════════════════


class TestInit:
    def test_stores_db(self):
        repo, db = _make_repo()
        assert repo.db is db


class TestUtcNow:
    def test_returns_datetime(self):
        result = utc_now()
        assert isinstance(result, datetime)


class TestFindById:
    @pytest.mark.asyncio
    async def test_returns_product(self):
        repo, db = _make_repo()
        product = _FakeProduct(id=uuid4(), name="Widget")
        db.get = AsyncMock(return_value=product)

        result = await repo.find_by_id(product.id)
        assert result is product
        db.get.assert_awaited_once_with(_FakeProduct, product.id)

    @pytest.mark.asyncio
    async def test_returns_none_when_not_found(self):
        repo, db = _make_repo()
        db.get = AsyncMock(return_value=None)

        result = await repo.find_by_id(uuid4())
        assert result is None


class TestFindBySku:
    @pytest.mark.asyncio
    async def test_returns_product(self):
        repo, db = _make_repo()
        product = _FakeProduct(id=uuid4(), sku="ABC-123")
        scalars_mock = MagicMock()
        scalars_mock.first.return_value = product
        result_mock = MagicMock()
        result_mock.scalars.return_value = scalars_mock
        db.execute = AsyncMock(return_value=result_mock)

        result = await repo.find_by_sku(uuid4(), "ABC-123")
        assert result is product

    @pytest.mark.asyncio
    async def test_returns_none_when_not_found(self):
        repo, db = _make_repo()
        scalars_mock = MagicMock()
        scalars_mock.first.return_value = None
        result_mock = MagicMock()
        result_mock.scalars.return_value = scalars_mock
        db.execute = AsyncMock(return_value=result_mock)

        result = await repo.find_by_sku(uuid4(), "NOPE")
        assert result is None


class TestCreate:
    @pytest.mark.asyncio
    async def test_creates_and_returns_product(self):
        repo, db = _make_repo()
        uid = uuid4()

        await repo.create(
            user_id=uid,
            name="Widget",
            sku="W-001",
            base_price=10.0,
            current_price=12.0,
            description="Nice",
            category="Gadgets",
            image_url="https://img.png",
        )

        # create() uses flush() (not commit) so caller can batch
        db.add.assert_called_once()
        db.flush.assert_awaited_once()
        # commit and refresh are NOT called — caller commits
        db.commit.assert_not_awaited()
        db.refresh.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_creates_with_defaults(self):
        repo, db = _make_repo()

        await repo.create(
            user_id=uuid4(),
            name="Basic",
            sku="B-001",
            base_price=5.0,
            current_price=5.0,
        )
        db.add.assert_called_once()
        db.flush.assert_awaited_once()


class TestUpdate:
    @pytest.mark.asyncio
    async def test_updates_name(self):
        repo, db = _make_repo()
        product = _FakeProduct(id=uuid4(), name="Old", sku="S", current_price=10.0, updated_at=None)

        await repo.update(product, name="New")
        assert product.name == "New"
        assert product.sku == "S"  # unchanged
        db.add.assert_called_once()
        # update() does NOT commit — caller batches
        db.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_updates_sku(self):
        repo, _db = _make_repo()
        product = _FakeProduct(id=uuid4(), name="W", sku="OLD", current_price=10.0, updated_at=None)

        await repo.update(product, sku="NEW")
        assert product.sku == "NEW"

    @pytest.mark.asyncio
    async def test_updates_current_price(self):
        repo, db = _make_repo()
        db.add = MagicMock()
        product = _FakeProduct(id=uuid4(), user_id=uuid4(), name="W", sku="S", current_price=10.0, updated_at=None)

        await repo.update(product, current_price=20.0)
        assert product.current_price == 20.0
        # Since 2026-12-11: the PriceHistory row of the store's price, for the caller's commit
        # (more in tests/test_price_audit_rows.py).
        (row,) = [call.args[0] for call in db.add.call_args_list if type(call.args[0]).__name__ == "PriceHistory"]
        assert (row.product_id, row.user_id, row.old_price, row.new_price, row.change_reason) == (
            product.id,
            product.user_id,
            Decimal("10.00"),
            Decimal("20.00"),
            "sync",
        )

    @pytest.mark.asyncio
    async def test_updates_base_price(self):
        """base_price is platform-owned — synced from Shopify."""
        repo, db = _make_repo()
        product = _FakeProduct(
            id=uuid4(),
            name="W",
            sku="S",
            current_price=10.0,
            base_price=8.0,
            updated_at=None,
        )

        await repo.update(product, base_price=12.0)
        assert product.base_price == 12.0
        db.add.assert_called_once()

    @pytest.mark.asyncio
    async def test_sets_updated_at(self):
        repo, _db = _make_repo()
        product = _FakeProduct(id=uuid4(), name="W", sku="S", current_price=10.0, updated_at=None)

        await repo.update(product, name="X")
        assert product.updated_at is not None
        assert isinstance(product.updated_at, datetime)

    @pytest.mark.asyncio
    async def test_skips_none_fields(self):
        repo, _db = _make_repo()
        product = _FakeProduct(id=uuid4(), name="W", sku="S", current_price=10.0, updated_at=None)

        await repo.update(product)
        assert product.name == "W"
        assert product.sku == "S"
        assert product.current_price == 10.0
