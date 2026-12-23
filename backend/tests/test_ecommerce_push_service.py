# backend/tests/test_ecommerce_push_service.py
"""
Comprehensive tests for EcommercePushService — pushes price updates
to connected e-commerce platforms (Shopify, WooCommerce).

Tests cover:
- Initialization
- push_price (orchestration, multi-platform aggregation)
- _get_service (per-instance platform clients)
- _push_to_platform (single platform push logic)

PATCHED (2026-02-22): Fixed mock patching bugs:
  - decrypt_token: patch at SERVICE_PATH (where imported), not source module.
  - ShopifyService/WooCommerceService: mock via _get_service instead of
    patching the class, because sys.modules stubs make EcommercePlatform
    a MagicMock, breaking enum comparisons inside _get_service.
  - Added setup_method to clear class-level _services cache between tests.

PATCHED (2026-11-30):
  - The service is imported for real. The sys.modules stubs this file used to
    install were never removed: in a full run they left core.encryption and
    the Shopify/WooCommerce service modules as MagicMocks for every test module
    collected later, and stubbing services.integration.base hid that the
    service could not be imported at all (PriceUpdateResult).
  - TestPushToPlatform is no longer skipped. It broke in the full suite because
    its helpers took IntegrationStatus / PriceUpdateResult from sys.modules at
    run time, where other test modules had replaced them by then; they now use
    the objects the service itself holds, and patches go through the module
    object (patch.object) instead of a dotted path.
  - test_partial_failure follows AP-003 (2026-03-29): one failed platform fails
    the push. New tests cover the reconnect error code from the same change and
    the per-instance client cache (BUG-087).

PATCHED (2026-12-11):
  - BUG-323: push_price() decides the reconnect code from the per-link
    error_code INVALID_CREDENTIALS, no longer from the word "reconnect".
    test_unauthorized_failure_asks_for_reconnect's stand-in result carries
    that code now; new tests cover a token rejected with HTTP 401 and a
    failure whose text merely holds the word.
  - pricing-r2-5: no result carries an exception's own text (new tests).
  - pricing-r3-2: push_price() pushes nothing when the links' store prices differ or one
    is unknown (tests/test_r2b_push_variant_links.py). The multi-link tests' links share
    one store price now (make_links_at_one_price); with None they would be refused.
  - pricing-r3-10: a token that cannot be decrypted gives INVALID_CREDENTIALS, no longer
    TOKEN_DECRYPT_FAILED (test_token_decrypt_failure, ..._does_not_return_its_text).
  - push_price() orders the links oldest first (created_at, then id):
    test_queries_only_enabled_links_of_active_integrations checks the ORDER BY too.
"""

import sys
from decimal import Decimal
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

# ---------------------------------------------------------------------------
# Import under test - for real, as this file's own copy
#
# Whatever this import loads from core.* / services.* is dropped from
# sys.modules again, the service module included; this file keeps its own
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
# patches it on the service module.
# ---------------------------------------------------------------------------


def _forget_modules_loaded_since(preloaded: set[str]) -> None:
    for name in set(sys.modules) - preloaded:
        if name.partition(".")[0] in ("core", "services"):
            module = sys.modules.pop(name)
            parent, _, child = name.rpartition(".")
            if getattr(sys.modules.get(parent), child, None) is module:
                delattr(sys.modules[parent], child)


def _decrypt_token_not_patched(_ciphertext):
    raise AssertionError("decrypt_token must be patched on the service module by the test")


_preloaded = set(sys.modules)

if "core.encryption" not in sys.modules:
    sys.modules["core.encryption"] = ModuleType("core.encryption")
    sys.modules["core.encryption"].decrypt_token = _decrypt_token_not_patched

import services.pricing.ecommerce_push_service as push_module
from services.integration.schemas import PriceUpdateResponse
from services.pricing.ecommerce_push_service import EcommercePushService

_forget_modules_loaded_since(_preloaded)

# The same objects the service compares against
EcommercePlatform = push_module.EcommercePlatform
IntegrationStatus = push_module.IntegrationStatus
PriceUpdateResult = push_module.PriceUpdateResult

# ============================================================
# Helpers
# ============================================================

PRODUCT_ID = uuid4()
INTEGRATION_ID = uuid4()
LINK_ID = uuid4()

# The text ShopifyService.update_price() puts on an UNAUTHORIZED response when Shopify
# rejects the mutation for a missing scope (services/integration/shopify_pricing.py,
# AP-003): a fixed prefix followed by Shopify's own userErrors message.
SHOPIFY_MISSING_SCOPE_ERROR = "Missing write_products scope — reconnect required: Access denied"


def make_mock_db():
    db = AsyncMock()
    db.execute = AsyncMock()
    db.get = AsyncMock()
    db.add = MagicMock()
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.rollback = AsyncMock()
    return db


def make_product(id=None, current_price=Decimal("99.99")):
    p = MagicMock()
    p.id = id or PRODUCT_ID
    p.current_price = current_price
    return p


def make_link(
    id=None,
    integration_id=None,
    external_product_id="ext-prod-1",
    external_variant_id="ext-var-1",
    external_price=None,
):
    link = MagicMock()
    link.id = id or LINK_ID
    link.integration_id = integration_id or INTEGRATION_ID
    link.external_product_id = external_product_id
    link.external_variant_id = external_variant_id
    link.product_id = PRODUCT_ID
    link.last_price_push_at = None
    link.external_price = external_price
    link.updated_at = None
    return link


def make_links_at_one_price(count=2, external_price=95.0):
    """A product's variant links that share one store price: push_price pushes to all of them
    (pricing-r3-2, 2026-12-11: links whose store prices differ, or are unknown, are refused)."""
    return [make_link(external_price=external_price) for _ in range(count)]


def make_integration(platform="shopify", active=True):
    integ = MagicMock()
    integ.id = INTEGRATION_ID
    integ.platform = MagicMock()
    integ.platform.value = platform
    integ.store_url = "https://test.myshopify.com"
    integ.access_token_encrypted = "encrypted_token"
    integ.status = IntegrationStatus.ACTIVE if active else IntegrationStatus.PAUSED
    return integ


def make_success_response(old_price=95.0):
    return PriceUpdateResponse(
        result=PriceUpdateResult.SUCCESS,
        external_product_id="ext-prod-1",
        old_price=old_price,
    )


def make_failure_response(error="API rate limited", result=PriceUpdateResult.FAILED):
    return PriceUpdateResponse(result=result, external_product_id="ext-prod-1", error=error)


def make_mock_service(success=True, old_price=95.0, error="API rate limited"):
    """Build a mock e-commerce service (Shopify/WooCommerce).

    It is an autospec of the real client interface, so update_price() only
    accepts the arguments the real clients take.
    """
    svc = create_autospec(push_module.EcommerceService, instance=True)
    if success:
        svc.update_price.return_value = make_success_response(old_price=old_price)
    else:
        svc.update_price.return_value = make_failure_response(error=error)
    return svc


# ============================================================
# 1. Initialization
# ============================================================


class TestEcommercePushServiceInit:
    def test_stores_db(self):
        db = make_mock_db()
        svc = EcommercePushService(db)
        assert svc.db is db


# ============================================================
# 2. push_price (orchestration)
# ============================================================


class TestPushPrice:
    @pytest.mark.asyncio
    async def test_queries_only_enabled_links_of_active_integrations(self):
        """
        The statement itself, built by the real select(). The other tests in this
        class replace `select`, so none of them would notice a missing condition:
        a price may only go to this product's links that have sync enabled, on
        integrations that are active.

        The comparison is on the rendered SQL. The order of the conditions does not
        matter, but writing one differently (`sync_enabled.is_(True)`, the JOIN
        operands swapped) changes the text and means updating it here.
        """
        db = make_mock_db()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        db.execute.return_value = mock_result
        product = make_product()

        result = await EcommercePushService(db).push_price(product)

        assert result["error_code"] == "NO_ACTIVE_INTEGRATION_LINK"
        db.execute.assert_awaited_once()
        statement = db.execute.await_args.args[0]
        compiled = statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
        sql = " ".join(str(compiled).split())
        links, integrations = "product_integration_links", "integrations"
        assert f"{links} JOIN {integrations} ON {links}.integration_id = {integrations}.id" in sql
        conditions, _, order = sql.split(" WHERE ")[1].partition(" ORDER BY ")
        assert set(conditions.split(" AND ")) == {
            f"{links}.product_id = '{product.id}'",
            f"{links}.sync_enabled",
            f"{integrations}.status = 'ACTIVE'",
        }
        # Oldest link first (2026-12-11): the pushes and the platform names keep one order.
        assert order == f"{links}.created_at ASC, {links}.id ASC"

    @pytest.mark.asyncio
    @patch.object(push_module, "select")
    async def test_no_links_returns_failure(self, mock_select):
        mock_chain = MagicMock()
        mock_chain.join.return_value = mock_chain
        mock_chain.where.return_value = mock_chain
        mock_select.return_value = mock_chain

        db = make_mock_db()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []
        db.execute.return_value = mock_result

        svc = EcommercePushService(db)
        result = await svc.push_price(make_product())

        assert result["success"] is False
        assert result["error_code"] == "NO_ACTIVE_INTEGRATION_LINK"

    @pytest.mark.asyncio
    @patch.object(push_module, "select")
    async def test_single_link_success(self, mock_select):
        mock_chain = MagicMock()
        mock_chain.join.return_value = mock_chain
        mock_chain.where.return_value = mock_chain
        mock_select.return_value = mock_chain

        db = make_mock_db()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [make_link()]
        db.execute.return_value = mock_result

        svc = EcommercePushService(db)
        svc._push_to_platform = AsyncMock(
            return_value={
                "platform": "shopify",
                "success": True,
            }
        )

        result = await svc.push_price(make_product())
        assert result["success"] is True
        assert result["platforms_pushed"] == 1
        # Link metadata is flushed; the commit belongs to the caller's transaction
        db.flush.assert_awaited_once()
        db.commit.assert_not_awaited()

    @pytest.mark.asyncio
    @patch.object(push_module, "select")
    async def test_multi_link_all_succeed(self, mock_select):
        mock_chain = MagicMock()
        mock_chain.join.return_value = mock_chain
        mock_chain.where.return_value = mock_chain
        mock_select.return_value = mock_chain

        db = make_mock_db()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = make_links_at_one_price()
        db.execute.return_value = mock_result

        svc = EcommercePushService(db)
        svc._push_to_platform = AsyncMock(
            side_effect=[
                {"platform": "shopify", "success": True},
                {"platform": "woocommerce", "success": True},
            ]
        )

        result = await svc.push_price(make_product())
        assert result["success"] is True
        assert result["platforms_pushed"] == 2
        assert result["platforms_failed"] == 0
        assert result["platform"] == "shopify, woocommerce"

    @pytest.mark.asyncio
    @patch.object(push_module, "select")
    async def test_partial_failure(self, mock_select):
        mock_chain = MagicMock()
        mock_chain.join.return_value = mock_chain
        mock_chain.where.return_value = mock_chain
        mock_select.return_value = mock_chain

        db = make_mock_db()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = make_links_at_one_price()
        db.execute.return_value = mock_result

        svc = EcommercePushService(db)
        svc._push_to_platform = AsyncMock(
            side_effect=[
                {"platform": "shopify", "success": True},
                {"platform": "woocommerce", "success": False, "error": "timeout"},
            ]
        )

        result = await svc.push_price(make_product())
        # AP-003: every linked platform must take the price. One failure fails the
        # push, so the caller rolls back and the recommendation never reaches APPLIED.
        assert result["success"] is False
        assert result["error_code"] == "ALL_PLATFORMS_FAILED"  # shared with the all-failed case
        assert result["platforms_pushed"] == 1
        assert result["platforms_failed"] == 1
        # What did go through is still reported, next to what failed
        assert result["platform"] == "shopify"
        assert result["error"] == "Platform push failed: woocommerce: timeout"
        assert len(result["details"]) == 2

    @pytest.mark.asyncio
    @patch.object(push_module, "select")
    async def test_unauthorized_failure_asks_for_reconnect(self, mock_select):
        """AP-003: a failure that tells the merchant to reconnect gets its own code for the UI.

        BUG-323 (2026-12-11): told by the per-link code _push_to_platform() gives an
        UNAUTHORIZED answer (INVALID_CREDENTIALS), no longer by the word "reconnect"."""
        mock_chain = MagicMock()
        mock_chain.join.return_value = mock_chain
        mock_chain.where.return_value = mock_chain
        mock_select.return_value = mock_chain

        db = make_mock_db()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = make_links_at_one_price()
        db.execute.return_value = mock_result

        svc = EcommercePushService(db)
        svc._push_to_platform = AsyncMock(
            side_effect=[
                {"platform": "woocommerce", "success": True},
                {
                    "platform": "shopify",
                    "success": False,
                    "error": SHOPIFY_MISSING_SCOPE_ERROR,
                    "error_code": "INVALID_CREDENTIALS",
                },
            ]
        )

        result = await svc.push_price(make_product())
        assert result["success"] is False
        assert result["error_code"] == "CREDENTIALS_INVALID_RECONNECT_REQUIRED"
        assert result["platforms_failed"] == 1

    @pytest.mark.asyncio
    @patch.object(push_module, "decrypt_token", return_value="decrypted_token")
    @patch.object(push_module, "select")
    async def test_missing_scope_reaches_the_caller_as_reconnect_code(self, mock_select, mock_decrypt):
        """AP-003 through both layers: the client's missing-scope answer goes through the
        real _push_to_platform() and comes out of push_price() as the reconnect code."""
        mock_chain = MagicMock()
        mock_chain.join.return_value = mock_chain
        mock_chain.where.return_value = mock_chain
        mock_select.return_value = mock_chain

        db = make_mock_db()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [make_link()]
        db.execute.return_value = mock_result
        db.get.return_value = make_integration(platform="shopify")

        client = make_mock_service()
        client.update_price.return_value = make_failure_response(
            error=SHOPIFY_MISSING_SCOPE_ERROR,
            result=PriceUpdateResult.UNAUTHORIZED,
        )

        svc = EcommercePushService(db)
        with patch.object(EcommercePushService, "_get_service", return_value=client):
            result = await svc.push_price(make_product())

        client.update_price.assert_awaited_once()
        assert result["success"] is False
        assert result["error_code"] == "CREDENTIALS_INVALID_RECONNECT_REQUIRED"
        assert result["platforms_pushed"] == 0
        assert result["platforms_failed"] == 1
        assert SHOPIFY_MISSING_SCOPE_ERROR in result["error"]

    @pytest.mark.asyncio
    @patch.object(push_module, "decrypt_token", return_value="decrypted_token")
    @patch.object(push_module, "select")
    async def test_a_store_that_rejects_the_token_asks_for_reconnect(self, mock_select, mock_decrypt):
        """BUG-323: a token the store rejects (Shopify answers HTTP 401, the client reports
        UNAUTHORIZED with the text "HTTP 401") is a credentials failure like a missing scope,
        decided by the client's result, not by a word in its text."""
        mock_chain = MagicMock()
        mock_chain.join.return_value = mock_chain
        mock_chain.where.return_value = mock_chain
        mock_select.return_value = mock_chain

        db = make_mock_db()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [make_link()]
        db.execute.return_value = mock_result
        db.get.return_value = make_integration(platform="shopify")

        client = make_mock_service()
        client.update_price.return_value = make_failure_response(
            error="HTTP 401", result=PriceUpdateResult.UNAUTHORIZED
        )

        svc = EcommercePushService(db)
        with patch.object(EcommercePushService, "_get_service", return_value=client):
            result = await svc.push_price(make_product())

        assert result["success"] is False
        assert result["error_code"] == "CREDENTIALS_INVALID_RECONNECT_REQUIRED"
        assert result["error"] == "Platform push failed: shopify: HTTP 401"

    @pytest.mark.asyncio
    @patch.object(push_module, "select")
    async def test_the_word_reconnect_in_another_failure_is_not_a_credentials_error(self, mock_select):
        """BUG-323: until 2026-12-11 any failure whose text held "reconnect" (a store's
        "reconnecting" during an outage, a product title) asked the merchant to reconnect."""
        mock_chain = MagicMock()
        mock_chain.join.return_value = mock_chain
        mock_chain.where.return_value = mock_chain
        mock_select.return_value = mock_chain

        db = make_mock_db()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [make_link()]
        db.execute.return_value = mock_result

        svc = EcommercePushService(db)
        svc._push_to_platform = AsyncMock(
            return_value={
                "platform": "shopify",
                "success": False,
                "error": "Service unavailable, reconnecting to the database",
                "error_code": "API_ERROR",
            }
        )

        result = await svc.push_price(make_product())
        assert result["success"] is False
        assert result["error_code"] == "ALL_PLATFORMS_FAILED"

    @pytest.mark.asyncio
    @patch.object(push_module, "select")
    async def test_metadata_flush_failure_does_not_return_the_database_error(self, mock_select):
        """pricing-r2-5: the database's error text (SQL, parameters) is logged, not returned:
        the result's error reaches the merchant through the API and the failure note."""
        mock_chain = MagicMock()
        mock_chain.join.return_value = mock_chain
        mock_chain.where.return_value = mock_chain
        mock_select.return_value = mock_chain

        db = make_mock_db()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [make_link()]
        db.execute.return_value = mock_result
        db.flush.side_effect = Exception("UPDATE product_integration_links SET ... [parameters: ('secret',)]")

        svc = EcommercePushService(db)
        svc._push_to_platform = AsyncMock(return_value={"platform": "shopify", "success": True})

        result = await svc.push_price(make_product())
        assert result["error_code"] == "METADATA_FLUSH_FAILED"
        assert "secret" not in result["error"] and "UPDATE" not in result["error"]
        assert result["error"] == "The store took the new price, but ActualPrice could not record the push. Try again."

    @pytest.mark.asyncio
    async def test_an_unexpected_error_does_not_return_its_text(self):
        db = make_mock_db()
        db.execute.side_effect = Exception("could not connect to postgresql://app:secret@db:5432/prod")

        svc = EcommercePushService(db)
        result = await svc.push_price(make_product())
        assert result["error_code"] == "EXCEPTION"
        assert "secret" not in result["error"]
        assert result["error"] == "Unexpected error while pushing the price to the store"

    @pytest.mark.asyncio
    @patch.object(push_module, "select")
    async def test_metadata_flush_failure_rolls_back(self, mock_select):
        """BUG-017: the push went out but the link update cannot be stored."""
        mock_chain = MagicMock()
        mock_chain.join.return_value = mock_chain
        mock_chain.where.return_value = mock_chain
        mock_select.return_value = mock_chain

        db = make_mock_db()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [make_link()]
        db.execute.return_value = mock_result
        db.flush.side_effect = Exception("connection reset")

        svc = EcommercePushService(db)
        svc._push_to_platform = AsyncMock(return_value={"platform": "shopify", "success": True})

        result = await svc.push_price(make_product())
        assert result["success"] is False
        assert result["error_code"] == "METADATA_FLUSH_FAILED"
        db.rollback.assert_awaited_once()
        db.commit.assert_not_awaited()

    @pytest.mark.asyncio
    @patch.object(push_module, "select")
    async def test_all_platforms_fail(self, mock_select):
        mock_chain = MagicMock()
        mock_chain.join.return_value = mock_chain
        mock_chain.where.return_value = mock_chain
        mock_select.return_value = mock_chain

        db = make_mock_db()
        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [make_link()]
        db.execute.return_value = mock_result

        svc = EcommercePushService(db)
        svc._push_to_platform = AsyncMock(
            return_value={
                "platform": "shopify",
                "success": False,
                "error": "API error",
            }
        )

        result = await svc.push_price(make_product())
        assert result["success"] is False
        assert result["error_code"] == "ALL_PLATFORMS_FAILED"

    @pytest.mark.asyncio
    async def test_exception_returns_error(self):
        db = make_mock_db()
        db.execute.side_effect = Exception("DB connection lost")

        svc = EcommercePushService(db)
        result = await svc.push_price(make_product())
        assert result["success"] is False
        assert result["error_code"] == "EXCEPTION"


# ============================================================
# 3. _get_service
# ============================================================


class TestGetService:
    @pytest.fixture(autouse=True)
    def platform_clients(self, monkeypatch):
        """Stand-in client classes; every construction yields a new client."""
        shopify = MagicMock(name="ShopifyService", side_effect=lambda: MagicMock(name="shopify client"))
        woocommerce = MagicMock(name="WooCommerceService", side_effect=lambda: MagicMock(name="woocommerce client"))
        monkeypatch.setattr(push_module, "ShopifyService", shopify)
        monkeypatch.setattr(push_module, "WooCommerceService", woocommerce)
        return {"shopify": shopify, "woocommerce": woocommerce}

    @pytest.mark.parametrize("platform", ["shopify", "woocommerce"])
    def test_builds_the_platform_client_once(self, platform_clients, platform):
        svc = EcommercePushService(make_mock_db())

        first = svc._get_service(EcommercePlatform(platform))
        second = svc._get_service(EcommercePlatform(platform))

        assert first is second
        platform_clients[platform].assert_called_once_with()

    def test_each_service_instance_has_its_own_clients(self):
        """BUG-087: a shared client would share one circuit breaker across all merchants."""
        one = EcommercePushService(make_mock_db())
        other = EcommercePushService(make_mock_db())

        assert one._get_service(EcommercePlatform.SHOPIFY) is not other._get_service(EcommercePlatform.SHOPIFY)

    def test_unsupported_platform_raises(self):
        svc = EcommercePushService(make_mock_db())

        with pytest.raises(ValueError, match="Unsupported platform"):
            svc._get_service("bigcommerce")


# ============================================================
# 4. _push_to_platform
#
# NOTE: Tests that need a mock ShopifyService/WooCommerceService use
# patch.object(EcommercePushService, '_get_service'), so no real platform
# client is ever built here; _get_service itself is covered above.
# ============================================================


class TestPushToPlatform:
    @pytest.mark.asyncio
    async def test_integration_not_found(self):
        db = make_mock_db()
        db.get.return_value = None

        svc = EcommercePushService(db)
        result = await svc._push_to_platform(make_product(), make_link())

        assert result["success"] is False
        assert result["error_code"] == "INTEGRATION_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_integration_inactive(self):
        db = make_mock_db()
        db.get.return_value = make_integration(active=False)

        svc = EcommercePushService(db)
        result = await svc._push_to_platform(make_product(), make_link())

        assert result["success"] is False
        assert result["error_code"] == "INTEGRATION_INACTIVE"
        assert result["platform"] == "shopify"
        assert result["error"] == "Integration status: paused"

    @pytest.mark.asyncio
    @patch.object(push_module, "decrypt_token")
    async def test_token_decrypt_failure(self, mock_decrypt):
        """pricing-r3-10 (2026-12-11): a token that cannot be decrypted (Bug 313.01) is a
        credentials failure, INVALID_CREDENTIALS like a token the store rejects, so that
        push_price() asks the merchant to reconnect. It was TOKEN_DECRYPT_FAILED."""
        mock_decrypt.side_effect = Exception("decryption failed")

        db = make_mock_db()
        db.get.return_value = make_integration(platform="shopify")

        svc = EcommercePushService(db)
        result = await svc._push_to_platform(make_product(), make_link())

        assert result["success"] is False
        assert result["error_code"] == "INVALID_CREDENTIALS"
        mock_decrypt.assert_called_once_with("encrypted_token")

    @pytest.mark.asyncio
    async def test_a_token_refresh_that_failed_for_now_is_not_a_credentials_failure(self):
        """2026-12-15: an expired Shopify token whose refresh failed for now (no answer, 5xx,
        429, the app's own credentials refused) is transient: TOKEN_REFRESH_UNAVAILABLE, so
        push_price() fails as ALL_PLATFORMS_FAILED and does not ask for a reconnect."""
        db = make_mock_db()
        db.get.return_value = make_integration(platform="shopify")
        unavailable = push_module.TokenRefreshUnavailableError("my-store.myshopify.com")

        with patch.object(push_module, "get_access_token", AsyncMock(side_effect=unavailable)):
            result = await EcommercePushService(db)._push_to_platform(make_product(), make_link())

        assert result["success"] is False
        assert result["error_code"] == "TOKEN_REFRESH_UNAVAILABLE"

    @pytest.mark.asyncio
    @patch.object(push_module, "decrypt_token", return_value="decrypted_token")
    async def test_shopify_success(self, mock_decrypt):
        db = make_mock_db()
        db.get.return_value = make_integration(platform="shopify")

        mock_service = make_mock_service(success=True, old_price=95.0)

        with patch.object(EcommercePushService, "_get_service", return_value=mock_service):
            svc = EcommercePushService(db)
            product = make_product(current_price=Decimal("99.99"))
            result = await svc._push_to_platform(product, make_link())

        assert result["success"] is True
        assert result["platform"] == "shopify"
        assert result["new_price"] == float(Decimal("99.99"))

    @pytest.mark.asyncio
    @patch.object(push_module, "decrypt_token", return_value="decrypted_token")
    async def test_woocommerce_success(self, mock_decrypt):
        db = make_mock_db()
        db.get.return_value = make_integration(platform="woocommerce")

        mock_service = make_mock_service(success=True)

        with patch.object(EcommercePushService, "_get_service", return_value=mock_service):
            svc = EcommercePushService(db)
            result = await svc._push_to_platform(make_product(), make_link())

        assert result["success"] is True
        assert result["platform"] == "woocommerce"

    @pytest.mark.asyncio
    @patch.object(push_module, "decrypt_token", return_value="decrypted_token")
    async def test_unsupported_platform(self, mock_decrypt):
        db = make_mock_db()
        # A platform the real _get_service has no client for
        db.get.return_value = make_integration(platform="bigcommerce")

        svc = EcommercePushService(db)
        result = await svc._push_to_platform(make_product(), make_link())

        assert result["success"] is False
        assert result["error_code"] == "UNSUPPORTED_PLATFORM"
        assert result["platform"] == "bigcommerce"

    @pytest.mark.asyncio
    @patch.object(push_module, "decrypt_token", return_value="decrypted_token")
    async def test_api_error_response(self, mock_decrypt):
        db = make_mock_db()
        db.get.return_value = make_integration(platform="shopify")

        mock_service = make_mock_service(success=False, error="rate limited")

        with patch.object(EcommercePushService, "_get_service", return_value=mock_service):
            svc = EcommercePushService(db)
            result = await svc._push_to_platform(make_product(), make_link())

        assert result["success"] is False
        assert result["error_code"] == "API_ERROR"
        assert result["error"] == "rate limited"
        # A failed push must not be recorded on the link
        db.add.assert_not_called()

    @pytest.mark.asyncio
    @patch.object(push_module, "decrypt_token", return_value="decrypted_token")
    async def test_missing_scope_response_asks_for_reconnect(self, mock_decrypt):
        """AP-003: a missing-scope rejection keeps the client's reconnect wording.

        A token rejected with HTTP 401 also arrives as UNAUTHORIZED, with the text
        "HTTP 401": since BUG-323 (2026-12-11) both get the INVALID_CREDENTIALS code
        (see test_a_token_rejected_with_http_401_is_a_credentials_failure).
        """
        db = make_mock_db()
        db.get.return_value = make_integration(platform="shopify")

        mock_service = make_mock_service()
        mock_service.update_price.return_value = make_failure_response(
            error=SHOPIFY_MISSING_SCOPE_ERROR,
            result=PriceUpdateResult.UNAUTHORIZED,
        )

        with patch.object(EcommercePushService, "_get_service", return_value=mock_service):
            svc = EcommercePushService(db)
            result = await svc._push_to_platform(make_product(), make_link())

        assert result["success"] is False
        assert result["platform"] == "shopify"
        assert SHOPIFY_MISSING_SCOPE_ERROR in result["error"]
        assert "reconnect" in result["error"].lower()  # what the merchant reads
        assert result["error_code"] == "INVALID_CREDENTIALS"  # what push_price() decides on
        db.add.assert_not_called()

    @pytest.mark.asyncio
    @patch.object(push_module, "decrypt_token", return_value="decrypted_token")
    async def test_unauthorized_without_error_text_gets_reconnect_wording(self, mock_decrypt):
        """The UNAUTHORIZED branch's own default text. No current client omits the text."""
        db = make_mock_db()
        db.get.return_value = make_integration(platform="shopify")

        mock_service = make_mock_service()
        mock_service.update_price.return_value = make_failure_response(
            error=None,
            result=PriceUpdateResult.UNAUTHORIZED,
        )

        with patch.object(EcommercePushService, "_get_service", return_value=mock_service):
            svc = EcommercePushService(db)
            result = await svc._push_to_platform(make_product(), make_link())

        assert result["success"] is False
        assert result["platform"] == "shopify"
        assert "reconnect" in result["error"].lower()
        assert result["error_code"] == "INVALID_CREDENTIALS"
        db.add.assert_not_called()

    @pytest.mark.asyncio
    @patch.object(push_module, "decrypt_token", return_value="decrypted_token")
    async def test_a_token_rejected_with_http_401_is_a_credentials_failure(self, mock_decrypt):
        """BUG-323: UNAUTHORIZED gets the code price_push_service gives it (INVALID_CREDENTIALS),
        whatever its text: here the client's "HTTP 401", which holds no "reconnect"."""
        db = make_mock_db()
        db.get.return_value = make_integration(platform="shopify")

        mock_service = make_mock_service()
        mock_service.update_price.return_value = make_failure_response(
            error="HTTP 401",
            result=PriceUpdateResult.UNAUTHORIZED,
        )

        with patch.object(EcommercePushService, "_get_service", return_value=mock_service):
            svc = EcommercePushService(db)
            result = await svc._push_to_platform(make_product(), make_link())

        assert (result["success"], result["error_code"], result["error"]) == (False, "INVALID_CREDENTIALS", "HTTP 401")
        db.add.assert_not_called()

    @pytest.mark.asyncio
    @patch.object(push_module, "decrypt_token")
    async def test_token_decrypt_failure_does_not_return_its_text(self, mock_decrypt):
        mock_decrypt.side_effect = Exception("InvalidToken: key b'...' rejected")

        db = make_mock_db()
        db.get.return_value = make_integration(platform="shopify")

        svc = EcommercePushService(db)
        result = await svc._push_to_platform(make_product(), make_link())

        assert result["error_code"] == "INVALID_CREDENTIALS"  # pricing-r3-10: was TOKEN_DECRYPT_FAILED
        assert result["error"] == "Failed to decrypt store credentials"

    @pytest.mark.asyncio
    async def test_an_unexpected_error_does_not_return_its_text(self):
        db = make_mock_db()
        db.get.side_effect = Exception("SELECT integrations.access_token_encrypted ... [parameters: ('secret',)]")

        svc = EcommercePushService(db)
        result = await svc._push_to_platform(make_product(), make_link())

        assert result["error_code"] == "EXCEPTION"
        assert "secret" not in result["error"]
        assert result["error"] == "Unexpected error while pushing the price to the store"

    @pytest.mark.asyncio
    @patch.object(push_module, "decrypt_token", return_value="decrypted_token")
    async def test_success_updates_link_metadata(self, mock_decrypt):
        db = make_mock_db()
        db.get.return_value = make_integration(platform="shopify")

        mock_service = make_mock_service(success=True)

        link = make_link()
        product = make_product(current_price=Decimal("99.99"))

        with patch.object(EcommercePushService, "_get_service", return_value=mock_service):
            svc = EcommercePushService(db)
            await svc._push_to_platform(product, link)

        # Service converts to float before assigning to link.external_price
        assert link.external_price == float(Decimal("99.99"))
        assert link.last_price_push_at is not None
        assert link.updated_at is not None
        db.add.assert_called_with(link)

    @pytest.mark.asyncio
    @patch.object(push_module, "decrypt_token", return_value="token")
    async def test_passes_correct_args_to_service(self, mock_decrypt):
        db = make_mock_db()
        db.get.return_value = make_integration(platform="shopify")

        mock_service = make_mock_service(success=True)

        with patch.object(EcommercePushService, "_get_service", return_value=mock_service):
            svc = EcommercePushService(db)
            await svc._push_to_platform(make_product(), make_link())

        mock_service.update_price.assert_awaited_once()
        call_kwargs = mock_service.update_price.call_args
        assert call_kwargs.kwargs["store_url"] == "https://test.myshopify.com"
        assert call_kwargs.kwargs["access_token"] == "token"
        mock_decrypt.assert_called_once_with("encrypted_token")

        # The request targets the linked variant with the product's current price
        request = call_kwargs.kwargs["request"]
        assert isinstance(request, push_module.PriceUpdateRequest)
        assert request.external_product_id == "ext-prod-1"
        assert request.external_variant_id == "ext-var-1"
        assert request.new_price == 99.99

    @pytest.mark.asyncio
    @patch.object(push_module, "decrypt_token", return_value="token")
    async def test_success_returns_old_price(self, mock_decrypt):
        db = make_mock_db()
        db.get.return_value = make_integration(platform="shopify")

        mock_service = make_mock_service(success=True, old_price=85.0)

        with patch.object(EcommercePushService, "_get_service", return_value=mock_service):
            svc = EcommercePushService(db)
            result = await svc._push_to_platform(make_product(), make_link())

        assert result["old_price"] == 85.0

    @pytest.mark.asyncio
    async def test_exception_returns_error(self):
        db = make_mock_db()
        db.get.side_effect = Exception("unexpected error")

        svc = EcommercePushService(db)
        result = await svc._push_to_platform(make_product(), make_link())

        assert result["success"] is False
        assert result["error_code"] == "EXCEPTION"
