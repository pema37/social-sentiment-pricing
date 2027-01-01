"""
Tests for services.integration.woocommerce_service
"""

import logging
import math
import sys
import types
from datetime import datetime
from decimal import Decimal
from unittest.mock import MagicMock

import httpx
import pytest

# ---------------------------------------------------------------------------
# Stub heavy external deps
# ---------------------------------------------------------------------------
_stubs: dict[str, types.ModuleType] = {}

_needed = [
    "sqlalchemy",
    "sqlalchemy.ext",
    "sqlalchemy.ext.asyncio",
    "sqlmodel",
    "services.integration.base",
    "services.integration.models",
    "services.integration.retry",
    "services.integration.http_client",
    "services.integration.circuit_breaker",
]

_originals = {m: sys.modules.get(m) for m in _needed}
for _mod_name in _needed:
    sys.modules[_mod_name] = types.ModuleType(_mod_name)


# Provide base class
class _FakeEcommerceService:
    def __init__(self, retry_config=None):
        self.retry_config = retry_config

    @staticmethod
    def normalize_store_url(url):
        return url.rstrip("/")


sys.modules["services.integration.base"].EcommerceService = _FakeEcommerceService


# Provide model classes (reuse same fakes as shopify tests)
class _FakeExternalProduct:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


class _FakeExternalProductVariant:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


class _FakeProductSyncResult:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


class _FakeOAuthResult:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


class _FakePriceUpdateResult:
    SUCCESS = "success"
    FAILED = "failed"
    UNAUTHORIZED = "unauthorized"
    PRODUCT_NOT_FOUND = "product_not_found"
    RATE_LIMITED = "rate_limited"


class _FakePriceUpdateResponse:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


class _FakeWebhookRegistration:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


class _FakeConnectionStatus:
    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"
    UNAUTHORIZED = "unauthorized"
    RATE_LIMITED = "rate_limited"


class _FakePriceUpdateRequest:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


class _FakeRetryConfig:
    def __init__(self, **kw):
        self.max_retries = kw.get("max_retries", 3)
        self.base_delay = kw.get("base_delay", 1.0)
        self.max_delay = kw.get("max_delay", 30.0)


_models = sys.modules["services.integration.models"]
_models.OAuthResult = _FakeOAuthResult
_models.ExternalProduct = _FakeExternalProduct
_models.ExternalProductVariant = _FakeExternalProductVariant
_models.ProductSyncResult = _FakeProductSyncResult
_models.PriceUpdateRequest = _FakePriceUpdateRequest
_models.PriceUpdateResponse = _FakePriceUpdateResponse
_models.PriceUpdateResult = _FakePriceUpdateResult
_models.WebhookRegistration = _FakeWebhookRegistration
_models.ConnectionStatus = _FakeConnectionStatus

sys.modules["services.integration.retry"].RetryConfig = _FakeRetryConfig
sys.modules["services.integration.http_client"].RetryableClient = MagicMock
# The service also imports the error RetryableClient raises for a store URL it refuses.
_StoreUrlNotAllowedError = type("StoreUrlNotAllowedError", (ValueError,), {})
sys.modules["services.integration.http_client"].StoreUrlNotAllowedError = _StoreUrlNotAllowedError
sys.modules["services.integration.circuit_breaker"].CircuitOpenError = type("CircuitOpenError", (Exception,), {})

# --- import under test ---
from services.integration.woocommerce_service import WooCommerceService

# Restore
for _name in _needed:
    if _originals[_name] is None:
        sys.modules.pop(_name, None)
    else:
        sys.modules[_name] = _originals[_name]


# ═══════════════════════════════════════════════════════════════════════════
# Tests
# ═══════════════════════════════════════════════════════════════════════════


class TestInit:
    def test_platform_name(self):
        svc = WooCommerceService()
        assert svc.platform_name == "woocommerce"

    def test_api_version(self):
        assert WooCommerceService.API_VERSION == "wc/v3"

    def test_default_retry_config(self):
        svc = WooCommerceService()
        assert svc.retry_config.max_retries == 3

    def test_custom_retry_config(self):
        cfg = _FakeRetryConfig(max_retries=5)
        svc = WooCommerceService(retry_config=cfg)
        assert svc.retry_config.max_retries == 5

    def test_price_verification_tolerance(self):
        assert WooCommerceService.PRICE_VERIFICATION_TOLERANCE == Decimal("0.02")


class TestParseCredentials:
    def test_valid_credentials(self):
        svc = WooCommerceService()
        key, secret = svc._parse_credentials("ck_abc:cs_xyz")
        assert key == "ck_abc"
        assert secret == "cs_xyz"

    def test_missing_separator_raises(self):
        svc = WooCommerceService()
        with pytest.raises(ValueError, match="consumer_key:consumer_secret"):
            svc._parse_credentials("no-separator-here")

    def test_multiple_colons(self):
        svc = WooCommerceService()
        key, secret = svc._parse_credentials("ck_abc:cs_xyz:extra")
        assert key == "ck_abc"
        assert secret == "cs_xyz:extra"


class TestGenerateOauthUrl:
    def test_returns_admin_url(self):
        svc = WooCommerceService()
        url = svc.generate_oauth_url("https://mystore.com", "state", "redirect")
        assert "wp-admin" in url
        assert "wc-settings" in url


class TestExchangeOauthCode:
    @pytest.mark.asyncio
    async def test_returns_failure(self):
        svc = WooCommerceService()
        result = await svc.exchange_oauth_code("url", "code", "redirect")
        assert result.success is False
        assert "API keys" in result.error


class TestRefreshAccessToken:
    @pytest.mark.asyncio
    async def test_returns_failure(self):
        svc = WooCommerceService()
        result = await svc.refresh_access_token("url", "token")
        assert result.success is False
        assert "expire" in result.error.lower()


class TestParseProduct:
    def test_simple_product(self):
        svc = WooCommerceService()
        data = {
            "id": 42,
            "name": "T-Shirt",
            "description": "<p>Cotton</p>",
            "sku": "TS-001",
            "price": "24.99",
            "sale_price": "",
            "regular_price": "24.99",
            "stock_quantity": 50,
            "type": "simple",
            "tags": [{"name": "clothing"}],
            "images": [{"src": "https://img.jpg"}],
            "variations": [],
        }
        product = svc._parse_product(data)
        assert product.id == "42"
        assert product.title == "T-Shirt"
        assert product.price == 24.99
        assert product.sku == "TS-001"
        assert len(product.tags) == 1

    def test_sale_product(self):
        svc = WooCommerceService()
        data = {
            "id": 1,
            "name": "Sale Item",
            "price": "15.00",
            "sale_price": "15.00",
            "regular_price": "20.00",
            "type": "simple",
            "tags": [],
            "images": [],
            "variations": [],
        }
        product = svc._parse_product(data)
        assert product.price == 15.00
        assert product.compare_at_price == 20.00

    @pytest.mark.parametrize("flag", [{"on_sale": False}, {}], ids=["on_sale-false", "without-on_sale"])
    def test_a_sale_price_that_is_not_charged_now_is_not_the_price(self, flag):
        """Before a planned sale begins and, since WooCommerce 10.5, after one has ended (BUG-1155)."""
        prices = {"price": "20.00", "sale_price": "15.00", "regular_price": "20.00", **flag}
        product = WooCommerceService()._parse_product({"id": 1, "name": "Planned", "variations": [prices], **prices})
        assert (product.price, product.compare_at_price) == (20.00, None)
        assert (product.variants[0].price, product.variants[0].compare_at_price) == (20.00, None)

    def test_a_variation_on_sale(self):
        prices = {"price": "15.00", "sale_price": "15.00", "regular_price": "20.00", "on_sale": True}
        product = WooCommerceService()._parse_product(
            {"id": 1, "name": "Variable", "price": "15.00", "variations": [prices]}
        )
        assert (product.price, product.compare_at_price) == (15.00, None)
        assert (product.variants[0].price, product.variants[0].compare_at_price) == (15.00, 20.00)

    def test_variation_as_dict(self):
        svc = WooCommerceService()
        data = {
            "id": 1,
            "name": "Variable",
            "price": "10.00",
            "type": "variable",
            "tags": [],
            "images": [],
            "variations": [
                {"id": 100, "price": "12.00", "sku": "V-1", "stock_quantity": 5, "attributes": [{"option": "Large"}]}
            ],
        }
        product = svc._parse_product(data)
        assert product.variants is not None
        assert len(product.variants) == 1
        assert product.variants[0].id == "100"

    def test_variation_as_int_skipped(self):
        svc = WooCommerceService()
        data = {
            "id": 1,
            "name": "Variable",
            "price": "10.00",
            "type": "variable",
            "tags": [],
            "images": [],
            "variations": [101, 102, 103],
        }
        product = svc._parse_product(data)
        # Int variants are skipped
        assert product.variants is None or len(product.variants) == 0

    def test_no_price(self):
        svc = WooCommerceService()
        data = {
            "id": 1,
            "name": "Draft",
            "type": "simple",
            "tags": [],
            "images": [],
            "variations": [],
        }
        product = svc._parse_product(data)
        assert product.price is None


class TestParseDatetime:
    def test_valid_iso(self):
        svc = WooCommerceService()
        result = svc._parse_datetime("2024-01-15T10:30:00")
        assert isinstance(result, datetime)

    def test_with_z(self):
        svc = WooCommerceService()
        result = svc._parse_datetime("2024-01-15T10:30:00Z")
        assert isinstance(result, datetime)

    def test_none(self):
        svc = WooCommerceService()
        assert svc._parse_datetime(None) is None

    def test_invalid(self):
        svc = WooCommerceService()
        assert svc._parse_datetime("not-a-date") is None


class TestVerifyWebhookSignature:
    def test_valid_signature(self):
        import base64
        import hashlib
        import hmac as _hmac

        svc = WooCommerceService()
        secret = "wc-secret"
        payload = b'{"id": 42}'
        sig = base64.b64encode(_hmac.new(secret.encode(), payload, hashlib.sha256).digest()).decode()

        assert svc.verify_webhook_signature(payload, sig, secret) is True

    def test_invalid_signature(self):
        svc = WooCommerceService()
        assert svc.verify_webhook_signature(b"data", "bad-sig", "secret") is False


# ═══════════════════════════════════════════════════════════════════════════
# fetch_products: paging (fixed 2026-12-10)
# ═══════════════════════════════════════════════════════════════════════════
#
# A page's X-WP-TotalPages header says how many pages there are. Some hosts and proxies
# strip the X-WP-* headers; a missing count used to read as "1 page", so a sync stopped
# after the first page and the full sync then unlinked every product it had not seen.
# Without the count, a full page means there may be more: paging goes on until a page
# comes back short, with a warning.


class _StoreAnswer:
    """A products page as RetryableClient returns it: the JSON list and the response headers."""

    def __init__(self, products, headers):
        self._products = products
        self.headers = httpx.Headers(headers)

    def json(self):
        return self._products


def _woo_product(number):
    return {
        "id": number,
        "name": f"Product {number}",
        "sku": f"SKU-{number}",
        "price": "10.00",
        "regular_price": "10.00",
        "sale_price": "",
        "type": "simple",
        "tags": [],
        "images": [],
        "variations": [],
    }


@pytest.fixture
def store(monkeypatch):
    """store(count, headers): every products request gets `count` products and `headers`; store.requests holds the params sent."""
    module = sys.modules[WooCommerceService.__module__]
    requests = []

    def answer(count, headers):
        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                return False

            async def get(self, url, auth=None, params=None):
                requests.append(dict(params))
                return _StoreAnswer([_woo_product(n) for n in range(count)], headers)

        monkeypatch.setattr(module, "RetryableClient", _Client)

    answer.requests = requests
    return answer


async def _fetch_page(page, per_page=2):
    return await WooCommerceService().fetch_products(
        "https://shop.example.com", "ck_test:cs_test", cursor=str(page), limit=per_page
    )


class TestFetchProductsPaging:
    async def test_the_page_count_header_says_whether_there_is_more(self, store):
        store(2, {"X-WP-TotalPages": "3"})

        first = await _fetch_page(1)
        last = await _fetch_page(3)

        assert first.success
        assert (first.has_more, first.next_cursor) == (True, "2")
        assert (last.has_more, last.next_cursor) == (False, None)
        assert [request["page"] for request in store.requests] == [1, 3]

    async def test_the_header_is_read_whatever_its_case(self, store):
        store(1, {"x-wp-totalpages": "2"})

        result = await _fetch_page(1)

        assert (result.has_more, result.next_cursor) == (True, "2")

    @pytest.mark.parametrize(
        ("headers", "total"), [({"X-WP-Total": "5"}, 5), ({}, None), ({"X-WP-Total": "many"}, None)]
    )
    async def test_the_number_of_products_the_store_has_comes_with_a_page(self, store, headers, total):
        """None when the store does not say it: no reason not to use the page."""
        store(2, {"X-WP-TotalPages": "3", **headers})

        result = await _fetch_page(1)

        assert (result.success, result.total) == (True, total)

    async def test_without_the_header_a_full_page_means_paging_on(self, store, caplog):
        store(2, {})

        with caplog.at_level(logging.WARNING, logger=WooCommerceService.__module__):
            result = await _fetch_page(1)

        assert result.success
        assert len(result.products) == 2
        assert (result.has_more, result.next_cursor) == (True, "2")
        assert any("X-WP-TotalPages" in record.getMessage() for record in caplog.records)

    async def test_without_the_header_a_short_page_is_the_last(self, store):
        store(1, {})

        result = await _fetch_page(4)

        assert len(result.products) == 1
        assert (result.has_more, result.next_cursor) == (False, None)

    async def test_without_the_header_an_empty_page_is_the_last(self, store):
        store(0, {})

        result = await _fetch_page(5)

        assert result.success
        assert result.products == []
        assert (result.has_more, result.next_cursor) == (False, None)

    async def test_a_page_count_that_is_not_a_number_is_an_unexpected_answer(self, store):
        store(2, {"X-WP-TotalPages": "many"})

        result = await _fetch_page(1)

        assert not result.success
        assert result.error == "The store returned an unexpected answer"


# ═══════════════════════════════════════════════════════════════════════════
# fetch_products_by_id: the products a full sync's pages did not have (BUG-666, 2026-12-24)
# ═══════════════════════════════════════════════════════════════════════════


@pytest.fixture
def catalogue(monkeypatch):
    """
    catalogue(numbers, page_size): a store with these products, `page_size` to a page at most, that
    answers `include` as WooCommerce does. catalogue.requests holds the (url, params) sent;
    catalogue.failures the errors that requests end in, by their number.
    """
    module = sys.modules[WooCommerceService.__module__]
    requests, failures = [], {}

    def has(numbers, page_size=100):
        class _Client:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                return False

            async def get(self, url, auth=None, params=None):
                requests.append((url, dict(params)))
                if len(requests) in failures:
                    raise failures[len(requests)]
                wanted = params["include"].split(",") if "include" in params else map(str, numbers)
                listed = [number for number in numbers if str(number) in set(wanted)]
                start = (params["page"] - 1) * page_size
                pages = {"X-WP-TotalPages": str(math.ceil(len(listed) / page_size))}
                return _StoreAnswer([_woo_product(n) for n in listed[start : start + page_size]], pages)

        monkeypatch.setattr(module, "RetryableClient", _Client)

    has.requests, has.failures = requests, failures
    return has


async def _ask_about(*product_ids):
    return await WooCommerceService().fetch_products_by_id(
        "https://shop.example.com/", "ck_test:cs_test", list(product_ids)
    )


def _ids(result):
    return sorted((product.id for product in result.products), key=int)


class TestFetchProductsById:
    async def test_it_asks_the_product_list_for_these_ids(self, catalogue):
        catalogue([8, 9, 10])

        result = await _ask_about("7", "8", "9")

        assert (result.success, _ids(result)) == (True, ["8", "9"])
        url = "https://shop.example.com/wp-json/wc/v3/products"
        assert catalogue.requests == [(url, {"include": "7,8,9", "per_page": 100, "page": 1})]

    async def test_it_leaves_out_what_the_list_leaves_out(self, catalogue):
        """The same request as for a page of the list, but for the ids: a filter of its own would differ."""
        catalogue([7])

        await _fetch_page(1, per_page=100)
        await _ask_about("7")

        [(list_url, of_the_list), (url, asked)] = catalogue.requests
        assert (url, asked) == (list_url, {**of_the_list, "include": "7"})

    async def test_a_request_asks_for_a_hundred_at_most(self, catalogue):
        catalogue(range(1, 251))

        result = await _ask_about(*map(str, range(1, 251)))

        assert _ids(result) == [str(number) for number in range(1, 251)]
        asked = [params["include"].split(",") for _, params in catalogue.requests]
        assert [len(ids) for ids in asked] == [100, 100, 50]
        assert len({product_id for ids in asked for product_id in ids}) == 250

    async def test_a_store_that_gives_fewer_to_a_page_is_asked_for_the_rest(self, catalogue):
        """By their ids: on page 2 a product could be missed again."""
        catalogue([1, 2, 3, 4], page_size=2)

        result = await _ask_about("1", "2", "3", "4", "5")

        assert _ids(result) == ["1", "2", "3", "4"]
        assert [(params["include"], params["page"]) for _, params in catalogue.requests] == [
            ("1,2,3,4,5", 1),
            ("3,4,5", 1),
        ]

    async def test_a_store_that_has_more_but_gives_none_of_them_has_not_answered(self, store):
        """As one that does not know `include`: its first page says nothing about these products."""
        store(2, {"X-WP-TotalPages": "9"})

        result = await _ask_about("77", "78")

        assert (result.success, result.error) == (False, "The store returned an unexpected answer")
        assert len(store.requests) == 1

    async def test_a_request_that_fails_is_the_answer(self, catalogue):
        catalogue(range(1, 251))
        catalogue.failures[2] = httpx.ConnectError("no")

        result = await _ask_about(*map(str, range(1, 251)))

        assert (result.success, result.error) == (False, "Could not reach the store")
        assert len(catalogue.requests) == 2

    async def test_an_id_that_is_no_number_is_not_sent(self, catalogue):
        """A store that refuses the whole request for it would fail every sync."""
        catalogue([7])

        assert _ids(await _ask_about("None", "7")) == ["7"]
        assert _ids(await _ask_about("None")) == []

        assert [params["include"] for _, params in catalogue.requests] == ["7"]
