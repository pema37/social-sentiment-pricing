"""
Tests for services.integration.handlers.product_sync_handler

PATCHED (2026-02-22): Updated to match handler changes:
  - _create_or_link now uses sibling variant check (find_any_by_external_product)
    instead of SKU fallback matching (find_by_sku removed)
  - Tests that create new products must mock find_any_by_external_product → None
  - test_links_to_existing_product_by_sku → rewritten as sibling variant test

PATCHED (2026-11-30): the handler is imported for real instead of against
sys.modules stubs. The stubs supplied ProductRepository / LinkRepository on the
services.integration.repositories package, which hid that the handler's own
import of them no longer worked, and they overwrote sqlmodel.select and
AsyncSession for every test module collected later. The repositories and the
platform client are now autospecs of the real classes, so a call the real
object would reject fails here too.

PATCHED (2026-12-11):
  - BUG-324: a store variant whose SKU an unlinked product of the same merchant already
    has adopts that product (test_never_matches_products_by_sku pinned the old
    "never match by SKU" rule and is replaced); a product with that SKU that is linked to
    another item of the store stays an error for that one product. upsert_products runs
    each product in a SAVEPOINT of its own (the stand-in session records them; the
    database side is in tests/test_product_sync_real_session.py).
  - sync_all_products stops with SyncError when a page brings nothing new (a store that
    keeps answering the same page), after MAX_SYNC_PAGES pages, and before unlinking more
    than 10 links that are more than half of the integration's active ones.
"""

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch
from uuid import uuid4

import pytest

# ---------------------------------------------------------------------------
# Import under test - for real, as this file's own copy
#
# Whatever this import loads from core.* / services.* is dropped from
# sys.modules again, the handler module included; this file keeps its own
# references. A copy left in sys.modules would be handed to every later test
# that imports the module, bound to the stand-in below and to the settings
# object core.config held while this file was collected.
# models.* stay loaded: importing a SQLModel table module twice redefines its
# table.
#
# core.encryption is the one dependency that gets a stand-in (unless it is
# already loaded): the real module builds a Fernet from settings.ENCRYPTION_KEY
# as soon as it is imported, so collecting this file would depend on what
# core.config holds at that moment. Every test that reaches decrypt_token
# patches it on the handler.
# ---------------------------------------------------------------------------


def _forget_modules_loaded_since(preloaded: set[str]) -> None:
    for name in set(sys.modules) - preloaded:
        if name.partition(".")[0] in ("core", "services"):
            module = sys.modules.pop(name)
            parent, _, child = name.rpartition(".")
            if getattr(sys.modules.get(parent), child, None) is module:
                delattr(sys.modules[parent], child)


def _decrypt_token_not_patched(_ciphertext):
    raise AssertionError("decrypt_token must be patched on the handler module by the test")


_preloaded = set(sys.modules)

if "core.encryption" not in sys.modules:
    sys.modules["core.encryption"] = ModuleType("core.encryption")
    sys.modules["core.encryption"].decrypt_token = _decrypt_token_not_patched

import services.integration.handlers.product_sync_handler as handler_module
from services.integration.handlers.product_sync_handler import (
    SKIP_GENERATED_SKU_TAKEN,
    SKIP_SKU_TAKEN,
    ProductSkippedError,
    ProductSyncHandler,
    SyncError,
)
from services.integration.schemas import ExternalProduct, ExternalProductVariant, ProductSyncResult

_forget_modules_loaded_since(_preloaded)

# The same objects the handler compares against and type-checks with
EcommercePlatform = handler_module.EcommercePlatform
EcommerceService = handler_module.EcommerceService
LinkRepository = handler_module.LinkRepository
ProductRepository = handler_module.ProductRepository


# ═══════════════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════════════


class _Savepoint:
    """Stands in for `async with session.begin_nested():` - records how each one ended."""

    def __init__(self, ended: list):
        self.ended = ended

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.ended.append("rolled back" if exc_type else "released")
        return False  # the exception goes on, as AsyncSessionTransaction lets it


def _make_handler(**kwargs):
    db = AsyncMock()
    db.add = MagicMock()  # AsyncSession.add() is synchronous
    db.savepoints = []
    db.begin_nested = MagicMock(side_effect=lambda: _Savepoint(db.savepoints))  # not a coroutine
    product_repo = create_autospec(ProductRepository, instance=True)
    link_repo = create_autospec(LinkRepository, instance=True)
    # Nothing found unless a test says otherwise (an autospec would hand back a MagicMock)
    db.execute.return_value = MagicMock()  # a Result's methods are not coroutines
    db.execute.return_value.scalar.return_value = None
    db.execute.return_value.scalars.return_value.first.return_value = None
    product_repo.find_by_sku.return_value = None
    link_repo.find_active_by_integration.return_value = []
    link_repo.find_active_of_products.return_value = []
    link_repo.keys_touched_since.return_value = set()
    handler = ProductSyncHandler(db, product_repo, link_repo, **kwargs)  # adopt_by_sku (2026-12-11, round 2b)
    return handler, db, product_repo, link_repo


def _make_links(keys):
    """Active links, as find_active_by_integration returns them, for (product id, variant id) keys."""
    return [SimpleNamespace(external_product_id=product, external_variant_id=variant) for product, variant in keys]


def _make_integration(**kw):
    integ = MagicMock()
    integ.id = kw.get("id", uuid4())
    integ.user_id = kw.get("user_id", uuid4())
    integ.platform = kw.get("platform", EcommercePlatform.SHOPIFY)
    integ.store_url = kw.get("store_url", "myshop.myshopify.com")
    integ.access_token_encrypted = kw.get("access_token_encrypted", "enc-token")
    integ.sync_cursor = kw.get("sync_cursor", None)
    return integ


def _make_external_product(**kw):
    """What the platform client hands the handler for one product."""
    values = {"id": "ext-1", "title": "Widget", "price": 19.99}
    values.update(kw)
    return ExternalProduct(**values)


def _make_variant(id, price, sku=None, compare_at_price=None):
    return ExternalProductVariant(id=id, title=f"Variant {id}", price=price, sku=sku, compare_at_price=compare_at_price)


def _make_product(**kw):
    """A stored Product, as far as the handler reads it."""
    values = {"id": uuid4(), "name": "Widget", "sku": "SKU-1", "base_price": 19.99, "current_price": 19.99}
    values.update(kw)
    return SimpleNamespace(**values)


def _make_sync_result(products=None, has_more=False, next_cursor=None, success=True, error=None):
    return ProductSyncResult(
        success=success,
        products=products or [],
        has_more=has_more,
        next_cursor=next_cursor,
        error=error,
    )


def _make_service(sync_result):
    """A platform client whose fetch_products() resolves to ``sync_result``."""
    service = create_autospec(EcommerceService, instance=True)
    service.fetch_products.return_value = sync_result
    return service


# ═══════════════════════════════════════════════════════════════════════════
# Tests
# ═══════════════════════════════════════════════════════════════════════════


class TestInit:
    def test_stores_deps(self):
        handler, db, prod_repo, link_repo = _make_handler()
        assert handler.db is db
        assert handler.product_repo is prod_repo
        assert handler.link_repo is link_repo


class TestGetService:
    @pytest.fixture(autouse=True)
    def platform_clients(self, monkeypatch):
        """Stand-in client classes, and an empty cache: get_service() caches on the class."""
        clients = SimpleNamespace(shopify=MagicMock(name="ShopifyService"), woocommerce=MagicMock(name="WooCommerce"))
        monkeypatch.setattr(handler_module, "ShopifyService", clients.shopify)
        monkeypatch.setattr(handler_module, "WooCommerceService", clients.woocommerce)
        monkeypatch.setattr(ProductSyncHandler, "_services", {})
        return clients

    def test_shopify(self, platform_clients):
        service = ProductSyncHandler.get_service(EcommercePlatform.SHOPIFY)
        assert service is platform_clients.shopify.return_value
        platform_clients.shopify.assert_called_once_with()
        platform_clients.woocommerce.assert_not_called()

    def test_woocommerce(self, platform_clients):
        service = ProductSyncHandler.get_service(EcommercePlatform.WOOCOMMERCE)
        assert service is platform_clients.woocommerce.return_value
        platform_clients.woocommerce.assert_called_once_with()
        platform_clients.shopify.assert_not_called()

    def test_unsupported_platform_raises(self):
        with pytest.raises(ValueError, match="Unsupported"):
            ProductSyncHandler.get_service("unknown_platform")

    def test_caches_service(self, platform_clients):
        s1 = ProductSyncHandler.get_service(EcommercePlatform.SHOPIFY)
        s2 = ProductSyncHandler.get_service(EcommercePlatform.SHOPIFY)
        assert s1 is s2
        platform_clients.shopify.assert_called_once_with()


class TestGenerateSku:
    def test_uses_external_sku_when_present(self):
        handler, *_ = _make_handler()
        ext = _make_external_product(sku="EXT-SKU-1")
        result = handler._generate_sku(EcommercePlatform.SHOPIFY, ext)
        assert result == "EXT-SKU-1"

    def test_generates_default_when_no_sku(self):
        handler, *_ = _make_handler()
        ext = _make_external_product(id="12345", sku=None)
        result = handler._generate_sku(EcommercePlatform.SHOPIFY, ext)
        assert "12345" in result
        assert "SHOPIFY" in result


class TestUpsertProduct:
    @pytest.mark.asyncio
    async def test_updates_when_link_exists(self):
        handler, _db, prod_repo, link_repo = _make_handler()
        existing_link = MagicMock(product_id=uuid4())
        link_repo.find_by_external_id.return_value = existing_link
        prod_repo.find_by_id.return_value = _make_product(name="Old", base_price=19.99, sku="S")

        integration = _make_integration()
        ext = _make_external_product()

        c, u = await handler.upsert_product(integration, ext)
        assert c == 0
        assert u == 1
        # A product without variants is keyed by its product id alone
        link_repo.find_by_external_id.assert_awaited_once_with(integration.id, "ext-1", external_variant_id=None)
        link_repo.update_prices.assert_awaited_once()
        link_repo.create.assert_not_awaited()
        prod_repo.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_creates_when_no_link(self):
        handler, _db, prod_repo, link_repo = _make_handler()
        link_repo.find_by_external_id.return_value = None
        link_repo.find_any_by_external_product.return_value = None
        new_product = MagicMock(id=uuid4())
        prod_repo.create.return_value = new_product

        integration = _make_integration()
        ext = _make_external_product()

        c, u = await handler.upsert_product(integration, ext)
        assert c == 1
        assert u == 0
        prod_repo.create.assert_awaited_once()
        assert link_repo.create.await_args.kwargs["product_id"] == new_product.id
        assert link_repo.create.await_args.kwargs["external_variant_id"] is None

    @pytest.mark.asyncio
    async def test_creates_one_link_per_variant(self):
        """Two variants of a new product: one Product, and a link for each variant."""
        handler, db, prod_repo, link_repo = _make_handler()
        link_repo.find_by_external_product.return_value = {}
        new_product = MagicMock(id=uuid4())
        prod_repo.create.return_value = new_product
        # Nothing is linked when the first variant is handled; by the second, the first one is
        link_repo.find_any_by_external_product.side_effect = [None, MagicMock(product_id=new_product.id)]

        integration = _make_integration()
        ext = _make_external_product(
            variants=[
                _make_variant("var-1", price=10.0, sku="RED", compare_at_price=15.0),
                _make_variant("var-2", price=12.0, sku="BLUE"),
            ]
        )

        c, u = await handler.upsert_product(integration, ext)

        assert (c, u) == (1, 1)
        # The links of all variants in one query (BUG-656)
        link_repo.find_by_external_product.assert_awaited_once_with(integration.id, "ext-1")
        link_repo.find_by_external_id.assert_not_awaited()
        prod_repo.create.assert_awaited_once()
        assert prod_repo.create.await_args.kwargs["sku"] == "RED"
        assert prod_repo.create.await_args.kwargs["base_price"] == 10.0
        assert [call.kwargs for call in link_repo.create.await_args_list] == [
            {
                "product_id": new_product.id,
                "integration_id": integration.id,
                "external_product_id": "ext-1",
                "external_variant_id": "var-1",
                "external_price": 10.0,
                "external_compare_at_price": 15.0,
                "sync_enabled": True,
            },
            {
                "product_id": new_product.id,
                "integration_id": integration.id,
                "external_product_id": "ext-1",
                "external_variant_id": "var-2",
                "external_price": 12.0,
                "external_compare_at_price": None,
                "sync_enabled": True,
            },
        ]
        db.commit.assert_not_awaited()  # the caller commits once per page or chunk

    @pytest.mark.asyncio
    async def test_updates_known_variant_and_links_new_one(self):
        handler, db, prod_repo, link_repo = _make_handler()
        known_link = MagicMock(product_id=uuid4())
        link_repo.find_by_external_product.return_value = {"var-1": known_link}
        prod_repo.find_by_id.return_value = _make_product(name="Widget", base_price=10.0)

        ext = _make_external_product(variants=[_make_variant("var-1", price=10.0), _make_variant("var-2", price=12.0)])

        c, u = await handler.upsert_product(_make_integration(), ext)

        assert (c, u) == (0, 2)
        link_repo.update_prices.assert_awaited_once_with(
            known_link, external_price=10.0, external_compare_at_price=None
        )
        link_repo.create.assert_awaited_once()
        assert link_repo.create.await_args.kwargs["product_id"] == known_link.product_id
        assert link_repo.create.await_args.kwargs["external_variant_id"] == "var-2"
        prod_repo.create.assert_not_awaited()
        db.commit.assert_not_awaited()  # the caller commits once per page or chunk


class TestUpdateExisting:
    @pytest.mark.asyncio
    async def test_updates_product_and_link(self):
        handler, _db, prod_repo, link_repo = _make_handler()
        product = _make_product(name="Old", sku="OLD", base_price=10.0, current_price=10.0)
        prod_repo.find_by_id.return_value = product

        link = MagicMock(product_id=uuid4())
        ext = _make_external_product(title="New Name", price=25.0)

        c, u = await handler._update_existing(link, ext, variant_price=25.0)
        assert c == 0
        assert u == 1
        # Platform-owned fields only: the title and the list price
        prod_repo.update.assert_awaited_once_with(product, name="New Name", base_price=25.0)
        link_repo.update_prices.assert_awaited_once_with(link, external_price=25.0, external_compare_at_price=None)

    @pytest.mark.asyncio
    async def test_skips_when_product_not_found(self):
        handler, _db, prod_repo, link_repo = _make_handler()
        prod_repo.find_by_id.return_value = None

        link = MagicMock(product_id=uuid4())
        ext = _make_external_product()

        c, u = await handler._update_existing(link, ext)
        assert c == 0
        assert u == 0
        prod_repo.update.assert_not_awaited()
        link_repo.update_prices.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_leaves_ssp_owned_fields_alone(self):
        """current_price belongs to the pricing engine, a SKU that is set to the merchant."""
        handler, _db, prod_repo, link_repo = _make_handler()
        product = _make_product(name="Widget", sku="MERCHANT-SKU", base_price=19.99, current_price=24.99)
        prod_repo.find_by_id.return_value = product

        link = MagicMock(product_id=uuid4())
        ext = _make_external_product(title="Widget", sku="PLATFORM-SKU", price=19.99)

        c, u = await handler._update_existing(link, ext, variant_price=19.99)

        assert (c, u) == (0, 1)
        prod_repo.update.assert_not_awaited()  # nothing the platform owns has changed
        assert product.current_price == 24.99
        assert product.sku == "MERCHANT-SKU"
        link_repo.update_prices.assert_awaited_once_with(link, external_price=19.99, external_compare_at_price=None)

    @pytest.mark.asyncio
    async def test_fills_in_a_blank_sku(self):
        handler, _db, prod_repo, _link_repo = _make_handler()
        product = _make_product(name="Widget", sku=None, base_price=19.99)
        prod_repo.find_by_id.return_value = product

        ext = _make_external_product(title="Widget", sku="PLATFORM-SKU", price=19.99)

        await handler._update_existing(MagicMock(product_id=uuid4()), ext, variant_price=19.99)

        prod_repo.update.assert_awaited_once_with(product, sku="PLATFORM-SKU")

    @pytest.mark.asyncio
    async def test_reenables_sync_on_the_link(self):
        """303.02: a variant that is back on the platform gets its link switched on again."""
        handler, _db, prod_repo, _link_repo = _make_handler()
        prod_repo.find_by_id.return_value = _make_product()

        link = MagicMock(product_id=uuid4(), sync_enabled=False)

        await handler._update_existing(link, _make_external_product(), variant_price=19.99)

        assert link.sync_enabled is True


class TestCreateOrLink:
    @pytest.mark.asyncio
    async def test_links_sibling_variant_to_existing_product(self):
        """When another variant of the same product already exists, link to it."""
        handler, _db, prod_repo, link_repo = _make_handler()
        sibling = MagicMock(product_id=uuid4())
        link_repo.find_any_by_external_product.return_value = sibling

        integration = _make_integration()
        ext = _make_external_product(id="ext-1")

        c, u = await handler._create_or_link(
            integration,
            ext,
            variant_id="var-2",
            variant_sku="SKU-2",
            variant_price=30.0,
        )
        assert c == 0
        assert u == 1  # counted as update since product existed
        link_repo.find_any_by_external_product.assert_awaited_once_with(integration.id, "ext-1")
        link_repo.create.assert_awaited_once_with(
            product_id=sibling.product_id,
            integration_id=integration.id,
            external_product_id="ext-1",
            external_variant_id="var-2",
            external_price=30.0,
            external_compare_at_price=None,
            sync_enabled=True,
        )
        prod_repo.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_creates_new_product_and_link(self):
        handler, _db, prod_repo, link_repo = _make_handler()
        link_repo.find_any_by_external_product.return_value = None
        new_product = MagicMock(id=uuid4())
        prod_repo.create.return_value = new_product

        integration = _make_integration()
        ext = _make_external_product(price=30.0)

        c, u = await handler._create_or_link(
            integration,
            ext,
            variant_id=None,
            variant_sku=None,
            variant_price=30.0,
        )
        assert c == 1
        assert u == 0
        prod_repo.create.assert_awaited_once_with(
            user_id=integration.user_id,
            name="Widget",
            sku="SHOPIFY-ext-1",
            base_price=30.0,
            current_price=30.0,
        )
        link_repo.create.assert_awaited_once_with(
            product_id=new_product.id,
            integration_id=integration.id,
            external_product_id="ext-1",
            external_variant_id=None,
            external_price=30.0,
            external_compare_at_price=None,
            sync_enabled=True,
        )

    @pytest.mark.asyncio
    async def test_uses_variant_id_when_available(self):
        handler, _db, prod_repo, link_repo = _make_handler()
        link_repo.find_any_by_external_product.return_value = None
        new_product = MagicMock(id=uuid4())
        prod_repo.create.return_value = new_product

        integration = _make_integration()
        ext = _make_external_product(variants=[_make_variant("var-1", price=19.99)])

        await handler._create_or_link(
            integration,
            ext,
            variant_id="var-1",
            variant_sku=None,
            variant_price=19.99,
        )
        call_kw = link_repo.create.call_args[1]
        assert call_kw["external_variant_id"] == "var-1"
        # No SKU on the variant: one is derived from the variant, not from the product
        assert prod_repo.create.await_args.kwargs["sku"] == "SHOPIFY-var-1"

    @pytest.mark.asyncio
    async def test_new_product_takes_the_variant_sku(self):
        handler, _db, prod_repo, link_repo = _make_handler()
        link_repo.find_any_by_external_product.return_value = None
        prod_repo.create.return_value = MagicMock(id=uuid4())

        await handler._create_or_link(
            _make_integration(),
            _make_external_product(sku="PRODUCT-SKU"),
            variant_id="var-1",
            variant_sku="VARIANT-SKU",
            variant_price=19.99,
        )

        assert prod_repo.create.await_args.kwargs["sku"] == "VARIANT-SKU"

    @pytest.mark.asyncio
    async def test_adopts_an_unlinked_product_with_the_same_sku(self):
        """BUG-324 (fixed 2026-12-11): the merchant's product with the variant's SKU and no
        active link to this store is linked, through the update path, instead of a second
        product that uq_products_user_id_sku would reject. (Replaces
        test_never_matches_products_by_sku, which pinned the old rule.)

        Round 2b (2026-12-11, workers-r2-1 / missed-1): only by a handler made with
        adopt_by_sku=True, and only for a product without an active link to another store.
        This test pinned the adoption by every sync; see
        test_a_routine_sync_does_not_adopt_a_product_by_sku."""
        handler, _db, prod_repo, link_repo = _make_handler(adopt_by_sku=True)
        handler._active_link_to_another_store = AsyncMock(return_value=None)
        link_repo.find_any_by_external_product.return_value = None
        sku_owner = _make_product(sku="SHARED-SKU", name="Old name", base_price=10.0)
        prod_repo.find_by_sku.return_value = sku_owner
        prod_repo.find_by_id.return_value = sku_owner
        link_repo.find_active_for_product.return_value = None
        new_link = MagicMock(product_id=sku_owner.id, sync_enabled=True)
        link_repo.create.return_value = new_link
        integration = _make_integration()

        result = await handler._create_or_link(
            integration,
            _make_external_product(title="Widget", sku="SHARED-SKU"),
            variant_id="var-1",
            variant_sku="SHARED-SKU",
            variant_price=19.99,
            variant_compare_at_price=24.99,
        )

        assert result == (0, 1)  # an existing product: counted as updated
        prod_repo.find_by_sku.assert_awaited_once_with(integration.user_id, "SHARED-SKU")
        link_repo.find_active_for_product.assert_awaited_once_with(sku_owner.id, integration.id)
        handler._active_link_to_another_store.assert_awaited_once_with(sku_owner.id, integration.id)
        prod_repo.create.assert_not_awaited()
        link_repo.create.assert_awaited_once_with(
            product_id=sku_owner.id,
            integration_id=integration.id,
            external_product_id="ext-1",
            external_variant_id="var-1",
            external_price=19.99,
            external_compare_at_price=24.99,
            sync_enabled=True,
        )
        # The update path: the store's name and price on the product, the link's prices
        prod_repo.update.assert_awaited_once_with(sku_owner, name="Widget", base_price=19.99)
        link_repo.update_prices.assert_awaited_once()
        assert link_repo.update_prices.await_args.args[0] is new_link

    @pytest.mark.asyncio
    async def test_a_routine_sync_does_not_adopt_a_product_by_sku(self):
        """Round 2b (2026-12-11, workers-r2-1): the product may be one the merchant unlinked.
        The store product is skipped, with its reason; nothing is linked or created."""
        handler, _db, prod_repo, link_repo = _make_handler()
        handler._active_link_to_another_store = AsyncMock(return_value=None)
        link_repo.find_any_by_external_product.return_value = None
        prod_repo.find_by_sku.return_value = _make_product(sku="SHARED-SKU")
        link_repo.find_active_for_product.return_value = None

        with pytest.raises(ProductSkippedError) as skipped:
            await handler._create_or_link(
                _make_integration(),
                _make_external_product(sku="SHARED-SKU"),
                variant_id="var-1",
                variant_sku="SHARED-SKU",
                variant_price=19.99,
            )

        assert skipped.value.reason == SKIP_SKU_TAKEN
        prod_repo.create.assert_not_awaited()
        link_repo.create.assert_not_awaited()
        prod_repo.update.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_generated_woocommerce_sku_is_never_adopted(self):
        """Round 2b (2026-12-11, missed-1): "WOOCOMMERCE-var-1" was made from the store's id, not set by the
        merchant, and post ids repeat between sites.

        2026-12-21 (BUG-573, decided): this test used a Shopify store; a SKU made from a Shopify id
        may now adopt on the merchant's relink (tests/test_r3b_sync_a_handler.py)."""
        handler, _db, prod_repo, link_repo = _make_handler(adopt_by_sku=True)
        link_repo.find_any_by_external_product.return_value = None
        prod_repo.find_by_sku.return_value = _make_product(sku="WOOCOMMERCE-var-1")
        link_repo.find_active_for_product.return_value = None

        with pytest.raises(ProductSkippedError) as skipped:
            await handler._create_or_link(
                _make_integration(platform=EcommercePlatform.WOOCOMMERCE),
                _make_external_product(sku=None),
                variant_id="var-1",
                variant_sku=None,
                variant_price=19.99,
            )

        assert skipped.value.reason == SKIP_GENERATED_SKU_TAKEN
        prod_repo.find_by_sku.assert_awaited_once()
        assert prod_repo.find_by_sku.await_args.args[1] == "WOOCOMMERCE-var-1"
        link_repo.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_sku_whose_product_is_linked_to_another_item_of_the_store_is_an_error(self):
        handler, _db, prod_repo, link_repo = _make_handler()
        link_repo.find_any_by_external_product.return_value = None
        sku_owner = _make_product(sku="SHARED-SKU")
        prod_repo.find_by_sku.return_value = sku_owner
        link_repo.find_active_for_product.return_value = MagicMock(external_product_id="ext-9")

        with pytest.raises(SyncError, match="SHARED-SKU"):
            await handler._create_or_link(
                _make_integration(),
                _make_external_product(sku="SHARED-SKU"),
                variant_id="var-1",
                variant_sku="SHARED-SKU",
                variant_price=19.99,
            )

        prod_repo.create.assert_not_awaited()
        link_repo.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_sibling_variant_wins_over_a_sku_match(self):
        """Variants of one store product stay on one product, whatever their SKUs say."""
        handler, _db, prod_repo, link_repo = _make_handler()
        sibling = MagicMock(product_id=uuid4())
        link_repo.find_any_by_external_product.return_value = sibling
        prod_repo.find_by_sku.return_value = _make_product(sku="SHARED-SKU")

        await handler._create_or_link(
            _make_integration(),
            _make_external_product(),
            variant_id="var-2",
            variant_sku="SHARED-SKU",
            variant_price=30.0,
        )

        assert link_repo.create.await_args.kwargs["product_id"] == sibling.product_id
        prod_repo.find_by_sku.assert_not_awaited()


class TestSyncAllProducts:
    @pytest.mark.asyncio
    async def test_single_page_sync(self):
        handler, db, _prod_repo, link_repo = _make_handler()
        ext = _make_external_product(id="ext-1")
        sync_result = _make_sync_result(products=[ext], has_more=False)

        mock_service = _make_service(sync_result)

        # Mock upsert
        handler.upsert_product = AsyncMock(return_value=(1, 0))
        link_repo.disable_missing.return_value = 0

        with patch.object(ProductSyncHandler, "get_service", return_value=mock_service):
            with patch.object(handler_module, "decrypt_token", return_value="token") as decrypt:
                integration = _make_integration()
                c, u, _d = await handler.sync_all_products(integration, "full")

        assert c == 1
        assert u == 0
        decrypt.assert_called_once_with("enc-token")
        mock_service.fetch_products.assert_awaited_once_with(
            store_url="myshop.myshopify.com",
            access_token="token",
            cursor=None,
            limit=100,
        )
        handler.upsert_product.assert_awaited_once_with(integration, ext)
        # One commit for the page: it carries the upserts and the cursor
        db.add.assert_called_once_with(integration)
        db.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_follows_pages_and_commits_each(self):
        handler, db, _prod_repo, link_repo = _make_handler()
        first, second = _make_external_product(id="ext-1"), _make_external_product(id="ext-2")
        mock_service = _make_service(None)
        mock_service.fetch_products.side_effect = [
            _make_sync_result(products=[first], has_more=True, next_cursor="page-2"),
            _make_sync_result(products=[second], has_more=False),
        ]
        handler.upsert_product = AsyncMock(side_effect=[(1, 0), (0, 1)])
        link_repo.disable_missing.return_value = 0

        with patch.object(ProductSyncHandler, "get_service", return_value=mock_service):
            with patch.object(handler_module, "decrypt_token", return_value="token"):
                integration = _make_integration()
                result = await handler.sync_all_products(integration, "full")

        assert result == (1, 1, 0)
        assert [call.kwargs["cursor"] for call in mock_service.fetch_products.await_args_list] == [None, "page-2"]
        assert db.commit.await_count == 2
        assert integration.sync_cursor is None  # the last page has no next cursor

    @pytest.mark.asyncio
    async def test_raises_on_fetch_failure(self):
        """2026-12-21: with a fixed text (FETCH_FAILED_MESSAGE); it was "Failed to fetch products: <client's error>"."""
        handler, _db, _prod_repo, link_repo = _make_handler()
        sync_result = _make_sync_result(success=False, error="Network error")

        mock_service = _make_service(sync_result)

        with patch.object(ProductSyncHandler, "get_service", return_value=mock_service):
            with patch.object(handler_module, "decrypt_token", return_value="token"):
                integration = _make_integration()
                with pytest.raises(SyncError) as raised:
                    await handler.sync_all_products(integration, "full")

        assert str(raised.value) == handler_module.FETCH_FAILED_MESSAGE
        assert "Network error" not in str(raised.value)

        # A failed fetch must not be read as "the store is empty"
        link_repo.disable_missing.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_incremental_uses_cursor(self):
        handler, _db, _prod_repo, _link_repo = _make_handler()
        sync_result = _make_sync_result(products=[], has_more=False)

        mock_service = _make_service(sync_result)

        with patch.object(ProductSyncHandler, "get_service", return_value=mock_service):
            with patch.object(handler_module, "decrypt_token", return_value="token"):
                integration = _make_integration(sync_cursor="page-2")
                await handler.sync_all_products(integration, "incremental")

        # Verify cursor was passed
        call_kw = mock_service.fetch_products.call_args[1]
        assert call_kw["cursor"] == "page-2"

    @pytest.mark.asyncio
    async def test_full_sync_handles_deletions(self):
        handler, _db, _prod_repo, link_repo = _make_handler()
        ext = _make_external_product(id="ext-1")
        sync_result = _make_sync_result(products=[ext], has_more=False)

        mock_service = _make_service(sync_result)
        handler.upsert_product = AsyncMock(return_value=(1, 0))
        link_repo.disable_missing.return_value = 2

        with patch.object(ProductSyncHandler, "get_service", return_value=mock_service):
            with patch.object(handler_module, "decrypt_token", return_value="token"):
                integration = _make_integration()
                _c, _u, d = await handler.sync_all_products(integration, "full")

        assert d == 2
        link_repo.disable_missing.assert_awaited_once_with(integration.id, {("ext-1", None)})

    @pytest.mark.asyncio
    async def test_full_sync_reports_every_variant_it_saw(self):
        """Deletion detection is per variant: a variant missing from this set gets disabled."""
        handler, _db, _prod_repo, link_repo = _make_handler()
        with_variants = _make_external_product(
            id="ext-1",
            variants=[_make_variant("var-1", price=10.0), _make_variant("var-2", price=12.0)],
        )
        without_variants = _make_external_product(id="ext-2")
        sync_result = _make_sync_result(products=[with_variants, without_variants], has_more=False)

        mock_service = _make_service(sync_result)
        handler.upsert_product = AsyncMock(return_value=(0, 1))
        link_repo.disable_missing.return_value = 0

        with patch.object(ProductSyncHandler, "get_service", return_value=mock_service):
            with patch.object(handler_module, "decrypt_token", return_value="token"):
                integration = _make_integration()
                await handler.sync_all_products(integration, "full")

        link_repo.disable_missing.assert_awaited_once_with(
            integration.id,
            {("ext-1", "var-1"), ("ext-1", "var-2"), ("ext-2", None)},
        )

    @pytest.mark.asyncio
    async def test_incremental_skips_deletions(self):
        handler, _db, _prod_repo, link_repo = _make_handler()
        sync_result = _make_sync_result(products=[], has_more=False)

        mock_service = _make_service(sync_result)

        with patch.object(ProductSyncHandler, "get_service", return_value=mock_service):
            with patch.object(handler_module, "decrypt_token", return_value="token"):
                integration = _make_integration()
                _c, _u, d = await handler.sync_all_products(integration, "incremental")

        assert d == 0
        link_repo.disable_missing.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_full_sync_that_fetches_nothing_fails_instead_of_unlinking(self):
        """An empty full fetch with linked products is a bad fetch, not an empty store."""
        handler, _db, _prod_repo, link_repo = _make_handler()
        mock_service = _make_service(_make_sync_result(products=[], has_more=False))
        handler.upsert_product = AsyncMock()
        link_repo.count_active.return_value = 490

        with patch.object(ProductSyncHandler, "get_service", return_value=mock_service):
            with patch.object(handler_module, "decrypt_token", return_value="token"):
                integration = _make_integration()
                with pytest.raises(SyncError, match="returned no products, but 490 products are linked"):
                    await handler.sync_all_products(integration, "full")

        link_repo.count_active.assert_awaited_once_with(integration.id)
        link_repo.disable_missing.assert_not_awaited()
        handler.upsert_product.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_full_sync_of_an_empty_store_with_no_links_succeeds(self):
        handler, _db, _prod_repo, link_repo = _make_handler()
        mock_service = _make_service(_make_sync_result(products=[], has_more=False))
        link_repo.count_active.return_value = 0

        with patch.object(ProductSyncHandler, "get_service", return_value=mock_service):
            with patch.object(handler_module, "decrypt_token", return_value="token"):
                result = await handler.sync_all_products(_make_integration(), "full")

        assert result == (0, 0, 0)
        link_repo.disable_missing.assert_not_awaited()

    # ── Paging that does not end (fixed 2026-12-11) ──────────────

    @pytest.mark.asyncio
    async def test_a_store_that_answers_the_same_page_again_stops_the_sync(self):
        """A cursor the store does not advance would page forever, one commit per page."""
        handler, db, _prod_repo, link_repo = _make_handler()
        page = _make_sync_result(products=[_make_external_product(id="ext-1")], has_more=True, next_cursor="page-2")
        mock_service = _make_service(None)
        mock_service.fetch_products.side_effect = [page, page, page, page]  # runs out if the sync never stops
        handler.upsert_product = AsyncMock(return_value=(0, 1))

        with patch.object(ProductSyncHandler, "get_service", return_value=mock_service):
            with patch.object(handler_module, "decrypt_token", return_value="token"):
                with pytest.raises(SyncError, match="same products"):
                    await handler.sync_all_products(_make_integration(), "full")

        assert mock_service.fetch_products.await_count == 2
        assert handler.upsert_product.await_count == 1  # the repeated page is not upserted again
        assert db.commit.await_count == 1
        link_repo.disable_missing.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_paging_stops_after_max_sync_pages(self, monkeypatch):
        handler, db, _prod_repo, link_repo = _make_handler()
        monkeypatch.setattr(handler_module, "MAX_SYNC_PAGES", 3, raising=False)
        pages = [
            _make_sync_result(
                products=[_make_external_product(id=f"ext-{n}")], has_more=True, next_cursor=f"page-{n + 1}"
            )
            for n in range(1, 6)
        ]
        mock_service = _make_service(None)
        mock_service.fetch_products.side_effect = pages
        handler.upsert_product = AsyncMock(return_value=(1, 0))

        with patch.object(ProductSyncHandler, "get_service", return_value=mock_service):
            with patch.object(handler_module, "decrypt_token", return_value="token"):
                with pytest.raises(SyncError, match="3 pages"):
                    await handler.sync_all_products(_make_integration(), "full")

        assert mock_service.fetch_products.await_count == 3
        assert db.commit.await_count == 3  # what was fetched is kept
        link_repo.disable_missing.assert_not_awaited()  # a sync that did not finish unlinks nothing

    def test_the_page_limit_covers_large_stores(self):
        assert handler_module.MAX_SYNC_PAGES * 100 >= 100_000

    # ── Unlinking most of a store (fixed 2026-12-11) ─────────────

    @staticmethod
    async def _full_sync(handler, seen, active, **kwargs):
        """A one-page full sync that sees products `seen` while `active` links are active."""
        products = [_make_external_product(id=external_id) for external_id in seen]
        handler.upsert_product = AsyncMock(return_value=(0, 1))
        handler.link_repo.find_active_by_integration.return_value = _make_links((id_, None) for id_ in active)
        handler.link_repo.disable_missing.return_value = len(set(active) - set(seen))
        mock_service = _make_service(_make_sync_result(products=products, has_more=False))
        with patch.object(ProductSyncHandler, "get_service", return_value=mock_service):
            with patch.object(handler_module, "decrypt_token", return_value="token"):
                return await handler.sync_all_products(_make_integration(), "full", **kwargs)

    @pytest.mark.asyncio
    async def test_a_sync_that_would_unlink_most_of_the_store_unlinks_nothing(self):
        """490 linked, 40 fetched: far more likely a bad fetch (wrong scope, a filter) than a store that lost 450."""
        handler, _db, _prod_repo, link_repo = _make_handler()
        active = [f"ext-{n}" for n in range(490)]

        with pytest.raises(SyncError, match="450 of the 490"):
            await self._full_sync(handler, seen=active[:40], active=active)

        link_repo.disable_missing.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_few_missing_products_are_unlinked(self):
        handler, _db, _prod_repo, link_repo = _make_handler()
        active = [f"ext-{n}" for n in range(12)]

        result = await self._full_sync(handler, seen=active[2:], active=active)  # 2 of 12 gone

        assert result[2] == 2
        link_repo.disable_missing.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_up_to_ten_missing_products_are_unlinked_even_from_a_small_store(self):
        handler, _db, _prod_repo, link_repo = _make_handler()
        active = [f"ext-{n}" for n in range(12)]

        result = await self._full_sync(handler, seen=active[10:], active=active)  # 10 of 12

        assert result[2] == 10
        link_repo.disable_missing.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_eleven_missing_products_that_are_more_than_half_are_not_unlinked(self):
        handler, _db, _prod_repo, link_repo = _make_handler()
        active = [f"ext-{n}" for n in range(21)]

        with pytest.raises(SyncError, match="11 of the 21"):
            await self._full_sync(handler, seen=active[11:], active=active)

        link_repo.disable_missing.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_large_unlink_that_is_not_most_of_the_store_goes_ahead(self):
        handler, _db, _prod_repo, link_repo = _make_handler()
        active = [f"ext-{n}" for n in range(60)]

        result = await self._full_sync(handler, seen=active[30:], active=active)  # 30 of 60: half, not more

        assert result[2] == 30
        link_repo.disable_missing.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_a_large_unlink_goes_ahead_on_the_merchants_word(self):
        """BUG-574; tests/test_sync_unlinks_what_is_gone.py runs whole syncs."""
        handler, db, _prod_repo, link_repo = _make_handler()
        # The notes in the store's settings (replaced_products): a store without any
        db.execute.return_value = MagicMock(scalar=MagicMock(return_value=None))
        active = [f"ext-{n}" for n in range(490)]

        result = await self._full_sync(handler, seen=active[:40], active=active, confirm_missing=450)

        assert result[2] == 450
        link_repo.disable_missing.assert_awaited_once()


class TestUpsertProducts:
    """The chunk path: sync_tasks fetches a page itself and hands the products over."""

    @pytest.mark.asyncio
    async def test_upserts_each_product_and_sums_counts(self):
        handler, db, _prod_repo, link_repo = _make_handler()
        handler.upsert_product = AsyncMock(side_effect=[(1, 0), (0, 2)])
        integration = _make_integration()
        products = [_make_external_product(id="ext-1"), _make_external_product(id="ext-2")]

        result = await handler.upsert_products(integration, products)

        assert result == (1, 2, 0)
        assert [call.args for call in handler.upsert_product.await_args_list] == [
            (integration, products[0]),
            (integration, products[1]),
        ]
        # A chunk never deletes (it sees one page only) and leaves the commit to the task
        link_repo.disable_missing.assert_not_awaited()
        db.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_one_failing_product_does_not_abort_the_chunk(self):
        """A failing product costs that product only: its SAVEPOINT is rolled back, the others are kept.

        On a real session that includes a database error such as a failed flush (BUG-324,
        fixed 2026-12-11): see tests/test_product_sync_real_session.py.
        """
        handler, db, _prod_repo, _link_repo = _make_handler()
        handler.upsert_product = AsyncMock(side_effect=[(1, 0), RuntimeError("bad product"), (0, 1)])
        products = [_make_external_product(id=f"ext-{n}") for n in (1, 2, 3)]

        result = await handler.upsert_products(_make_integration(), products)

        assert result == (1, 1, 0)
        assert handler.upsert_product.await_count == 3
        assert db.savepoints == ["released", "rolled back", "released"]

    @pytest.mark.asyncio
    async def test_each_product_gets_a_savepoint_of_its_own(self):
        handler, db, _prod_repo, _link_repo = _make_handler()
        handler.upsert_product = AsyncMock(return_value=(1, 0))

        await handler.upsert_products(_make_integration(), [_make_external_product(id=f"ext-{n}") for n in (1, 2)])

        assert db.begin_nested.call_count == 2
        assert db.savepoints == ["released", "released"]

    @pytest.mark.asyncio
    async def test_empty_chunk(self):
        handler, _db, _prod_repo, _link_repo = _make_handler()
        handler.upsert_product = AsyncMock()

        result = await handler.upsert_products(_make_integration(), [])

        assert result == (0, 0, 0)
        handler.upsert_product.assert_not_awaited()
