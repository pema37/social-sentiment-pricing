"""
WooCommerce store URLs: refused when they do not point at a public address, both when
they are saved and every time they are used.

A WooCommerce store URL is free text from a logged-in user (registration is open). The
application then sends GET/POST/PUT/DELETE requests with the merchant's API keys to
that URL from the API process, and from Celery every 30 minutes (health poll), for as
long as the row exists. Nothing validated it, so it could name 127.0.0.1, a cloud
metadata address or any host of the internal network, and status lines, error texts and
JSON came back to the caller.

Decisions these tests pin down:
  * plain http and any port stay allowed (such stores exist and worked before);
  * a path stays allowed (WordPress in a sub-directory);
  * credentials, a query string or a fragment in the URL are refused;
  * a host has to be plain ASCII (an IDN in its xn-- form) and public.

Nothing leaves the process: see conftest.py in this directory.
"""

import importlib
import socket
import threading
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlmodel import select

STORE = "https://shop.example"
PRODUCTS_URL = f"{STORE}/wp-json/wc/v3/products"
WEBHOOKS_URL = f"{STORE}/wp-json/wc/v3/webhooks"
WEBHOOK_ADDRESS = "https://api.actualprice.test/api/v1/webhooks/woocommerce/1"
KEYS = "ck_0123456789:cs_0123456789"
NOT_ALLOWED = "Store URL is not allowed. Check the store address."
REMOTE_TEXT = "REMOTE-7f3a-<script>-internal-10.0.0.5"

# host name -> the non-public address it resolves to in these tests
INTERNAL_NAMES = {
    "localhost": "127.0.0.1",
    "internal.example": "10.0.0.5",
    "intranet.example": "192.168.1.20",
    "metadata.example": "169.254.169.254",
    "carrier.example": "100.64.0.1",
    "loopback6.example": "::1",
    "linklocal6.example": "fe80::1",
    "private6.example": "fc00::1",
    "mapped.example": "::ffff:127.0.0.1",
}

# IPv4 addresses spelled other than as a dotted quad. URL parsers that follow WHATWG read
# them all as an address (127.0.0.1 for the first five); getaddrinfo() reads some of them
# as names, which do not resolve, and the address check lets an unresolvable name pass.
# Refused by their form, before any lookup.
OTHER_IPV4_SPELLINGS = [
    "http://127.0.0.1.",
    "http://2130706433",
    "http://0x7f.1",
    "http://0x7f000001",
    "http://0177.0.0.1",
    "http://127.1",
    "http://127.0.0.01:8080",
    "http://93.184.216.34.",
    "http://shop.example.123",
    "http://0x",
]

# Store URLs (as the service uses them, scheme included) that must never be requested.
NOT_PUBLIC = [
    "http://127.0.0.1:8888",
    "http://127.0.0.1",
    "http://10.0.0.5:8080/admin",
    "http://192.168.1.1",
    "http://172.16.0.1",
    "http://169.254.169.254/latest/meta-data",
    "http://0.0.0.0:8000",
    "http://[::1]:8080",
    "http://[::ffff:127.0.0.1]",
    "http://[fe80::1]",
    *[f"http://{name}" for name in INTERNAL_NAMES],
    "https://internal.example:8443/wordpress",
]

BAD_SHAPE = [
    "",
    "shop.example",  # no scheme
    "ftp://shop.example",
    "file:///etc/passwd",
    "gopher://shop.example",
    "javascript:alert(1)",
    "HTTPS://shop.example",
    "https://user:pw@shop.example",
    "https://user@shop.example",
    "https://shop.example@internal.example",
    "https://shop.example?x=",
    "https://shop.example/x?y=",  # would cut off the /wp-json/... the service appends
    "https://shop.example/?rest_route=/",
    "https://shop.example#",
    "https://shop.example/x#y",
    "https://shop.example\\@internal.example",
    "https://shop.example\\.internal.example",
    "https://shop.example/wordpress\\..\\x",  # some parsers read a backslash as a slash
    "https://shop.example /x",
    "https://shop.example\n/x",
    "https://shop.example\t",
    "https://shop.example\x00",
    "https://caf\u00e9.example",
    "https://shop\u3002example",
    "https://shop.example:0",
    "https://shop.example:99999",
    "https://shop.example:",
    "https://shop.example:80a",
    "https://:80",
    "https://",
    "https:///x",
    "https://[::1",
    "https://[not-an-address]",
    "https://-shop.example",
    "https://shop.example/" + "a" * 2100,
    *OTHER_IPV4_SPELLINGS,
]
GOOD_SHAPE = [
    "https://shop.example",
    "http://shop.example",  # plain http: kept
    "https://shop.example:8443",  # any port: kept
    "https://shop.example/wordpress",  # WordPress in a sub-directory
    "https://shop.example/wp-json/wc/v3/products/42",
    "https://sub_domain.shop.example",
    "https://xn--caf-dma.example",
    "https://shop.example.",
    "https://123.example",  # a name that starts with digits is a name
    "https://shop.example/1.2.3.4",
    "http://93.184.216.34",
    "https://[2606:2800:220:1:248:1893:25c8:1946]/x",
]


def product(product_id=42, price="19.99", **more):
    return {"id": product_id, "name": "Widget", "sku": "W-1", "price": price, "type": "simple", **more}


@pytest.fixture
def woo(network):
    """The real WooCommerce service and HTTP client modules. shop.example is public, the INTERNAL_NAMES are not."""
    network.resolve("shop.example")
    for name, address in INTERNAL_NAMES.items():
        network.resolve(name, address)
    return SimpleNamespace(
        http_client=importlib.import_module("services.integration.http_client"),
        service=importlib.import_module("services.integration.woocommerce_service"),
        schemas=importlib.import_module("services.integration.schemas"),
        network=network,
    )


@pytest.fixture
def svc(woo):
    return woo.service.WooCommerceService()


# ---------------------------------------------------------------------------
# The check itself
# ---------------------------------------------------------------------------


class TestStoreUrlShape:
    @pytest.mark.parametrize("url", GOOD_SHAPE)
    def test_allowed(self, woo, url):
        assert woo.http_client.store_url_shape_problem(url) is None

    @pytest.mark.parametrize("url", BAD_SHAPE)
    def test_refused(self, woo, url):
        assert woo.http_client.store_url_shape_problem(url) is not None

    @pytest.mark.parametrize("url", [None, 5, b"https://shop.example", ["https://shop.example"]])
    def test_non_strings_are_refused(self, woo, url):
        assert woo.http_client.store_url_shape_problem(url) is not None

    @pytest.mark.parametrize("url", BAD_SHAPE)
    async def test_a_badly_shaped_url_is_refused_without_any_lookup(self, woo, url):
        assert await woo.http_client.store_url_problem(url) is not None
        assert woo.network.lookups == []


class TestStoreUrlAddress:
    async def test_public_host_is_allowed(self, woo):
        assert await woo.http_client.store_url_problem(f"{STORE}/wp-json/wc/v3/products") is None
        assert woo.network.lookups == ["shop.example"]

    @pytest.mark.parametrize("url", NOT_PUBLIC)
    async def test_private_loopback_and_link_local_addresses_are_refused(self, woo, url):
        assert await woo.http_client.store_url_problem(url) == "not a public address"

    async def test_the_lookup_runs_off_the_event_loop(self, woo, monkeypatch):
        """getaddrinfo() blocks. On the event loop it would stall every other request of the API process."""
        threads = []

        def lookup(host, *args, **kwargs):
            threads.append(threading.current_thread())
            return woo.network.getaddrinfo(host, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", lookup)

        assert await woo.http_client.store_url_problem(STORE) is None
        assert threads
        assert threading.main_thread() not in threads

    async def test_a_lookup_that_does_not_come_back_is_a_refusal(self, woo, monkeypatch):
        """getaddrinfo() has no timeout of its own. The lookup here answers only once the check has given up."""
        monkeypatch.setattr(woo.http_client, "DNS_CHECK_TIMEOUT_SECONDS", 0.05)
        given_up = threading.Event()

        def stuck_lookup(host, *args, **kwargs):
            given_up.wait(timeout=5)
            return woo.network.getaddrinfo(host, *args, **kwargs)

        monkeypatch.setattr(socket, "getaddrinfo", stuck_lookup)

        try:
            assert await woo.http_client.store_url_problem(STORE) == "could not be checked"
        finally:
            given_up.set()  # lets the worker thread finish

    async def test_a_lookup_that_raises_is_a_refusal(self, woo, monkeypatch):
        """
        Refused, and nothing is sent. Which reason is reported depends on where the
        failure is caught: around the validator ("could not be checked"), or inside it,
        since core.url_validation refuses a name it could not resolve ("not a public
        address"). Either is a refusal.
        """

        def broken_lookup(host, *args, **kwargs):
            raise UnicodeError("label empty or too long")

        monkeypatch.setattr(socket, "getaddrinfo", broken_lookup)

        assert await woo.http_client.store_url_problem(STORE) in {"could not be checked", "not a public address"}
        async with woo.http_client.RetryableClient(STORE, "woocommerce") as client:
            with pytest.raises(woo.http_client.StoreUrlNotAllowedError):
                await client.get(PRODUCTS_URL, auth=("ck_key", "cs_secret"))
        assert woo.network.requests == []


# ---------------------------------------------------------------------------
# Every time the URL is used: RetryableClient
# ---------------------------------------------------------------------------


class TestRetryableClientStoreRequests:
    @pytest.mark.parametrize("method", ["get", "post", "put", "delete"])
    @pytest.mark.parametrize("url", [*NOT_PUBLIC, "https://shop.example/x?y=", "https://user:pw@shop.example/x"])
    async def test_request_to_a_non_public_or_misshapen_url_is_not_sent(self, woo, method, url):
        async with woo.http_client.RetryableClient(url, "woocommerce") as client:
            with pytest.raises(woo.http_client.StoreUrlNotAllowedError) as refused:
                await getattr(client, method)(f"{url}/wp-json/wc/v3/products", auth=("ck_key", "cs_secret"))

        assert isinstance(refused.value, ValueError)
        assert str(refused.value) == "Store URL is not allowed"  # fixed: the URL is not echoed
        assert woo.network.requests == []

    async def test_public_store_is_requested_and_checked_before_every_request(self, woo):
        woo.network.answer("GET", f"{PRODUCTS_URL}?per_page=1", httpx.Response(200, json=[]))

        async with woo.http_client.RetryableClient(STORE, "woocommerce") as client:
            await client.get(PRODUCTS_URL, params={"per_page": 1})
            await client.get(PRODUCTS_URL, params={"per_page": 1})

        assert woo.network.sent == [("GET", f"{PRODUCTS_URL}?per_page=1")] * 2
        assert woo.network.lookups == ["shop.example", "shop.example"]

    async def test_a_name_that_starts_resolving_to_an_internal_address_is_refused_from_then_on(self, woo):
        """A URL that passed when it was saved is not trusted for ever: what the name resolves to can change."""
        woo.network.answer("GET", PRODUCTS_URL, httpx.Response(200, json=[]))

        async with woo.http_client.RetryableClient(STORE, "woocommerce") as client:
            await client.get(PRODUCTS_URL)
            woo.network.resolve("shop.example", "169.254.169.254")
            with pytest.raises(woo.http_client.StoreUrlNotAllowedError):
                await client.get(PRODUCTS_URL)

        assert woo.network.sent == [("GET", PRODUCTS_URL)]

    async def test_a_platform_without_a_rule_of_its_own_gets_the_same_check(self, woo):
        async with woo.http_client.RetryableClient("http://internal.example", "some-new-platform") as client:
            with pytest.raises(woo.http_client.StoreUrlNotAllowedError):
                await client.get("http://internal.example/api")

        assert woo.network.requests == []

    @pytest.mark.parametrize("url", OTHER_IPV4_SPELLINGS)
    async def test_other_ipv4_spellings_are_refused_without_a_lookup(self, woo, url):
        """A row saved with http://127.0.0.1. before the form check knew such spellings."""
        async with woo.http_client.RetryableClient(url, "woocommerce") as client:
            with pytest.raises(woo.http_client.StoreUrlNotAllowedError):
                await client.get(f"{url}/wp-json/wc/v3/products", auth=("ck_key", "cs_secret"))

        assert woo.network.requests == []
        assert woo.network.lookups == []

    async def test_refused_requests_do_not_open_the_stores_circuit_breaker(self, woo):
        woo.network.answer("GET", PRODUCTS_URL, httpx.Response(200, json=[]))

        async with woo.http_client.RetryableClient(STORE, "woocommerce") as client:
            for _ in range(6):
                with pytest.raises(woo.http_client.StoreUrlNotAllowedError):
                    await client.get(f"{STORE}/x?y=")
            response = await client.get(PRODUCTS_URL)

        assert response.status_code == 200

    async def test_deleted_products_do_not_open_the_stores_circuit_breaker(self, woo):
        """BUG-831: the store's other products could not be read, or pushed, for 30 s."""
        woo.network.answer("GET", f"{PRODUCTS_URL}/7", lambda _: httpx.Response(404, json={}))
        woo.network.answer("GET", PRODUCTS_URL, httpx.Response(200, json=[]))

        async with woo.http_client.RetryableClient(STORE, "woocommerce") as client:
            for _ in range(6):
                with pytest.raises(httpx.HTTPStatusError):
                    await client.get(f"{PRODUCTS_URL}/7")
            response = await client.get(PRODUCTS_URL)

        assert response.status_code == 200


class TestRetryAfter:
    """
    The Retry-After header of a 429 is written by the store. It used to be read with
    int(), so "2.0" (what Shopify's REST API sends) or any text turned the 429 into a
    ValueError. How long a call waits because of it is decided in rate_limit.py.
    """

    @pytest.mark.parametrize(
        ("header", "seconds"),
        [
            (None, None),
            ("", None),
            ("5", 5.0),
            (" 7 ", 7.0),
            ("2.0", 2.0),
            ("86400", 86400.0),
            ("86401", None),
            ("100000", None),
            ("1e400", None),
            ("inf", None),
            ("nan", None),
            ("0", None),
            ("-5", None),
            ("soon", None),
            ("Wed, 21 Oct 2026 07:28:00 GMT", None),
        ],
    )
    def test_header_is_read_defensively(self, woo, header, seconds):
        assert woo.http_client.retry_after_seconds(header) == seconds

    @pytest.mark.parametrize("header", ["soon", "2.0", "1e400", "-1", "Wed, 21 Oct 2026 07:28:00 GMT"])
    async def test_a_429_stays_a_429_whatever_the_header_says(self, woo, header):
        woo.network.answer("GET", PRODUCTS_URL, httpx.Response(429, headers={"Retry-After": header}))
        tracker = importlib.import_module("services.integration.rate_limit").rate_limit_tracker

        async with woo.http_client.RetryableClient(STORE, "woocommerce") as client:
            with pytest.raises(httpx.HTTPStatusError):
                await client.get(PRODUCTS_URL)

        assert (await tracker.get_state(STORE)).is_limited is True


# ---------------------------------------------------------------------------
# WooCommerceService: a refused URL is an ordinary failure, and nothing is sent
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("store_url", [*NOT_PUBLIC, "http://internal.example/x?y=", "https://user:pw@shop.example"])
class TestServiceWithAStoreUrlThatIsNotAllowed:
    @pytest.fixture(autouse=True)
    def _nothing_was_sent(self, woo):
        yield
        assert woo.network.requests == []

    async def test_verify_credentials(self, svc, store_url):
        assert await svc.verify_credentials(store_url, KEYS) is False

    async def test_health_check(self, svc, woo, store_url):
        assert await svc.health_check(store_url, KEYS) == woo.schemas.ConnectionStatus.UNHEALTHY

    async def test_fetch_products(self, svc, store_url):
        result = await svc.fetch_products(store_url, KEYS)

        assert (result.success, result.error, result.products) == (False, NOT_ALLOWED, None)

    async def test_fetch_single_product(self, svc, store_url):
        assert await svc.fetch_single_product(store_url, KEYS, "42") is None

    async def test_update_price(self, svc, woo, store_url):
        request = woo.schemas.PriceUpdateRequest(external_product_id="42", new_price=19.99)

        response = await svc.update_price(store_url, KEYS, request)

        assert (response.result, response.error) == (woo.schemas.PriceUpdateResult.FAILED, NOT_ALLOWED)

    async def test_register_webhooks(self, svc, store_url):
        results = await svc.register_webhooks(store_url, KEYS, WEBHOOK_ADDRESS, "the-secret")

        assert [(r.success, r.error) for r in results] == [(False, NOT_ALLOWED)] * 4

    async def test_unregister_webhooks(self, svc, store_url):
        assert await svc.unregister_webhooks(store_url, KEYS, ["1", "2"]) is False


class TestServiceWithAPublicStore:
    """Positive control, and what comes back when the store misbehaves."""

    async def test_verify_credentials_and_fetch_products(self, svc, woo):
        woo.network.answer("GET", f"{PRODUCTS_URL}?per_page=1", httpx.Response(200, json=[]))
        woo.network.answer(
            "GET",
            f"{PRODUCTS_URL}?per_page=100&page=1",
            httpx.Response(200, json=[product()], headers={"X-WP-TotalPages": "1"}),
        )

        assert await svc.verify_credentials(STORE, KEYS) is True
        result = await svc.fetch_products(STORE, KEYS)

        assert (result.success, [p.id for p in result.products], result.has_more) == (True, ["42"], False)
        assert all(request.headers["Authorization"].startswith("Basic ") for request in woo.network.requests)
        assert {request.url.host for request in woo.network.requests} == {"shop.example"}

    @pytest.mark.parametrize(
        "store_url", ["shop.example", "http://shop.example", "https://shop.example:8443/wordpress"]
    )
    async def test_scheme_less_plain_http_port_and_sub_directory_stores_still_work(self, svc, woo, store_url):
        base = store_url if "://" in store_url else f"https://{store_url}"
        woo.network.answer("GET", f"{base}/wp-json/wc/v3/products?per_page=1", httpx.Response(200, json=[]))

        assert await svc.health_check(store_url, KEYS) == woo.schemas.ConnectionStatus.HEALTHY

    @pytest.mark.parametrize(
        ("answer", "error"),
        [
            pytest.param(httpx.Response(500, text=REMOTE_TEXT), "The store returned an error", id="500"),
            pytest.param(httpx.Response(418, text=REMOTE_TEXT), "The store returned an error", id="418"),
            pytest.param(httpx.Response(401, text=REMOTE_TEXT), "Unauthorized", id="401"),
            pytest.param(httpx.ConnectError(REMOTE_TEXT), "Could not reach the store", id="connect-error"),
            pytest.param(httpx.ReadTimeout(REMOTE_TEXT), "Could not reach the store", id="timeout"),
            pytest.param(
                httpx.Response(200, text=REMOTE_TEXT), "The store returned an unexpected answer", id="not-json"
            ),
            pytest.param(
                httpx.Response(200, json={"message": REMOTE_TEXT}),
                "The store returned an unexpected answer",
                id="not-a-list",
            ),
            pytest.param(
                httpx.Response(200, json=[product(price=REMOTE_TEXT)]),
                "The store returned an unexpected answer",
                id="price-not-a-number",
            ),
            pytest.param(
                httpx.Response(200, json=[product()], headers={"X-WP-TotalPages": REMOTE_TEXT}),
                "The store returned an unexpected answer",
                id="page-count-not-a-number",
            ),
        ],
    )
    async def test_fetch_products_reports_a_fixed_text_never_what_the_store_said(self, svc, woo, answer, error):
        woo.network.answer("GET", f"{PRODUCTS_URL}?per_page=100&page=1", answer)

        result = await svc.fetch_products(STORE, KEYS)

        assert (result.success, result.error) == (False, error)

    @pytest.mark.parametrize(
        ("answer", "outcome", "error"),
        [
            pytest.param(httpx.Response(500, text=REMOTE_TEXT), "failed", "The store returned an error", id="500"),
            pytest.param(httpx.Response(404, text=REMOTE_TEXT), "product_not_found", "Product not found", id="404"),
            pytest.param(httpx.Response(401, text=REMOTE_TEXT), "unauthorized", "Unauthorized", id="401"),
            pytest.param(httpx.ConnectError(REMOTE_TEXT), "failed", "Could not reach the store", id="connect-error"),
        ],
    )
    async def test_update_price_reports_a_fixed_text(self, svc, woo, answer, outcome, error):
        woo.network.answer("GET", f"{PRODUCTS_URL}/42", httpx.Response(200, json=product()))
        woo.network.answer("PUT", f"{PRODUCTS_URL}/42", answer)
        request = woo.schemas.PriceUpdateRequest(external_product_id="42", new_price=25.0)

        response = await svc.update_price(STORE, KEYS, request)

        assert (response.result.value, response.error) == (outcome, error)

    async def test_update_price_with_keys_in_another_format_is_a_failure_not_an_exception(self, svc, woo):
        """Keys stored as "key|secret" (the product push's format) used to raise ValueError out of update_price."""
        request = woo.schemas.PriceUpdateRequest(external_product_id="42", new_price=25.0)

        response = await svc.update_price(STORE, "ck_0123456789|cs_0123456789", request)

        assert response.result == woo.schemas.PriceUpdateResult.FAILED
        assert woo.network.requests == []

    async def test_update_price_when_reading_the_price_back_fails_reports_a_fixed_text(self, svc, woo, monkeypatch):
        woo.network.answer("PUT", f"{PRODUCTS_URL}/42", httpx.Response(200, json={"id": 42}))
        answers = iter([None, RuntimeError(REMOTE_TEXT)])  # the price before the update, then the read-back

        async def fetch_single_product(*_args, **_kwargs):
            answer = next(answers)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        monkeypatch.setattr(svc, "fetch_single_product", fetch_single_product)
        request = woo.schemas.PriceUpdateRequest(external_product_id="42", new_price=25.0)

        response = await svc.update_price(STORE, KEYS, request)

        assert (response.result, response.error) == (
            woo.schemas.PriceUpdateResult.FAILED,
            "Price verification failed: Verification error",
        )

    async def test_update_price_lets_the_soft_time_limit_through_the_read_back(self, svc, woo, monkeypatch):
        """
        BUG-633 (2026-12-21): Celery's soft time limit (SoftTimeLimitExceeded, an Exception) ends
        the task. The read-back's broad except turned it into "Verification error", a failed
        push, and the task ran on until the hard limit killed the worker.
        """
        woo.network.answer("PUT", f"{PRODUCTS_URL}/42", httpx.Response(200, json={"id": 42}))
        answers = iter([None, SoftTimeLimitExceeded()])  # the price before the update, then the read-back

        async def fetch_single_product(*_args, **_kwargs):
            answer = next(answers)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        monkeypatch.setattr(svc, "fetch_single_product", fetch_single_product)
        request = woo.schemas.PriceUpdateRequest(external_product_id="42", new_price=25.0)

        with pytest.raises(SoftTimeLimitExceeded):
            await svc.update_price(STORE, KEYS, request)

    async def test_update_price_when_the_product_read_back_is_not_a_product(self, svc, woo):
        woo.network.answer("GET", f"{PRODUCTS_URL}/42", httpx.Response(200, json=product(price=REMOTE_TEXT)))
        woo.network.answer("PUT", f"{PRODUCTS_URL}/42", httpx.Response(200, json={}))
        request = woo.schemas.PriceUpdateRequest(external_product_id="42", new_price=25.0)

        response = await svc.update_price(STORE, KEYS, request)

        assert response.result == woo.schemas.PriceUpdateResult.FAILED
        assert "REMOTE" not in (response.error or "")

    @pytest.mark.parametrize(
        ("answer", "error"),
        [
            pytest.param(httpx.Response(404, text=REMOTE_TEXT), "The store returned an error", id="404"),
            pytest.param(httpx.ConnectError(REMOTE_TEXT), "Could not reach the store", id="connect-error"),
            pytest.param(
                httpx.Response(201, text=REMOTE_TEXT), "The store returned an unexpected answer", id="not-json"
            ),
        ],
    )
    async def test_register_webhooks_reports_a_fixed_text(self, svc, woo, answer, error):
        """str(HTTPStatusError) names the URL, the status and the reason phrase; it used to be the error."""
        woo.network.answer_webhook_registration(STORE)
        woo.network.answer("POST", WEBHOOKS_URL, answer)

        results = await svc.register_webhooks(STORE, KEYS, WEBHOOK_ADDRESS, "the-secret")

        assert [(r.success, r.error) for r in results] == [(False, error)] * 4


# ---------------------------------------------------------------------------
# The one WooCommerce request outside RetryableClient: the product push
# ---------------------------------------------------------------------------


class TestProductPushToWooCommerce:
    @pytest.fixture
    def push(self, woo, monkeypatch):
        module = importlib.import_module("services.integration.product_sync_service")
        # The keys as POST /woocommerce/connect stores them. (This was "ck_key|cs_secret",
        # the form the push used to look for and no code path ever stored; the push now
        # reads the stored form, see test_woocommerce_push.py.)
        monkeypatch.setattr(module, "decrypt_token", MagicMock(return_value="ck_key:cs_secret"))
        item = SimpleNamespace(
            id=uuid4(),
            name="Widget",
            description="A widget",
            category="Gadgets",
            sku="W-1",
            current_price=19.99,
            is_active=True,
        )

        async def run(store_url):
            integration = SimpleNamespace(
                id=uuid4(), store_url=store_url, access_token_encrypted=b"ciphertext", refresh_token_encrypted=None
            )
            return await module.ProductSyncService(db=AsyncMock())._push_to_woocommerce(item, integration)

        return run

    @pytest.mark.parametrize("store_url", [*NOT_PUBLIC, "http://internal.example/x?y=", "https://user:pw@shop.example"])
    async def test_store_url_that_is_not_allowed_gets_nothing(self, push, woo, store_url):
        result = await push(store_url)

        assert result == {"success": False, "error": NOT_ALLOWED, "error_code": "INVALID_STORE_URL"}
        assert woo.network.requests == []

    @pytest.mark.parametrize("store_url", [STORE, "shop.example", f"{STORE}/"])
    async def test_public_store_gets_the_product(self, push, woo, store_url):
        woo.network.answer("POST", PRODUCTS_URL, httpx.Response(201, json={"id": 42, "permalink": f"{STORE}/p/widget"}))

        result = await push(store_url)

        assert result == {
            "success": True,
            "external_product_id": "42",
            "external_url": f"{STORE}/p/widget",
            "platform": "woocommerce",
        }
        assert woo.network.sent == [("POST", PRODUCTS_URL)]

    @pytest.mark.parametrize(
        ("answer", "error", "code"),
        [
            pytest.param(
                httpx.Response(400, json={"message": REMOTE_TEXT}),
                "WooCommerce rejected the product",
                "BAD_REQUEST",
                id="400",
            ),
            pytest.param(
                httpx.Response(400, text=REMOTE_TEXT), "WooCommerce rejected the product", "BAD_REQUEST", id="400-text"
            ),
            pytest.param(
                httpx.Response(400, json={"message": "Invalid or duplicated SKU. " + REMOTE_TEXT}),
                "A product with SKU 'W-1' already exists in WooCommerce",
                "DUPLICATE_SKU",
                id="duplicate-sku",
            ),
            pytest.param(
                httpx.Response(401, text=REMOTE_TEXT),
                "Invalid WooCommerce credentials",
                "INVALID_CREDENTIALS",
                id="401",
            ),
            pytest.param(httpx.Response(503, text=REMOTE_TEXT), "WooCommerce returned an error", "API_ERROR", id="503"),
            pytest.param(
                httpx.ConnectError(REMOTE_TEXT),
                "Could not push the product to WooCommerce",
                "UNKNOWN_ERROR",
                id="connect",
            ),
            pytest.param(
                httpx.Response(201, text=REMOTE_TEXT),
                "Could not push the product to WooCommerce",
                "UNKNOWN_ERROR",
                id="201-text",
            ),
            pytest.param(
                httpx.Response(201, json={"id": f"42/../../{REMOTE_TEXT}"}),
                "WooCommerce returned an unexpected answer",
                "API_ERROR",
                id="id-not-a-number",
            ),
            pytest.param(
                httpx.Response(201, json={"id": True}),
                "WooCommerce returned an unexpected answer",
                "API_ERROR",
                id="id-bool",
            ),
            pytest.param(
                httpx.Response(201, json=[REMOTE_TEXT]),
                "WooCommerce returned an unexpected answer",
                "API_ERROR",
                id="list",
            ),
        ],
    )
    async def test_what_the_store_answers_is_not_passed_on(self, push, woo, answer, error, code):
        woo.network.answer("POST", PRODUCTS_URL, answer)

        result = await push(STORE)

        assert result == {"success": False, "error": error, "error_code": code}

    @pytest.mark.parametrize("permalink", ["javascript:alert(1)", "data:text/html,x", "//attacker.example", 5, None])
    async def test_a_permalink_that_is_not_a_web_address_is_dropped(self, push, woo, permalink):
        woo.network.answer("POST", PRODUCTS_URL, httpx.Response(201, json={"id": 42, "permalink": permalink}))

        result = await push(STORE)

        assert (result["success"], result["external_product_id"], result["external_url"]) == (True, "42", None)


# ---------------------------------------------------------------------------
# When the URL is saved, and rows that were saved before
# ---------------------------------------------------------------------------

CONNECT = "/api/v1/integrations/woocommerce/connect"
INIT = "/api/v1/integrations/oauth/init"
REFUSED = {
    "detail": "This store URL cannot be used. Enter the public address of your store, for example https://shop.example.com"
}
WOOCOMMERCE_USES_API_KEYS = {
    "detail": "WooCommerce stores are connected with API keys. Enter your store's consumer key and secret instead."
}
# As a merchant would type them: the routes add https:// when there is no scheme (http:// for localhost).
TYPED_NOT_ALLOWED = [
    "http://127.0.0.1:8888",
    "127.0.0.1:8888",
    "localhost:8888",
    "http://169.254.169.254",
    "internal.example",
    "https://intranet.example/wordpress",
    "http://[::1]:8080",
    "https://user:pw@shop.example",
    "https://shop.example/?rest_route=",
    "https://shop.example#x",
    "ftp://shop.example",
    "https://caf\u00e9.example",
    "http://127.0.0.1.",  # accepted until the form check knew other IPv4 spellings
    "http://0x7f.1:8080",
]


def connect_body(store_url):
    return {"store_url": store_url, "consumer_key": "ck_0123456789", "consumer_secret": "cs_0123456789"}


class TestSavingAStoreUrl:
    @pytest.mark.parametrize("store_url", TYPED_NOT_ALLOWED)
    async def test_connect_refuses_and_neither_requests_nor_stores(
        self, make_app, routes, woo, untouched_db, user_id, store_url
    ):
        client = make_app(routes.oauth, session=untouched_db, user=SimpleNamespace(id=user_id))

        response = await client.post(CONNECT, json=connect_body(store_url))

        assert (response.status_code, response.json()) == (400, REFUSED)
        assert untouched_db.used == []
        assert woo.network.requests == []

    @pytest.mark.parametrize("store_url", TYPED_NOT_ALLOWED)
    async def test_oauth_init_for_woocommerce_refuses_and_stores_nothing(
        self, make_app, routes, woo, untouched_db, user_id, store_url
    ):
        client = make_app(routes.oauth, session=untouched_db, user=SimpleNamespace(id=user_id))

        response = await client.post(INIT, json={"platform": "woocommerce", "store_url": store_url})

        # Since BUG-621 /oauth/init refuses WooCommerce before it looks at the URL (see
        # test_woocommerce_store_address.py); it answered REFUSED for these before.
        assert (response.status_code, response.json()) == (400, WOOCOMMERCE_USES_API_KEYS)
        assert untouched_db.used == []
        assert woo.network.requests == []

    @pytest.mark.parametrize(
        ("typed", "base"),
        [
            ("https://shop.example", "https://shop.example"),
            ("shop.example", "https://shop.example"),
            ("http://shop.example", "http://shop.example"),
            ("https://shop.example:8443/wordpress", "https://shop.example:8443/wordpress"),
        ],
    )
    async def test_connect_accepts_a_public_store(
        self, make_app, routes, woo, session_factory, db, tables, user_id, typed, base
    ):
        client = make_app(routes.oauth, session=session_factory, user=SimpleNamespace(id=user_id))
        woo.network.answer("GET", f"{base}/wp-json/wc/v3/products?per_page=1", httpx.Response(200, json=[]))
        woo.network.answer_webhook_registration(base)

        response = await client.post(CONNECT, json=connect_body(typed))

        assert response.status_code == 200, response.text
        [row] = (await db.execute(select(tables.Integration))).scalars().all()
        assert (row.store_url, row.status, row.user_id) == (typed, tables.IntegrationStatus.ACTIVE, user_id)
        assert {request.url.host for request in woo.network.requests} == {"shop.example"}

    async def test_oauth_init_for_woocommerce_refuses_a_public_store_too(
        self, make_app, routes, woo, session_factory, db, tables, user_id
    ):
        """It answered the store's WP admin page and stored a DISCONNECTED row before BUG-621."""
        client = make_app(routes.oauth, session=session_factory, user=SimpleNamespace(id=user_id))

        response = await client.post(INIT, json={"platform": "woocommerce", "store_url": STORE})

        assert (response.status_code, response.json()) == (400, WOOCOMMERCE_USES_API_KEYS)
        assert (await db.execute(select(tables.Integration))).scalars().all() == []
        assert (woo.network.requests, woo.network.lookups) == ([], [])


class TestRowsSavedBeforeTheCheck:
    """integrations.store_url values that were stored when nothing validated them."""

    @pytest.fixture
    async def rows(self, db, tables, user_id):
        encrypt = importlib.import_module("core.encryption").encrypt_token

        async def add(store_url, **fields):
            row = tables.Integration(
                user_id=user_id,
                platform=tables.EcommercePlatform.WOOCOMMERCE,
                store_url=store_url,
                status=tables.IntegrationStatus.ACTIVE,
                access_token_encrypted=encrypt(KEYS),
                last_sync_at=datetime(2026, 1, 1, tzinfo=UTC),
                **fields,
            )
            db.add(row)
            await db.commit()
            return row

        return add

    @pytest.mark.parametrize(
        "store_url", ["http://internal.example:8080", "http://169.254.169.254/latest?x=", "localhost:8888"]
    )
    async def test_manual_health_check_sends_nothing_and_reports_unhealthy(
        self, make_app, routes, woo, session_factory, db, tables, user_id, rows, store_url
    ):
        row = await rows(store_url)
        client = make_app(routes.operations, session=session_factory, user=SimpleNamespace(id=user_id))

        response = await client.get(f"/api/v1/integrations/{row.id}/health")

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "unhealthy"
        assert woo.network.requests == []
        await db.refresh(row)
        assert (row.status, row.error_message) == (
            tables.IntegrationStatus.ERROR,
            "Could not reach the store. Check the store URL.",
        )

    async def test_new_keys_for_such_a_row_are_not_sent_to_it(
        self, make_app, routes, woo, session_factory, db, tables, user_id, rows
    ):
        row = await rows("http://internal.example:8080")
        client = make_app(routes.crud, session=session_factory, user=SimpleNamespace(id=user_id))

        response = await client.patch(
            f"/api/v1/integrations/{row.id}", json={"consumer_key": "ck_9876543210", "consumer_secret": "cs_9876543210"}
        )

        assert response.status_code == 400
        assert woo.network.requests == []

    async def test_health_poll_skips_the_bad_rows_and_checks_the_good_one(
        self, woo, session_factory, db, tables, rows, monkeypatch
    ):
        """The Celery task behind the request every 30 minutes: one loop over every integration."""
        tasks = importlib.import_module("workers.tasks.sync_verification_tasks")
        monkeypatch.setattr(tasks, "get_task_session_maker", lambda: session_factory)
        bad_first = await rows("http://internal.example:8080")
        good = await rows(STORE)
        bad_last = await rows("http://169.254.169.254/latest/meta-data?x=")
        woo.network.answer("GET", f"{PRODUCTS_URL}?per_page=1", httpx.Response(200, json=[]))

        results = await tasks._check_all_integration_health()

        assert (results["checked"], results["healthy"], results["unhealthy"], results["errors"]) == (3, 1, 2, 0)
        assert woo.network.sent == [("GET", f"{PRODUCTS_URL}?per_page=1")]
        for row in (bad_first, good, bad_last):
            await db.refresh(row)
        assert [row.status for row in (bad_first, good, bad_last)] == [
            tables.IntegrationStatus.ERROR,
            tables.IntegrationStatus.ACTIVE,
            tables.IntegrationStatus.ERROR,
        ]
