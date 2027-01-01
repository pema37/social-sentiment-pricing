"""
Tests for services/products/import_service.py — ProductImportService

Covers:
- ImportProductRow: validation, price parsing ($, €, £, commas)
- ImportResult: defaults, total_processed property
- ProductImportService.__init__
- import_products: batch insert, skip_duplicates, update_existing,
  max batch size, row errors, commit/rollback, MAX_ERRORS cap
- _get_existing_skus: query building, empty results
- _get_existing_products_by_sku: keyed by stripped SKU, empty results
- _update_product_from_row: field overwrite, stripping, None handling (the PriceHistory row
  of a changed price: tests/test_price_audit_rows.py)
- _create_product_from_row: field mapping, stripping, None handling
- parse_csv_row: Shopify fields, WooCommerce fields, missing fields
"""

import os
import sys
from contextlib import contextmanager
from decimal import Decimal
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch, sentinel
from uuid import uuid4

import pytest
from pydantic import ValidationError

# ---------------------------------------------------------------------------
# 1. sys.modules stub isolation
# ---------------------------------------------------------------------------
_MOCKED = [
    "db.session",
    "models.product",
    "sqlmodel",
]
_originals = {m: sys.modules.get(m) for m in _MOCKED}

# Ensure db.session stub
for _m in "db.session":
    if _m not in sys.modules:
        sys.modules[_m] = MagicMock()

# Compute real filesystem paths
_backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Ensure parent packages with real paths
for _pkg, _subdir in [
    ("services", "services"),
    ("services.products", "services/products"),
]:
    if _pkg not in sys.modules:
        _mod = ModuleType(_pkg)
        _mod.__path__ = [os.path.join(_backend_dir, _subdir)]
        _mod.__package__ = _pkg
        sys.modules[_pkg] = _mod

# Stub models.product with a dual-purpose fake Product
if "models" not in sys.modules:
    _models_pkg = ModuleType("models")
    _models_pkg.__path__ = [os.path.join(_backend_dir, "models")]
    _models_pkg.__package__ = "models"
    sys.modules["models"] = _models_pkg

_product_stub = ModuleType("models.product")


class _FakeProduct:
    """Dual-purpose fake: class-level attrs for queries, instance for construction."""

    user_id = MagicMock()
    sku = MagicMock()
    # sku.isnot must return a MagicMock for query building
    sku.isnot = MagicMock(return_value=MagicMock())

    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


_product_stub.Product = _FakeProduct
sys.modules["models.product"] = _product_stub

# Stub sqlmodel
_sqlmodel_stub = ModuleType("sqlmodel")
_sqlmodel_stub.select = MagicMock()
sys.modules["sqlmodel"] = _sqlmodel_stub

# ---------------------------------------------------------------------------
# 2. Import module under test
# ---------------------------------------------------------------------------
from services.products.import_service import (
    ImportProductRow,
    ImportResult,
    ProductImportService,
)

# ---------------------------------------------------------------------------
# 3. Restore sys.modules
# ---------------------------------------------------------------------------
for _m in _MOCKED:
    if _originals[_m] is None:
        sys.modules.pop(_m, None)
    else:
        sys.modules[_m] = _originals[_m]
del _m


# ===========================================================================
# Helpers
# ===========================================================================


def _make_row(**overrides) -> ImportProductRow:
    defaults = {"name": "Test Product", "base_price": Decimal("19.99")}
    defaults.update(overrides)
    return ImportProductRow(**defaults)


def _make_existing_product(**overrides) -> _FakeProduct:
    """A product already stored for the user, as returned by _get_existing_products_by_sku."""
    fields = {
        "id": uuid4(),
        "user_id": uuid4(),
        "name": "Old Name",
        "sku": "SKU-001",
        "base_price": Decimal("5.00"),
        "current_price": Decimal("4.50"),
        "description": "Old description",
        "category": "Old category",
        "image_url": "https://img.com/old.jpg",
    }
    fields.update(overrides)
    return _FakeProduct(**fields)


def _make_service(session=None) -> ProductImportService:
    if session is None:
        session = AsyncMock()
        session.add = MagicMock()
        session.commit = AsyncMock()
        session.rollback = AsyncMock()
        session.execute = AsyncMock()
    return ProductImportService(session)


# ===========================================================================
# ImportProductRow Tests
# ===========================================================================


class TestImportProductRow:
    """Test ImportProductRow schema validation."""

    def test_valid_minimal(self):
        row = ImportProductRow(name="Widget", base_price=Decimal("9.99"))
        assert row.name == "Widget"
        assert row.base_price == Decimal("9.99")
        assert row.sku is None
        assert row.description is None

    def test_valid_full(self):
        row = ImportProductRow(
            name="Widget",
            base_price=Decimal("9.99"),
            sku="WDG-001",
            description="A fine widget",
            category="Gadgets",
            image_url="https://img.com/w.jpg",
            stock_quantity=50,
        )
        assert row.sku == "WDG-001"
        assert row.stock_quantity == 50

    def test_price_from_float(self):
        row = ImportProductRow(name="X", base_price=19.99)
        assert row.base_price == Decimal("19.99")

    def test_price_from_int(self):
        row = ImportProductRow(name="X", base_price=20)
        assert row.base_price == Decimal("20")

    def test_price_from_dollar_string(self):
        row = ImportProductRow(name="X", base_price="$29.99")
        assert row.base_price == Decimal("29.99")

    def test_price_from_euro_string(self):
        row = ImportProductRow(name="X", base_price="€15.50")
        assert row.base_price == Decimal("15.50")

    def test_price_from_pound_string(self):
        row = ImportProductRow(name="X", base_price="£9.99")
        assert row.base_price == Decimal("9.99")

    def test_price_with_commas(self):
        row = ImportProductRow(name="X", base_price="1,299.99")
        assert row.base_price == Decimal("1299.99")

    def test_price_with_spaces(self):
        row = ImportProductRow(name="X", base_price="  $19.99  ")
        assert row.base_price == Decimal("19.99")

    @pytest.mark.parametrize(
        ("text", "price"),
        [
            ("19,99", "19.99"),
            ("19,99 €", "19.99"),
            ("1.299,00 €", "1299.00"),
            ("1 299,00 kr", "1299.00"),
            ("CHF 1'299.00", "1299.00"),
            ("$1,299", "1299"),
        ],
    )
    def test_prices_outside_the_us(self, text, price):
        """BUG-624: "19,99" was read as 1999."""
        assert ImportProductRow(name="X", base_price=text).base_price == Decimal(price)

    @pytest.mark.parametrize("value", ["not-a-price", "", "-5", "$-5", "10-20", "nan", "inf", "1e5", True, False])
    def test_invalid_price(self, value):
        """True is an int to Python: Decimal("True") failed with no ValueError, and the import with a 500."""
        with pytest.raises(ValidationError, match="Invalid price format"):
            ImportProductRow(name="X", base_price=value)

    def test_zero_price_rejected(self):
        with pytest.raises(Exception):
            ImportProductRow(name="X", base_price=Decimal("0"))

    def test_negative_price_rejected(self):
        with pytest.raises(Exception):
            ImportProductRow(name="X", base_price=Decimal("-5"))

    def test_empty_name_rejected(self):
        with pytest.raises(Exception):
            ImportProductRow(name="", base_price=Decimal("9.99"))

    def test_negative_stock_rejected(self):
        with pytest.raises(Exception):
            ImportProductRow(name="X", base_price=Decimal("9.99"), stock_quantity=-1)

    @pytest.mark.parametrize(
        ("field", "most", "refusal"),
        [
            ("description", 100_000, "The description can have at most 100,000 characters"),
            ("image_url", 8_000, "The image URL can have at most 8,000 characters"),
        ],
    )
    @pytest.mark.parametrize(("character", "size"), [("x", 1), ("\U0001f600", 4)], ids=["x", "emoji"])
    def test_a_text_too_long_for_the_product_list_is_rejected(self, field, most, refusal, character, size):
        """
        As in the product's own requests (BUG-673), in bytes of the answer (BUG-675). The import window leaves such a
        row out before it sends the others.
        """
        text = character * (most // size)
        assert getattr(_make_row(**{field: text}), field) == text
        with pytest.raises(ValidationError, match=refusal):
            _make_row(**{field: text + character})


class TestImportResult:
    """Test ImportResult model."""

    def test_defaults(self):
        r = ImportResult()
        assert r.created == 0
        assert r.updated == 0
        assert r.skipped == 0
        assert r.failed == 0
        assert r.errors == []

    def test_total_processed(self):
        r = ImportResult(created=5, updated=2, skipped=1, failed=3)
        assert r.total_processed == 11

    def test_total_processed_all_zero(self):
        r = ImportResult()
        assert r.total_processed == 0


# ===========================================================================
# ProductImportService Tests
# ===========================================================================


class TestImportServiceInit:
    """Test __init__."""

    def test_stores_session(self):
        session = AsyncMock()
        svc = ProductImportService(session)
        assert svc.session is session

    def test_class_constants(self):
        assert ProductImportService.MAX_BATCH_SIZE == 1000
        assert ProductImportService.MAX_ERRORS == 50


class TestImportProducts:
    """Test import_products method."""

    @pytest.mark.asyncio
    async def test_exceeds_max_batch_raises(self):
        svc = _make_service()
        rows = [_make_row(name=f"P{i}") for i in range(1001)]
        with pytest.raises(ValueError, match="Maximum 1000"):
            await svc.import_products(user_id=uuid4(), products=rows)

    @pytest.mark.asyncio
    async def test_basic_import_creates_products(self):
        svc = _make_service()
        svc._get_existing_skus = AsyncMock(return_value=set())
        rows = [_make_row(name="A"), _make_row(name="B")]

        result = await svc.import_products(user_id=uuid4(), products=rows)
        assert result.created == 2
        assert result.skipped == 0
        assert result.failed == 0
        assert svc.session.add.call_count == 2
        svc.session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_skip_duplicates(self):
        svc = _make_service()
        svc._get_existing_skus = AsyncMock(return_value={"SKU-001"})
        rows = [
            _make_row(name="Existing", sku="SKU-001"),
            _make_row(name="New", sku="SKU-002"),
        ]

        result = await svc.import_products(user_id=uuid4(), products=rows, skip_duplicates=True)
        assert result.skipped == 1
        assert result.created == 1

    @pytest.mark.asyncio
    async def test_update_existing_increments(self):
        """update_existing rewrites the stored product from the row and persists it (BUG-082)."""
        svc = _make_service()
        user_id = uuid4()
        existing = _make_existing_product()
        svc._get_existing_skus = AsyncMock(return_value={"SKU-001"})
        svc._get_existing_products_by_sku = AsyncMock(return_value={"SKU-001": existing})
        rows = [_make_row(name="Existing", sku="SKU-001", base_price=Decimal("24.99"))]

        result = await svc.import_products(user_id=user_id, products=rows, update_existing=True)
        assert result.updated == 1
        assert result.created == 0
        assert result.skipped == 0
        svc._get_existing_products_by_sku.assert_awaited_once_with(user_id)
        assert existing.name == "Existing"
        assert existing.base_price == Decimal("24.99")
        assert existing.current_price == Decimal("24.99")
        # The product and, since 2026-12-11 (BUG-327), the PriceHistory row of its new price
        # (more in tests/test_price_audit_rows.py).
        row, product_added = (call.args[0] for call in svc.session.add.call_args_list)
        assert product_added is existing
        assert (row.user_id, row.product_id, row.old_price, row.new_price, row.change_reason) == (
            existing.user_id,
            existing.id,
            Decimal("4.50"),
            Decimal("24.99"),
            "import",
        )
        # An update-only import must still commit, or the changes are lost with the session.
        svc.session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_update_existing_alongside_new_products(self):
        """Updates and inserts from the same import are persisted by a single commit."""
        svc = _make_service()
        existing = _make_existing_product()
        svc._get_existing_skus = AsyncMock(return_value={"SKU-001"})
        svc._get_existing_products_by_sku = AsyncMock(return_value={"SKU-001": existing})
        rows = [
            _make_row(name="Renamed", sku="SKU-001"),
            _make_row(name="Brand New", sku="SKU-002"),
        ]

        result = await svc.import_products(user_id=uuid4(), products=rows, update_existing=True)
        assert result.updated == 1
        assert result.created == 1
        assert existing.name == "Renamed"
        added = [call.args[0] for call in svc.session.add.call_args_list]
        # Since 2026-12-11 (BUG-327) the new price of the stored product adds its PriceHistory row.
        history = [p for p in added if type(p).__name__ == "PriceHistory"]
        assert [(row.product_id, row.change_reason) for row in history] == [(existing.id, "import")]
        assert sum(p is existing for p in added) == 1
        assert [p.name for p in added if p is not existing and type(p).__name__ != "PriceHistory"] == ["Brand New"]
        svc.session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_update_existing_commit_failure_rollback(self):
        svc = _make_service()
        svc._get_existing_skus = AsyncMock(return_value={"SKU-001"})
        svc._get_existing_products_by_sku = AsyncMock(return_value={"SKU-001": _make_existing_product()})
        svc.session.commit = AsyncMock(side_effect=Exception("db error"))
        rows = [_make_row(name="Existing", sku="SKU-001")]

        with pytest.raises(Exception, match="db error"):
            await svc.import_products(user_id=uuid4(), products=rows, update_existing=True)
        svc.session.rollback.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_all_skipped_leaves_existing_products_untouched(self):
        """Without update_existing, known SKUs are never loaded, modified or committed."""
        svc = _make_service()
        svc._get_existing_skus = AsyncMock(return_value={"SKU-001"})
        svc._get_existing_products_by_sku = AsyncMock()
        rows = [_make_row(name="Existing", sku="SKU-001")]

        result = await svc.import_products(user_id=uuid4(), products=rows, skip_duplicates=True)
        assert result.skipped == 1
        assert result.updated == 0
        assert result.created == 0
        svc._get_existing_products_by_sku.assert_not_awaited()
        svc.session.add.assert_not_called()
        svc.session.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_within_import_duplicate_detection(self):
        """If two rows in same import have same SKU, second should be skipped."""
        svc = _make_service()
        svc._get_existing_skus = AsyncMock(return_value=set())
        rows = [
            _make_row(name="First", sku="DUP-SKU"),
            _make_row(name="Second", sku="DUP-SKU"),
        ]

        result = await svc.import_products(user_id=uuid4(), products=rows, skip_duplicates=True)
        assert result.created == 1
        assert result.skipped == 1

    @pytest.mark.asyncio
    async def test_row_error_isolated(self):
        svc = _make_service()
        svc._get_existing_skus = AsyncMock(return_value=set())
        svc._create_product_from_row = MagicMock(
            side_effect=[
                Exception("bad row"),
                _FakeProduct(name="Good"),
            ]
        )
        rows = [_make_row(name="Bad"), _make_row(name="Good")]

        result = await svc.import_products(user_id=uuid4(), products=rows)
        assert result.failed == 1
        assert result.created == 1
        assert "Row 1 (Bad)" in result.errors[0]

    @pytest.mark.asyncio
    async def test_max_errors_cap(self):
        svc = _make_service()
        svc._get_existing_skus = AsyncMock(return_value=set())
        svc._create_product_from_row = MagicMock(side_effect=Exception("fail"))
        rows = [_make_row(name=f"P{i}") for i in range(60)]

        result = await svc.import_products(user_id=uuid4(), products=rows)
        assert result.failed == 60
        assert len(result.errors) == 50  # capped at MAX_ERRORS

    @pytest.mark.asyncio
    async def test_commit_failure_rollback(self):
        svc = _make_service()
        svc._get_existing_skus = AsyncMock(return_value=set())
        svc.session.commit = AsyncMock(side_effect=Exception("db error"))
        rows = [_make_row(name="A")]

        with pytest.raises(Exception, match="db error"):
            await svc.import_products(user_id=uuid4(), products=rows)
        svc.session.rollback.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_empty_list_returns_clean_result(self):
        svc = _make_service()
        svc._get_existing_skus = AsyncMock(return_value=set())
        result = await svc.import_products(user_id=uuid4(), products=[])
        assert result.created == 0
        assert result.total_processed == 0
        svc.session.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_sku_products_not_deduped(self):
        """Products without SKU should never be treated as duplicates."""
        svc = _make_service()
        svc._get_existing_skus = AsyncMock(return_value=set())
        rows = [
            _make_row(name="A", sku=None),
            _make_row(name="B", sku=None),
        ]

        result = await svc.import_products(user_id=uuid4(), products=rows)
        assert result.created == 2
        assert result.skipped == 0


@contextmanager
def _recorded_lookup():
    """
    Stand-ins for the query builder and for the two columns the SKU lookups filter
    on, so that a test can tell exactly which statement a lookup built.
    """
    fake_sqlmodel = MagicMock()
    owner_column, sku_column = MagicMock(), MagicMock()
    owner_column.__eq__.return_value = sentinel.owned_by_the_importing_merchant
    sku_column.isnot.return_value = sentinel.has_a_sku
    with (
        patch.dict("sys.modules", {"sqlmodel": fake_sqlmodel}),
        patch.object(_FakeProduct, "user_id", owner_column),
        patch.object(_FakeProduct, "sku", sku_column),
    ):
        yield SimpleNamespace(select=fake_sqlmodel.select, owner_column=owner_column, sku_column=sku_column)


def _assert_only_this_merchants_products_were_queried(svc, lookup, user_id):
    """
    The SKU lookups must run `select(...).where(user_id == <merchant>, sku IS NOT NULL)`.

    They decide which stored products an import skips or overwrites, so a lookup that
    is not limited to the importing merchant would let one merchant's file touch
    another merchant's product that happens to share a SKU.
    """
    lookup.owner_column.__eq__.assert_called_once_with(user_id)
    lookup.sku_column.isnot.assert_called_once_with(None)
    where = lookup.select.return_value.where
    where.assert_called_once_with(sentinel.owned_by_the_importing_merchant, sentinel.has_a_sku)
    svc.session.execute.assert_awaited_once_with(where.return_value)


class TestGetExistingSkus:
    """Test _get_existing_skus."""

    @pytest.mark.asyncio
    async def test_returns_set_of_skus(self):
        svc = _make_service()
        mock_result = MagicMock()
        mock_result.all.return_value = [("SKU-001",), ("SKU-002",), (None,)]
        svc.session.execute = AsyncMock(return_value=mock_result)
        user_id = uuid4()

        with _recorded_lookup() as lookup:
            skus = await svc._get_existing_skus(user_id)

        assert skus == {"SKU-001", "SKU-002"}
        lookup.select.assert_called_once_with(lookup.sku_column)
        _assert_only_this_merchants_products_were_queried(svc, lookup, user_id)

    @pytest.mark.asyncio
    async def test_empty_results(self):
        svc = _make_service()
        mock_result = MagicMock()
        mock_result.all.return_value = []
        svc.session.execute = AsyncMock(return_value=mock_result)

        with patch.dict("sys.modules", {"sqlmodel": MagicMock()}):
            skus = await svc._get_existing_skus(uuid4())
        assert skus == set()


class TestGetExistingProductsBySku:
    """Test _get_existing_products_by_sku (lookup behind update_existing)."""

    @pytest.mark.asyncio
    async def test_returns_products_keyed_by_stripped_sku(self):
        svc = _make_service()
        padded = _make_existing_product(sku="  SKU-001  ")
        plain = _make_existing_product(sku="SKU-002")
        no_sku = _make_existing_product(sku=None)
        empty_sku = _make_existing_product(sku="")
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [padded, plain, no_sku, empty_sku]
        svc.session.execute = AsyncMock(return_value=mock_result)
        user_id = uuid4()

        with _recorded_lookup() as lookup:
            by_sku = await svc._get_existing_products_by_sku(user_id)

        assert by_sku == {"SKU-001": padded, "SKU-002": plain}
        lookup.select.assert_called_once_with(_FakeProduct)
        _assert_only_this_merchants_products_were_queried(svc, lookup, user_id)

    @pytest.mark.asyncio
    async def test_empty_results(self):
        svc = _make_service()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        svc.session.execute = AsyncMock(return_value=mock_result)

        with patch.dict("sys.modules", {"sqlmodel": MagicMock()}):
            by_sku = await svc._get_existing_products_by_sku(uuid4())
        assert by_sku == {}


class TestUpdateProductFromRow:
    """Test _update_product_from_row (applied to stored products by update_existing)."""

    def test_overwrites_and_strips_provided_fields(self):
        svc = _make_service()
        product = _make_existing_product()
        row = _make_row(
            name="  New Name  ",
            sku="SKU-001",
            base_price=Decimal("24.99"),
            description="  New description  ",
            category="  New category  ",
            image_url="  https://img.com/new.jpg  ",
        )

        svc._update_product_from_row(product, row)
        assert product.name == "New Name"
        assert product.base_price == Decimal("24.99")
        assert product.current_price == Decimal("24.99")
        assert product.description == "New description"
        assert product.category == "New category"
        assert product.image_url == "https://img.com/new.jpg"
        assert product.sku == "SKU-001"

    def test_a_cost_replaces_the_stored_one_and_none_keeps_it(self):
        svc = _make_service()
        product = _make_existing_product()
        product.cost = Decimal("7.00")

        svc._update_product_from_row(product, _make_row(name="X", sku="SKU-001"))
        assert product.cost == Decimal("7.00")
        svc._update_product_from_row(product, _make_row(name="X", sku="SKU-001", cost="8.00"))
        assert product.cost == Decimal("8.00")

    def test_missing_optional_fields_keep_stored_values(self):
        """Columns absent from the import row must not blank out stored data."""
        svc = _make_service()
        product = _make_existing_product()
        row = _make_row(name="New Name", sku="SKU-001", description=None, category=None, image_url=None)

        svc._update_product_from_row(product, row)
        assert product.name == "New Name"
        assert product.description == "Old description"
        assert product.category == "Old category"
        assert product.image_url == "https://img.com/old.jpg"


class TestCreateProductFromRow:
    """Test _create_product_from_row."""

    def test_basic_fields(self):
        svc = _make_service()
        uid = uuid4()
        row = _make_row(
            name="  Widget  ",
            sku="  WDG-001  ",
            base_price=Decimal("19.99"),
            description="  A widget  ",
            category="  Gadgets  ",
            image_url="  https://img.com/w.jpg  ",
        )

        product = svc._create_product_from_row(uid, row)
        assert product.user_id == uid
        assert product.name == "Widget"
        assert product.sku == "WDG-001"
        assert product.description == "A widget"
        assert product.category == "Gadgets"
        assert product.image_url == "https://img.com/w.jpg"
        assert product.base_price == Decimal("19.99")
        assert product.current_price == Decimal("19.99")
        assert product.is_active is True
        assert product.auto_pricing_enabled is False
        assert product.keywords == []

    @pytest.mark.parametrize(("given", "stored"), [("12,50 €", Decimal("12.50")), (0, Decimal("0")), (None, None)])
    def test_the_cost(self, given, stored):
        """The minimum margin counts on it (BUG-520)."""
        product = _make_service()._create_product_from_row(uuid4(), _make_row(name="X", cost=given))
        assert product.cost == stored

    def test_none_optional_fields(self):
        svc = _make_service()
        row = _make_row(name="X", sku=None, description=None, category=None, image_url=None)
        product = svc._create_product_from_row(uuid4(), row)
        assert product.sku is None
        assert product.description is None
        assert product.category is None
        assert product.image_url is None


class TestParseCsvRow:
    """Test parse_csv_row classmethod."""

    def test_standard_fields(self):
        row_dict = {"name": "Widget", "price": "19.99", "sku": "W-001"}
        row = ProductImportService.parse_csv_row(row_dict)
        assert row.name == "Widget"
        assert row.base_price == Decimal("19.99")
        assert row.sku == "W-001"

    def test_shopify_fields(self):
        row_dict = {
            "Title": "Shopify Product",
            "Variant Price": "$29.99",
            "Variant SKU": "SP-001",
            "Body (HTML)": "<p>Description</p>",
            "Product Type": "Clothing",
            "Image Src": "https://img.com/sp.jpg",
            "Cost per item": "12.50",
        }
        row = ProductImportService.parse_csv_row(row_dict)
        assert row.cost == Decimal("12.50")
        assert row.name == "Shopify Product"
        assert row.base_price == Decimal("29.99")
        assert row.sku == "SP-001"
        assert row.description == "<p>Description</p>"
        assert row.category == "Clothing"
        assert row.image_url == "https://img.com/sp.jpg"

    def test_woocommerce_fields(self):
        row_dict = {
            "Name": "Woo Product",
            "regular_price": "49.99",
            "SKU": "WOO-001",
            "Description": "Woo desc",
            "Category": "Electronics",
        }
        row = ProductImportService.parse_csv_row(row_dict)
        assert row.name == "Woo Product"
        assert row.base_price == Decimal("49.99")
        assert row.sku == "WOO-001"
        assert row.category == "Electronics"

    @pytest.mark.parametrize(
        ("images", "first"),
        [
            ("https://shop.example/a.jpg, https://shop.example/b.jpg", "https://shop.example/a.jpg"),
            (r"https://shop.example/w_9\,h_9/a.jpg, https://shop.example/b.jpg", "https://shop.example/w_9,h_9/a.jpg"),
        ],
        ids=["two", "a comma in the first"],
    )
    @pytest.mark.parametrize("column", ["images", "Images"])
    def test_a_woocommerce_product_gets_the_first_of_its_pictures(self, column, images, first):
        """All of them were stored as one address, and "Images", as WooCommerce writes it, was not found (BUG-675)."""
        row = ProductImportService.parse_csv_row({"Name": "Mug", "price": "5", column: images})
        assert row.image_url == first
        # Shopify's column has one address, whatever is in it.
        row = ProductImportService.parse_csv_row({"Title": "Mug", "Variant Price": "5", "Image Src": images})
        assert row.image_url == images

    def test_missing_name_uses_empty(self):
        """Missing name fields fall through to empty string, which should fail validation."""
        with pytest.raises(Exception):
            ProductImportService.parse_csv_row({"price": "9.99"})

    def test_missing_price_uses_zero(self):
        """Missing price falls through to '0', which should fail gt=0 validation."""
        with pytest.raises(Exception):
            ProductImportService.parse_csv_row({"name": "X"})

    def test_priority_order_name(self):
        """'name' takes priority over 'Name' and 'title'."""
        row_dict = {"name": "First", "Name": "Second", "title": "Third", "price": "1"}
        row = ProductImportService.parse_csv_row(row_dict)
        assert row.name == "First"

    def test_priority_order_price(self):
        """'base_price' takes priority over 'price'."""
        row_dict = {"name": "X", "base_price": "10", "price": "20"}
        row = ProductImportService.parse_csv_row(row_dict)
        assert row.base_price == Decimal("10")


# ===========================================================================
# Rows the database would refuse (BUG-629, 2026-12-21)
# ===========================================================================


class TestRowsTheDatabaseWouldRefuse:
    """
    products.base_price is NUMERIC(10,2), and the import writes every row in one commit. Before the
    fix one row the database refused (a price above 99,999,999.99, a NUL character) failed that commit,
    so every row of the import was lost and the route answered 500. Each such row is now counted failed
    on its own, before anything is added, and the other rows are imported.
    """

    @staticmethod
    def _service(existing_skus=(), by_sku=None):
        svc = _make_service()
        svc._get_existing_skus = AsyncMock(return_value=set(existing_skus))
        svc._get_existing_products_by_sku = AsyncMock(return_value=by_sku or {})
        return svc

    @staticmethod
    def _added(svc):
        return [call.args[0] for call in svc.session.add.call_args_list]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("field", "price", "problem"),
        [
            ("base_price", Decimal("100000000"), "the price is larger than 99,999,999.99"),
            # rounds to 100,000,000.00
            ("base_price", Decimal("99999999.995"), "the price is larger than 99,999,999.99"),
            ("base_price", Decimal("1E+40"), "the price is larger than 99,999,999.99"),  # too long to round to cents
            ("base_price", Decimal("0.004"), "the price is less than 0.01"),  # rounds to 0.00
            ("cost", Decimal("99999999.995"), "the cost is larger than 99,999,999.99"),
        ],
    )
    async def test_a_price_the_column_cannot_hold_fails_its_row_only(self, field, price, problem):
        svc = self._service()
        rows = [_make_row(name="A"), _make_row(name="Too much", **{field: price}), _make_row(name="C")]

        result = await svc.import_products(user_id=uuid4(), products=rows)

        assert (result.created, result.failed, result.errors) == (2, 1, [f"Row 2 (Too much): {problem}"])
        assert [product.name for product in self._added(svc)] == ["A", "C"]
        svc.session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "price", [Decimal("99999999.99"), Decimal("99999999.994"), Decimal("0.005"), Decimal("0.01")]
    )
    async def test_a_price_the_column_holds_after_rounding_is_imported(self, price):
        svc = self._service()

        result = await svc.import_products(user_id=uuid4(), products=[_make_row(base_price=price)])

        assert (result.created, result.failed, result.errors) == (1, 0, [])

    @pytest.mark.asyncio
    async def test_an_existing_product_is_not_updated_from_a_refused_row(self):
        existing = _make_existing_product()
        svc = self._service(existing_skus={"SKU-001"}, by_sku={"SKU-001": existing})
        rows = [_make_row(name="New name", sku="SKU-001", base_price=Decimal("123456789"))]

        result = await svc.import_products(user_id=uuid4(), products=rows, update_existing=True)

        assert (result.updated, result.failed) == (0, 1)
        assert (existing.name, existing.base_price, existing.current_price) == (
            "Old Name",
            Decimal("5.00"),
            Decimal("4.50"),
        )
        svc.session.commit.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("field", ["name", "sku", "description", "category", "image_url"])
    async def test_a_nul_character_fails_its_row_only(self, field):
        """PostgreSQL refuses a text with a NUL character (0x00) in it."""
        svc = self._service()
        bad = _make_row(**{"name": "Bad", field: "a\x00b"})

        result = await svc.import_products(user_id=uuid4(), products=[bad, _make_row(name="Good")])

        assert (result.created, result.failed) == (1, 1)
        assert result.errors[0].endswith(": the row contains a NUL character")
        assert [product.name for product in self._added(svc)] == ["Good"]

    @pytest.mark.asyncio
    async def test_a_blank_name_fails_its_row(self):
        svc = self._service()

        result = await svc.import_products(user_id=uuid4(), products=[_make_row(name="   ")])

        assert (result.created, result.failed, result.errors) == (0, 1, ["Row 1 (   ): the name is empty"])

    @pytest.mark.asyncio
    async def test_a_blank_sku_is_stored_as_none_and_is_never_a_duplicate(self):
        """Stored as "", a blank SKU made the next blank SKU a duplicate (skipped), and a second ""
        for the same merchant broke the (user_id, sku) key."""
        svc = self._service()
        rows = [_make_row(name="A", sku="   "), _make_row(name="B", sku=" "), _make_row(name="C", sku=" X ")]

        result = await svc.import_products(user_id=uuid4(), products=rows)

        assert (result.created, result.skipped) == (3, 0)
        assert [product.sku for product in self._added(svc)] == [None, None, "X"]

    @pytest.mark.asyncio
    async def test_a_failed_row_is_reported_and_logged_without_the_exception_text(self, caplog):
        svc = self._service()
        svc._create_product_from_row = MagicMock(side_effect=[ValueError("internal detail"), _FakeProduct(name="B")])
        caplog.set_level("DEBUG")

        result = await svc.import_products(user_id=uuid4(), products=[_make_row(name="A"), _make_row(name="B")])

        assert result.errors == ["Row 1 (A): the row could not be imported"]
        assert "Import row 1 failed: ValueError" in caplog.text
        assert "internal detail" not in caplog.text

    @pytest.mark.asyncio
    async def test_a_failed_commit_is_logged_without_the_exception_text(self, caplog):
        svc = self._service()
        svc.session.commit = AsyncMock(side_effect=RuntimeError("DETAIL: Key (user_id, sku) = (secret)"))
        caplog.set_level("DEBUG")

        with pytest.raises(RuntimeError):
            await svc.import_products(user_id=uuid4(), products=[_make_row(name="A")])

        assert "Bulk import failed: RuntimeError" in caplog.text
        assert "secret" not in caplog.text
