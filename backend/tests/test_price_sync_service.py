# backend/tests/test_price_sync_service.py
"""
Comprehensive tests for PriceSyncService — fetches and syncs live prices
from connected e-commerce platforms (Shopify, WooCommerce).

Tests cover:
- Initialization
- get_live_price (orchestration, error handling)
- sync_product_price (update logic, no-op paths, the price_update event of a change,
  its PriceHistory row)
- _get_active_link (DB query for active integration)
- _fetch_from_platform (platform routing)
- _fetch_shopify_price (Shopify service delegation)
- _fetch_woocommerce_price (WooCommerce service delegation)

PATCHED (2026-11-30): sections 6 and 7 follow the BUG-053 fix (2026-03-22):
the platform services are built without arguments, the stored token is
decrypted, and the price is read from fetch_single_product() - the tests still
mocked get_product_price(), a method the services never had. The service
doubles are now autospecs of the real EcommerceService interface, so a call the
real services would reject fails here as well.
The module-level sys.modules stubs are gone too: they were never removed and
replaced models.integration.Integration / ProductIntegrationLink for every
test module collected afterwards.

PATCHED (2026-12-11, audit-r2-2): _get_active_link orders the links by created_at,
then id; the fake link has those attributes and the statement test checks the
ORDER BY (tests/test_r2b_push_sync_link_choice.py runs the query on SQLite).
"""

import importlib
import sys
from decimal import Decimal
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch
from uuid import uuid4

import pytest
from cryptography.fernet import InvalidToken
from sqlalchemy.dialects import postgresql

# ---------------------------------------------------------------------------
# Real imports, without leaving services.integration.* behind: other test
# modules stub or re-import those modules while they are collected, so for
# them this file puts sys.modules back the way it found it.
# ---------------------------------------------------------------------------


def _forget_modules_loaded_since(preloaded: set[str]) -> None:
    for name in set(sys.modules) - preloaded:
        if name.startswith("services.integration."):
            module = sys.modules.pop(name)
            parent, _, child = name.rpartition(".")
            if getattr(sys.modules.get(parent), child, None) is module:
                delattr(sys.modules[parent], child)


_preloaded = set(sys.modules)

import services.pricing.price_sync_service as price_sync_module
from models.integration import IntegrationStatus
from services.integration.base import EcommerceService
from services.integration.schemas import ExternalProduct, ExternalProductVariant
from services.pricing.price_sync_service import PriceSyncService

_forget_modules_loaded_since(_preloaded)


# Fake model classes with class-level attrs for SQLAlchemy .join()/.where()
class _FakeIntegration:
    id = MagicMock()
    user_id = MagicMock()
    status = MagicMock()


class _FakeProductLink:
    id = MagicMock()
    integration_id = MagicMock()
    product_id = MagicMock()
    sync_enabled = MagicMock()
    created_at = MagicMock()  # audit-r2-2 (2026-12-11): the statement orders by created_at, then id


# ============================================================
# Helpers
# ============================================================

PRODUCT_ID = uuid4()
USER_ID = uuid4()
STORE_URL = "https://test-store.myshopify.com"
ENCRYPTED_TOKEN = "gAAAAA-encrypted-token"
ACCESS_TOKEN = "shpat-decrypted-token"


def make_mock_db(product=None):
    """product: the one the database has, for a change of its price."""
    db = AsyncMock()
    db.execute = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.refresh = AsyncMock()
    db.get = AsyncMock(return_value=product)
    return db


def make_product(
    id=None,
    name="Test Product",
    current_price=Decimal("100.00"),
):
    p = MagicMock()
    p.id = id or PRODUCT_ID
    p.user_id = USER_ID
    p.name = name
    p.current_price = current_price
    return p


def make_link(
    external_product_id="ext-123",
    external_variant_id="var-456",
    integration_id=None,
):
    link = MagicMock()
    link.external_product_id = external_product_id
    link.external_variant_id = external_variant_id
    link.integration_id = integration_id or uuid4()
    return link


def make_integration(platform="shopify", status="active"):
    integ = MagicMock()
    integ.platform = platform
    integ.status = status
    integ.id = uuid4()
    integ.store_url = STORE_URL
    integ.access_token_encrypted = ENCRYPTED_TOKEN
    return integ


def make_external_product(price=None, variants=None, id="ext-123"):
    """What fetch_single_product() returns for a product that exists on the platform."""
    return ExternalProduct(id=id, title="Test Product", price=price, variants=variants)


def make_variant(id, price):
    return ExternalProductVariant(id=id, title=f"Variant {id}", price=price)


@pytest.fixture(autouse=True)
def price_updates(monkeypatch):
    """The price_update events sent, in order with "commit" for each commit of the test's
    session (see make_mock_db). core.websocket's helper is replaced: nothing reaches Redis."""
    log = []

    async def broadcast_price_update(product_id, data, user_id):
        log.append((product_id, data, user_id))

    monkeypatch.setattr(importlib.import_module("core.websocket"), "broadcast_price_update", broadcast_price_update)
    return log


@pytest.fixture
def platform(monkeypatch):
    """Doubles for what _fetch_*_price imports when it runs.

    decrypt_token and the two platform service classes are imported inside the
    methods, so they are swapped at their source modules for the duration of one
    test. The services are autospecs of EcommerceService: a method the real
    services do not have, or arguments fetch_single_product() does not take,
    raise here exactly like they would in production (that was BUG-053).
    """
    doubles = SimpleNamespace(
        decrypt_token=MagicMock(name="decrypt_token", return_value=ACCESS_TOKEN),
        shopify=create_autospec(EcommerceService, instance=True),
        woocommerce=create_autospec(EcommerceService, instance=True),
    )
    doubles.shopify_cls = MagicMock(name="ShopifyService", return_value=doubles.shopify)
    doubles.woocommerce_cls = MagicMock(name="WooCommerceService", return_value=doubles.woocommerce)

    stand_ins = {
        "core.encryption": {"decrypt_token": doubles.decrypt_token},
        "services.integration.shopify_service": {"ShopifyService": doubles.shopify_cls},
        "services.integration.woocommerce_service": {"WooCommerceService": doubles.woocommerce_cls},
    }
    for module_name, attributes in stand_ins.items():
        module = ModuleType(module_name)
        vars(module).update(attributes)
        monkeypatch.setitem(sys.modules, module_name, module)
    return doubles


# ============================================================
# 1. Initialization
# ============================================================


class TestPriceSyncServiceInit:
    def test_stores_db(self):
        db = make_mock_db()
        svc = PriceSyncService(db)
        assert svc.db is db


# ============================================================
# 2. get_live_price
# ============================================================


class TestGetLivePrice:
    @pytest.mark.asyncio
    async def test_returns_live_price(self):
        db = make_mock_db()
        svc = PriceSyncService(db)

        link = make_link()
        integ = make_integration(platform="shopify")
        svc._get_active_link = AsyncMock(return_value=(link, integ))
        svc._fetch_from_platform = AsyncMock(return_value=Decimal("99.99"))

        result = await svc.get_live_price(make_product(), USER_ID)
        assert result == Decimal("99.99")

    @pytest.mark.asyncio
    async def test_returns_none_when_no_link(self):
        db = make_mock_db()
        svc = PriceSyncService(db)
        svc._get_active_link = AsyncMock(return_value=(None, None))

        result = await svc.get_live_price(make_product(), USER_ID)
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_fetch_returns_none(self):
        db = make_mock_db()
        svc = PriceSyncService(db)

        link = make_link()
        integ = make_integration()
        svc._get_active_link = AsyncMock(return_value=(link, integ))
        svc._fetch_from_platform = AsyncMock(return_value=None)

        result = await svc.get_live_price(make_product(), USER_ID)
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_on_exception(self):
        db = make_mock_db()
        svc = PriceSyncService(db)
        svc._get_active_link = AsyncMock(side_effect=Exception("connection failed"))

        result = await svc.get_live_price(make_product(), USER_ID)
        assert result is None

    @pytest.mark.asyncio
    async def test_calls_get_active_link_with_correct_args(self):
        db = make_mock_db()
        svc = PriceSyncService(db)

        product = make_product()
        svc._get_active_link = AsyncMock(return_value=(None, None))

        await svc.get_live_price(product, USER_ID)
        svc._get_active_link.assert_awaited_once_with(product.id, USER_ID)

    @pytest.mark.asyncio
    async def test_calls_fetch_from_platform(self):
        db = make_mock_db()
        svc = PriceSyncService(db)

        link = make_link()
        integ = make_integration()
        svc._get_active_link = AsyncMock(return_value=(link, integ))
        svc._fetch_from_platform = AsyncMock(return_value=Decimal("50"))

        await svc.get_live_price(make_product(), USER_ID)
        svc._fetch_from_platform.assert_awaited_once_with(link, integ)

    @pytest.mark.asyncio
    async def test_returns_none_when_stored_token_cannot_be_decrypted(self, platform):
        """Bug 313.01: a token encrypted with another ENCRYPTION_KEY means "no live price", not a crash."""
        db = make_mock_db()
        svc = PriceSyncService(db)
        platform.decrypt_token.side_effect = InvalidToken

        svc._get_active_link = AsyncMock(return_value=(make_link(), make_integration(platform="shopify")))

        result = await svc.get_live_price(make_product(), USER_ID)
        assert result is None
        platform.decrypt_token.assert_called_once_with(ENCRYPTED_TOKEN)
        platform.shopify.fetch_single_product.assert_not_awaited()


# ============================================================
# 3. sync_product_price
# ============================================================


class TestSyncProductPrice:
    @pytest.mark.asyncio
    async def test_updates_when_price_differs(self):
        product = make_product(current_price=Decimal("100"))
        db = make_mock_db(product)
        svc = PriceSyncService(db)

        svc.get_live_price = AsyncMock(return_value=Decimal("110"))

        result = await svc.sync_product_price(product, USER_ID)
        assert result is True
        assert product.current_price == Decimal("110")
        # The product and, since 2026-12-11 (BUG-338), the PriceHistory row of the change
        # (more in tests/test_price_audit_rows.py).
        product_added, row = (call.args[0] for call in db.add.call_args_list)
        assert product_added is product
        assert (row.user_id, row.product_id, row.old_price, row.new_price, row.change_reason) == (
            USER_ID,
            PRODUCT_ID,
            Decimal("100.00"),
            Decimal("110.00"),
            "sync",
        )
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(product)

    @pytest.mark.asyncio
    async def test_no_update_when_prices_match(self):
        db = make_mock_db()
        svc = PriceSyncService(db)

        product = make_product(current_price=Decimal("100"))
        svc.get_live_price = AsyncMock(return_value=Decimal("100"))

        result = await svc.sync_product_price(product, USER_ID)
        assert result is False
        db.add.assert_not_called()
        db.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_returns_false_when_no_live_price(self):
        db = make_mock_db()
        svc = PriceSyncService(db)
        svc.get_live_price = AsyncMock(return_value=None)

        result = await svc.sync_product_price(make_product(), USER_ID)
        assert result is False

    @pytest.mark.asyncio
    async def test_updates_product_object_in_place(self):
        product = make_product(current_price=Decimal("50"))
        svc = PriceSyncService(make_mock_db(product))

        svc.get_live_price = AsyncMock(return_value=Decimal("75"))

        await svc.sync_product_price(product, USER_ID)
        assert product.current_price == Decimal("75")

    @pytest.mark.asyncio
    async def test_commits_and_refreshes(self):
        product = make_product(current_price=Decimal("100"))
        db = make_mock_db(product)
        svc = PriceSyncService(db)

        svc.get_live_price = AsyncMock(return_value=Decimal("95"))

        await svc.sync_product_price(product, USER_ID)
        db.commit.assert_awaited_once()
        db.refresh.assert_awaited_once_with(product)

    @pytest.mark.asyncio
    async def test_a_synced_price_sends_one_price_update_after_the_commit(self, price_updates):
        product = make_product(current_price=Decimal("100.00"))
        db = make_mock_db(product)
        db.commit = AsyncMock(side_effect=lambda: price_updates.append("commit"))
        svc = PriceSyncService(db)

        svc.get_live_price = AsyncMock(return_value=Decimal("94.50"))

        await svc.sync_product_price(product, USER_ID)
        assert price_updates == [
            "commit",
            (
                str(PRODUCT_ID),
                {"current_price": 94.5, "previous_price": 100.0, "change_percent": -5.5, "recommendation_id": None},
                str(USER_ID),
            ),
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("live_price", [Decimal("100.00"), None])
    async def test_no_price_update_when_the_price_is_unchanged_or_unknown(self, price_updates, live_price):
        db = make_mock_db()
        svc = PriceSyncService(db)
        svc.get_live_price = AsyncMock(return_value=live_price)

        await svc.sync_product_price(make_product(current_price=Decimal("100.00")), USER_ID)
        assert price_updates == []


# ============================================================
# 4. _get_active_link
# ============================================================


class TestGetActiveLink:
    @pytest.mark.asyncio
    @patch.object(price_sync_module, "select")
    async def test_returns_link_and_integration(self, mock_select):
        _im = ModuleType("models.integration")
        _im.IntegrationStatus = IntegrationStatus
        _im.Integration = _FakeIntegration
        _im.ProductIntegrationLink = _FakeProductLink

        with patch.dict(sys.modules, {"models.integration": _im}):
            mock_chain = MagicMock()
            mock_chain.join.return_value = mock_chain
            mock_chain.where.return_value = mock_chain
            mock_select.return_value = mock_chain

            db = make_mock_db()
            link = make_link()
            integ = make_integration()
            mock_result = MagicMock()
            mock_result.first.return_value = (link, integ)
            db.execute.return_value = mock_result

            svc = PriceSyncService(db)
            result = await svc._get_active_link(PRODUCT_ID, USER_ID)
            assert result == (link, integ)

    @pytest.mark.asyncio
    @patch.object(price_sync_module, "select")
    async def test_returns_none_none_when_not_found(self, mock_select):
        _im = ModuleType("models.integration")
        _im.IntegrationStatus = IntegrationStatus
        _im.Integration = _FakeIntegration
        _im.ProductIntegrationLink = _FakeProductLink

        with patch.dict(sys.modules, {"models.integration": _im}):
            mock_chain = MagicMock()
            mock_chain.join.return_value = mock_chain
            mock_chain.where.return_value = mock_chain
            mock_select.return_value = mock_chain

            db = make_mock_db()
            mock_result = MagicMock()
            mock_result.first.return_value = None
            db.execute.return_value = mock_result

            svc = PriceSyncService(db)
            result = await svc._get_active_link(PRODUCT_ID, USER_ID)
            assert result == (None, None)

    @pytest.mark.asyncio
    async def test_statement_is_limited_to_the_users_enabled_link(self):
        """
        The statement itself, built by the real select() on the real models. The two
        tests above replace both, so neither would notice a missing condition, and
        the user condition is what keeps one merchant from reading another's link.

        The comparison is on the rendered SQL. The order of the conditions does not
        matter, but writing one differently (`sync_enabled.is_(True)`, the JOIN
        operands swapped) changes the text and means updating it here.
        """
        db = make_mock_db()
        mock_result = MagicMock()
        mock_result.first.return_value = None
        db.execute.return_value = mock_result

        assert await PriceSyncService(db)._get_active_link(PRODUCT_ID, USER_ID) == (None, None)

        db.execute.assert_awaited_once()
        statement = db.execute.await_args.args[0]
        compiled = statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        sql = " ".join(str(compiled).split())
        links, integrations = "product_integration_links", "integrations"
        assert f"{links} JOIN {integrations} ON {links}.integration_id = {integrations}.id" in sql
        conditions, _, order = sql.split(" WHERE ")[1].partition(" ORDER BY ")
        assert set(conditions.split(" AND ")) == {
            f"{links}.product_id = '{PRODUCT_ID}'",
            f"{integrations}.user_id = '{USER_ID}'",
            # A store in error counts for the choice, and then there is no live price (BUG-824).
            f"{integrations}.status IN ('ACTIVE', 'ERROR')",
            f"{links}.sync_enabled",
        }
        # audit-r2-2 (2026-12-11): the same link on every sync, the oldest. Without ORDER BY
        # the row order could change and current_price flipped between two variants' prices.
        assert order == f"{links}.created_at ASC, {links}.id ASC"


# ============================================================
# 5. _fetch_from_platform
# ============================================================


class TestFetchFromPlatform:
    @pytest.mark.asyncio
    async def test_routes_to_shopify(self):
        db = make_mock_db()
        svc = PriceSyncService(db)

        link = make_link()
        integ = make_integration(platform="shopify")
        svc._fetch_shopify_price = AsyncMock(return_value=Decimal("99"))

        result = await svc._fetch_from_platform(link, integ)
        assert result == Decimal("99")
        svc._fetch_shopify_price.assert_awaited_once_with(link, integ)

    @pytest.mark.asyncio
    async def test_routes_to_woocommerce(self):
        db = make_mock_db()
        svc = PriceSyncService(db)

        link = make_link()
        integ = make_integration(platform="woocommerce")
        svc._fetch_woocommerce_price = AsyncMock(return_value=Decimal("89"))

        result = await svc._fetch_from_platform(link, integ)
        assert result == Decimal("89")
        svc._fetch_woocommerce_price.assert_awaited_once_with(link, integ)

    @pytest.mark.asyncio
    async def test_unknown_platform_returns_none(self):
        db = make_mock_db()
        svc = PriceSyncService(db)

        link = make_link()
        integ = make_integration(platform="bigcommerce")

        result = await svc._fetch_from_platform(link, integ)
        assert result is None


# ============================================================
# 6. _fetch_shopify_price
# ============================================================


class TestFetchShopifyPrice:
    @pytest.mark.asyncio
    async def test_returns_price(self, platform):
        db = make_mock_db()
        svc = PriceSyncService(db)

        platform.shopify.fetch_single_product.return_value = make_external_product(
            variants=[make_variant("var-1", price=49.99)]
        )

        link = make_link(external_product_id="prod-1", external_variant_id="var-1")
        integ = make_integration(platform="shopify")

        result = await svc._fetch_shopify_price(link, integ)
        assert result == Decimal("49.99")

    @pytest.mark.asyncio
    async def test_returns_none_when_no_data(self, platform):
        db = make_mock_db()
        svc = PriceSyncService(db)

        platform.shopify.fetch_single_product.return_value = None

        link = make_link()
        integ = make_integration()

        result = await svc._fetch_shopify_price(link, integ)
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_product_has_no_price(self, platform):
        db = make_mock_db()
        svc = PriceSyncService(db)

        platform.shopify.fetch_single_product.return_value = make_external_product(price=None, variants=None)

        link = make_link()
        integ = make_integration()

        result = await svc._fetch_shopify_price(link, integ)
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_price_is_none(self, platform):
        """The linked variant exists but has no price: no guessing from the product-level price."""
        db = make_mock_db()
        svc = PriceSyncService(db)

        platform.shopify.fetch_single_product.return_value = make_external_product(
            price=10.0,
            variants=[make_variant("var-456", price=None)],
        )

        link = make_link(external_variant_id="var-456")
        integ = make_integration()

        result = await svc._fetch_shopify_price(link, integ)
        assert result is None

    @pytest.mark.asyncio
    async def test_fetches_product_with_decrypted_token(self, platform):
        """BUG-053: client built without arguments, real token, fetch_single_product()."""
        db = make_mock_db()
        svc = PriceSyncService(db)

        platform.shopify.fetch_single_product.return_value = make_external_product(price=10.0)

        link = make_link(external_product_id="p-abc", external_variant_id="v-xyz")
        integ = make_integration()

        await svc._fetch_shopify_price(link, integ)
        platform.shopify_cls.assert_called_once_with()
        platform.decrypt_token.assert_called_once_with(ENCRYPTED_TOKEN)
        platform.shopify.fetch_single_product.assert_awaited_once_with(
            store_url=STORE_URL,
            access_token=ACCESS_TOKEN,
            external_product_id="p-abc",
        )
        platform.woocommerce_cls.assert_not_called()

    @pytest.mark.asyncio
    async def test_uses_price_of_linked_variant(self, platform):
        """The link names one variant; its price counts, not a sibling's or the product's."""
        db = make_mock_db()
        svc = PriceSyncService(db)

        platform.shopify.fetch_single_product.return_value = make_external_product(
            price=10.0,
            variants=[make_variant("v-other", price=10.0), make_variant("v-xyz", price=12.5)],
        )

        link = make_link(external_product_id="p-abc", external_variant_id="v-xyz")
        integ = make_integration()

        result = await svc._fetch_shopify_price(link, integ)
        assert result == Decimal("12.5")

    @pytest.mark.asyncio
    async def test_falls_back_to_product_price_when_variant_is_not_listed(self, platform):
        db = make_mock_db()
        svc = PriceSyncService(db)

        platform.shopify.fetch_single_product.return_value = make_external_product(
            price=10.0,
            variants=[make_variant("v-other", price=11.0)],
        )

        link = make_link(external_variant_id="v-xyz")
        integ = make_integration()

        result = await svc._fetch_shopify_price(link, integ)
        assert result == Decimal("10.0")

    @pytest.mark.asyncio
    async def test_uses_product_price_when_link_has_no_variant(self, platform):
        db = make_mock_db()
        svc = PriceSyncService(db)

        platform.shopify.fetch_single_product.return_value = make_external_product(
            price=10.0,
            variants=[make_variant("v-other", price=11.0)],
        )

        link = make_link(external_variant_id=None)
        integ = make_integration()

        result = await svc._fetch_shopify_price(link, integ)
        assert result == Decimal("10.0")


# ============================================================
# 7. _fetch_woocommerce_price
# ============================================================


class TestFetchWooCommercePrice:
    @pytest.mark.asyncio
    async def test_returns_price(self, platform):
        db = make_mock_db()
        svc = PriceSyncService(db)

        platform.woocommerce.fetch_single_product.return_value = make_external_product(price=39.99)

        link = make_link(external_product_id="woo-123")
        integ = make_integration(platform="woocommerce")

        result = await svc._fetch_woocommerce_price(link, integ)
        assert result == Decimal("39.99")

    @pytest.mark.asyncio
    async def test_returns_none_when_no_data(self, platform):
        db = make_mock_db()
        svc = PriceSyncService(db)

        platform.woocommerce.fetch_single_product.return_value = None

        link = make_link()
        integ = make_integration()

        result = await svc._fetch_woocommerce_price(link, integ)
        assert result is None

    @pytest.mark.asyncio
    async def test_returns_none_when_price_is_none(self, platform):
        db = make_mock_db()
        svc = PriceSyncService(db)

        platform.woocommerce.fetch_single_product.return_value = make_external_product(price=None)

        link = make_link()
        integ = make_integration()

        result = await svc._fetch_woocommerce_price(link, integ)
        assert result is None

    @pytest.mark.asyncio
    async def test_passes_product_id_only(self, platform):
        """WooCommerce doesn't use variant ID."""
        db = make_mock_db()
        svc = PriceSyncService(db)

        platform.woocommerce.fetch_single_product.return_value = make_external_product(
            price=10.0,
            variants=[make_variant("var-456", price=99.0)],
        )

        link = make_link(external_product_id="woo-999", external_variant_id="var-456")
        integ = make_integration(platform="woocommerce")

        result = await svc._fetch_woocommerce_price(link, integ)
        platform.woocommerce_cls.assert_called_once_with()
        platform.decrypt_token.assert_called_once_with(ENCRYPTED_TOKEN)
        platform.woocommerce.fetch_single_product.assert_awaited_once_with(
            store_url=STORE_URL,
            access_token=ACCESS_TOKEN,
            external_product_id="woo-999",
        )
        platform.shopify_cls.assert_not_called()
        # ...and the product-level price is the answer even though the link names a variant
        assert result == Decimal("10.0")
