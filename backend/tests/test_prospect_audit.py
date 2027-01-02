"""
Tests for ProspectAuditService

Covers:
  - CSV product analysis (categorization, gap calculation)
  - Impact estimation math
  - Edge cases (empty input, single product, all same price)
  - Shopify URL parsing / normalization
  - The store fetch: SSRF (direct, by redirect, by host-name spelling), and the
    bounds on rows, bytes, time, on how finely the answer may be cut up, on what
    a TLS handshake may cost, and on how many fetches run at once

The fetch itself now lives in core/safe_fetch.py (tests/test_safe_fetch.py covers it on
its own); these tests drive it through the prospect service, as the routes do.
"""

import asyncio
import datetime
import gzip
import inspect
import ipaddress
import json
import socket
import ssl
import threading
import time
import zlib
from contextlib import asynccontextmanager, contextmanager
from decimal import Decimal
from unittest.mock import MagicMock, patch

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

import core.safe_fetch as safe_fetch
import core.url_validation as url_validation
import services.prospect_audit_service as prospect_service
from schemas.prospect_audit import (
    ProspectAuditRequest,
    ProspectProductResult,
    ProspectProductRow,
)
from services.prospect_audit_service import ProspectAuditService

# ── Fixtures ──────────────────────────────────────────────────


def make_products(data: list[tuple[str, float]]) -> list[ProspectProductRow]:
    """Helper to create product lists from (name, price) tuples."""
    return [ProspectProductRow(name=name, price=Decimal(str(price))) for name, price in data]


# ── Analysis Tests ────────────────────────────────────────────


class TestAnalyzeProducts:
    def test_empty_input(self):
        service = ProspectAuditService()
        results = service._analyze_products([])
        assert results == []

    def test_single_product(self):
        products = make_products([("Widget A", 29.99)])
        service = ProspectAuditService()
        results = service._analyze_products(products)
        assert len(results) == 1
        # Single product = benchmark is itself, so aligned
        assert results[0].gap_type == "aligned"

    def test_two_products_detects_overpriced(self):
        """If one product is much higher than the other, it should be overpriced."""
        products = make_products(
            [
                ("Running Shoes Pro", 150.00),
                ("Running Shoes Basic", 50.00),
            ]
        )
        service = ProspectAuditService()
        results = service._analyze_products(products)
        assert len(results) == 2
        # At least one should be overpriced or underpriced
        gap_types = {r.gap_type for r in results}
        assert gap_types != {"aligned"}

    def test_all_same_price_aligned(self):
        """Products at the same price should all be aligned."""
        products = make_products(
            [
                ("T-Shirt Red", 25.00),
                ("T-Shirt Blue", 25.00),
                ("T-Shirt Green", 25.00),
            ]
        )
        service = ProspectAuditService()
        results = service._analyze_products(products)
        for r in results:
            assert r.gap_type == "aligned"

    def test_zero_price_excluded(self):
        """Products with zero price should get no_data."""
        products = make_products(
            [
                ("Free Sample", 0.00),
                ("Paid Item", 30.00),
            ]
        )
        service = ProspectAuditService()
        results = service._analyze_products(products)
        free = next(r for r in results if r.name == "Free Sample")
        assert free.gap_type == "no_data"

    def test_market_avg_populated(self):
        """Results should include a market average price."""
        products = make_products(
            [
                ("Gadget A", 100.00),
                ("Gadget B", 80.00),
                ("Gadget C", 120.00),
            ]
        )
        service = ProspectAuditService()
        results = service._analyze_products(products)
        for r in results:
            assert r.market_avg_price is not None
            assert r.market_avg_price > 0


class TestCategorization:
    def test_groups_by_keyword(self):
        products = make_products(
            [
                ("Running Shoes Pro", 150.00),
                ("Running Shoes Basic", 50.00),
                ("Yoga Mat Premium", 80.00),
                ("Yoga Mat Standard", 30.00),
            ]
        )
        service = ProspectAuditService()
        categories = service._categorize_products(products)
        # Should create at least 2 groups
        assert len(categories) >= 2

    def test_empty_names_go_to_other(self):
        products = [ProspectProductRow(name="", price=Decimal("10.00"))]
        service = ProspectAuditService()
        categories = service._categorize_products(products)
        assert "other" in categories


class TestImpactEstimation:
    def test_no_overpriced_zero_impact(self):
        """If nothing is overpriced, monthly impact is zero."""
        products = make_products(
            [
                ("Widget A", 25.00),
                ("Widget B", 25.00),
            ]
        )
        service = ProspectAuditService()
        results = service._analyze_products(products)
        impact = service._estimate_monthly_impact(results)
        assert impact == Decimal("0")

    def test_overpriced_produces_positive_impact(self):
        """Overpriced items should generate positive impact estimate."""
        products = make_products(
            [
                ("Premium Widget", 200.00),
                ("Budget Widget", 20.00),
                ("Standard Widget", 30.00),
                ("Basic Widget", 25.00),
            ]
        )
        service = ProspectAuditService()
        results = service._analyze_products(products)
        impact = service._estimate_monthly_impact(results)
        # The $200 widget should be heavily overpriced vs the ~$25 avg
        assert impact > 0

    @pytest.mark.parametrize(
        ("gap_type", "gap", "impact"),
        [
            ("overpriced", "10", "675"),  # 3 sales a day x 15% x $50 x 30 days
            ("overpriced", "200", "4500"),  # all 3 sales, and not 9 of them (BUG-740)
            ("underpriced", "-50", "0"),
            ("aligned", "2", "0"),
        ],
    )
    def test_at_most_all_assumed_sales_are_lost(self, gap_type, gap, impact):
        result = ProspectProductResult(
            name="Widget", your_price=Decimal("50"), gap_percent=Decimal(gap), gap_type=gap_type
        )
        assert ProspectAuditService()._estimate_monthly_impact([result, result]) == 2 * Decimal(impact)


# ── Teaser Generation Tests ───────────────────────────────────


class TestGenerateTeaser:
    @pytest.mark.asyncio
    async def test_csv_products_teaser(self):
        products = make_products(
            [
                ("Sneakers A", 120.00),
                ("Sneakers B", 80.00),
                ("Jacket A", 200.00),
                ("Jacket B", 150.00),
                ("Socks Pack", 15.00),
                ("Hat Classic", 25.00),
                ("Belt Leather", 45.00),
            ]
        )
        request = ProspectAuditRequest(products=products)
        service = ProspectAuditService()
        teaser = await service.generate_teaser(request)

        assert teaser.total_products_found == 7
        assert teaser.assumed_daily_units == 3  # what the amount rests on (BUG-738)
        assert len(teaser.top_products) <= 5
        assert teaser.remaining_products_count >= 0

    @pytest.mark.asyncio
    async def test_empty_request_returns_empty(self):
        request = ProspectAuditRequest(products=[])
        service = ProspectAuditService()
        teaser = await service.generate_teaser(request)

        assert teaser.total_products_found == 0
        assert teaser.estimated_monthly_impact == Decimal("0")

    @pytest.mark.asyncio
    async def test_top_products_capped_at_5(self):
        products = make_products([(f"Product {i}", 10.00 + i * 20) for i in range(20)])
        request = ProspectAuditRequest(products=products)
        service = ProspectAuditService()
        teaser = await service.generate_teaser(request)

        assert len(teaser.top_products) <= 5
        assert teaser.remaining_products_count == 20 - len(teaser.top_products)


# ── The store fetch, driven for real ──────────────────────────
#
# Everything below runs the production fetch code. The service calls core.safe_fetch,
# which builds its own httpx.AsyncClient and its own pinning transport; these tests only
# replace what lies underneath (the transport that opens connections) with an
# httpx.MockTransport, so URL handling, the DNS check, the pinning, the hand-written
# redirect loop, the streamed read, the size cap and the deadline are the real thing.
#
# What reaches the network is the request as it goes out: to the address that was
# checked, with the host's name in the Host header. `FakeInternet.urls` gives the URLs
# the fetch asked for (name and path); `request.url.host` is the address connected to.
#
# (The tests used to replace the client with a mock and assert on client.get().
# When the service moved to client.stream() the "nothing was requested" assertions
# kept passing without checking anything.)

PUBLIC_IP = "93.184.216.34"  # an IP literal, so the validator needs no DNS
ONE_PRODUCT = {"products": [{"title": "Test Product", "variants": [{"price": "29.99", "sku": "TEST-001"}]}]}
REMOTE_DELAY = 5.0  # seconds a deliberately slow remote would take; no passing test waits for it


def requested_url(request: httpx.Request) -> str:
    """The URL a request was sent for: it goes to the checked address, and its Host header names the host."""
    return f"{request.url.scheme}://{request.headers['host']}{request.url.raw_path.decode('ascii')}"


def ok(payload=None, **kwargs) -> httpx.Response:
    return httpx.Response(200, json=ONE_PRODUCT if payload is None else payload, **kwargs)


def redirect(location: str, status_code: int = 302) -> httpx.Response:
    # Raw bytes, as on the wire: a Location header is not always ASCII.
    return httpx.Response(status_code, headers=[(b"Location", location.encode("utf-8"))])


def in_turn(*answers):
    """A handler that gives each request the next of `answers`, in order."""
    remaining = list(answers)

    def handler(request):
        return remaining.pop(0)

    return handler


class FakeInternet:
    """Answers the service's HTTP requests from `handler` and records them as they go out."""

    def __init__(self, handler, real_client):
        self._handler = handler
        self._real_client = real_client
        self.requests: list[httpx.Request] = []
        self.client_options: list[dict] = []

    @property
    def urls(self) -> list[str]:
        return [requested_url(request) for request in self.requests]

    def client(self, **options):
        """The fetch's own client, unchanged; only its options are recorded."""
        self.client_options.append(options)
        return self._real_client(**options)

    def wire(self, verify):
        """In place of the transport that would open the connection to the checked address."""
        assert isinstance(verify, ssl.SSLContext), "the fetch gives its connections TLS settings of its own"
        return httpx.MockTransport(self._handle)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self._handler(request)
        return await answer if inspect.isawaitable(answer) else answer


@contextmanager
def internet(handler):
    """`handler(request)` returns (or awaits, or raises) what the remote host answers."""
    net = FakeInternet(handler, httpx.AsyncClient)
    with (
        patch("core.safe_fetch.httpx.AsyncClient", side_effect=net.client),
        patch("core.safe_fetch._wire_transport", side_effect=net.wire),
    ):
        yield net


class FakeDns:
    """Name resolution from a table. Unknown names do not resolve; every lookup is recorded."""

    def __init__(self):
        self.addresses = {
            "localhost": "127.0.0.1",
            "internal.example": "10.1.2.3",
            # public hosts the tests fetch from
            "mystore.myshopify.com": PUBLIC_IP,
            "my-store.myshopify.com": PUBLIC_IP,
            "deadstore.myshopify.com": PUBLIC_IP,
            "shop.example": PUBLIC_IP,
            "www.shop.example": PUBLIC_IP,
            "xn--fa-hia.example": PUBLIC_IP,  # fa\u00df.example
            "xn--mnchen-shop-thb.de": PUBLIC_IP,  # m\u00fcnchen-shop.de
            "xn--bcher-kva.example": PUBLIC_IP,  # b\u00fccher.example
            "shop.example.": PUBLIC_IP,
        }
        self.lookups: list[str] = []

    def getaddrinfo(self, host, *args, **kwargs):
        self.lookups.append(host)
        if host in self.addresses:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (self.addresses[host], 0))]
        raise socket.gaierror(f"no such host: {host}")


@pytest.fixture
def fake_dns():
    """Resolve names from a table instead of the network."""
    dns = FakeDns()
    with patch("core.url_validation.socket.getaddrinfo", side_effect=dns.getaddrinfo):
        yield dns


async def fetch(store_url: str):
    return (await ProspectAuditService()._fetch_shopify_products(store_url))[:2]


# ── Shopify URL Tests ─────────────────────────────────────────


class TestTheStoresCurrency:
    """Its catalogue names none, so every amount of the audit was shown in dollars (BUG-687)."""

    CATALOGUE = {"products": [{"title": "Mug", "handle": "mug", "variants": [{"price": "12.00"}]}]}
    ASKED = ["https://shop.example/products.json?limit=250", "https://shop.example/products/mug.json"]

    @staticmethod
    async def teaser():
        return await ProspectAuditService().generate_teaser(ProspectAuditRequest(store_url="shop.example"))

    @pytest.mark.parametrize(
        ("variant", "currency"),
        [
            ({"price": "12.00", "price_currency": "GBP"}, "GBP"),
            ({"price": "15.00", "price_currency": "EUR"}, None),  # what the store shows another country
            ({"price": "12.00"}, None),
        ],
    )
    async def test_it_is_the_one_its_first_product_names(self, fake_dns, variant, currency):
        with internet(in_turn(ok(self.CATALOGUE), ok({"product": {"variants": [variant]}}))) as net:
            teaser = await self.teaser()

        assert (teaser.currency, teaser.total_products_found) == (currency, 1)
        assert net.urls == self.ASKED

    async def test_a_store_that_does_not_answer_costs_only_the_currency(self, fake_dns, monkeypatch):
        monkeypatch.setattr(prospect_service, "CURRENCY_DEADLINE_SECONDS", 0.1)

        async def answer(request):
            if request.url.path != "/products.json":
                await asyncio.sleep(REMOTE_DELAY)
            return ok(self.CATALOGUE)

        started = time.monotonic()
        with internet(answer) as net:
            teaser = await self.teaser()

        assert (teaser.currency, teaser.total_products_found) == (None, 1)
        assert net.urls == self.ASKED
        assert time.monotonic() - started < REMOTE_DELAY - 1  # not waited for


class TestShopifyScraper:
    @pytest.mark.asyncio
    async def test_url_normalization(self, fake_dns):
        """Service should handle URLs with/without https."""
        with internet(lambda request: ok()) as net:
            store_name, products = await fetch("mystore.myshopify.com")

        assert store_name == "Mystore"
        assert len(products) == 1
        assert products[0].name == "Test Product"
        assert products[0].price == Decimal("29.99")
        assert products[0].sku == "TEST-001"
        assert net.urls == ["https://mystore.myshopify.com/products.json?limit=250"]
        # What the store is asked for, and by whom.
        request = net.requests[0]
        assert (request.headers["accept"], request.headers["user-agent"]) == (
            "application/json",
            "ActualPrice-Audit/1.0",
        )

    @pytest.mark.asyncio
    async def test_failed_fetch_returns_empty(self, fake_dns):
        """If the store cannot be reached, we should get empty list, not crash."""

        def refuse(request):
            raise httpx.ConnectError("Connection refused", request=request)

        with internet(refuse) as net:
            _store_name, products = await fetch("https://deadstore.myshopify.com")

        assert products == []
        assert net.urls == ["https://deadstore.myshopify.com/products.json?limit=250"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [401, 403, 404, 429, 500, 503])
    async def test_error_status_returns_empty(self, status_code, fake_dns):
        """If Shopify returns an error, its body is not taken for a catalogue."""
        with internet(lambda request: httpx.Response(status_code, json=ONE_PRODUCT)) as net:
            store_name, products = await fetch("https://mystore.myshopify.com")

        assert (store_name, products) == ("Mystore", [])
        assert len(net.requests) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("store_url", "requested", "store_name"),
        [
            ("my-store.myshopify.com", "https://my-store.myshopify.com/products.json?limit=250", "My-Store"),
            ("https://my-store.myshopify.com", "https://my-store.myshopify.com/products.json?limit=250", "My-Store"),
            ("http://shop.example", "http://shop.example/products.json?limit=250", "Shop"),
            ("https://www.shop.example", "https://www.shop.example/products.json?limit=250", "Shop"),
            ("shop.example/", "https://shop.example/products.json?limit=250", "Shop"),
            ("https://shop.example///", "https://shop.example/products.json?limit=250", "Shop"),
            ("https://shop.example/collections/all?page=2#top", "https://shop.example/products.json?limit=250", "Shop"),
            ("HTTPS://My-Store.MyShopify.COM/", "https://my-store.myshopify.com/products.json?limit=250", "My-Store"),
            ("Shop.Example", "https://shop.example/products.json?limit=250", "Shop"),
            ("  shop.example\n", "https://shop.example/products.json?limit=250", "Shop"),
            ("xn--fa-hia.example", "https://xn--fa-hia.example/products.json?limit=250", "Xn--Fa-Hia"),
            # an internationalised name, typed as such: fetched under its one ASCII spelling
            ("m\u00fcnchen-shop.de", "https://xn--mnchen-shop-thb.de/products.json?limit=250", "M\u00fcnchen-Shop"),
            (
                "https://M\u00dcNCHEN-shop.de/",
                "https://xn--mnchen-shop-thb.de/products.json?limit=250",
                "M\u00fcnchen-Shop",
            ),
            # a port and credentials in what was typed are not carried into the request
            ("https://user:pw@shop.example:8443/x", "https://shop.example/products.json?limit=250", "Shop"),
            # host:port without a scheme is a bare host, fetched over https on the default port
            ("shop.example:443", "https://shop.example/products.json?limit=250", "Shop"),
            (
                "My-Store.myshopify.com:443/collections/all",
                "https://my-store.myshopify.com/products.json?limit=250",
                "My-Store",
            ),
        ],
    )
    async def test_what_merchants_type_is_fetched(self, store_url, requested, store_name, fake_dns):
        with internet(lambda request: ok()) as net:
            name, products = await fetch(store_url)

        assert net.urls == [requested]
        assert name == store_name
        assert [p.name for p in products] == ["Test Product"]
        assert all("authorization" not in request.headers for request in net.requests)
        # The one spelling is what was looked up, and the connection went to what it resolved to.
        assert fake_dns.lookups == [httpx.URL(requested).raw_host.decode("ascii")]
        assert [request.url.host for request in net.requests] == [PUBLIC_IP]

    @pytest.mark.asyncio
    async def test_a_url_inside_the_query_string_does_not_make_a_bare_host_look_like_a_url(self, fake_dns):
        """Only a scheme at the very start counts: this is the bare host shop.example."""
        with internet(lambda request: ok()) as net:
            name, products = await fetch("shop.example/?ref=https://x")

        assert net.urls == ["https://shop.example/products.json?limit=250"]
        assert name == "Shop"
        assert len(products) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "store_url",
        [
            "ftp://",  # used to lose its slashes and become a request to a host called "ftp"
            "x://",
            "ftp://example.com",
            "ftp://shop.example/products.json",
            "file:///etc/passwd",
            "gopher://shop.example",
            "http://",
            "https:///shop.example",
            "",
            "   ",
            # malformed brackets: urlparse() raises ValueError for these
            "[",
            "https://[",
            "https://[x]",
            "]",
            "http://[::1",
        ],
    )
    async def test_unusable_urls_are_not_fetched_at_all(self, store_url, fake_dns):
        with internet(lambda request: ok()) as net:
            result = await fetch(store_url)

        assert result == (None, [])
        assert net.requests == []
        assert fake_dns.lookups == []

    @pytest.mark.asyncio
    async def test_nothing_the_caller_or_the_remote_supplied_reaches_a_log_line_raw(self, fake_dns):
        """
        A host name can carry an escape sequence: a console log would act on it. An error's text
        can too, and is the remote's: the line has safe_fetch's sentence and the cause's type.
        """

        def refuse(request):
            raise httpx.ConnectError("refused \x1b[31m by\r\nthe remote", request=request)

        with patch.object(prospect_service, "logger", MagicMock()) as logger:
            with internet(refuse):
                await fetch("ftp://sho\x1bp.example")  # not an http(s) URL: the "unsupported URL" line
                await fetch("https://sho\x1bp.example")  # turned down before anything is requested
                await fetch("https://shop.example")  # the remote refuses the connection
            with internet(lambda request: httpx.Response(404)):
                await fetch("https://shop.example")
            with internet(lambda request: ok()):
                await fetch("https://shop.example")

        warnings = [call.args[0] for call in logger.warning.call_args_list]
        infos = [call.args[0] for call in logger.info.call_args_list]
        for message in warnings + infos:
            assert message.isprintable(), message
        unsupported, rejected, refused, not_found = warnings
        assert unsupported == "Prospect audit store URL rejected: unsupported URL 'ftp://sho\\x1bp.example'"
        assert rejected == "Prospect audit store URL rejected for 'sho\\x1bp.example': 'unsupported host name'"
        assert refused == (
            "Failed to fetch products from 'shop.example': 'the request to the remote host failed' (ConnectError)"
        )
        assert not_found == "Shopify products.json returned 404 for 'shop.example'"
        assert infos == ["Fetched 1 products from 'shop.example'"]

    @pytest.mark.asyncio
    async def test_a_failure_the_fetch_does_not_name_is_a_store_without_products(self, fake_dns):
        """
        safe_fetch maps what it knows to fail with to a SafeFetchError; anything else still
        must not turn the public endpoints into a 500, and is logged by its type.
        """

        def fail(request):
            raise RuntimeError("boom \x1b[2J")

        with patch.object(prospect_service, "logger", MagicMock()) as logger:
            with internet(fail) as net:
                result = await fetch("https://shop.example")

        assert result == ("Shop", [])
        assert len(net.requests) == 1
        (warning,) = [call.args[0] for call in logger.warning.call_args_list]
        assert warning == "Failed to fetch products from 'shop.example': RuntimeError"


# ── Store URL safety (SSRF) ───────────────────────────────────
#
# /prospect/audit and /prospect/audit/pdf are unauthenticated and fetch whatever
# host the caller types in. Nothing here may reach loopback, private-network or
# cloud-metadata addresses, directly or through a redirect.


class TestStoreUrlSafety:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "store_url",
        [
            "http://169.254.169.254",  # cloud metadata service
            "http://169.254.169.254/latest/meta-data/",
            "http://127.0.0.1",
            "http://127.0.0.1:8000",
            "http://10.0.0.5",
            "http://192.168.1.10",
            "http://172.16.0.1",
            "http://[::1]",
            "localhost",  # resolves to loopback
            "https://internal.example",  # resolves to a private address
            "ftp://example.com",
            "file:///etc/passwd",
        ],
    )
    async def test_non_public_targets_are_never_requested(self, store_url, fake_dns):
        with internet(lambda request: ok()) as net:
            _store_name, products = await fetch(store_url)

        assert products == []
        assert net.requests == []

    @pytest.mark.asyncio
    async def test_a_name_is_contacted_at_the_address_its_one_lookup_gave(self, fake_dns):
        """A DNS server that answers the check with a public address and any later lookup with 127.0.0.1 gets no later lookup."""
        answers = iter([PUBLIC_IP, "127.0.0.1", "127.0.0.1"])

        def rebinding(host, *args, **kwargs):
            fake_dns.lookups.append(host)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (next(answers), 0))]

        with (
            patch("core.url_validation.socket.getaddrinfo", side_effect=rebinding),
            internet(lambda request: ok()) as net,
        ):
            _store_name, products = await fetch("https://rebind.example")

        assert [p.name for p in products] == ["Test Product"]
        assert fake_dns.lookups == ["rebind.example"]
        assert [request.url.host for request in net.requests] == [PUBLIC_IP]
        assert net.urls == ["https://rebind.example/products.json?limit=250"]

    @pytest.mark.asyncio
    async def test_a_name_that_does_not_resolve_is_not_requested(self, fake_dns):
        """Fail closed: a lookup that fails is a refusal, not "nothing internal found"."""
        with internet(lambda request: ok()) as net:
            _store_name, products = await fetch("https://no-such-store.example")

        assert products == []
        assert fake_dns.lookups == ["no-such-store.example"]
        assert net.requests == []

    @pytest.mark.asyncio
    async def test_public_host_is_fetched_without_automatic_redirects(self, fake_dns):
        with internet(lambda request: ok()) as net:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert [p.name for p in products] == ["Test Product"]
        assert net.urls == [f"https://{PUBLIC_IP}/products.json?limit=250"]
        # Redirects are followed by hand so every hop can be validated.
        assert [options["follow_redirects"] for options in net.client_options] == [False]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "location",
        [
            "http://169.254.169.254/latest/meta-data/",
            "http://127.0.0.1/products.json",
            "http://localhost/products.json",
            "//10.0.0.5/products.json",  # scheme-relative
            "http://0.0.0.0:8000/",
            # IPv6 spellings of the same places. "::" and "::ffff:0.0.0.0" are "this host",
            # exactly like 0.0.0.0; "::ffff:a.b.c.d" is the IPv4 address a.b.c.d.
            "http://[::ffff:0.0.0.0]:8000/",
            "http://[::]:8000/",
            "http://[::ffff:100.64.0.1]/",
            "http://[::ffff:127.0.0.1]/",
            "http://[::1]/products.json",
            "http://[::ffff:169.254.169.254]/latest/meta-data/",
            "http://[::ffff:a00:5]/",  # ::ffff:10.0.0.5 written in hex
            "http://[::ffff:192.0.0.1]/",
            "http://[::ffff:198.18.0.1]/",
            "http://[fd00:ec2::254]/latest/meta-data/",  # unique-local (the EC2 IPv6 metadata address)
            "http://[fe80::1]/",
            # a public address in front of the "@" is a user name, not the host
            "http://93.184.216.35@127.0.0.1/products.json",
            "http://93.184.216.35:443@[::ffff:0.0.0.0]:8000/",
            "http://93.184.216.35\\@127.0.0.1/products.json",
            # anything that is not http(s)
            "ftp://93.184.216.35/products.json",
            "file:///etc/passwd",
            "gopher://93.184.216.35:70/",
        ],
    )
    async def test_redirect_to_an_internal_address_is_not_followed(self, location, fake_dns):
        answers = in_turn(
            redirect(location),
            ok(),  # must never be asked for
        )

        with internet(answers) as net:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert products == []
        assert net.urls == [f"https://{PUBLIC_IP}/products.json?limit=250"]

    @pytest.mark.asyncio
    async def test_redirect_to_another_public_host_is_followed(self, fake_dns):
        answers = in_turn(
            redirect("https://93.184.216.35/products.json?limit=250", 301),
            redirect("/en/products.json?limit=250", 307),  # relative to the current hop
            ok(),
        )

        with internet(answers) as net:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert [p.name for p in products] == ["Test Product"]
        assert net.urls == [
            f"https://{PUBLIC_IP}/products.json?limit=250",
            "https://93.184.216.35/products.json?limit=250",
            "https://93.184.216.35/en/products.json?limit=250",
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [301, 302, 303, 307, 308])
    async def test_every_kind_of_redirect_is_followed(self, status_code, fake_dns):
        """A store behind a 308 is still a store."""
        target = "https://93.184.216.35/products.json?limit=250"

        with internet(in_turn(redirect(target, status_code), ok())) as net:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert [p.name for p in products] == ["Test Product"]
        assert net.urls == [f"https://{PUBLIC_IP}/products.json?limit=250", target]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "location",
        [
            "http://[2606:4700:4700::1111]/products.json",
            "http://[::ffff:93.184.216.35]/products.json",  # judged as 93.184.216.35, which is public
        ],
    )
    async def test_redirect_to_a_public_ipv6_address_is_followed(self, location, fake_dns):
        with internet(in_turn(redirect(location), ok())) as net:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert [p.name for p in products] == ["Test Product"]
        assert net.urls == [f"https://{PUBLIC_IP}/products.json?limit=250", location]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "location",
        [
            "http://127.0.0.1@93.184.216.35/products.json",  # "127.0.0.1" is the user name here
            "http://93.184.216.35/products.json#@127.0.0.1/",
            "http://93.184.216.35/products.json?next=http://127.0.0.1/",
        ],
    )
    async def test_the_host_that_was_checked_is_the_host_that_is_contacted(self, location, fake_dns):
        """The validator (urllib) and the client (httpx) must agree on which part of a URL is the host."""
        with internet(in_turn(redirect(location), ok())) as net:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert [p.name for p in products] == ["Test Product"]
        assert [request.url.host for request in net.requests] == [PUBLIC_IP, "93.184.216.35"]

    # Where urllib and httpx do not agree on the host, nothing is requested. Python's
    # urlsplit() used to take the bracketed part of the URLs below for the host ("v1.x",
    # which resolves to nothing and so passed the validator) while httpx contacts
    # "127.0.0.1%5Bv1.x%5D.attacker.example". Interpreters with the 2025 fix raise
    # "Invalid IPv6 URL" instead; either way the redirect must not be followed.

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "location",
        [
            "http://127.0.0.1[v1.x].attacker.example/products.json",
            "http://127.0.0.1[v1.x].attacker.example:8000/x",
            "//127.0.0.1[v1.x].attacker.example/",
        ],
    )
    async def test_redirect_to_a_url_whose_host_the_client_reads_differently_is_not_followed(self, location, fake_dns):
        with internet(in_turn(redirect(location), ok())) as net:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert products == []
        assert fake_dns.lookups == []
        assert len(net.requests) == 1

    @pytest.mark.parametrize(
        ("url", "host"),
        [
            ("https://shop.example/products.json?limit=250", "shop.example"),
            ("https://Shop.Example./", "shop.example."),
            ("http://user:pw@shop.example:8443/x?y#z", "shop.example"),
            ("https://xn--fa-hia.example/", "xn--fa-hia.example"),  # httpx shows "fa\u00df.example", contacts this
            # Converted once, as httpx converts it (IDNA 2008), and only that spelling goes on.
            ("http://fa\u00df.example/", "xn--fa-hia.example"),
            ("http://93.184.216.34/", "93.184.216.34"),
            ("http://[2606:4700:4700::1111]/", "2606:4700:4700::1111"),
            (
                "http://[::FFFF:93.184.216.35]/",
                "::ffff:93.184.216.35",
            ),  # urllib lower-cases, httpx does not: same address
        ],
    )
    def test_url_with_one_reading_of_its_host_is_accepted(self, url, host):
        hop = safe_fetch._hop(url)

        assert hop.host == host
        assert httpx.URL(hop.url).raw_host.decode("ascii") == host  # httpx is handed nothing to convert again

    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1[v1.x].attacker.example/",
            "http://[v1.x]/",
            "http://[::1",
            "http://sho\x1bp.example/",  # httpx refuses to parse it at all
            "http://\uff53hop.example/",  # a full-width "s": the idna package has no spelling for it
            "http://a b.example/",
            "http:///products.json",
            # httpx reads the same host in these, but none is a host name: the plain-host rule refuses them
            "http://a..b.example/",
            "http://" + "a" * 64 + ".example/",
        ],
    )
    def test_url_with_an_unclear_host_is_refused(self, url):
        with pytest.raises(safe_fetch.UnsafeUrlError):
            safe_fetch._hop(url)

    @pytest.mark.asyncio
    async def test_redirect_loop_gives_up(self, fake_dns):
        def always_redirects(request):
            return redirect(f"https://{PUBLIC_IP}/products.json?limit=250")

        with internet(always_redirects) as net:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert products == []
        assert len(net.requests) == 4  # the first request plus MAX_STORE_REDIRECTS

    @pytest.mark.asyncio
    async def test_redirect_without_location_is_rejected(self, fake_dns):
        answers = in_turn(
            httpx.Response(302),
            ok(),  # must never be asked for
        )

        with internet(answers) as net:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert products == []
        assert len(net.requests) == 1

    # The validator used to look a name up with getaddrinfo() while httpx connected to what
    # *it* made of the name. For anything but plain ASCII letters, digits, "-", "_" and "."
    # the two differ: httpx IDNA-2008-encodes a sharp s to "xn--fa-hia" while getaddrinfo()
    # resolves "fass", and httpx percent-encodes a space. So round 1 refused every such
    # name. The rule now: a name is converted ONCE, exactly as httpx converts it, and that
    # one spelling is looked up, judged and requested (see the next two tests); a name with
    # no such spelling is refused before anything is looked up.

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "store_url",
        [
            "https://a b.example",
            "a b.example/collections",
            "https://a%20b.example",
            "https://\uff53hop.example",  # full-width "s": no IDNA 2008 spelling
            "https://sho\u200bp.example",  # zero-width space: none either
            "https://a..b.example",  # an empty label
            "https://" + "a" * 64 + ".example",  # a label over 63 characters
        ],
    )
    async def test_host_name_that_is_not_plain_ascii_is_rejected_before_any_lookup(self, store_url, fake_dns):
        with internet(lambda request: ok()) as net:
            _store_name, products = await fetch(store_url)

        assert products == []
        assert fake_dns.lookups == []
        assert net.requests == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("store_url", "spelling"),
        [
            ("https://fa\u00df.example", "xn--fa-hia.example"),  # sharp s, kept by IDNA 2008 (not "fass")
            ("fa\u00df.example", "xn--fa-hia.example"),
            ("https://shop.example\u3002", "shop.example."),  # an ideographic full stop is a dot to IDNA
        ],
    )
    async def test_host_name_with_one_ascii_spelling_is_fetched_under_that_spelling_only(
        self, store_url, spelling, fake_dns
    ):
        with internet(lambda request: ok()) as net:
            _store_name, products = await fetch(store_url)

        assert [p.name for p in products] == ["Test Product"]
        assert fake_dns.lookups == [spelling]
        assert net.urls == [f"https://{spelling}/products.json?limit=250"]
        # SNI and the certificate check name the host without a trailing dot, as browsers
        # do: a certificate for shop.example does not name "shop.example." (the dot used
        # to be sent, and a real store's certificate then failed the check).
        assert [request.extensions["sni_hostname"] for request in net.requests] == [spelling.removesuffix(".")]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "location",
        [
            "http://a b.example/products.json",
            "http://a%20b.example/products.json",
            "http://\uff53hop.example/products.json",
        ],
    )
    async def test_redirect_to_a_host_name_that_is_not_plain_ascii_is_not_followed(self, location, fake_dns):
        with internet(in_turn(redirect(location), ok())) as net:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert products == []
        assert fake_dns.lookups == []
        assert len(net.requests) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("location", "requested"),
        [
            ("http://fa\u00df.example/products.json", "http://xn--fa-hia.example/products.json"),
            ("//b\u00fccher.example/products.json", "https://xn--bcher-kva.example/products.json"),  # scheme-relative
        ],
    )
    async def test_redirect_to_an_internationalised_host_is_followed_under_its_ascii_spelling(
        self, location, requested, fake_dns
    ):
        with internet(in_turn(redirect(location), ok())) as net:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert [p.name for p in products] == ["Test Product"]
        assert fake_dns.lookups == [httpx.URL(requested).raw_host.decode("ascii")]
        assert net.urls == [f"https://{PUBLIC_IP}/products.json?limit=250", requested]

    @pytest.mark.parametrize(
        "host",
        [
            "shop.example",
            "my-store.myshopify.com",
            "a_b.shop.example",
            "xn--fa-hia.example",  # an IDN already in its ASCII form is a plain name
            "shop.example.",
            "localhost",
            "93.184.216.34",
            "2606:4700:4700::1111",
            "::ffff:10.0.0.5",  # literals are plain: the validator, not this rule, judges them
        ],
    )
    def test_plain_host_names_and_ip_literals_are_accepted(self, host):
        assert url_validation.is_plain_host(host) is True

    @pytest.mark.parametrize(
        "host",
        [
            "",
            "fa\u00df.example",
            "a b.example",
            "a%20b.example",
            "shop.example/",
            "shop.example:443",
            "user@shop.example",
            ".shop.example",
            "-shop.example",
            "shop.example..",
            "shop.example\n",
        ],
    )
    def test_other_host_names_are_not_plain(self, host):
        assert url_validation.is_plain_host(host) is False


# ── Store fetch bounds ────────────────────────────────────────
#
# The 1000-row cap on the request body says nothing about the store_url path:
# there the remote host decides how many rows, how many bytes and how much time.


class TestStoreFetchBounds:
    def test_the_limits_are_of_the_intended_size(self):
        """The tests below patch or scale with these constants, so none of them notices a limit that was switched off."""
        assert 1 <= prospect_service.STORE_FETCH_DEADLINE_SECONDS <= 30
        assert 2 * 1024 * 1024 <= prospect_service.MAX_STORE_RESPONSE_BYTES <= 16 * 1024 * 1024
        assert prospect_service.SHOPIFY_PRODUCTS_LIMIT == 250
        assert 1 <= prospect_service.MAX_STORE_REDIRECTS <= 5
        # A read brings at most 64 KiB, and the one that completes the headers may be full.
        assert 128 * 1024 <= safe_fetch.MAX_HEAD_BYTES <= 1024 * 1024
        assert 64 <= safe_fetch.MAX_SMALL_PIECES <= 1024
        assert 256 <= safe_fetch.MIN_AVERAGE_PIECE_BYTES <= 1024
        # Room for a 64 KiB read not yet decrypted and a record still incomplete; little more than that.
        assert 96 * 1024 <= safe_fetch.MAX_TLS_OVERHEAD_BYTES <= 256 * 1024
        # ... and for each TLS connection, its handshake and certificate chain.
        assert 32 * 1024 <= safe_fetch.TLS_HANDSHAKE_ALLOWANCE_BYTES <= 96 * 1024
        assert 32 <= safe_fetch.TLS_OVERHEAD_SHARE <= 128
        # A redirect's Location: room for any a store sends, none for a host no name could have.
        assert 2 * 1024 <= safe_fetch.MAX_LOCATION_LENGTH <= 16 * 1024
        # ... and for an internationalised host or a non-Latin path, none for thousands of combining marks.
        assert 64 <= safe_fetch.MAX_NON_ASCII_IN_LOCATION <= 512
        assert safe_fetch.MAX_NON_ASCII_IN_LOCATION <= safe_fetch.MAX_NON_ASCII_IN_URL <= 2048
        assert safe_fetch.MAX_NON_ASCII_IN_URL == url_validation.MAX_NON_ASCII_IN_URL
        assert 16 <= url_validation.MAX_HOST_ADDRESSES <= 256
        # Room for the largest body with its framing, and not much more.
        over_the_body = prospect_service.MAX_STORE_WIRE_BYTES - prospect_service.MAX_STORE_RESPONSE_BYTES
        assert 1024 * 1024 <= over_the_body <= 4 * 1024 * 1024
        assert 1 <= prospect_service.MAX_CONCURRENT_STORE_FETCHES <= 4
        assert prospect_service._fetch_slots.limit == prospect_service.MAX_CONCURRENT_STORE_FETCHES
        assert 1 <= prospect_service.STORE_LOOKUP_THREADS <= 4
        assert prospect_service._lookups.threads == prospect_service.STORE_LOOKUP_THREADS
        assert prospect_service._lookups is not safe_fetch.SHARED_LOOKUPS

    @pytest.mark.asyncio
    async def test_at_most_250_rows_are_taken_from_the_remote(self, fake_dns):
        catalogue = {"products": [{"title": f"Product {i}", "variants": [{"price": "10.00"}]} for i in range(5000)]}

        with internet(lambda request: ok(catalogue)):
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert [p.name for p in products] == [f"Product {i}" for i in range(250)]

    @pytest.mark.asyncio
    async def test_a_large_but_honest_catalogue_is_read_in_full(self, fake_dns):
        """250 products with long descriptions: about 2 MB, more than any store measured."""
        catalogue = {
            "products": [
                {
                    "title": f"Product {i}",
                    "body_html": "<p>" + "lorem ipsum " * 650 + "</p>",
                    "variants": [{"price": "10"}],
                }
                for i in range(250)
            ]
        }
        body = json.dumps(catalogue).encode()
        assert 1_900_000 < len(body) < prospect_service.MAX_STORE_RESPONSE_BYTES

        with internet(lambda request: httpx.Response(200, content=body)):
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert len(products) == 250

    # Turning a JSON number into text takes time quadratic in its digits, on the event loop.
    # A title that was a list of 2,400 numbers of 4,300 digits each (the most digits Python
    # reads; within the byte cap and the value bound) held the loop 1.2 s, and SKUs or prices
    # made the same way as much again. The parse itself runs in a worker thread.
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("where", "rows"), [("title", 1), ("sku", 250), ("price", 0)])
    async def test_numbers_no_title_sku_or_price_is_made_of_cost_the_loop_next_to_nothing(self, fake_dns, where, rows):
        cap = prospect_service.MAX_STORE_RESPONSE_BYTES
        digits = b"9" * 4300
        if where == "title":
            numbers = b"[" + b",".join([digits] * ((cap - 100) // 4301)) + b"]"
            body = b'{"products": [{"variants": [{"price": "1"}], "title": %s}]}' % numbers
        else:
            numbers = b"[" + b",".join([digits] * ((cap - 200) // 4301 // 250)) + b"]"
            variant = b'{"price": "1", "sku": %s}' % numbers if where == "sku" else b'{"price": %s}' % numbers
            body = b'{"products": [' + b",".join([b'{"title": "t", "variants": [%s]}' % variant] * 250) + b"]}"
        assert 9_000_000 < len(body) < cap

        with internet(lambda request: httpx.Response(200, content=body)):
            started = time.thread_time()  # the event loop's thread
            store_name, products = await fetch("https://shop.example")
            spent = time.thread_time() - started

        assert store_name == "Shop"
        assert len(products) == rows
        assert all(product.sku is None for product in products)
        assert [product.name for product in products] == (["Unknown"] if where == "title" else ["t"] * rows)
        assert spent < 0.2  # 1.1 to 1.2 s before

    @pytest.mark.asyncio
    async def test_oversized_body_is_rejected_without_being_read_to_the_end(self, fake_dns):
        cap = prospect_service.MAX_STORE_RESPONSE_BYTES
        piece = b" " * 65536
        on_offer = 3 * cap
        served = {"bytes": 0}

        async def body():
            # A complete, valid catalogue first: cutting the body off at the cap and
            # parsing what arrived would "work", and must not.
            yield json.dumps(ONE_PRODUCT).encode()
            while served["bytes"] < on_offer:
                served["bytes"] += len(piece)
                yield piece

        with internet(lambda request: httpx.Response(200, content=body())):
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert products == []
        assert cap - len(piece) < served["bytes"] <= cap + len(piece)  # stopped where the cap is, not at the end

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("bytes_over_the_cap", "rows"), [(0, 1), (1, 0)])
    async def test_body_size_cap_is_exact(self, bytes_over_the_cap, rows, fake_dns, monkeypatch):
        monkeypatch.setattr(prospect_service, "MAX_STORE_RESPONSE_BYTES", 4096)
        document = json.dumps(ONE_PRODUCT).encode()
        body = document + b" " * (4096 + bytes_over_the_cap - len(document))  # still valid JSON

        with internet(lambda request: httpx.Response(200, content=body)):
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert len(products) == rows

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("content_encoding", "compress"),
        [
            ("gzip", gzip.compress),
            ("GZIP", gzip.compress),
            ("x-gzip", gzip.compress),
            ("deflate", zlib.compress),
            ("identity, gzip", gzip.compress),
            # Encodings this httpx cannot decode today (it would pass the body through).
            # The rule is "identity or nothing", not "no gzip": it must not start
            # inflating them the day a brotli or zstandard package is installed.
            ("br", bytes),
            ("zstd", bytes),
            ("compress", bytes),
        ],
    )
    async def test_compressed_response_is_refused_unread(self, content_encoding, compress, fake_dns):
        """A compressed body can inflate a thousandfold inside one chunk, past any byte cap."""
        compressed = compress(json.dumps(ONE_PRODUCT).encode())
        pulled = []

        async def body():
            pulled.append(len(compressed))
            yield compressed

        def answer(request):
            return httpx.Response(200, headers={"Content-Encoding": content_encoding}, content=body())

        with internet(answer) as net:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert products == []
        assert pulled == []
        assert len(net.requests) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("content_encoding", ["identity", "Identity", ""])
    async def test_uncompressed_response_is_asked_for_and_accepted(self, content_encoding, fake_dns):
        def answer(request):
            return httpx.Response(200, headers={"Content-Encoding": content_encoding}, json=ONE_PRODUCT)

        with internet(answer) as net:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert [p.name for p in products] == ["Test Product"]
        assert [request.headers["accept-encoding"] for request in net.requests] == ["identity"]

    # The deadline tests below never wait for REMOTE_DELAY: the fetch is cancelled after
    # 0.3 s. What the remote was doing at that moment is recorded in `outcome`. An empty
    # `outcome` is accepted too: it means the machine was too starved to even send the
    # request within 0.3 s, in which case the deadline still did its job.

    @pytest.fixture
    def short_deadline(self, monkeypatch):
        monkeypatch.setattr(prospect_service, "STORE_FETCH_DEADLINE_SECONDS", 0.3)

    @pytest.mark.asyncio
    async def test_remote_slower_than_the_deadline_is_abandoned(self, fake_dns, short_deadline):
        outcome = []

        async def slow_to_answer(request):
            outcome.append("asked")
            try:
                await asyncio.sleep(REMOTE_DELAY)
            except asyncio.CancelledError:
                outcome.append("abandoned")  # cancelled in flight, not left running
                raise
            outcome.append("answered")
            return ok()

        with internet(slow_to_answer) as net:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert products == []
        assert outcome in (["asked", "abandoned"], [])
        assert len(net.requests) <= 1

    @pytest.mark.asyncio
    async def test_body_that_trickles_past_the_deadline_is_abandoned(self, fake_dns, short_deadline):
        """httpx's own timeout is per read, so a body sent a little at a time never trips it."""
        outcome = []

        async def trickle():
            outcome.append("started")
            try:
                yield b'{"products": ['
                await asyncio.sleep(REMOTE_DELAY)
            except (asyncio.CancelledError, GeneratorExit):
                outcome.append("abandoned")
                raise
            outcome.append("sent")
            yield json.dumps(ONE_PRODUCT["products"][0]).encode() + b"]}"

        with internet(lambda request: httpx.Response(200, content=trickle())):
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert products == []
        assert outcome in (["started", "abandoned"], [])

    @pytest.mark.asyncio
    async def test_deadline_is_for_the_whole_redirect_chain(self, fake_dns, monkeypatch):
        """Each hop is well inside the deadline; the four of them together are not."""
        monkeypatch.setattr(prospect_service, "STORE_FETCH_DEADLINE_SECONDS", 0.5)

        async def slow_hop(request):
            hop = len(net.requests)
            await asyncio.sleep(0.2)
            return redirect(f"https://{PUBLIC_IP}/hop-{hop}") if hop <= 3 else ok()

        with internet(slow_hop) as net:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert products == []

    @pytest.mark.asyncio
    async def test_dns_lookup_slower_than_the_deadline_is_abandoned(self, short_deadline):
        """The validator's lookup is a blocking call in a worker thread; the deadline covers it too."""
        release = threading.Event()

        def stuck_lookup(host, *args, **kwargs):
            release.wait(REMOTE_DELAY)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, 0))]

        try:
            with (
                patch("core.url_validation.socket.getaddrinfo", side_effect=stuck_lookup),
                internet(lambda request: ok()) as net,
            ):
                _store_name, products = await fetch("https://shop.example")
        finally:
            release.set()  # let the worker thread go

        assert products == []
        assert net.requests == []


# ── How finely the answer is cut up ───────────────────────────
#
# Every piece of a response costs CPU on the event loop, however little it carries.
# A store that sent its body as one-byte HTTP chunks, or an endless run of interim
# "100 Continue" responses, kept the API's only loop busy until the deadline with a
# few megabytes of traffic: its bytes and its seconds were bounded, its protocol
# events were not.


def in_pieces(body: bytes, size: int):
    """`body` as a stream of pieces of `size` bytes, the way HTTP framing can deliver it."""

    async def pieces():
        for start in range(0, len(body), size):
            yield body[start : start + size]

    return pieces()


class TestStoreAnswerFraming:
    @pytest.mark.asyncio
    async def test_body_in_one_byte_pieces_is_refused_after_a_bounded_number_of_them(self, fake_dns):
        served = {"pieces": 0}

        async def body():
            # A complete, valid catalogue first: giving up must not mean "parse what came".
            document = json.dumps(ONE_PRODUCT).encode() + b" " * 100_000
            for position in range(len(document)):
                served["pieces"] += 1
                yield document[position : position + 1]

        with internet(lambda request: httpx.Response(200, content=body())):
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert products == []
        assert served["pieces"] == safe_fetch.MAX_SMALL_PIECES + 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("piece_size", [600, 1400])
    async def test_catalogue_in_small_honest_pieces_is_read(self, piece_size, fake_dns):
        """About 1,400 bytes at a time (one TCP segment) is how a slow link delivers any body."""
        catalogue = {
            "products": [
                {"title": f"Product {i}", "body_html": "lorem ipsum " * 650, "variants": [{"price": "10"}]}
                for i in range(250)
            ]
        }
        body = json.dumps(catalogue).encode()
        assert len(body) // piece_size > safe_fetch.MAX_SMALL_PIECES

        with internet(lambda request: httpx.Response(200, content=in_pieces(body, piece_size))):
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert len(products) == 250

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("pieces_over_the_allowance", "rows"), [(0, 1), (1, 0)])
    async def test_a_fixed_number_of_pieces_may_be_as_small_as_they_like(
        self, pieces_over_the_allowance, rows, fake_dns, monkeypatch
    ):
        document = json.dumps(ONE_PRODUCT).encode()
        monkeypatch.setattr(safe_fetch, "MAX_SMALL_PIECES", len(document) - pieces_over_the_allowance)

        with internet(lambda request: httpx.Response(200, content=in_pieces(document, 1))):
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert len(products) == rows

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("body_size", "rows"), [(500, 1), (499, 0)])
    async def test_beyond_that_the_pieces_must_average_out(self, body_size, rows, fake_dns, monkeypatch):
        monkeypatch.setattr(safe_fetch, "MAX_SMALL_PIECES", 4)
        monkeypatch.setattr(safe_fetch, "MIN_AVERAGE_PIECE_BYTES", 100)
        document = json.dumps(ONE_PRODUCT).encode()
        body = document + b" " * (body_size - len(document))  # still valid JSON

        async def five_pieces():
            for position in range(4):
                yield body[position : position + 1]
            yield body[4:]  # the fifth: 5 pieces must have brought 500 bytes

        with internet(lambda request: httpx.Response(200, content=five_pieces())):
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert len(products) == rows


# httpx hands the service a response once its headers are complete, and a body in the
# pieces HTTP framing makes of it. What the remote sends before that is parsed inside
# httpcore, where only the connection's read() sees it: the budget below counts there.


class FakeNetworkStream:
    """Stands in for the network stream httpcore reads from: read() hands out prepared data."""

    def __init__(self, *reads: bytes):
        self.pending = list(reads)
        self.calls: list[tuple] = []

    async def read(self, max_bytes, timeout=None):
        self.calls.append((max_bytes, timeout))
        return self.pending.pop(0)


class FakeSocketStream:
    """Stands in for the socket stream inside httpcore's: what TLS itself reads from."""

    def __init__(self, *reads: bytes):
        self.pending = list(reads)

    async def receive(self, max_bytes=65536):
        return self.pending.pop(0)


class FakePlainConnection(FakeNetworkStream):
    """httpcore's stream for a connection without TLS: each read() is one receive() from the socket."""

    def __init__(self, *reads: bytes):
        super().__init__()
        self._stream = FakeSocketStream(*reads)

    async def read(self, max_bytes, timeout=None):
        return await self._stream.receive(max_bytes)


async def connect(budget, *reads: bytes, event: str = "connection.connect_tcp.complete") -> FakeNetworkStream:
    """A connection as httpcore announces it to the request's "trace" extension."""
    stream = FakeNetworkStream(*reads)
    await budget.trace(event, {"return_value": stream})
    return stream


async def read_all(stream: FakeNetworkStream) -> int:
    count = 0
    while stream.pending:
        await stream.read(65536, timeout=15.0)
        count += 1
    return count


WIRE_LIMIT = prospect_service.MAX_STORE_WIRE_BYTES  # what the store fetch hands the budget: 12 MiB


class TestWireBudget:
    @pytest.mark.asyncio
    async def test_reading_is_unchanged_for_the_connection(self):
        stream = await connect(safe_fetch._WireBudget(WIRE_LIMIT), b"HTTP/1.1 200 OK\r\n", b"")

        assert await stream.read(65536, timeout=15.0) == b"HTTP/1.1 200 OK\r\n"
        assert await stream.read(1024) == b""
        assert stream.calls == [(65536, 15.0), (1024, None)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("event", ["connection.connect_tcp.complete", "connection.start_tls.complete"])
    async def test_bytes_before_the_headers_are_limited(self, event):
        limit = safe_fetch.MAX_HEAD_BYTES
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        budget.awaiting_head = True
        stream = await connect(budget, b"x" * 65536, b"x" * (limit - 65536), b"x", event=event)

        await stream.read(65536)
        await stream.read(65536)  # exactly the limit
        with pytest.raises(safe_fetch.ResponseRefusedError, match="before the response headers"):
            await stream.read(65536)

    @pytest.mark.asyncio
    async def test_the_limit_is_for_all_hops_together(self):
        limit = safe_fetch.MAX_HEAD_BYTES
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        budget.awaiting_head = True
        first_hop = await connect(budget, b"x" * (limit - 1000))
        second_hop = await connect(budget, b"x" * 1000, b"x")

        await first_hop.read(65536)
        await second_hop.read(65536)
        with pytest.raises(safe_fetch.ResponseRefusedError, match="before the response headers"):
            await second_hop.read(65536)

    @pytest.mark.asyncio
    async def test_a_body_is_not_counted_as_headers(self):
        limit = safe_fetch.MAX_HEAD_BYTES
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        stream = await connect(budget, b"x" * 1000, b"x" * limit, b"x" * limit, b"x" * (limit - 1000), b"x")

        budget.awaiting_head = True
        await stream.read(65536)  # the headers, and whatever of the body came with them
        budget.awaiting_head = False
        await stream.read(65536)
        await stream.read(65536)  # twice the limit: the body has a cap of its own
        budget.awaiting_head = True  # the next hop
        await stream.read(65536)  # the headers of both hops: exactly the limit
        with pytest.raises(safe_fetch.ResponseRefusedError, match="before the response headers"):
            await stream.read(65536)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("awaiting_head", [True, False])
    async def test_reads_may_not_stay_small(self, awaiting_head):
        """A header, a chunk-size line or a body sent a byte at a time costs a wake-up of the loop per byte."""
        allowance = safe_fetch.MAX_SMALL_PIECES
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        budget.awaiting_head = awaiting_head
        stream = await connect(budget, *[b"x"] * (allowance + 1))

        for _ in range(allowance):
            await stream.read(65536)
        with pytest.raises(safe_fetch.ResponseRefusedError, match="too many small reads"):
            await stream.read(65536)

    @pytest.mark.asyncio
    async def test_any_number_of_reads_of_ordinary_size_is_fine(self):
        average = safe_fetch.MIN_AVERAGE_PIECE_BYTES
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        stream = await connect(budget, *[b"x" * average] * 5000)

        assert await read_all(stream) == 5000

    @pytest.mark.asyncio
    async def test_what_tls_reads_from_the_socket_may_not_stay_small_either(self):
        """A handshake, or an encrypted record, sent a byte at a time: httpcore reads nothing meanwhile."""
        allowance = safe_fetch.MAX_SMALL_PIECES
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        connection = FakeNetworkStream()
        connection._stream = FakeSocketStream(*[b"x"] * (allowance + 1))
        await budget.trace("connection.connect_tcp.complete", {"return_value": connection})

        for _ in range(allowance):
            assert await connection._stream.receive() == b"x"
        with pytest.raises(safe_fetch.ResponseRefusedError, match="too many small reads"):
            await connection._stream.receive()

    @pytest.mark.asyncio
    async def test_everything_read_from_the_socket_is_limited(self):
        """
        Whatever it is: headers, body, framing. (Round 1 fed this the socket layer alone,
        i.e. 12 MiB that never became part of the answer. The rule below refuses such data
        long before 12 MiB, so the cap on everything is shown here with data that all
        reaches the parser, as on a connection without TLS.)
        """
        limit = WIRE_LIMIT
        read_size = 65536  # what httpcore asks for, and so the most one read brings
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        connection = FakePlainConnection(*[b"x" * read_size] * (limit // read_size), b"x")
        await budget.trace("connection.connect_tcp.complete", {"return_value": connection})

        for _ in range(limit // read_size):
            await connection.read(read_size)  # exactly the limit
        with pytest.raises(safe_fetch.ResponseRefusedError, match="too much data from the remote host"):
            await connection.read(read_size)

    @pytest.mark.asyncio
    async def test_what_tls_reads_that_is_no_part_of_the_answer_is_limited(self):
        """Session tickets, KeyUpdates, HelloRequests: OpenSSL handles each on the event loop and the answer gets nothing."""
        allowance = safe_fetch.MAX_TLS_OVERHEAD_BYTES
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        connection = FakeNetworkStream()
        connection._stream = FakeSocketStream(*[b"x" * 65536] * (allowance // 65536), b"x")
        await budget.trace("connection.connect_tcp.complete", {"return_value": connection})

        for _ in range(allowance // 65536):
            await connection._stream.receive()  # exactly the allowance, and not one byte of answer
        with pytest.raises(safe_fetch.ResponseRefusedError, match="TLS data that is no part of the answer"):
            await connection._stream.receive()

    @pytest.mark.asyncio
    async def test_the_tls_allowance_grows_with_the_answer(self):
        """Record framing grows with the data: 1/64 of what the answer brought is added to the allowance."""
        answer = 4 * 1024 * 1024
        allowance = safe_fetch.MAX_TLS_OVERHEAD_BYTES + answer // safe_fetch.TLS_OVERHEAD_SHARE
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        connection = FakeNetworkStream(*[b"x" * 65536] * (answer // 65536))  # what TLS hands to httpcore
        connection._stream = FakeSocketStream(*[b"x" * 65536] * (answer // 65536), b"x" * allowance, b"x")
        await budget.trace("connection.connect_tcp.complete", {"return_value": connection})

        assert await read_all(connection) == answer // 65536
        for _ in range(answer // 65536):
            await connection._stream.receive()  # the records that carried the answer
        await connection._stream.receive()  # and exactly the allowance on top of them
        with pytest.raises(safe_fetch.ResponseRefusedError, match="TLS data that is no part of the answer"):
            await connection._stream.receive()

    @pytest.mark.asyncio
    async def test_each_tls_connection_brings_room_for_its_handshake(self):
        """
        Every hop of a redirect chain opens a TLS connection of its own, with a full
        handshake and certificate chain: while its handshake runs, each TLS connection
        started adds TLS_HANDSHAKE_ALLOWANCE_BYTES to what TLS may read beyond the answer.
        (Once a handshake ends, its connection keeps only what that handshake read, at
        most TLS_HANDSHAKE_ALLOWANCE_BYTES; see tests/test_safe_fetch.py
        TestRoomForEachHandshake. Here both handshakes are still running.)
        """
        allowance = safe_fetch.MAX_TLS_OVERHEAD_BYTES + 2 * safe_fetch.TLS_HANDSHAKE_ALLOWANCE_BYTES
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        connection = FakeNetworkStream()
        connection._stream = FakeSocketStream(*[b"x" * 65536] * (allowance // 65536), b"x")
        await budget.trace("connection.connect_tcp.complete", {"return_value": connection})
        for _ in range(2):  # two TLS connections, as httpcore announces them
            await budget.trace("connection.start_tls.started", {"server_hostname": "shop.example", "timeout": 15.0})

        for _ in range(allowance // 65536):
            await connection._stream.receive()  # exactly the allowance of a fetch with two TLS connections
        with pytest.raises(safe_fetch.ResponseRefusedError, match="TLS data that is no part of the answer"):
            await connection._stream.receive()

    @pytest.mark.asyncio
    async def test_a_read_is_not_counted_twice_where_both_layers_see_it(self):
        """Without TLS, what httpcore reads is what comes off the socket: one read, not two."""
        allowance = safe_fetch.MAX_SMALL_PIECES
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        connection = FakePlainConnection(*[b"x"] * (allowance + 1))
        await budget.trace("connection.connect_tcp.complete", {"return_value": connection})

        for _ in range(allowance):
            assert await connection.read(65536) == b"x"
        with pytest.raises(safe_fetch.ResponseRefusedError, match="too many small reads"):
            await connection.read(65536)

    @pytest.mark.asyncio
    async def test_other_steps_of_a_request_are_left_alone(self):
        budget = safe_fetch._WireBudget(WIRE_LIMIT)
        untouched = FakeNetworkStream(b"x")

        await budget.trace("connection.connect_tcp.started", {"host": "93.184.216.34", "port": 443})
        await budget.trace("http11.send_request_headers.started", {"request": object()})
        await budget.trace("http11.receive_response_headers.complete", {"return_value": (b"HTTP/1.1", 200, b"OK", [])})
        await budget.trace("http11.response_closed.complete", {"return_value": untouched})

        assert "read" not in vars(untouched)  # still the stream's own read()
        assert await untouched.read(65536) == b"x"


# The same, over a real socket: only there do interim responses and split-up headers
# exist at all (httpx.MockTransport sits above the code that parses them). And over TLS
# as well, which is how every store is really fetched: there the connection the client
# reads from is a different object, announced by a different event.


class LoopbackTls:
    """
    A throwaway certificate, and a server that presents it.

    The certificate names the hosts the tests fetch (93.184.216.34, shop.example): the
    fetch verifies it against the host it asked for, whatever address it connects to.
    """

    def __init__(self, directory):
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "store on loopback")])
        now = datetime.datetime.now(datetime.UTC)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(hours=1))
            .add_extension(
                x509.SubjectAlternativeName(
                    [
                        x509.IPAddress(ipaddress.ip_address(PUBLIC_IP)),
                        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                        x509.DNSName("shop.example"),
                    ]
                ),
                critical=False,
            )
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256())
        )
        certificate_file = directory / "certificate.pem"
        key_file = directory / "key.pem"
        certificate_file.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        key_file.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
            )
        )
        self._files = (certificate_file, key_file)
        self.certificate_file = certificate_file
        self.server = self._server_context()

    def _server_context(self) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*self._files)
        return context

    def _variant(self) -> "LoopbackTls":
        """The same certificate, on a server of its own."""
        variant = object.__new__(LoopbackTls)
        variant._files, variant.certificate_file = self._files, self.certificate_file
        variant.server = self._server_context()
        return variant

    def sending_session_tickets(self, count: int) -> "LoopbackTls":
        """A server that follows its handshake with `count` TLS 1.3 session tickets."""
        variant = self._variant()
        variant.server.num_tickets = count
        return variant

    def speaking_tls_1_2_only(self) -> "LoopbackTls":
        variant = self._variant()
        variant.server.maximum_version = ssl.TLSVersion.TLSv1_2
        return variant


@pytest.fixture(scope="module")
def loopback_tls(tmp_path_factory):
    return LoopbackTls(tmp_path_factory.mktemp("loopback-tls"))


@pytest.fixture(params=["http", "https"])
def tls(request, loopback_tls):
    """Each test below runs twice: over plain TCP (None) and over TLS."""
    return loopback_tls if request.param == "https" else None


class ViaLoopback(httpx.AsyncBaseTransport):
    """
    Carries each request, as it leaves the fetch (to the checked public address), to a
    server on 127.0.0.1 through the real HTTP/1.1 client (httpcore and h11) and a real
    socket.

    Over TLS it uses the settings the fetch gave its connections (`verify`), which then
    trust the loopback certificate as well, and it keeps the request's extensions: the
    certificate is checked against the host the fetch named in SNI.
    """

    def __init__(self, port: int, tls: LoopbackTls | None, service_tls: ssl.SSLContext | None):
        assert isinstance(service_tls, ssl.SSLContext), "the fetch gives its connections TLS settings of its own"
        self._port = port
        self._scheme = "https" if tls else "http"
        if tls:
            service_tls.load_verify_locations(cafile=tls.certificate_file)  # a fresh context for every fetch
        self._wire = httpx.AsyncHTTPTransport(verify=service_tls)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == PUBLIC_IP, "the fetch connects to the address it checked"
        target = request.url.copy_with(scheme=self._scheme, host="127.0.0.1", port=self._port)
        local = httpx.Request(
            request.method, target, headers=request.headers, stream=request.stream, extensions=request.extensions
        )
        return await self._wire.handle_async_request(local)

    async def aclose(self) -> None:
        await self._wire.aclose()


@contextmanager
def connections_via_loopback(port: int, tls: LoopbackTls | None):
    """Every connection the fetch opens goes to 127.0.0.1:`port` instead, with a TLS context of its own."""
    with (
        patch("core.safe_fetch._tls_context", side_effect=safe_fetch._new_tls_context),
        patch("core.safe_fetch._wire_transport", side_effect=lambda verify: ViaLoopback(port, tls, verify)),
    ):
        yield


@asynccontextmanager
async def store_on_loopback(respond, tls: LoopbackTls | None = None):
    """
    A server on 127.0.0.1 in place of the internet. For each connection,
    `respond(send, path)` writes the raw bytes of the answer; over TLS every send()
    is a record of its own. Yields the paths asked for.
    """
    paths: list[str] = []

    async def on_connection(reader, writer):
        async def send(data: bytes) -> None:
            writer.write(data)
            await writer.drain()

        try:
            request_head = await reader.readuntil(b"\r\n\r\n")
            paths.append(request_head.split(b" ", 2)[1].decode())
            await respond(send, paths[-1])
        except (OSError, asyncio.IncompleteReadError):
            pass  # the client hung up: what a refusal looks like from this side
        finally:
            writer.close()

    server = await asyncio.start_server(on_connection, "127.0.0.1", 0, ssl=tls.server if tls else None)
    port = server.sockets[0].getsockname()[1]

    try:
        with connections_via_loopback(port, tls):
            yield paths
    finally:
        server.close()
        await server.wait_closed()


@asynccontextmanager
async def tls_store_sending_a_byte_at_a_time(tls: LoopbackTls, answer: bytes, *, from_the_handshake_on: bool):
    """
    A TLS server on 127.0.0.1 that sends what TLS produces one byte per write: its
    handshake messages too, or only the encrypted record holding `answer`.
    Yields what happened on the server's side.
    """
    seen = {"handshakes_completed": 0, "bytes_sent": 0, "bytes_held_back": 0}

    async def on_connection(reader, writer):
        incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        session = tls.server.wrap_bio(incoming, outgoing, server_side=True)

        async def send_pending(a_byte_at_a_time: bool) -> None:
            pending = outgoing.read()
            if not a_byte_at_a_time:
                writer.write(pending)
                await writer.drain()
                seen["bytes_sent"] += len(pending)
                return
            seen["bytes_held_back"] += len(pending)
            for position in range(len(pending)):
                writer.write(pending[position : position + 1])
                await writer.drain()
                seen["bytes_sent"] += 1
                seen["bytes_held_back"] -= 1
                await asyncio.sleep(0)  # let the client take this byte before the next one

        async def until_done(step):
            while True:
                try:
                    return step()
                except ssl.SSLWantReadError:
                    await send_pending(from_the_handshake_on)
                    data = await reader.read(65536)
                    if not data:
                        raise ConnectionResetError from None
                    incoming.write(data)

        try:
            await until_done(session.do_handshake)
            seen["handshakes_completed"] += 1
            await send_pending(from_the_handshake_on)
            await until_done(lambda: session.read(65536))  # the request
            session.write(answer)
            await send_pending(True)
        except OSError:
            pass  # the client hung up
        finally:
            writer.close()

    server = await asyncio.start_server(on_connection, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    try:
        with connections_via_loopback(port, tls):
            yield seen
    finally:
        server.close()
        await server.wait_closed()


def response_head(*header_lines: bytes, status: bytes = b"200 OK") -> bytes:
    return b"\r\n".join([b"HTTP/1.1 " + status, *header_lines, b"", b""])


async def get_json():
    return await ProspectAuditService()._get_public_json(f"https://{PUBLIC_IP}/products.json")


class TestStoreAnswerOnTheWire:
    # The deadline is left at its real value: on a starved machine a short one would end
    # these tests before the bound under test does.

    @pytest.fixture
    def small_head_budget(self, monkeypatch):
        """A quarter of the real budget: the flood tests then parse 64 KiB of interim responses, not 256."""
        monkeypatch.setattr(safe_fetch, "MAX_HEAD_BYTES", 64 * 1024)

    @pytest.mark.asyncio
    async def test_ordinary_chunked_answer_is_read(self, tls, fake_dns):
        """More body than the headers may bring with them: a body is not charged to their budget."""
        catalogue = {
            "products": [
                {"title": f"Product {i}", "body_html": "lorem ipsum " * 200, "variants": [{"price": "10"}]}
                for i in range(250)
            ]
        }
        body = json.dumps(catalogue).encode()
        assert len(body) > 2 * safe_fetch.MAX_HEAD_BYTES

        async def respond(send, path):
            await send(response_head(b"Content-Type: application/json", b"Transfer-Encoding: chunked"))
            for start in range(0, len(body), 8192):
                piece = body[start : start + 8192]
                await send(b"%x\r\n%b\r\n" % (len(piece), piece))
            await send(b"0\r\n\r\n")

        async with store_on_loopback(respond, tls) as paths:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        assert len(products) == 250
        assert paths == ["/products.json?limit=250"]

    @pytest.mark.asyncio
    async def test_a_few_interim_responses_and_a_redirect_are_ordinary_too(self, tls, fake_dns):
        document = json.dumps(ONE_PRODUCT).encode()

        async def respond(send, path):
            await send(b"HTTP/1.1 103 Early Hints\r\nLink: </style.css>; rel=preload\r\n\r\n" * 3)
            if path == "/products.json":
                await send(response_head(b"Location: /en/products.json", b"Content-Length: 0", status=b"301 Moved"))
            else:
                await send(response_head(b"Content-Length: %d" % len(document)) + document)

        async with store_on_loopback(respond, tls) as paths:
            data = await get_json()

        assert data == ONE_PRODUCT
        assert paths == ["/products.json", "/en/products.json"]

    @pytest.mark.asyncio
    async def test_endless_interim_responses_are_cut_off(self, tls, fake_dns, small_head_budget):
        async def respond(send, path):
            for _ in range(4000):  # 100 MB if anyone keeps reading
                await send(b"HTTP/1.1 100 Continue\r\n\r\n" * 1000)

        async with store_on_loopback(respond, tls) as paths:
            with pytest.raises(safe_fetch.ResponseRefusedError, match="before the response headers"):
                await get_json()

        assert paths == ["/products.json"]

    @pytest.mark.asyncio
    async def test_interim_responses_on_every_hop_come_out_of_one_budget(self, tls, fake_dns, small_head_budget):
        per_hop = safe_fetch.MAX_HEAD_BYTES * 6 // 10  # under the limit on its own

        async def respond(send, path):
            await send(b"HTTP/1.1 100 Continue\r\n\r\n" * (per_hop // 25))
            await send(response_head(b"Location: /hop-%d" % len(paths), b"Content-Length: 0", status=b"302 Found"))

        async with store_on_loopback(respond, tls) as paths:
            with pytest.raises(safe_fetch.ResponseRefusedError, match="before the response headers"):
                await get_json()

        assert paths == ["/products.json", "/hop-1"]

    @pytest.mark.asyncio
    async def test_headers_sent_a_byte_at_a_time_are_cut_off(self, tls, fake_dns):
        sent = {"bytes": 0}

        async def respond(send, path):
            await send(b"HTTP/1.1 200 OK\r\nX-Padding: ")
            for _ in range(20 * safe_fetch.MAX_SMALL_PIECES):
                await send(b"a")
                sent["bytes"] += 1
                await asyncio.sleep(0)  # let the client take this byte before the next one

        async with store_on_loopback(respond, tls):
            with pytest.raises(safe_fetch.ResponseRefusedError, match="too many small reads"):
                await get_json()

        assert sent["bytes"] < 20 * safe_fetch.MAX_SMALL_PIECES  # hung up on, not listened to until the end

    @pytest.mark.asyncio
    async def test_tls_handshake_sent_a_byte_at_a_time_is_cut_off(self, loopback_tls, fake_dns):
        """Before any HTTP: the certificate alone can be 100 kB, and each byte wakes the loop."""
        document = json.dumps(ONE_PRODUCT).encode()
        answer = response_head(b"Content-Length: %d" % len(document)) + document

        async with tls_store_sending_a_byte_at_a_time(loopback_tls, answer, from_the_handshake_on=True) as seen:
            with pytest.raises(safe_fetch.ResponseRefusedError, match="too many small reads"):
                await get_json()

        assert seen["handshakes_completed"] == 0
        assert seen["bytes_sent"] > safe_fetch.MAX_SMALL_PIECES / 2  # it was the byte-by-byte sending
        assert seen["bytes_held_back"] > 0  # and the server had more to say

    @pytest.mark.asyncio
    async def test_tls_record_sent_a_byte_at_a_time_is_cut_off(self, loopback_tls, fake_dns):
        """An encrypted record is of no use until its last byte: httpcore waits in one read() throughout."""
        document = json.dumps(ONE_PRODUCT).encode() + b" " * (8 * safe_fetch.MAX_SMALL_PIECES)
        answer = response_head(b"Content-Length: %d" % len(document)) + document

        async with tls_store_sending_a_byte_at_a_time(loopback_tls, answer, from_the_handshake_on=False) as seen:
            with pytest.raises(safe_fetch.ResponseRefusedError, match="too many small reads"):
                await get_json()

        assert seen["handshakes_completed"] == 1
        assert seen["bytes_held_back"] > 0

    @pytest.mark.asyncio
    async def test_tls_answer_in_one_short_record_is_read(self, loopback_tls, fake_dns):
        """The same server, with an answer small enough to arrive within the allowance."""
        document = json.dumps(ONE_PRODUCT).encode()
        answer = response_head(b"Content-Length: %d" % len(document)) + document
        assert len(answer) + 64 < safe_fetch.MAX_SMALL_PIECES  # the record: the answer and some TLS framing

        async with tls_store_sending_a_byte_at_a_time(loopback_tls, answer, from_the_handshake_on=False) as seen:
            data = await get_json()

        assert data == ONE_PRODUCT
        assert seen == {"handshakes_completed": 1, "bytes_sent": seen["bytes_sent"], "bytes_held_back": 0}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tickets", "wire_limit", "refusal"),
        [
            (2, None, None),  # what a TLS 1.3 server sends by default: read as before
            # Round 1 read this one: 2,000 tickets were counted against the 12 MiB cap only.
            # A flood of them (650,000) then cost 12 s of event-loop CPU and still succeeded.
            (2000, None, "TLS data that is no part of the answer"),
            (2000, 64 * 1024, "too much data from the remote host"),  # and the cap on everything still holds
        ],
    )
    async def test_tls_data_that_is_no_part_of_the_answer_counts_too(
        self, tickets, wire_limit, refusal, loopback_tls, fake_dns, monkeypatch
    ):
        """Session tickets after the handshake: a few hundred kB that httpcore never sees."""
        if wire_limit:
            monkeypatch.setattr(prospect_service, "MAX_STORE_WIRE_BYTES", wire_limit)
        document = json.dumps(ONE_PRODUCT).encode()

        async def respond(send, path):
            await send(response_head(b"Content-Length: %d" % len(document)) + document)

        async with store_on_loopback(respond, loopback_tls.sending_session_tickets(tickets)):
            if refusal is None:
                assert await get_json() == ONE_PRODUCT
            else:
                with pytest.raises(safe_fetch.ResponseRefusedError, match=refusal):
                    await get_json()

    @pytest.mark.asyncio
    async def test_one_byte_chunks_are_cut_off(self, tls, fake_dns):
        async def respond(send, path):
            await send(response_head(b"Content-Type: application/json", b"Transfer-Encoding: chunked"))
            for _ in range(2000):  # 12 MB of framing around 2 MB of spaces, if anyone keeps reading
                await send(b"1\r\n \r\n" * 1000)

        async with store_on_loopback(respond, tls):
            with pytest.raises(safe_fetch.ResponseRefusedError, match="too many small pieces"):
                await get_json()


# ── The TLS handshake ─────────────────────────────────────────
#
# The handshake runs on the event loop as well, and a TLS 1.2 server can make it as
# costly as it likes. With a DHE suite the server chooses the modulus, and OpenSSL
# computes with whatever it is sent, prime or not, up to 10,000 bits: one such handshake
# cost the client 1.6 s of CPU, and a fetch through three redirects held the event loop
# for 8.6 s, 2.6 s of it in one stretch. A TLS 1.2 server may also ask for a new
# handshake as often as it likes. So the store fetch offers no DHE suite and refuses
# renegotiation. Since round 2 it offers no CBC suite either: their records carry more
# framing than the bound on TLS data that is no part of the answer allows for small
# records (see tests/test_safe_fetch.py). Everything else is as httpx would have it.


def client_hello_cipher_suites(handshake: bytes) -> list[int]:
    """The cipher suites a TLS ClientHello offers (RFC 8446, section 4.1.2)."""
    assert handshake[0] == 1, "a ClientHello"
    position = 4 + 2 + 32  # handshake header, legacy_version, random
    position += 1 + handshake[position]  # legacy_session_id
    length = int.from_bytes(handshake[position : position + 2], "big")
    suites = handshake[position + 2 : position + 2 + length]
    return [int.from_bytes(suites[start : start + 2], "big") for start in range(0, len(suites), 2)]


def suites_of(context: ssl.SSLContext, key_exchange: str, *, aead: bool | None = None) -> set[int]:
    """The code points of the suites `context` offers with this key exchange (OpenSSL's id is 0x0300 + code point)."""
    return {
        cipher["id"] & 0xFFFF
        for cipher in context.get_ciphers()
        if cipher["kea"] == key_exchange and (aead is None or cipher["aead"] is aead)
    }


@asynccontextmanager
async def store_reading_the_client_hello(tls: LoopbackTls):
    """A "store" on 127.0.0.1 that reads the cipher suites of the client's hello and hangs up."""
    offered: list[int] = []

    async def on_connection(reader, writer):
        try:
            record_header = await reader.readexactly(5)  # content type, version, length
            hello = await reader.readexactly(int.from_bytes(record_header[3:5], "big"))
            offered.extend(client_hello_cipher_suites(hello))
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(on_connection, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    try:
        with connections_via_loopback(port, tls):
            yield offered
    finally:
        server.close()
        await server.wait_closed()


class TestStoreTls:
    def test_settings_are_httpx_own_less_dhe_cbc_and_renegotiation(self):
        ours = safe_fetch._new_tls_context()
        httpx_own = httpx.create_ssl_context()

        assert [cipher["name"] for cipher in ours.get_ciphers()] == [
            cipher["name"] for cipher in httpx_own.get_ciphers() if cipher["kea"] != "kx-dhe" and cipher["aead"]
        ]
        assert ours.options == httpx_own.options | ssl.OP_NO_RENEGOTIATION
        # Certificates are checked as before, against the same authorities.
        assert (ours.verify_mode, ours.check_hostname) == (ssl.CERT_REQUIRED, True)
        assert ours.cert_store_stats() == httpx_own.cert_store_stats()
        assert (ours.minimum_version, ours.maximum_version, ours.security_level) == (
            httpx_own.minimum_version,
            httpx_own.maximum_version,
            httpx_own.security_level,
        )

    @pytest.mark.asyncio
    async def test_no_dhe_or_cbc_suite_is_offered_to_a_store(self, loopback_tls, fake_dns):
        async with store_reading_the_client_hello(loopback_tls) as offered:
            _store_name, products = await fetch(f"https://{PUBLIC_IP}")

        stdlib = ssl.create_default_context()
        assert products == []  # this store hangs up after the hello
        assert offered, "the client said hello"
        assert not suites_of(stdlib, "kx-dhe") & set(offered)
        assert suites_of(stdlib, "kx-ecdhe", aead=False)  # the stdlib offers CBC suites ...
        assert not suites_of(stdlib, "kx-ecdhe", aead=False) & set(offered)  # ... the store fetch does not
        assert suites_of(stdlib, "kx-ecdhe", aead=True) <= set(offered)  # TLS 1.2 is still on offer, with ECDHE

    @pytest.mark.asyncio
    async def test_store_that_speaks_only_tls_1_2_is_read(self, loopback_tls, fake_dns):
        document = json.dumps(ONE_PRODUCT).encode()

        async def respond(send, path):
            await send(response_head(b"Content-Length: %d" % len(document)) + document)

        async with store_on_loopback(respond, loopback_tls.speaking_tls_1_2_only()):
            assert await get_json() == ONE_PRODUCT


# ── How many fetches run at once ──────────────────────────────
#
# A fetch holds a worker thread for its DNS check, up to MAX_STORE_RESPONSE_BYTES of
# memory and a share of the event loop, so only a few run at a time. The others
# wait, and the wait is part of their own deadline.


async def eventually(condition, within: float = 30.0) -> None:
    """Return as soon as `condition()` holds; fail if it does not within `within` seconds."""
    async with asyncio.timeout(within):
        while not condition():
            await asyncio.sleep(0.002)


class TestStoreFetchConcurrency:
    @pytest.mark.asyncio
    async def test_only_a_few_fetches_run_at_once_and_the_rest_take_their_turn(self, fake_dns):
        limit = prospect_service.MAX_CONCURRENT_STORE_FETCHES
        let_them_finish = asyncio.Event()
        in_flight = {"now": 0, "most": 0}

        async def held(request):
            in_flight["now"] += 1
            in_flight["most"] = max(in_flight["most"], in_flight["now"])
            await let_them_finish.wait()
            in_flight["now"] -= 1
            return ok()

        with internet(held) as net:
            fetches = [asyncio.create_task(fetch("https://shop.example")) for _ in range(3 * limit)]
            await eventually(lambda: in_flight["now"] == limit)
            await asyncio.sleep(0.1)  # time for one more to get through, if anything let it
            while_held = (in_flight["now"], len(net.requests), len(fake_dns.lookups))
            let_them_finish.set()
            results = await asyncio.gather(*fetches)

        # The waiting ones had not started anything: no request, and no DNS check either.
        assert while_held == (limit, limit, limit)
        assert [len(products) for _store_name, products in results] == [1] * (3 * limit)
        assert len(net.requests) == 3 * limit
        assert in_flight["most"] == limit

    @pytest.mark.asyncio
    async def test_waiting_for_a_turn_is_part_of_the_deadline(self, fake_dns, monkeypatch):
        limit = prospect_service.MAX_CONCURRENT_STORE_FETCHES
        let_them_finish = asyncio.Event()

        async def held(request):
            await let_them_finish.wait()
            return ok()

        with internet(held) as net:
            holders = [asyncio.create_task(fetch(f"https://{PUBLIC_IP}")) for _ in range(limit)]
            await eventually(lambda: len(net.requests) == limit)
            # Only the late-comer gets a short deadline: the constant is read when a fetch starts.
            monkeypatch.setattr(prospect_service, "STORE_FETCH_DEADLINE_SECONDS", 0.2)
            _store_name, products = await asyncio.wait_for(fetch(f"https://{PUBLIC_IP}"), timeout=10.0)
            asked_for = len(net.requests)
            let_them_finish.set()
            held_results = await asyncio.gather(*holders)

        assert products == []
        assert asked_for == limit  # it gave up waiting without having requested anything
        assert [len(products) for _store_name, products in held_results] == [1] * limit

    @pytest.mark.asyncio
    async def test_a_turn_is_given_back_however_a_fetch_ends(self, fake_dns, monkeypatch):
        monkeypatch.setattr(prospect_service, "STORE_FETCH_DEADLINE_SECONDS", 0.2)
        rounds = prospect_service.MAX_CONCURRENT_STORE_FETCHES + 1

        def refuse(request):
            raise httpx.ConnectError("Connection refused", request=request)

        async def never_answers(request):
            await asyncio.sleep(REMOTE_DELAY)

        for unhappy_ending in (refuse, lambda request: redirect("http://127.0.0.1/"), lambda request: ok([1, 2])):
            with internet(unhappy_ending):
                for _ in range(rounds):
                    assert await fetch(f"https://{PUBLIC_IP}") == ("93", [])
        with internet(never_answers):
            results = await asyncio.gather(*(fetch(f"https://{PUBLIC_IP}") for _ in range(rounds)))
        assert results == [("93", [])] * rounds

        # Were a turn still taken, this fetch would wait for it instead of asking the store.
        monkeypatch.setattr(prospect_service, "STORE_FETCH_DEADLINE_SECONDS", 60.0)
        with internet(lambda request: ok()):
            _store_name, products = await asyncio.wait_for(fetch(f"https://{PUBLIC_IP}"), timeout=10.0)
        assert len(products) == 1

    def test_fetches_can_queue_in_one_event_loop_after_another(self, fake_dns):
        """Production has one loop; every test, and every TestClient request, has its own."""
        one_more_than_fits = prospect_service.MAX_CONCURRENT_STORE_FETCHES + 1

        async def slow_enough_to_overlap(request):
            await asyncio.sleep(0.02)
            return ok()

        async def several_at_once():
            return await asyncio.gather(*(fetch(f"https://{PUBLIC_IP}") for _ in range(one_more_than_fits)))

        for _ in range(2):
            loop = asyncio.new_event_loop()
            try:
                with internet(slow_enough_to_overlap):
                    results = loop.run_until_complete(several_at_once())
            finally:
                loop.close()

            assert [len(products) for _store_name, products in results] == [1] * one_more_than_fits


# ── Whose threads the store names are looked up on ───────────
#
# Anyone can make the store fetch look up a name of their choosing, and a lookup that
# never gets an answer (an authoritative server that does not respond) holds its thread
# after the fetch has given up on it. The store fetch therefore looks names up on threads
# of its own: however many of them a caller keeps busy, every other user of core.safe_fetch
# still gets its lookups answered.


class TestStoreLookups:
    @pytest.mark.asyncio
    async def test_store_names_are_looked_up_on_the_store_fetchs_own_threads(self, fake_dns):
        threads = []

        def recording(host, *args, **kwargs):
            threads.append(threading.current_thread().name)
            return fake_dns.getaddrinfo(host, *args, **kwargs)

        with patch("core.url_validation.socket.getaddrinfo", side_effect=recording), internet(lambda request: ok()):
            _store_name, products = await fetch("https://shop.example")

        assert len(products) == 1
        assert threads and all(name.startswith("prospect-store-dns") for name in threads), threads

    @pytest.mark.asyncio
    async def test_names_that_never_resolve_cannot_hold_up_the_lookups_of_other_callers(self, fake_dns, monkeypatch):
        monkeypatch.setattr(prospect_service, "STORE_FETCH_DEADLINE_SECONDS", 0.2)
        release = threading.Event()
        stuck = []

        def resolver(host, *args, **kwargs):
            if host.endswith(".slow.example"):
                stuck.append(host)
                release.wait(10)
                raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
            return fake_dns.getaddrinfo(host, *args, **kwargs)

        slots = prospect_service.MAX_CONCURRENT_STORE_FETCHES
        waves = safe_fetch.LOOKUP_THREADS // slots + 1  # enough to fill the shared pool, were they looked up there
        try:
            with patch("core.url_validation.socket.getaddrinfo", side_effect=resolver), internet(lambda r: ok()) as net:
                for wave in range(waves):  # each wave gives up after its 0.2 s deadline, its lookups still stuck
                    results = await asyncio.gather(*(fetch(f"https://s{wave}-{i}.slow.example") for i in range(slots)))
                    assert [products for _store_name, products in results] == [[]] * slots
                # Another caller of core.safe_fetch, on the shared lookup threads.
                answer = await safe_fetch.fetch("https://shop.example/", deadline=2)
                stuck_lookups = len(stuck)
        finally:
            release.set()

        assert answer.status_code == 200
        assert [request.url.host for request in net.requests] == [PUBLIC_IP]
        assert stuck_lookups == prospect_service.STORE_LOOKUP_THREADS  # only the store fetch's own threads
