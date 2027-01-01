"""
What a failed product fetch or sync tells the merchant: fixed texts, never an exception's text
or a store's own words (R8-G, 2026-12-16).

The store clients' ProductSyncResult.error goes into the sync's message ("Failed to fetch
products: <error>", ProductSyncHandler and SyncService._sync_products), which the worker stores
on the integration (integration.error_message, shown on the integration card) and on the
sync's log (error_details, returned by GET /integrations/{id}/sync/logs and shown in the sync
history). A chunk's error does not reach them: when a chunk fails, the worker stores a fixed text
(sync_tasks.mark_sync_failed, BUG-577). Before:
  * shopify_products.fetch_products answered str(e) for httpx.RequestError and ValueError:
    Shopify's own error messages ("GraphQL error: <messages>"), an httpx error's text, a value
    from the store's answer (float() of a price), a JSON decoder's text;
  * woocommerce_service.fetch_products answered f"Invalid credentials: {e}", also for a page
    cursor that is not a number (the cursor's value);
  * SyncService.run_sync stored str(e) of any exception on the integration and the log, and
    raised it again (no production caller today: the worker runs ProductSyncHandler).
Now each is a fixed text, and only the exception's type is logged. The fixed texts other code
compares with stay as they were: _graphql's GRAPHQL_* texts, the fixed MESSAGE of
StoreUrlNotAllowedError, ShopLookupFailedError and StoreAnswerRefusedError, the
ERROR_* texts of an unusable product list, "HTTP <status>", "Unauthorized", "Rate limited".

The real ShopifyService, RetryableClient and transport; Shopify behind the conftest network.
"""

import importlib
import json
import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

SHOP = "my-store.myshopify.com"
TOKEN = "shpat_the_merchants_access_token"
# Text only the remote side (or an exception about it) could have produced.
REMOTE_TEXT = "REMOTE-qx9k-<script>"


def _module(name: str):
    return importlib.import_module(name)


@pytest.fixture
def shopify(network):
    products = _module("services.integration.shopify_products")
    service = _module("services.integration.shopify_service")
    return SimpleNamespace(products=products, service=service, svc=service.ShopifyService())


def graphql_url(shopify) -> str:
    return f"https://{SHOP}/admin/api/{shopify.service.ShopifyService.API_VERSION}/graphql.json"


def errors_answer(*errors: dict) -> httpx.Response:
    return httpx.Response(200, json={"errors": list(errors)})


def product_page(price: str = "12.50") -> dict:
    node = {
        "id": "gid://shopify/Product/1",
        "title": "Widget",
        "variants": {"edges": [{"node": {"id": "gid://shopify/ProductVariant/2", "price": price, "sku": "W-1"}}]},
    }
    return {"data": {"products": {"edges": [{"node": node, "cursor": "c1"}], "pageInfo": {"hasNextPage": False}}}}


async def fetch(shopify, caplog):
    with caplog.at_level(logging.DEBUG):
        return await shopify.svc.fetch_products(SHOP, TOKEN)


def assert_fixed(result, expected: str, caplog) -> None:
    assert (result.success, result.error) == (False, expected)
    assert REMOTE_TEXT not in result.error
    assert REMOTE_TEXT not in caplog.text
    assert TOKEN not in caplog.text


class TestShopifyFetchProductsAnswersFixedTexts:
    async def test_shopifys_error_messages_are_not_repeated(self, shopify, network, caplog):
        network.answer(
            "POST",
            graphql_url(shopify),
            errors_answer(
                {"message": f"Access denied for products field. {REMOTE_TEXT}", "extensions": {"code": "ACCESS_DENIED"}}
            ),
        )

        result = await fetch(shopify, caplog)

        assert_fixed(result, shopify.products.ERROR_SHOPIFY_REFUSED, caplog)
        assert "ShopifyGraphQLError" in caplog.text

    async def test_an_error_without_a_code_is_not_repeated(self, shopify, network, caplog):
        network.answer("POST", graphql_url(shopify), errors_answer({"message": REMOTE_TEXT}))

        result = await fetch(shopify, caplog)

        assert_fixed(result, shopify.products.ERROR_SHOPIFY_REFUSED, caplog)

    async def test_a_throttled_request_says_so_in_a_fixed_text(self, shopify, network, caplog):
        network.answer(
            "POST",
            graphql_url(shopify),
            errors_answer({"message": f"Throttled {REMOTE_TEXT}", "extensions": {"code": "THROTTLED"}}),
        )

        result = await fetch(shopify, caplog)

        assert_fixed(result, shopify.products.ERROR_THROTTLED, caplog)

    async def test_a_connection_error_is_not_repeated(self, shopify, network, caplog):
        network.answer("POST", graphql_url(shopify), httpx.ReadTimeout(f"timed out reading {REMOTE_TEXT}"))

        result = await fetch(shopify, caplog)

        # After the client's retries, the store's circuit breaker may have opened: either fixed text.
        assert result.error in (shopify.products.ERROR_UNREACHABLE, "Service temporarily unavailable")
        assert_fixed(result, result.error, caplog)

    async def test_an_answer_that_is_not_json_is_not_repeated(self, shopify, network, caplog):
        network.answer(
            "POST",
            graphql_url(shopify),
            httpx.Response(200, content=REMOTE_TEXT.encode(), headers={"content-type": "application/json"}),
        )

        result = await fetch(shopify, caplog)

        assert_fixed(result, shopify.products.ERROR_UNREADABLE_ANSWER, caplog)

    async def test_a_value_from_the_answer_is_not_repeated(self, shopify, network, caplog):
        """float() of a price that is not a number: its ValueError quotes the store's value."""
        network.answer("POST", graphql_url(shopify), httpx.Response(200, json=product_page(price=REMOTE_TEXT)))

        result = await fetch(shopify, caplog)

        assert_fixed(result, shopify.products.ERROR_UNREADABLE_ANSWER, caplog)

    async def test_graphqls_own_fixed_texts_stay(self, shopify, network, caplog):
        network.answer("POST", graphql_url(shopify), httpx.Response(200, json=[REMOTE_TEXT]))

        result = await fetch(shopify, caplog)

        assert_fixed(result, shopify.service.GRAPHQL_ANSWER_NOT_AN_OBJECT, caplog)

    async def test_an_unusable_product_list_keeps_its_text(self, shopify, network, caplog):
        network.answer("POST", graphql_url(shopify), httpx.Response(200, json={"data": {"products": None}}))

        result = await fetch(shopify, caplog)

        assert_fixed(result, shopify.products.ERROR_NO_PRODUCT_LIST, caplog)

    async def test_a_page_still_reads(self, shopify, network, caplog):
        network.answer("POST", graphql_url(shopify), httpx.Response(200, json=product_page()))

        result = await fetch(shopify, caplog)

        assert (result.success, result.error, [product.id for product in result.products]) == (True, None, ["1"])

    async def test_a_failed_count_after_an_empty_page_logs_no_text(self, shopify, network, caplog):
        """The count is only a check: its failure is logged, by type, and the empty page stands."""

        def answer(request: httpx.Request) -> httpx.Response:
            if "CountProducts" in json.loads(request.content)["query"]:
                return errors_answer({"message": REMOTE_TEXT})
            return httpx.Response(200, json={"data": {"products": {"edges": [], "pageInfo": {"hasNextPage": False}}}})

        network.answer("POST", graphql_url(shopify), answer)

        result = await fetch(shopify, caplog)

        assert (result.success, result.products) == (True, [])
        assert "productsCount failed (ShopifyGraphQLError)" in caplog.text
        assert REMOTE_TEXT not in caplog.text


class TestWooCommerceFetchProductsAnswersFixedTexts:
    @pytest.fixture
    def woo(self):
        module = _module("services.integration.woocommerce_service")
        return SimpleNamespace(module=module, svc=module.WooCommerceService())

    async def test_credentials_that_cannot_be_read(self, woo, caplog):
        with caplog.at_level(logging.DEBUG):
            result = await woo.svc.fetch_products("https://shop.example", f"no-colon-{REMOTE_TEXT}")

        assert (result.success, result.error) == (False, woo.module.ERROR_CREDENTIALS_UNREADABLE)
        assert REMOTE_TEXT not in caplog.text

    async def test_a_page_cursor_that_is_not_a_number(self, woo, caplog):
        """It used to read "Invalid credentials: invalid literal for int() ... '<cursor>'"."""
        with caplog.at_level(logging.DEBUG):
            result = await woo.svc.fetch_products("https://shop.example", "ck_key:cs_secret", cursor=REMOTE_TEXT)

        assert (result.success, result.error) == (False, woo.module.ERROR_BAD_PAGE_CURSOR)
        assert REMOTE_TEXT not in caplog.text
        assert "cs_secret" not in caplog.text


# ---------------------------------------------------------------------------
# SyncService.run_sync
# ---------------------------------------------------------------------------


class TestRunSyncStoresFixedTexts:
    @pytest.fixture
    def sync(self, monkeypatch):
        module = _module("services.integration.sync_service")
        models = _module("models.integration")
        integration = SimpleNamespace(
            id=uuid4(),
            platform=models.EcommercePlatform.WOOCOMMERCE,  # no token check against Shopify first
            store_url="https://shop.example",
            status=models.IntegrationStatus.ACTIVE,
            sync_status="idle",
            error_message=None,
            sync_cursor=None,
        )
        log = SimpleNamespace(started_at=datetime.now(UTC), success=None, error_details=None, completed_at=None)
        db = AsyncMock()
        db.add = lambda row: None
        service = module.SyncService(db)
        monkeypatch.setattr(service, "_get_integration", AsyncMock(return_value=integration))
        monkeypatch.setattr(service, "_create_sync_log", AsyncMock(return_value=log))
        monkeypatch.setattr(module, "get_access_token", AsyncMock(return_value="ck_key:cs_secret"))
        return SimpleNamespace(module=module, service=service, integration=integration, log=log)

    async def run(self, sync, caplog):
        with caplog.at_level(logging.DEBUG), pytest.raises(sync.module.SyncError) as raised:
            await sync.service.run_sync(sync.integration.id)
        assert REMOTE_TEXT not in caplog.text
        return raised.value

    async def test_credentials_that_cannot_be_read(self, sync, monkeypatch, caplog):
        monkeypatch.setattr(sync.module, "get_access_token", AsyncMock(side_effect=ValueError(REMOTE_TEXT)))

        raised = await self.run(sync, caplog)

        assert str(raised) == sync.module.CREDENTIALS_UNREADABLE_MESSAGE
        assert "(ValueError)" in caplog.text

    async def test_an_unexpected_error_is_stored_as_a_fixed_text(self, sync, monkeypatch, caplog):
        monkeypatch.setattr(sync.service, "_sync_products", AsyncMock(side_effect=RuntimeError(REMOTE_TEXT)))

        raised = await self.run(sync, caplog)

        expected = sync.module.SYNC_FAILED_MESSAGE
        assert str(raised) == expected
        assert (sync.log.success, sync.log.error_details) == (False, expected)
        assert (sync.integration.sync_status, sync.integration.error_message) == ("error", expected)
        assert "(RuntimeError)" in caplog.text

    async def test_an_open_circuit_breaker_is_a_fixed_text(self, sync, monkeypatch, caplog):
        circuit_open = _module("services.integration.circuit_breaker").CircuitOpenError
        monkeypatch.setattr(
            sync.service, "_sync_products", AsyncMock(side_effect=circuit_open(f"Circuit {REMOTE_TEXT} is OPEN"))
        )

        with caplog.at_level(logging.DEBUG), pytest.raises(sync.module.SyncTemporarilyUnavailable) as raised:
            await sync.service.run_sync(sync.integration.id)

        assert str(raised.value) == "Service temporarily unavailable"
        assert sync.integration.error_message == "Service temporarily unavailable"
        assert REMOTE_TEXT not in caplog.text

    async def test_the_syncs_own_text_stays(self, sync, monkeypatch, caplog):
        """A SyncError of the sync's own (written for the merchant) is stored as it is."""
        own = "The store returned no products, but 3 store items are linked. Nothing was unlinked."
        monkeypatch.setattr(sync.service, "_sync_products", AsyncMock(side_effect=sync.module.SyncError(own)))

        raised = await self.run(sync, caplog)

        assert str(raised) == own
        assert (sync.log.error_details, sync.integration.error_message) == (own, own)

    async def test_a_failed_fetch_is_told_with_the_clients_fixed_text(self, sync, monkeypatch, caplog):
        """The store client's error is one of its fixed texts now: the sync's message names it."""
        woo = _module("services.integration.woocommerce_service")
        monkeypatch.setattr(
            sync.module.SyncService, "get_service", classmethod(lambda cls, platform: woo.WooCommerceService())
        )
        sync.integration.sync_cursor = None

        async def no_page(**_kwargs):
            return _module("services.integration.schemas").ProductSyncResult(success=False, error=woo.ERROR_UNREACHABLE)

        monkeypatch.setattr(woo.WooCommerceService, "fetch_products", lambda self, **kwargs: no_page(**kwargs))

        raised = await self.run(sync, caplog)

        expected = f"Failed to fetch products: {woo.ERROR_UNREACHABLE}"
        assert str(raised) == expected
        assert sync.integration.error_message == expected
