"""
Tests for services/audit/store_scanner.py: the store fetch behind the public,
unauthenticated GET /api/v1/audit/price-check/stream.

Before, the scanner checked nothing: the caller chose scheme, host, port, path and query,
httpx followed up to 20 redirects per request to any address, bodies were read whole,
there was no deadline, and exception text and the store's HTTP status reached the stream.
What is pinned here:

  * every request goes through core.safe_fetch: an internal store, a redirect to an
    internal address and a name whose next DNS answer is internal are never contacted,
    and the connection goes to the address that was checked;
  * the URL is rebuilt from the scheme and host the caller typed;
  * Shopify first, then WooCommerce, one request each; MAX_PRODUCTS is a real cap;
  * one deadline for the whole scan; at most four store fetches at once, and no store's
    answer kept by a scan while it waits for its next fetch;
  * a store's answer is hostile: bad rows are skipped, never raised on, text is taken
    only as text and URLs handed on to a browser only as http(s);
  * the caller gets fixed messages only; log lines quote and cut what they carry, and
    never write out a body (as the repr of a UnicodeDecodeError would).

Nothing here reaches a real resolver or leaves the process: names resolve from a table
(core.url_validation.socket.getaddrinfo) and the transport underneath the pinning is an
httpx.MockTransport (core.safe_fetch._wire_transport). Everything else is the real code.
"""

import asyncio
import gc
import itertools
import json
import socket
import threading
import time
import tracemalloc
import weakref
from unittest.mock import patch

import httpx
import pytest

import services.audit.store_scanner as scanner

PUBLIC = "93.184.216.34"
OTHER_PUBLIC = "93.184.216.35"
SHOP = "https://shop.example"
SHOPIFY = "/products.json?limit=30"
WOO = "/wp-json/wc/store/products?per_page=30"

FIXED_MESSAGES = {
    scanner.DETECTION_FAILED,
    scanner.NO_PRODUCTS.format(platform="shopify"),
    scanner.NO_PRODUCTS.format(platform="woocommerce"),
    scanner.TIMED_OUT,
    scanner.SCAN_FAILED,
}


# ── The network underneath the real fetch ─────────────────────────────


def requested_url(request: httpx.Request) -> str:
    """The URL a request was sent for: it goes to the checked address, and its Host header names the host."""
    return f"{request.url.scheme}://{request.headers['host']}{request.url.raw_path.decode('ascii')}"


class Internet:
    """
    Names from a table, pages by URL. A name not in the table does not resolve; a URL
    without a page is a 404. An entry of the table is a list of answers, one per lookup,
    the last one repeating, so a name can answer differently each time it is asked, as a
    hostile DNS server would. Every lookup and every request is recorded.
    """

    def __init__(self):
        self.names: dict[str, list] = {"shop.example": [[PUBLIC]], "www.shop.example": [[PUBLIC]]}
        self.pages: dict[str, object] = {}
        self.lookups: list[str] = []
        self.lookup_threads: list[str] = []
        self.requests: list[httpx.Request] = []

    def resolve(self, name: str, *answers) -> None:
        self.names[name] = list(answers)

    def page(self, url: str, answer) -> None:
        """`answer`: a callable taking the request and returning an httpx.Response (or awaitable), or raising."""
        self.pages[url] = answer

    def getaddrinfo(self, host, *args, **kwargs):
        self.lookups.append(host)
        self.lookup_threads.append(threading.current_thread().name)
        answers = self.names.get(host)
        if answers is None:
            raise socket.gaierror(socket.EAI_NONAME, "no such host in the test's table")
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, 0, 0, 0))
            if ":" in address
            else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))
            for address in answer
        ]

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.pages.get(requested_url(request))
        if answer is None:
            return httpx.Response(404, text="Not Found")
        response = answer(request)
        if asyncio.iscoroutine(response):
            response = await response
        return response

    @property
    def urls(self) -> list[str]:
        return [requested_url(request) for request in self.requests]

    @property
    def addresses(self) -> list[str]:
        return [request.url.host for request in self.requests]


@pytest.fixture
def internet():
    net = Internet()
    with (
        patch("core.safe_fetch._wire_transport", side_effect=lambda verify: httpx.MockTransport(net.handle)),
        patch("core.url_validation.socket.getaddrinfo", side_effect=net.getaddrinfo),
    ):
        yield net


def json_page(payload, status_code: int = 200):
    """A page answering `payload` as JSON (a new response for every request)."""
    return lambda request: httpx.Response(status_code, json=payload)


def raw_page(content: bytes | str, status_code: int = 200, headers=None):
    return lambda request: httpx.Response(status_code, content=content, headers=headers)


def redirect_to(location: str, status_code: int = 301):
    return lambda request: httpx.Response(status_code, headers=[(b"Location", location.encode())])


def shopify_product(i: int, **overrides) -> dict:
    """A product as Shopify's public /products.json writes it."""
    product = {
        "id": 7000000000 + i,
        "title": f"Product {i}",
        "handle": f"product-{i}",
        "body_html": "<p>" + "A well made product. " * 120 + "</p>",
        "published_at": "2026-01-01T10:00:00-05:00",
        "vendor": "Acme",
        "product_type": "Widgets",
        "tags": ["new", "sale", "widgets"],
        "variants": [
            {
                "id": 40000000000 + i * 10 + v,
                "title": f"Size {v}",
                "option1": f"Size {v}",
                "sku": f"SKU-{i}-{v}",
                "requires_shipping": True,
                "taxable": True,
                "available": True,
                "price": f"{10 + i}.99",
                "grams": 250,
                "compare_at_price": f"{20 + i}.00" if v == 0 else None,
                "position": v + 1,
                "product_id": 7000000000 + i,
            }
            for v in range(3)
        ],
        "images": [
            {"id": 30000000000 + i * 10 + n, "src": f"https://cdn.shopify.com/s/files/1/0001/products/{i}-{n}.jpg"}
            for n in range(2)
        ],
        "options": [{"name": "Size", "position": 1, "values": ["Size 0", "Size 1", "Size 2"]}],
    }
    product.update(overrides)
    return product


def product_without_a_page() -> dict:
    """One whose store is not asked for its currency (see TestTheCurrencyOfAShopifyStore)."""
    return shopify_product(1, handle=None)


def woo_product(i: int, **overrides) -> dict:
    """A product as the WooCommerce Store API writes it (prices in minor units, as text)."""
    product = {
        "id": 100 + i,
        "name": f"Mug {i}",
        "slug": f"mug-{i}",
        "permalink": f"https://woo.example/product/mug-{i}/",
        "prices": {
            "price": f"{1000 + i}",
            "regular_price": f"{1500 + i}",
            "sale_price": f"{1000 + i}",
            "currency_code": "USD",
            "currency_minor_unit": 2,
        },
        "categories": [{"id": 1, "name": "Mugs", "slug": "mugs"}, {"id": 2, "name": "Kitchen", "slug": "kitchen"}],
        "images": [{"id": 500 + i, "src": f"https://woo.example/wp-content/uploads/mug-{i}.jpg"}],
    }
    product.update(overrides)
    return product


def assert_untouched(internet, *, lookups=()):
    assert internet.requests == []
    assert internet.lookups == list(lookups)


# ── What legitimate callers type ──────────────────────────────────────


class TestLegitimateStores:
    @pytest.mark.parametrize(
        ("typed", "requested"),
        [
            ("shop.example", f"{SHOP}{SHOPIFY}"),
            ("https://shop.example", f"{SHOP}{SHOPIFY}"),
            ("http://shop.example", f"http://shop.example{SHOPIFY}"),
            ("https://shop.example/", f"{SHOP}{SHOPIFY}"),
            ("  shop.example/  ", f"{SHOP}{SHOPIFY}"),
            ("www.shop.example", f"https://www.shop.example{SHOPIFY}"),
            ("HTTPS://SHOP.EXAMPLE", f"{SHOP}{SHOPIFY}"),
            ("Shop.Example/collections/all?page=2#top", f"{SHOP}{SHOPIFY}"),
            ("shop.example:443", f"{SHOP}{SHOPIFY}"),
            ("https://user:secret@shop.example:8443/admin", f"{SHOP}{SHOPIFY}"),
            ("shop.example/?ref=https://x", f"{SHOP}{SHOPIFY}"),  # only a scheme at the very start counts
        ],
    )
    async def test_the_catalogue_of_the_typed_host_is_read(self, internet, typed, requested):
        """Only the scheme and the host are kept: no caller-chosen port, user, path or query reaches a request."""
        internet.page(requested, json_page({"products": [product_without_a_page()]}))

        result = await scanner.scan_store(typed)

        assert result.error == ""
        assert result.platform == "shopify"
        assert [p.title for p in result.products] == ["Product 1"]
        assert internet.urls == [requested]
        assert internet.addresses == [PUBLIC]
        assert requested.startswith(result.store_url)

    async def test_the_products_of_a_shopify_store_are_read_as_before(self, internet):
        internet.page(f"{SHOP}{SHOPIFY}", json_page({"products": [shopify_product(1), shopify_product(2)]}))

        result = await scanner.scan_store("shop.example")

        assert result == scanner.ScanResult(
            store_name="Shop Example",
            store_url=SHOP,
            platform="shopify",
            products=[
                scanner.ScannedProduct(
                    title=f"Product {i}",
                    price=float(f"{10 + i}.99"),
                    compare_at_price=20.0 + i,
                    product_type="Widgets",
                    vendor="Acme",
                    image_url=f"https://cdn.shopify.com/s/files/1/0001/products/{i}-0.jpg",
                    url=f"{SHOP}/products/product-{i}",
                )
                for i in (1, 2)
            ],
            error="",
        )

    async def test_a_store_on_myshopify_gets_its_name_as_before(self, internet):
        internet.resolve("my-cool-store.myshopify.com", [PUBLIC])
        internet.page(f"https://my-cool-store.myshopify.com{SHOPIFY}", json_page({"products": [shopify_product(1)]}))

        result = await scanner.scan_store("my-cool-store.myshopify.com")

        assert result.store_name == "My Cool Store"
        assert result.products[0].url == "https://my-cool-store.myshopify.com/products/product-1"

    async def test_an_internationalised_store_domain_is_read(self, internet):
        """The name is converted once, as httpx converts it, and that spelling is looked up and requested."""
        internet.resolve("xn--mnchen-shop-thb.de", [PUBLIC])
        internet.page(f"https://xn--mnchen-shop-thb.de{SHOPIFY}", json_page({"products": [product_without_a_page()]}))

        result = await scanner.scan_store("münchen-shop.de")

        assert result.error == ""
        assert result.store_name == "München Shop De"
        assert internet.lookups == ["xn--mnchen-shop-thb.de"]
        assert internet.urls == [f"https://xn--mnchen-shop-thb.de{SHOPIFY}"]

    @pytest.mark.parametrize(
        "location",
        [
            f"https://www.shop.example{SHOPIFY}",  # to the primary domain
            f"https://shop.example{SHOPIFY}",  # http to https
        ],
    )
    async def test_a_store_that_redirects_to_its_primary_domain_or_to_https_is_read(self, internet, location):
        internet.page(f"http://shop.example{SHOPIFY}", redirect_to(location))
        internet.page(location, json_page({"products": [product_without_a_page()]}))

        result = await scanner.scan_store("http://shop.example")

        assert result.error == ""
        assert [p.title for p in result.products] == ["Product 1"]
        assert internet.urls == [f"http://shop.example{SHOPIFY}", location]

    async def test_a_store_reached_through_three_redirects_is_read(self, internet):
        """The myshopify.com name, then https, then the store's own domain, then www: three redirects, each checked."""
        internet.resolve("my-store.myshopify.com", [PUBLIC])
        hops = [
            f"http://my-store.myshopify.com{SHOPIFY}",
            f"https://my-store.myshopify.com{SHOPIFY}",
            f"https://shop.example{SHOPIFY}",
            f"https://www.shop.example{SHOPIFY}",
        ]
        for here, there in itertools.pairwise(hops):
            internet.page(here, redirect_to(there))
        internet.page(hops[-1], json_page({"products": [product_without_a_page()]}))

        result = await scanner.scan_store("http://my-store.myshopify.com")

        assert result.error == ""
        assert [p.title for p in result.products] == ["Product 1"]
        assert internet.urls == hops
        assert internet.lookups == [
            "my-store.myshopify.com",
            "my-store.myshopify.com",
            "shop.example",
            "www.shop.example",
        ]

    async def test_a_store_typed_as_a_public_ipv6_address_is_read_at_that_address(self, internet):
        """An IP literal is checked as it is (no lookup), and stays in brackets in the URL that is requested."""
        typed = "https://[2606:4700:4700::1111]/"
        internet.page(f"https://[2606:4700:4700::1111]{SHOPIFY}", json_page({"products": [product_without_a_page()]}))

        result = await scanner.scan_store(typed)

        assert result.error == ""
        assert result.store_url == "https://[2606:4700:4700::1111]"
        assert internet.urls == [f"https://[2606:4700:4700::1111]{SHOPIFY}"]
        assert internet.addresses == ["2606:4700:4700::1111"]
        assert internet.lookups == []

    async def test_the_catalogue_is_asked_for_as_json_by_the_scanner(self, internet):
        internet.page(f"{SHOP}{SHOPIFY}", json_page({"products": [product_without_a_page()]}))

        await scanner.scan_store(SHOP)

        [request] = internet.requests
        assert request.headers["accept"] == "application/json"
        assert request.headers["user-agent"] == "ActualPrice-Scanner/1.0 (+https://getactualprice.com)"

    async def test_a_woocommerce_store_is_read_after_the_shopify_url_answers_404(self, internet):
        internet.resolve("woo.example", [PUBLIC])
        internet.page(f"https://woo.example{WOO}", json_page([woo_product(1), woo_product(2)]))

        result = await scanner.scan_store("https://woo.example/shop/")

        assert result.error == ""
        assert result.platform == "woocommerce"
        assert internet.urls == [f"https://woo.example{SHOPIFY}", f"https://woo.example{WOO}"]
        assert result.products == [
            scanner.ScannedProduct(
                title=f"Mug {i}",
                price=(1000 + i) / 100,
                compare_at_price=(1500 + i) / 100,
                product_type="Mugs, Kitchen",
                vendor="",
                image_url=f"https://woo.example/wp-content/uploads/mug-{i}.jpg",
                url=f"https://woo.example/product/mug-{i}/",
                currency="USD",
            )
            for i in (1, 2)
        ]

    async def test_a_realistic_250_product_catalogue_yields_the_first_30(self, internet):
        """A store that ignores limit=30 (a real catalogue page is about 1.5 MB): only MAX_PRODUCTS rows are taken."""
        body = json.dumps({"products": [shopify_product(i) for i in range(250)]})
        assert 900_000 < len(body) < scanner.MAX_STORE_RESPONSE_BYTES
        internet.page(f"{SHOP}{SHOPIFY}", raw_page(body, headers={"Content-Type": "application/json"}))

        result = await scanner.scan_store(SHOP)

        assert result.error == ""
        assert [p.title for p in result.products] == [f"Product {i}" for i in range(30)]

    async def test_a_woocommerce_store_answering_100_rows_yields_30(self, internet):
        internet.resolve("woo.example", [PUBLIC])
        internet.page(f"https://woo.example{WOO}", json_page([woo_product(i) for i in range(100)]))

        result = await scanner.scan_store("woo.example")

        assert len(result.products) == scanner.MAX_PRODUCTS == 30
        assert result.products[-1].title == "Mug 29"

    async def test_lookups_run_on_the_scanners_own_threads(self, internet):
        """A stranger chooses the names: their lookups must not hold the threads the API's other fetches use."""
        internet.page(f"{SHOP}{SHOPIFY}", json_page({"products": [shopify_product(1)]}))

        await scanner.scan_store(SHOP)

        assert internet.lookup_threads
        assert all(name.startswith("price-check-dns") for name in internet.lookup_threads), internet.lookup_threads


# ── Where requests may go ─────────────────────────────────────────────


class TestTheCurrencyOfAShopifyStore:
    """Its catalogue names none, so pounds were compared with a competitor's dollars (BUG-686)."""

    PAGE = f"{SHOP}/products/product-1.json"

    @staticmethod
    def own_json(**variant) -> dict:
        """What Shopify's public /products/product-1.json holds of the product, in short."""
        return {"product": {"title": "Product 1", "variants": [{"price": "11.99", **variant}]}}

    @pytest.fixture
    def store(self, internet):
        rows = [product_without_a_page(), shopify_product(1), shopify_product(2)]
        internet.page(f"{SHOP}{SHOPIFY}", json_page({"products": rows}))
        return internet

    async def test_it_is_the_one_its_first_product_with_a_page_names(self, store):
        store.page(self.PAGE, json_page(self.own_json(price_currency="GBP")))

        result = await scanner.scan_store(SHOP)

        assert [product.currency for product in result.products] == ["GBP"] * 3
        assert store.urls == [f"{SHOP}{SHOPIFY}", self.PAGE]

    @pytest.mark.parametrize(
        "answer",
        [
            json_page({}, status_code=404),
            redirect_to("http://127.0.0.1/products/product-1.json"),
            raw_page("<html>no JSON</html>"),
            json_page([]),
            json_page({"product": None}),
            json_page({"product": {"variants": []}}),
            json_page({"product": {"variants": "11.99"}}),
            json_page(own_json()),
            json_page(own_json(price_currency=None)),
            json_page(own_json(price_currency="pounds")),
            json_page(own_json(price="13.50", price_currency="EUR")),  # what the store shows another country
        ],
    )
    async def test_an_answer_that_does_not_name_it_costs_only_the_currency(self, store, answer):
        store.page(self.PAGE, answer)

        result = await scanner.scan_store(SHOP)

        assert (result.platform, result.error) == ("shopify", "")
        assert [product.currency for product in result.products] == [""] * 3
        assert store.addresses == [PUBLIC] * 2

    async def test_the_question_is_checked_like_every_request(self, store):
        store.resolve("shop.example", [PUBLIC], ["127.0.0.1"])

        result = await scanner.scan_store(SHOP)

        assert [product.currency for product in result.products] == [""] * 3
        assert store.addresses == [PUBLIC]

    async def test_the_question_has_a_deadline_of_its_own(self, store, monkeypatch):
        monkeypatch.setattr(scanner, "CURRENCY_DEADLINE_SECONDS", 0.1)

        async def never_mind(request):
            await asyncio.sleep(10)

        store.page(self.PAGE, never_mind)

        started = time.monotonic()
        result = await scanner.scan_store(SHOP)

        assert (result.error, len(result.products)) == ("", 3)
        assert time.monotonic() - started < 8  # not waited for

    async def test_a_woocommerce_store_is_not_asked(self, internet):
        internet.page(f"{SHOP}{WOO}", json_page([woo_product(1)]))

        result = await scanner.scan_store(SHOP)

        assert result.platform == "woocommerce"
        assert internet.urls == [f"{SHOP}{SHOPIFY}", f"{SHOP}{WOO}"]


class TestWhereRequestsGo:
    @pytest.mark.parametrize(
        "typed",
        [
            "http://169.254.169.254",
            "http://169.254.169.254/latest/meta-data/?x=",
            "127.0.0.1",
            "http://127.0.0.1:6379/",
            "http://10.0.0.5:8080/admin?x=",
            "http://[::1]/",
            "https://[fd00::1]:8443/",
            "0.0.0.0",
            "http://192.168.1.1#",
            "https://[::ffff:127.0.0.1]/",  # loopback, written as an IPv4-mapped IPv6 address
            "http://[::ffff:a9fe:a9fe]/",  # 169.254.169.254, the same way
        ],
    )
    async def test_an_internal_address_is_never_requested(self, internet, typed):
        result = await scanner.scan_store(typed)

        assert result.error == scanner.DETECTION_FAILED
        assert result.platform == "unknown"
        assert_untouched(internet)

    async def test_a_name_that_resolves_to_an_internal_address_is_never_requested(self, internet):
        internet.resolve("intranet.example", ["10.0.0.7"])

        result = await scanner.scan_store("https://intranet.example")

        assert result.error == scanner.DETECTION_FAILED
        assert_untouched(internet, lookups=["intranet.example"])  # and not looked up again for WooCommerce

    async def test_a_name_with_one_internal_address_among_public_ones_is_never_requested(self, internet):
        internet.resolve("mixed.example", [PUBLIC, "127.0.0.1"])

        result = await scanner.scan_store("mixed.example")

        assert result.error == scanner.DETECTION_FAILED
        assert_untouched(internet, lookups=["mixed.example"])

    async def test_a_name_that_does_not_resolve_is_never_requested(self, internet):
        result = await scanner.scan_store("https://no-such-store.example")

        assert result.error == scanner.DETECTION_FAILED
        assert_untouched(internet, lookups=["no-such-store.example"])

    async def test_a_name_whose_next_answer_is_internal_is_contacted_where_it_was_checked(self, internet):
        """One lookup per request, and the request goes to its answer: there is no second answer to change."""
        internet.resolve("rebind.example", [PUBLIC], ["127.0.0.1"])
        internet.page(f"https://rebind.example{SHOPIFY}", json_page({"products": [product_without_a_page()]}))

        result = await scanner.scan_store("rebind.example")

        assert result.error == ""
        assert internet.lookups == ["rebind.example"]
        assert internet.addresses == [PUBLIC]
        assert [request.headers["host"] for request in internet.requests] == ["rebind.example"]

    async def test_a_woocommerce_request_whose_answer_turned_internal_is_never_sent(self, internet):
        """The second request has a lookup of its own; an internal answer to it is refused, not contacted."""
        internet.resolve("rebind.example", [PUBLIC], ["127.0.0.1"])
        internet.page(f"https://rebind.example{WOO}", json_page([woo_product(1)]))

        result = await scanner.scan_store("rebind.example")

        assert result.error == scanner.DETECTION_FAILED
        assert internet.lookups == ["rebind.example", "rebind.example"]
        assert internet.urls == [f"https://rebind.example{SHOPIFY}"]  # the 404; the WooCommerce request never left
        assert internet.addresses == [PUBLIC]

    @pytest.mark.parametrize(
        "location",
        [
            "http://127.0.0.1:6379/",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/",
            "http://intranet.example/",  # a name that resolves to 10.0.0.7
            "ftp://shop.example/",
        ],
    )
    async def test_a_redirect_to_an_internal_address_is_not_followed(self, internet, location):
        internet.resolve("intranet.example", ["10.0.0.7"])
        internet.page(f"{SHOP}{SHOPIFY}", redirect_to(location, 302))
        internet.page(f"{SHOP}{WOO}", redirect_to(location, 302))

        result = await scanner.scan_store(SHOP)

        assert result.error == scanner.DETECTION_FAILED
        assert internet.urls == [f"{SHOP}{SHOPIFY}"]  # refused there: nothing more is asked of the store
        assert internet.addresses == [PUBLIC]

    async def test_a_store_redirecting_without_end_costs_a_few_requests(self, internet):
        """httpx followed 20 redirects for each of three requests (63 in all); now 3, then the next platform."""
        hops = iter(range(1000))
        internet.pages = _EveryUrl(lambda request: httpx.Response(302, headers=[(b"Location", b"/r%d" % next(hops))]))

        result = await scanner.scan_store(SHOP)

        assert result.error == scanner.DETECTION_FAILED
        assert len(internet.requests) == 2 * (3 + 1) == 2 * (scanner.MAX_STORE_REDIRECTS + 1)

    async def test_the_caller_chooses_neither_path_nor_query(self, internet):
        """Before, the fixed suffix was appended to whatever was typed: '...:8080/admin?x=' requested /admin."""
        for typed in ("http://shop.example/admin?x=", "http://shop.example/admin#", "http://shop.example/a/../b%2f?"):
            await scanner.scan_store(typed)

        assert {request.url.raw_path.decode() for request in internet.requests} == {SHOPIFY, WOO}

    @pytest.mark.parametrize(
        "typed",
        [
            "",
            "   ",
            "ftp://shop.example",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "https://",
            "https://[",
            "]",
            "https://shop.example/" + "a" * 3000,  # no store URL is that long: not parsed at all
            "https://shop.example/" + "é" * 1100,  # urllib would normalise it (see safe_fetch)
        ],
    )
    async def test_what_names_no_store_is_refused_before_any_lookup(self, internet, typed):
        result = await scanner.scan_store(typed)

        assert result.error == scanner.DETECTION_FAILED
        assert result.store_url == ""  # nothing of an unusable URL is kept
        assert_untouched(internet)


class _EveryUrl(dict):
    """Pages for every URL: the same answer whatever is asked."""

    def __init__(self, answer):
        super().__init__()
        self._answer = answer

    def get(self, url, default=None):
        return self._answer


# ── Bounds ────────────────────────────────────────────────────────────


class TestBounds:
    async def test_one_deadline_covers_the_whole_scan(self, internet, monkeypatch):
        """
        Each request gets what is left of the scan's deadline, not a deadline of its own:
        two answers that each come in time for a request of their own do not both fit.
        """
        monkeypatch.setattr(scanner, "SCAN_DEADLINE_SECONDS", 0.8)

        async def slow_404(request):
            await asyncio.sleep(0.5)
            return httpx.Response(404)

        async def slow_catalogue(request):
            await asyncio.sleep(0.5)
            return httpx.Response(200, json=[woo_product(1)])

        internet.page(f"{SHOP}{SHOPIFY}", slow_404)
        internet.page(f"{SHOP}{WOO}", slow_catalogue)

        result = await scanner.scan_store(SHOP)

        assert result.error == scanner.TIMED_OUT
        assert result.products == []

    async def test_a_store_slower_than_the_deadline_is_given_up_on(self, internet, monkeypatch):
        monkeypatch.setattr(scanner, "SCAN_DEADLINE_SECONDS", 0.3)

        async def never_mind(request):
            await asyncio.sleep(10)
            return httpx.Response(200, json={"products": [shopify_product(1)]})

        internet.pages = _EveryUrl(never_mind)

        started = time.monotonic()
        result = await scanner.scan_store(SHOP)

        assert result.error == scanner.TIMED_OUT
        assert time.monotonic() - started < 8  # not waited for

    async def test_the_body_cap_applies(self, internet, monkeypatch):
        monkeypatch.setattr(scanner, "MAX_STORE_RESPONSE_BYTES", 10_000)
        internet.page(f"{SHOP}{SHOPIFY}", json_page({"products": [shopify_product(i) for i in range(30)]}))

        result = await scanner.scan_store(SHOP)

        assert result.error == scanner.DETECTION_FAILED
        assert len(internet.requests) == 2  # refused, then the WooCommerce URL (a 404)

    async def test_an_answer_with_more_values_than_any_catalogue_is_refused_unparsed(self, internet):
        """600,000 values in 1.2 MB: under the byte cap, over MAX_STORE_JSON_VALUES (safe_fetch's default allows it)."""
        body = '{"products": [' + "0," * 600_000 + "0]}"
        assert len(body) < scanner.MAX_STORE_RESPONSE_BYTES
        assert scanner.MAX_STORE_JSON_VALUES < 600_000 < scanner.safe_fetch.DEFAULT_MAX_JSON_TOKENS
        internet.page(f"{SHOP}{SHOPIFY}", raw_page(body))

        with patch("core.safe_fetch.json.loads", side_effect=json.loads) as loads:
            result = await scanner.scan_store(SHOP)

        assert result.error == scanner.DETECTION_FAILED
        loads.assert_not_called()  # refused by its count, before any parse

    async def test_30_products_of_250_variants_each_are_read(self, internet):
        """An extreme real catalogue (about 190,000 values as safe_fetch counts them, 2.3 MB) is within both caps."""
        products = [shopify_product(i) for i in range(30)]
        for product in products:
            product["variants"] = [{**product["variants"][0], "id": v, "sku": f"S-{v}"} for v in range(250)]
        body = json.dumps({"products": products})
        values = sum(body.count(c) for c in ",:[{")
        assert 150_000 < values < scanner.MAX_STORE_JSON_VALUES
        internet.page(f"{SHOP}{SHOPIFY}", raw_page(body))

        result = await scanner.scan_store(SHOP)

        assert result.error == ""
        assert len(result.products) == 30

    async def test_a_compressed_answer_is_refused_unread(self, internet):
        internet.page(
            f"{SHOP}{SHOPIFY}",
            raw_page(b"\x1f\x8b" + b"\x00" * 64, headers={"Content-Encoding": "gzip"}),
        )

        result = await scanner.scan_store(SHOP)

        assert result.error == scanner.DETECTION_FAILED
        assert internet.requests[0].headers["accept-encoding"] == "identity"

    async def test_numbers_no_title_is_made_of_cost_the_loop_next_to_nothing(self, internet, numbers_for_titles):
        """
        Turning a JSON number into text takes time quadratic in its digits, on the event
        loop: titles that were lists of 2,400 numbers of 4,300 digits cost the prospect
        audit 1.2 s. A title is taken only as text. (The body is parsed in a worker
        thread, which this thread's CPU time does not count.)
        """
        internet.page(f"{SHOP}{SHOPIFY}", raw_page(numbers_for_titles))

        started = time.thread_time()
        result = await scanner.scan_store(SHOP)
        spent = time.thread_time() - started

        assert result.error == ""
        assert [p.title for p in result.products] == ["Untitled"] * 30
        assert spent < 0.5, spent

    @pytest.mark.parametrize("price", [int("9" * 4300), -int("9" * 4300), 10**30, [10**30] * 3])
    async def test_a_number_too_long_to_be_a_price_is_no_price(self, internet, price):
        internet.page(f"{SHOP}{SHOPIFY}", json_page({"products": [shopify_product(2, variants=[{"price": price}])]}))

        result = await scanner.scan_store(SHOP)

        assert result.error == scanner.NO_PRODUCTS.format(platform="shopify")

    async def test_a_url_that_times_out_on_its_own_leaves_the_next_platform_what_remains(self, internet):
        """A socket timeout (httpx's own, per operation) comes before the scan's deadline: WooCommerce is still asked."""

        def time_out(request):
            raise httpx.ReadTimeout("SECRET: timed out")

        internet.page(f"{SHOP}{SHOPIFY}", time_out)
        internet.page(f"{SHOP}{WOO}", json_page([woo_product(1)]))

        result = await scanner.scan_store(SHOP)

        assert result.error == ""
        assert result.platform == "woocommerce"
        assert internet.urls == [f"{SHOP}{SHOPIFY}", f"{SHOP}{WOO}"]

    async def test_at_most_four_store_fetches_run_at_once(self, internet):
        """Five scans at once: four fetch, the fifth waits for a turn (inside its deadline), and then fetches too."""
        release = asyncio.Event()
        in_flight = peak = 0

        async def held_catalogue(request):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await release.wait()
            in_flight -= 1
            return httpx.Response(200, json={"products": [product_without_a_page()]})

        internet.page(f"{SHOP}{SHOPIFY}", held_catalogue)
        scans = [asyncio.create_task(scanner.scan_store(SHOP)) for _ in range(5)]
        try:
            for _ in range(500):
                if in_flight >= 4:
                    break
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.2)  # time enough for a fifth request to come, were it let through
            held = (in_flight, len(internet.requests), len(internet.lookups))
        finally:
            release.set()
            results = await asyncio.gather(*scans)

        assert held == (4, 4, 4)  # the fifth scan has not even looked the name up: it waits for a turn first
        assert peak == 4 == scanner.MAX_CONCURRENT_STORE_FETCHES
        assert [result.platform for result in results] == ["shopify"] * 5
        assert len(internet.requests) == 5

    async def test_no_store_answer_is_kept_while_the_next_one_is_awaited(self, internet, monkeypatch):
        """
        The fetch slots bound how many answers are being read at once. A scan that kept its
        Shopify answer (tens of MB parsed) while it waited for its WooCommerce turn would
        hold it outside any slot, and that memory would grow with the scans in flight.
        """

        class Answer(list):
            """A parsed answer that is no Shopify catalogue, as any JSON list is."""

        answers: list[weakref.ref] = []
        waiting = 0
        release = asyncio.Event()

        async def get_json(url, deadline_at):
            nonlocal waiting
            if url.endswith(SHOPIFY):
                answer = Answer([None])
                answers.append(weakref.ref(answer))
                return answer
            waiting += 1
            await release.wait()  # every scan waits here for its WooCommerce answer
            raise scanner.safe_fetch.HTTPStatusError(404)

        monkeypatch.setattr(scanner, "_get_json", get_json)
        scans = [asyncio.create_task(scanner.scan_store(SHOP)) for _ in range(8)]
        try:
            for _ in range(500):
                if waiting == 8:
                    break
                await asyncio.sleep(0.01)
            gc.collect()
            alive = sum(answer() is not None for answer in answers)
        finally:
            release.set()
            results = await asyncio.gather(*scans)

        assert (waiting, len(answers)) == (8, 8)
        assert alive == 0
        assert {result.error for result in results} == {scanner.DETECTION_FAILED}
        assert internet.requests == []

    async def test_an_answer_that_is_not_utf8_costs_the_loop_next_to_nothing(self, internet):
        """
        safe_fetch refuses it with the UnicodeDecodeError as its cause, which holds the whole
        body: logged as a repr, 10 MiB became 40 MB of text built on the event loop, twice a
        scan (0.26 to 0.41 s measured), for lines cut at 300 characters.
        """
        body = b"\xff" * scanner.MAX_STORE_RESPONSE_BYTES
        internet.pages = _EveryUrl(raw_page(body, headers={"Content-Type": "application/json"}))
        await scanner.scan_store(SHOP)  # first-use costs are not the point

        gc.collect()
        collecting = gc.isenabled()
        gc.disable()  # this thread's own work is measured, not a collection that falls due meanwhile
        try:
            started = time.thread_time()
            result = await scanner.scan_store(SHOP)
            spent = time.thread_time() - started
        finally:
            if collecting:
                gc.enable()

        assert result.error == scanner.DETECTION_FAILED
        assert len(internet.requests) == 4  # both platforms, both scans: each answer read and refused
        assert spent < 0.1, spent

    def test_the_documented_limits(self):
        """The values the module declares: the tests above prove each bound, some with it patched, but none pins it."""
        assert (scanner.SCAN_DEADLINE_SECONDS, scanner.CURRENCY_DEADLINE_SECONDS) == (30, 5)
        assert scanner.MAX_STORE_RESPONSE_BYTES == 10 * 1024 * 1024
        assert scanner.MAX_STORE_JSON_VALUES == 500_000
        assert scanner._lookups.threads == scanner.STORE_LOOKUP_THREADS == 4  # the scanner's own lookup threads


@pytest.fixture(scope="module")
def numbers_for_titles() -> bytes:
    """30 rows whose titles are lists of 80 numbers of 4,300 digits: about 10.3 MB, under the cap."""
    huge = int("9" * 4300)
    rows = [{"title": [huge] * 80, "handle": f"p{i}", "variants": [{"price": "10.00"}]} for i in range(30)]
    body = json.dumps({"products": rows}).encode()
    assert len(body) < scanner.MAX_STORE_RESPONSE_BYTES
    return body


# ── What is taken from a store's answer ───────────────────────────────

GOOD_ROW = shopify_product(1)


class TestStoreAnswers:
    @pytest.mark.parametrize(
        "body",
        [
            "[]",
            '["products"]',  # was taken for Shopify ("products" in a list), then failed with the exception's text
            '"products"',  # the same, in a string
            "{}",
            '{"product": []}',
            "5",
            "null",
            "<!doctype html><title>Opening soon</title>",
            "",
            '{"products": [',
            '{"products": [' + "[" * 100_000,
        ],
    )
    async def test_a_shopify_answer_that_is_no_catalogue_is_no_store(self, internet, body):
        internet.page(f"{SHOP}{SHOPIFY}", raw_page(body, headers={"Content-Type": "application/json"}))

        result = await scanner.scan_store(SHOP)

        assert result.error == scanner.DETECTION_FAILED
        assert result.platform == "unknown"
        assert internet.urls == [f"{SHOP}{SHOPIFY}", f"{SHOP}{WOO}"]  # the WooCommerce URL: a 404

    @pytest.mark.parametrize("body", ["[]", "{}", '{"products": [1]}', '"x"', "null", "[" * 100_000])
    async def test_a_woocommerce_answer_that_is_no_catalogue_is_no_store(self, internet, body):
        internet.page(f"{SHOP}{WOO}", raw_page(body))

        result = await scanner.scan_store(SHOP)

        assert result.error == scanner.DETECTION_FAILED

    @pytest.mark.parametrize("rows", ['["x"]', "[null, 5, []]", '[{"name": "free", "prices": {"price": "0"}}]'])
    async def test_a_woocommerce_list_without_a_usable_product_is_a_store_without_products(self, internet, rows):
        internet.page(f"{SHOP}{WOO}", raw_page(rows))

        result = await scanner.scan_store(SHOP)

        assert result.platform == "woocommerce"
        assert result.error == scanner.NO_PRODUCTS.format(platform="woocommerce")

    @pytest.mark.parametrize("products", ["null", "{}", '"x"', "5", "[]"])
    async def test_a_shopify_answer_without_a_list_of_products_is_a_store_without_products(self, internet, products):
        internet.page(f"{SHOP}{SHOPIFY}", raw_page(f'{{"products": {products}}}'))

        result = await scanner.scan_store(SHOP)

        assert result.platform == "shopify"
        assert result.error == scanner.NO_PRODUCTS.format(platform="shopify")

    @pytest.mark.parametrize(
        "row",
        [
            None,
            5,
            "product",
            [GOOD_ROW],
            {},
            {**GOOD_ROW, "variants": None},
            {**GOOD_ROW, "variants": []},
            {**GOOD_ROW, "variants": "x"},
            {**GOOD_ROW, "variants": [None]},
            {**GOOD_ROW, "variants": [{"price": None}]},
            {**GOOD_ROW, "variants": [{"price": [1]}]},
            {**GOOD_ROW, "variants": [{"price": {"amount": 1}}]},
            {**GOOD_ROW, "variants": [{"price": True}]},
            {**GOOD_ROW, "variants": [{"price": "abc"}]},
            {**GOOD_ROW, "variants": [{"price": "0.00"}]},
            {**GOOD_ROW, "variants": [{"price": "-5"}]},
            {**GOOD_ROW, "variants": [{"price": "nan"}]},
            {**GOOD_ROW, "variants": [{"price": "inf"}]},
            {**GOOD_ROW, "variants": [{"price": "1e999"}]},
            {**GOOD_ROW, "variants": [{"price": 1e999}]},
            {**GOOD_ROW, "variants": [{"price": 10**31}]},
            {**GOOD_ROW, "variants": [{"price": "1" * 65}]},
        ],
    )
    async def test_a_row_that_is_not_a_usable_product_is_skipped(self, internet, row):
        internet.page(
            f"{SHOP}{SHOPIFY}",
            raw_page(json.dumps({"products": [row, GOOD_ROW]}, allow_nan=True).replace("Infinity", "1e999")),
        )

        result = await scanner.scan_store(SHOP)

        assert result.error == ""
        assert [p.title for p in result.products] == ["Product 1"]

    @pytest.mark.parametrize(
        ("field", "value", "taken"),
        [
            ("title", 12345, "Untitled"),
            ("title", ["a"], "Untitled"),
            ("title", {"en": "a"}, "Untitled"),
            ("title", "", "Untitled"),
            ("title", "x" * 600, "x" * 500),
            ("title", "Café 日本 \U0001f680", "Café 日本 \U0001f680"),
            ("product_type", [1], ""),
            ("vendor", {"a": 1}, ""),
        ],
    )
    async def test_text_is_taken_only_as_text(self, internet, field, value, taken):
        internet.page(f"{SHOP}{SHOPIFY}", json_page({"products": [{**GOOD_ROW, field: value}]}))

        result = await scanner.scan_store(SHOP)

        assert getattr(result.products[0], field) == taken

    @pytest.mark.parametrize(
        ("handle", "url"),
        [
            ("blue-widget", f"{SHOP}/products/blue-widget"),
            ("../../admin?x=1#y", f"{SHOP}/products/..%2F..%2Fadmin%3Fx%3D1%23y"),
            ("a b/c", f"{SHOP}/products/a%20b%2Fc"),
            ("über", f"{SHOP}/products/%C3%BCber"),
            ("javascript:alert(1)", f"{SHOP}/products/javascript%3Aalert%281%29"),
            ("", ""),
            (None, ""),
            (123, ""),
            (["a"], ""),
            ("h" * 256, ""),
            ("a\ud800b", ""),  # valid JSON, and no UTF-8: the product is kept without a page
        ],
    )
    async def test_the_product_page_is_on_the_store_and_its_handle_is_percent_quoted(self, internet, handle, url):
        # json.dumps writes a lone surrogate as the escape "\ud800" (httpx's json= could not encode it)
        internet.page(f"{SHOP}{SHOPIFY}", raw_page(json.dumps({"products": [{**GOOD_ROW, "handle": handle}]})))

        result = await scanner.scan_store(SHOP)

        assert [p.title for p in result.products] == ["Product 1"]
        assert result.products[0].url == url

    @pytest.mark.parametrize(
        ("src", "kept"),
        [
            ("https://cdn.shopify.com/s/files/1/a.jpg?v=1", True),
            ("http://cdn.example/a%20b.jpg", True),
            ("HTTPS://CDN.EXAMPLE/A.JPG", True),
            ("https://cdn.example/über.jpg", True),
            ("javascript:alert(1)", False),
            ("JavaScript:alert(1)", False),
            ("data:image/svg+xml,<svg onload=alert(1)>", False),
            ("vbscript:x", False),
            ("//cdn.example/a.jpg", False),
            ("/a.jpg", False),
            ("https://", False),
            ("https:///a.jpg", False),
            ("https://user@evil.example/a.jpg", False),
            ("https://cdn.example\\@evil.example/a.jpg", False),
            ("https://evil.example\\cdn.example/a.jpg", False),  # a backslash in the host part, without "@"
            (" https://cdn.example/a.jpg", False),
            ("https://cdn.example/a.jpg\n", False),
            ("https://cdn.example/a b.jpg", False),
            ("https://cdn.example/a\x00.jpg", False),
            ("https://cdn.example/a\x85.jpg", False),
            ("https://cdn\x85.example/a.jpg", False),  # C1 controls in the host part
            ("https://cdn.example\x9b/a.jpg", False),
            ("https://cdn.example/" + "a" * 2100, False),
            (["https://cdn.example/a.jpg"], False),
            (None, False),
        ],
    )
    async def test_urls_handed_on_to_a_browser_are_http_or_https_only(self, internet, src, kept):
        internet.resolve("woo.example", [PUBLIC])
        internet.page(f"{SHOP}{SHOPIFY}", json_page({"products": [{**GOOD_ROW, "images": [{"src": src}]}]}))
        internet.page(f"https://woo.example{WOO}", json_page([woo_product(1, permalink=src, images=[{"src": src}])]))

        shopify = await scanner.scan_store(SHOP)
        woocommerce = await scanner.scan_store("woo.example")

        expected = src if kept else ""
        assert shopify.products[0].image_url == expected
        assert woocommerce.products[0].image_url == expected
        assert woocommerce.products[0].url == expected

    @pytest.mark.parametrize(
        ("platform", "url", "rows", "kept"),
        [
            ("shopify", f"{SHOP}{SHOPIFY}", {"products": [{**GOOD_ROW, "title": "Boom"}, GOOD_ROW]}, ["Product 1"]),
            ("woocommerce", f"{SHOP}{WOO}", [woo_product(0, name="Boom"), woo_product(1)], ["Mug 1"]),
        ],
    )
    async def test_a_row_whose_reading_fails_in_a_way_nobody_foresaw_is_skipped(
        self, internet, monkeypatch, platform, url, rows, kept
    ):
        """Every field is checked before it is used; should reading a row raise all the same, only that row is lost."""
        reader = "_shopify_product" if platform == "shopify" else "_woocommerce_product"
        read_row = getattr(scanner, reader)

        def fragile(row, base_url):
            if isinstance(row, dict) and "Boom" in (row.get("title"), row.get("name")):
                raise RuntimeError("SECRET: a failure no check foresaw")
            return read_row(row, base_url)

        monkeypatch.setattr(scanner, reader, fragile)
        internet.page(url, json_page(rows))

        result = await scanner.scan_store(SHOP)

        assert result.error == ""
        assert result.platform == platform
        assert [p.title for p in result.products] == kept

    @pytest.mark.parametrize(
        "row",
        [
            None,
            [],
            {},
            {"name": "x", "prices": None},
            {"name": "x", "prices": {"price": None}},
            {"name": "x", "prices": {"price": "0"}},
            {"name": "x", "prices": {"price": ["1"]}},
            {"name": "x", "prices": {"price": "nan"}},
            {"name": "x", "prices": {"price": 10**40}},
        ],
    )
    async def test_a_woocommerce_row_that_is_not_a_usable_product_is_skipped(self, internet, row):
        internet.resolve("woo.example", [PUBLIC])
        internet.page(f"https://woo.example{WOO}", json_page([row, woo_product(1)]))

        result = await scanner.scan_store("woo.example")

        assert result.error == ""
        assert [p.title for p in result.products] == ["Mug 1"]

    @pytest.mark.parametrize(
        ("prices", "read"),
        [
            ({"currency_code": "CAD", "currency_minor_unit": 2}, (20.0, 25.0, "CAD")),
            ({"currency_code": "JPY", "currency_minor_unit": 0}, (2000.0, 2500.0, "JPY")),  # was read as 20 yen
            ({"currency_code": "KWD", "currency_minor_unit": 3}, (2.0, 2.5, "KWD")),
            ({}, (20.0, 25.0, "")),
            ({"currency_code": "$", "currency_minor_unit": "0"}, (20.0, 25.0, "")),
            ({"currency_code": None, "currency_minor_unit": 10**9}, (20.0, 25.0, "")),
        ],
    )
    async def test_a_woocommerce_price_is_in_the_unit_and_currency_the_store_says(self, internet, prices, read):
        internet.resolve("woo.example", [PUBLIC])
        row = woo_product(1, prices={"price": "2000", "regular_price": "2500", **prices})
        internet.page(f"https://woo.example{WOO}", json_page([row]))

        [found] = (await scanner.scan_store("woo.example")).products

        assert (found.price, found.compare_at_price, found.currency) == read

    async def test_woocommerce_categories_are_taken_only_as_text(self, internet):
        internet.resolve("woo.example", [PUBLIC])
        categories = [{"name": "A"}, None, {"name": 5}, {"name": ["b"]}, {"name": ""}, "c", {"name": "B" * 600}]
        internet.page(f"https://woo.example{WOO}", json_page([woo_product(1, categories=categories)]))

        result = await scanner.scan_store("woo.example")

        assert result.products[0].product_type == ("A, " + "B" * 600)[:500]

    async def test_at_most_ten_woocommerce_categories_are_named(self, internet):
        internet.resolve("woo.example", [PUBLIC])
        categories = [{"name": f"C{i}"} for i in range(15)]
        internet.page(f"https://woo.example{WOO}", json_page([woo_product(1, categories=categories)]))

        result = await scanner.scan_store("woo.example")

        assert result.products[0].product_type == ", ".join(f"C{i}" for i in range(10))

    @pytest.mark.parametrize(("price", "compare_at", "taken"), [(12.5, 20.25, (12.5, 20.25)), (12, 20, (12.0, 20.0))])
    async def test_prices_written_as_json_numbers_are_read(self, internet, price, compare_at, taken):
        """Shopify writes prices as text; a number, as the old scanner read it, is read too."""
        row = {**GOOD_ROW, "variants": [{"price": price, "compare_at_price": compare_at}]}
        internet.page(f"{SHOP}{SHOPIFY}", json_page({"products": [row]}))

        result = await scanner.scan_store(SHOP)

        assert [(p.price, p.compare_at_price) for p in result.products] == [taken]

    @pytest.mark.parametrize(
        "compare_at",
        [
            "abc",
            "",
            "0.00",
            "-5",
            0,
            "nan",
            "1e999",
            [1],
            {"a": 1},
            True,
            None,
            -(10**400),  # a JSON integer below any float: float() of it raises OverflowError
        ],
    )
    async def test_a_compare_at_price_that_is_no_usable_price_is_none_and_the_row_is_kept(self, internet, compare_at):
        row = {**GOOD_ROW, "variants": [{"price": "19.99", "compare_at_price": compare_at}]}
        internet.page(f"{SHOP}{SHOPIFY}", raw_page(json.dumps({"products": [row]}).replace('"1e999"', "1e999")))

        result = await scanner.scan_store(SHOP)

        assert [(p.title, p.price, p.compare_at_price) for p in result.products] == [("Product 1", 19.99, None)]

    @pytest.mark.parametrize(
        "regular",
        [
            "abc",
            "",
            None,
            [1],
            "1" * 65,
            "900",
            "1000",  # the price itself: a compare-at price must be higher, as the old scanner required
            -(10**400),  # a JSON integer below any float: float() of it raises OverflowError
        ],
    )
    async def test_a_woocommerce_regular_price_that_is_no_higher_price_is_none_and_the_row_is_kept(
        self, internet, regular
    ):
        internet.resolve("woo.example", [PUBLIC])
        row = woo_product(1, prices={"price": "1000", "regular_price": regular})
        internet.page(f"https://woo.example{WOO}", raw_page(json.dumps([row])))

        result = await scanner.scan_store("woo.example")

        assert [(p.title, p.price, p.compare_at_price) for p in result.products] == [("Mug 1", 10.0, None)]

    @pytest.mark.parametrize("images", ["x", 5, {"src": "https://cdn.example/a.jpg"}, None, [], ["x"], [None], [[{}]]])
    async def test_an_images_field_that_is_no_list_of_images_gives_no_image_and_the_row_is_kept(self, internet, images):
        internet.resolve("woo.example", [PUBLIC])
        internet.page(f"{SHOP}{SHOPIFY}", json_page({"products": [{**GOOD_ROW, "images": images}]}))
        internet.page(f"https://woo.example{WOO}", json_page([woo_product(1, images=images)]))

        shopify = await scanner.scan_store(SHOP)
        woocommerce = await scanner.scan_store("woo.example")

        assert [(p.title, p.image_url) for p in shopify.products] == [("Product 1", "")]
        assert [(p.title, p.image_url) for p in woocommerce.products] == [("Mug 1", "")]


# ── What the caller is told ───────────────────────────────────────────


class TestMessages:
    @pytest.mark.parametrize(
        "answer",
        [
            raw_page("SECRET upstream body", status_code=500),
            raw_page("SECRET", status_code=403),
            raw_page("SECRET upstream body", status_code=503),
            raw_page("not json SECRET"),
        ],
    )
    async def test_no_status_code_and_nothing_the_store_sent_reaches_the_caller(self, internet, answer):
        internet.pages = _EveryUrl(answer)

        result = await scanner.scan_store(SHOP)

        assert result.error == scanner.DETECTION_FAILED
        assert "SECRET" not in result.error
        assert not any(code in result.error for code in ("403", "500", "503"))

    async def test_a_connection_failure_is_told_in_fixed_words(self, internet):
        def refuse(request):
            raise httpx.ConnectError("SECRET: All connection attempts failed to 10.1.2.3:5432")

        internet.pages = _EveryUrl(refuse)

        result = await scanner.scan_store(SHOP)

        assert result.error == scanner.DETECTION_FAILED

    async def test_a_store_that_is_found_without_products_is_told_so(self, internet):
        internet.page(f"{SHOP}{SHOPIFY}", json_page({"products": []}))

        result = await scanner.scan_store(SHOP)

        assert result.platform == "shopify"
        assert result.error == (
            "Found a shopify store but no products. The catalog may be empty or the store may be password-protected."
        )

    async def test_the_three_messages_a_caller_may_see_are_unchanged(self):
        assert scanner.DETECTION_FAILED == (
            "Could not detect a Shopify or WooCommerce store at this URL. "
            "Make sure the store is public and not password-protected."
        )
        assert scanner.TIMED_OUT == "Store took too long to respond. Please try again."
        assert scanner.NO_PRODUCTS.format(platform="woocommerce") == (
            "Found a woocommerce store but no products. "
            "The catalog may be empty or the store may be password-protected."
        )

    async def test_an_unexpected_failure_is_a_fixed_message(self, internet, monkeypatch, caplog):
        def broken(data, base_url):
            raise RuntimeError("SECRET \x1b[2J internal detail")

        monkeypatch.setattr(scanner, "_PLATFORMS", (("shopify", SHOPIFY, broken),))
        internet.page(f"{SHOP}{SHOPIFY}", json_page({"products": [GOOD_ROW]}))

        with caplog.at_level("INFO", logger=scanner.__name__):
            result = await scanner.scan_store(SHOP)

        assert result.error == scanner.SCAN_FAILED
        assert [record.getMessage() for record in caplog.records if record.name == scanner.__name__] == [
            "Unexpected error scanning 'shop.example': RuntimeError"
        ]  # its type, not its text (BUG-711)

    async def test_nothing_from_the_caller_or_the_store_reaches_a_log_line_raw(self, internet, caplog):
        def refuse(request):
            raise httpx.ConnectError("boom \x1b[2J")

        internet.page(f"{SHOP}{SHOPIFY}", raw_page("x", status_code=500))
        internet.page(f"{SHOP}{WOO}", refuse)

        with caplog.at_level("INFO", logger=scanner.__name__):
            await scanner.scan_store("https://sho\x1bp.example")
            await scanner.scan_store("ftp://sho\x1bp.example")
            await scanner.scan_store(SHOP)

        messages = [record.getMessage() for record in caplog.records if record.name == scanner.__name__]
        assert messages
        assert all(message.isprintable() for message in messages), messages


# ── Log lines ─────────────────────────────────────────────────────────


def allocated_by(function, *args):
    """What function(*args) returns, and the most memory it held at once while it ran (tracemalloc)."""
    tracing = tracemalloc.is_tracing()
    if not tracing:
        tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        before, _ = tracemalloc.get_traced_memory()
        value = function(*args)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        if not tracing:
            tracemalloc.stop()
    return value, peak - before


class TestLogLines:
    async def test_a_body_that_is_not_utf8_is_never_written_out_for_a_log_line(self):
        """
        safe_fetch refuses such a body with the UnicodeDecodeError as the cause, and that
        error's repr holds the whole body: 10 MiB written as 40 MB of text. Its type is logged.
        """
        with pytest.raises(scanner.safe_fetch.ResponseRefusedError) as refused:
            await scanner.safe_fetch.parse_json(
                b"\xff" * scanner.MAX_STORE_RESPONSE_BYTES, max_tokens=scanner.MAX_STORE_JSON_VALUES
            )
        assert isinstance(refused.value.__cause__, UnicodeDecodeError)

        described, allocated = allocated_by(scanner._what_failed, refused.value)

        assert allocated < 1024 * 1024, allocated
        assert described == "ResponseRefusedError('the response is not valid JSON') from UnicodeDecodeError"

    def test_a_cause_is_its_type_and_costs_next_to_nothing(self):
        """The cause's text may be the store's, of any length."""
        error = scanner.safe_fetch.FetchFailedError("the request to the remote host failed")
        error.__cause__ = httpx.ConnectError("\x1b[2J" * 2_500_000)  # 10 million characters

        described, allocated = allocated_by(scanner._what_failed, error)

        assert allocated < 1024 * 1024, allocated
        assert described == "FetchFailedError('the request to the remote host failed') from ConnectError"

    def test_only_an_error_of_safe_fetch_is_told_with_its_text(self):
        assert scanner._what_failed(scanner.safe_fetch.UnsafeUrlError("the URL is malformed")) == (
            "UnsafeUrlError('the URL is malformed')"
        )
        assert scanner._what_failed(RuntimeError("boom\x1b[2J")) == "RuntimeError"

    async def test_an_unusable_url_is_logged_quoted_and_cut(self, internet, caplog):
        typed = "ftp://" + "\x1b[2J" * 500

        with caplog.at_level("INFO", logger=scanner.__name__):
            await scanner.scan_store(typed)

        assert [record.getMessage() for record in caplog.records if record.name == scanner.__name__] == [
            f"Price check store URL refused: unsupported URL {typed[:100]!r}"
        ]

    async def test_a_failed_fetch_is_logged_without_the_text_of_its_cause(self, internet, caplog):
        def refuse(request):
            raise httpx.ConnectError("\x1b[2J" * 5_000)

        internet.pages = _EveryUrl(refuse)

        with caplog.at_level("INFO", logger=scanner.__name__):
            result = await scanner.scan_store(SHOP)

        assert result.error == scanner.DETECTION_FAILED
        assert [record.getMessage() for record in caplog.records if record.name == scanner.__name__] == [
            f"Price check: {platform} catalogue of 'shop.example' not read: "
            "FetchFailedError('the request to the remote host failed') from ConnectError"
            for platform in ("shopify", "woocommerce")
        ]

    async def test_the_timeout_and_status_lines_quote_a_host_holding_a_joiner(self, internet, caplog):
        """
        A host holding a control character is refused before any request, but IDNA allows a
        zero-width non-joiner after a virama: such a host is scanned, and the lines that name
        it quote it, as every other line does.
        """
        host = "\u0915\u094d\u200c\u0937.example"  # KA, VIRAMA, ZERO WIDTH NON-JOINER, SSA
        spelled = scanner.url_validation.ascii_host(host)
        internet.resolve(spelled, [PUBLIC])

        def time_out(request):
            raise httpx.ReadTimeout("timed out")

        internet.page(f"https://{spelled}{SHOPIFY}", time_out)
        internet.page(f"https://{spelled}{WOO}", raw_page("x", status_code=500))

        with caplog.at_level("INFO", logger=scanner.__name__):
            result = await scanner.scan_store(host)

        assert result.error == scanner.TIMED_OUT
        assert internet.urls == [f"https://{spelled}{SHOPIFY}", f"https://{spelled}{WOO}"]
        lines = [record.getMessage() for record in caplog.records if record.name == scanner.__name__]
        assert f"Price check: shopify catalogue of {host!r} not fetched in time" in lines
        assert f"Price check: woocommerce catalogue of {host!r} answered HTTP 500" in lines
        assert all(line.isprintable() for line in lines), lines
