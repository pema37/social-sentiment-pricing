# backend/tests/test_competitor_scraper.py
"""
Comprehensive tests for CompetitorScraperService — fetches competitor prices
from websites via CSS selectors, JSON-LD, meta tags, with price anomaly detection.

Tests cover:
- ScrapeResult dataclass
- CompetitorScraperService initialization & constants
- _parse_price (more in test_price_text.py)
- _validate_price (anomaly detection)
- _check_availability (out-of-stock detection)
- _extract_from_meta (OG/meta tag extraction)
- _extract_from_json_ld (structured data extraction)
- _extract_price (orchestration of extraction methods)
- _fetch_page (HTTP fetch with retries)
- scrape_price (full orchestration)
- create_price_history_record (change detection)

And, since the page is fetched with core.safe_fetch (2026-12-01), through the real fetch:
- legitimate URLs (http, https, www, trailing slash, typed path, upper-case host, bare
  host, internationalised host, a redirect to the primary domain or to https);
- internal addresses never requested, on the first hop or a redirect; a name whose
  second answer is internal contacted only at the address checked; an unresolvable name
  refused;
- configured headers limited to an allow-list and kept to the stored URL's origin;
- the byte cap, the redirect limit, one deadline for every attempt, the retry loop;
- fixed error messages, never exception or remote text;
- hostile pages decoded and read in linear time, off the event loop, within limits on
  elements, attributes, characters of tag and attribute names (and of those not all
  ASCII), class words and parser events, and
  ordinary pages parsed exactly as html.parser parses them and linked as Beautiful Soup
  links them; the end of a page read by the rules of the
  html.parser that has CPython's fix, whichever Python runs (except an end tag cut short
  inside quotes, read as the running html.parser reads it in mid-page); linear price
  patterns;
- CSS selectors with combinators (the common ones and configured ones) matched in one pass
  over the page, as soupsieve matches them, also with soupsieve 2.8.3 (which takes time
  quadratic or cubic in the depth of the page); what the common selectors match found in
  one pass, as soupsieve finds it; a configured selector outside that form or beyond its
  bounds (length, compounds, one #id per compound, #id, .class and [attribute] selectors
  and their text) not used, whatever soupsieve is installed, and refused before the page
  is fetched; the costliest pages and configured selectors within all the bounds at once
  read within a few seconds;
- a redirect whose Location httpx cannot complete refused once, not retried.

Nothing here reaches a real resolver or network: names resolve from a table (any other
name does not resolve) and every request goes to a stand-in for the wire that fails the
test when it gets a request the test did not prepare an answer for.
"""

import _markupbase
import asyncio
import contextlib
import gc
import gzip
import html.parser as html_parser_module
import importlib.util
import json
import os
import random
import re
import socket
import sys
import threading
import time
import weakref
from datetime import UTC, datetime
from decimal import Decimal
from html.parser import HTMLParser
from types import FrameType, SimpleNamespace, TracebackType
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx

# === Import isolation ===
for mod in [
    "db.session",
    "models.competitor",
    "models.competitor_product",
    "models.competitor_price_history",
]:
    if mod not in sys.modules:
        sys.modules[mod] = MagicMock()

import pytest


# Replace mocked CompetitorPriceHistory with a real class that stores kwargs
class _FakePriceHistory:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


sys.modules["models.competitor_price_history"].CompetitorPriceHistory = _FakePriceHistory

import bs4
import soupsieve
from bs4 import BeautifulSoup, NavigableString, ParserRejectedMarkup, Tag
from bs4.element import PageElement

import core.safe_fetch as safe_fetch
import services.competitor_scraper as scraper
from services.competitor_scraper import (
    CompetitorScraperService,
    ScrapeResult,
)

SERVICE_PATH = "services.competitor_scraper"

PUBLIC = "93.184.216.34"
OTHER_PUBLIC = "93.184.216.35"
OUR_NAME = CompetitorScraperService.DEFAULT_HEADERS["User-Agent"]
PRODUCT_PAGE = '<html><head><title>Widget</title></head><body><span class="price">$45.00</span></body></html>'


def fetched(html: str, charset: str = "utf-8") -> safe_fetch.FetchResult:
    """What _fetch_page answers with for a page: the final 2xx answer, its body not yet decoded."""
    headers = httpx.Headers({"content-type": f"text/html; charset={charset}"})
    return safe_fetch.FetchResult(200, "https://example.com/product", headers, html.encode(charset))


# ============================================================
# The network: names from a table, requests to a stand-in wire
# ============================================================


class Resolver:
    """
    Name resolution from a table, in place of getaddrinfo(). An entry is a list of
    answers, one per lookup, the last one repeating: a name can answer differently each
    time it is asked, as a hostile DNS server would. Every lookup is recorded.
    """

    def __init__(self):
        self.table: dict[str, list] = {}
        self.lookups: list[str] = []
        self.threads: list[str] = []

    def answers(self, name: str, *answers) -> None:
        self.table[name] = list(answers)

    def getaddrinfo(self, host, *args, **kwargs):
        self.lookups.append(host)
        self.threads.append(threading.current_thread().name)
        answers = self.table.get(host)
        if answers is None:
            raise socket.gaierror(socket.EAI_NONAME, "no such host in the test's table")
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        return [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (address, 0, 0, 0))
            if ":" in address
            else (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))
            for address in answer
        ]


@pytest.fixture(autouse=True)
def dns():
    """Every lookup goes to the table; a name a test did not put there does not resolve."""
    resolver = Resolver()
    with patch("core.url_validation.socket.getaddrinfo", side_effect=resolver.getaddrinfo):
        yield resolver


class Network:
    """
    Stands in for the transport that opens connections (core.safe_fetch._wire_transport):
    sees each request as it leaves the fetch (sent to the checked address, the name in
    its Host header) and answers with `handler`. A request while no handler is set is
    recorded as unexpected and fails the test.
    """

    def __init__(self):
        self.handler = None
        self.requests: list[httpx.Request] = []
        self.unexpected: list[str] = []

    def wire(self, verify):
        return httpx.MockTransport(self._handle)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.handler is None:
            self.unexpected.append(f"{request.method} {request.headers.get('host')}{request.url.raw_path!r}")
            raise AssertionError("a request this test prepared no answer for")
        answer = self.handler(request)
        if asyncio.iscoroutine(answer):
            answer = await answer
        return answer

    @property
    def urls(self) -> list[str]:
        """The URLs requested: scheme, the Host header, path and query."""
        return [f"{r.url.scheme}://{r.headers['host']}{r.url.raw_path.decode('ascii')}" for r in self.requests]

    @property
    def addresses(self) -> list[str]:
        """The addresses the requests went to."""
        return [r.url.host for r in self.requests]


@pytest.fixture(autouse=True)
def net():
    network = Network()
    with patch("core.safe_fetch._wire_transport", side_effect=network.wire):
        yield network
    assert network.unexpected == [], f"requests nothing was prepared for: {network.unexpected}"


def page(html: str = PRODUCT_PAGE, status_code: int = 200, **headers) -> httpx.Response:
    return httpx.Response(
        status_code, headers={"Content-Type": "text/html; charset=utf-8", **headers}, content=html.encode("utf-8")
    )


def gzipped_page(html: str = PRODUCT_PAGE) -> httpx.Response:
    """A page sent gzip-compressed although identity was asked for."""
    return httpx.Response(
        200,
        headers={"Content-Type": "text/html; charset=utf-8", "Content-Encoding": "gzip"},
        content=gzip.compress(html.encode("utf-8")),
    )


def redirect(location: str, status_code: int = 301) -> httpx.Response:
    return httpx.Response(status_code, headers=[(b"Location", location.encode("utf-8"))])


def in_turn(*answers):
    remaining = list(answers)

    def answer(request):
        item = remaining.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    return answer


# ============================================================
# Helpers
# ============================================================


def make_competitor_product(
    url="https://example.com/product",
    current_price=Decimal("39.99"),
    price_available=True,
    currency="USD",
):
    cp = MagicMock()
    cp.id = uuid4()
    cp.competitor_product_url = url
    cp.current_price = current_price
    cp.currency = currency
    cp.price_available = price_available
    return cp


def make_competitor(scraping_config=None):
    c = MagicMock()
    c.scraping_config = scraping_config or {}
    return c


# ============================================================
# 1. ScrapeResult dataclass
# ============================================================


class TestScrapeResult:
    def test_defaults(self):
        r = ScrapeResult(success=True)
        assert r.price is None
        assert r.currency is None  # not known (BUG-625: it was "USD" for every price)
        assert r.is_available is True
        assert r.error is None
        assert r.scraped_at is not None

    def test_success_with_price(self):
        r = ScrapeResult(success=True, price=Decimal("29.99"))
        assert r.success is True
        assert r.price == Decimal("29.99")

    def test_failure_with_error(self):
        r = ScrapeResult(success=False, error="timeout")
        assert r.success is False
        assert r.error == "timeout"

    def test_scraped_at_auto_set(self):
        before = datetime.now(UTC)
        r = ScrapeResult(success=True)
        assert r.scraped_at >= before


# ============================================================
# 2. Initialization & Constants
# ============================================================


class TestCompetitorScraperServiceInit:
    def test_default_params(self):
        svc = CompetitorScraperService()
        assert svc.timeout == 30.0
        assert svc.max_retries == 3

    def test_custom_params(self):
        svc = CompetitorScraperService(timeout=10.0, max_retries=1)
        assert svc.timeout == 10.0
        assert svc.max_retries == 1

    def test_price_validation_constants(self):
        assert CompetitorScraperService.MAX_PRICE_INCREASE_RATIO == Decimal("5.0")
        assert CompetitorScraperService.MIN_PRICE_DECREASE_RATIO == Decimal("0.1")
        assert CompetitorScraperService.MAX_COMPETITOR_VS_OUR_PRICE_RATIO == Decimal("20.0")

    def test_it_says_who_it_is(self):
        """BUG-679: it gave itself out as Chrome on Windows."""
        assert CompetitorScraperService.DEFAULT_HEADERS["User-Agent"].startswith("ActualPrice/")


# ============================================================
# 3. _parse_price
# ============================================================


class TestParsePrice:
    def setup_method(self):
        self.svc = CompetitorScraperService()

    def test_dollar_sign(self):
        assert self.svc._parse_price("$29.99") == Decimal("29.99")

    def test_dollar_with_commas(self):
        assert self.svc._parse_price("$1,234.56") == Decimal("1234.56")

    def test_usd_suffix(self):
        assert self.svc._parse_price("29.99 USD") == Decimal("29.99")

    def test_usd_prefix(self):
        assert self.svc._parse_price("USD 29.99") == Decimal("29.99")

    def test_plain_number(self):
        assert self.svc._parse_price("29.99") == Decimal("29.99")

    def test_empty_string(self):
        assert self.svc._parse_price("") is None

    def test_none_returns_none(self):
        assert self.svc._parse_price(None) is None

    def test_no_match(self):
        assert self.svc._parse_price("no price here") is None

    def test_large_price(self):
        assert self.svc._parse_price("$12,345,678.90") == Decimal("12345678.90")

    def test_whole_number(self):
        assert self.svc._parse_price("$50") == Decimal("50")

    @pytest.mark.parametrize(
        ("text", "price"),
        [("29,99 €", "29.99"), ("1.299,00 €", "1299.00"), ("1 299,00 kr", "1299.00"), ("CHF 1'299.00", "1299.00")],
    )
    def test_prices_outside_the_us(self, text, price):
        """BUG-624: they were 2999, 1.299, 1 and 1."""
        assert self.svc._parse_price(text) == Decimal(price)

    def test_a_value_for_machines(self):
        assert self.svc._parse_price("1.299") == Decimal("1299")
        assert self.svc._parse_price("1.299", data=True) == Decimal("1.299")


# ============================================================
# 4. _validate_price (anomaly detection)
# ============================================================


class TestValidatePrice:
    def setup_method(self):
        self.svc = CompetitorScraperService()

    def test_valid_price(self):
        result = self.svc._validate_price(
            price=Decimal("42.00"),
            last_price=Decimal("39.99"),
        )
        assert result["valid"] is True

    def test_zero_price_rejected(self):
        result = self.svc._validate_price(price=Decimal("0"), last_price=None)
        assert result["valid"] is False
        assert "zero or negative" in result["reason"]

    def test_negative_price_rejected(self):
        result = self.svc._validate_price(price=Decimal("-5"), last_price=None)
        assert result["valid"] is False

    def test_massive_increase_rejected(self):
        # 53x increase (e.g., $39 → $2095)
        result = self.svc._validate_price(
            price=Decimal("2095"),
            last_price=Decimal("39.99"),
        )
        assert result["valid"] is False
        assert "Max allowed increase" in result["reason"]

    def test_within_increase_ratio_accepted(self):
        # 4x increase — within 5x limit
        result = self.svc._validate_price(
            price=Decimal("160"),
            last_price=Decimal("40"),
        )
        assert result["valid"] is True

    def test_at_max_increase_ratio_rejected(self):
        # Exactly 5x — ratio > threshold
        result = self.svc._validate_price(
            price=Decimal("200.01"),
            last_price=Decimal("40"),
        )
        assert result["valid"] is False

    def test_massive_decrease_rejected(self):
        # 0.01x decrease (e.g., $39 → $0.39)
        result = self.svc._validate_price(
            price=Decimal("0.39"),
            last_price=Decimal("39.99"),
        )
        assert result["valid"] is False
        assert "Min allowed" in result["reason"]

    def test_within_decrease_ratio_accepted(self):
        # 0.5x decrease — within 0.1x limit
        result = self.svc._validate_price(
            price=Decimal("20"),
            last_price=Decimal("40"),
        )
        assert result["valid"] is True

    def test_no_last_price_skips_ratio_check(self):
        result = self.svc._validate_price(
            price=Decimal("9999"),
            last_price=None,
        )
        assert result["valid"] is True

    def test_zero_last_price_skips_ratio_check(self):
        result = self.svc._validate_price(
            price=Decimal("50"),
            last_price=Decimal("0"),
        )
        assert result["valid"] is True

    def test_competitor_vs_our_price_rejected(self):
        # 25x our price
        result = self.svc._validate_price(
            price=Decimal("500"),
            last_price=None,
            our_product_price=Decimal("20"),
        )
        assert result["valid"] is False
        assert "Price $500.00 is too far from your price of $20.00" in result["reason"]

    @pytest.mark.parametrize(("price", "valid"), [("1.99", False), ("2.00", True), ("800.00", True), ("800.01", False)])
    def test_a_20th_of_our_price_is_as_far_as_20_times_it(self, price, valid):
        result = self.svc._validate_price(price=Decimal(price), last_price=None, our_product_price=Decimal("40.00"))
        assert result["valid"] is valid

    def test_competitor_vs_our_price_within_ratio(self):
        # 5x our price — within 20x limit
        result = self.svc._validate_price(
            price=Decimal("100"),
            last_price=None,
            our_product_price=Decimal("20"),
        )
        assert result["valid"] is True

    def test_no_our_price_skips_check(self):
        result = self.svc._validate_price(
            price=Decimal("9999"),
            last_price=None,
            our_product_price=None,
        )
        assert result["valid"] is True

    def test_first_scrape_valid(self):
        """First scrape with no last price or our price."""
        result = self.svc._validate_price(
            price=Decimal("49.99"),
            last_price=None,
            our_product_price=None,
        )
        assert result["valid"] is True


# ============================================================
# 5. _check_availability
# ============================================================


class TestCheckAvailability:
    def setup_method(self):
        self.svc = CompetitorScraperService()

    def _make_soup(self, html):
        from bs4 import BeautifulSoup

        return BeautifulSoup(html, "html.parser")

    def test_available_by_default(self):
        soup = self._make_soup("<html><body><p>Buy now!</p></body></html>")
        assert self.svc._check_availability(soup, {}) is True

    def test_out_of_stock_text(self):
        soup = self._make_soup("<html><body><p>This item is out of stock</p></body></html>")
        assert self.svc._check_availability(soup, {}) is False

    def test_sold_out_text(self):
        soup = self._make_soup("<html><body><p>Sold Out</p></body></html>")
        assert self.svc._check_availability(soup, {}) is False

    def test_custom_oos_selector(self):
        soup = self._make_soup('<html><body><div class="oos-banner">Unavailable</div></body></html>')
        config = {"out_of_stock_selector": ".oos-banner"}
        assert self.svc._check_availability(soup, config) is False

    def test_currently_unavailable(self):
        soup = self._make_soup("<html><body><p>Currently unavailable</p></body></html>")
        assert self.svc._check_availability(soup, {}) is False

    # As on every product page of Shopify's own themes: the badge is there, and hidden until it is true (BUG-682)
    BADGE = '<span class="badge price__badge-sold-out">Sold out</span>'

    @staticmethod
    def _offers(*stated, group=False):
        offers = [{"@type": "Offer", "price": f"{10 + at}.00", "availability": word} for at, word in enumerate(stated)]
        product = {"@type": "Product", "offers": offers}
        if group:
            product = {"@type": "ProductGroup", "hasVariant": [{"@type": "Product", "offers": one} for one in offers]}
        return f'<script type="application/ld+json">{json.dumps(product)}</script>'

    @pytest.mark.parametrize("group", [False, True])
    @pytest.mark.parametrize(
        ("stated", "available"),
        [
            (["http://schema.org/InStock"], True),
            (["https://schema.org/OutOfStock"], False),
            (["OutOfStock", "InStock"], True),  # one of the variants can be bought
            (["SoldOut", "https://schema.org/Discontinued"], False),
            (["PreOrder"], True),
            (["OutOfStock", None], False),
        ],
    )
    def test_the_pages_data_decides_and_not_its_words(self, stated, available, group):
        words = self.BADGE if available else "<p>Buy now!</p>"
        soup = self._make_soup(self._offers(*stated, group=group) + words)
        assert self.svc._check_availability(soup, {}) is available

    @pytest.mark.parametrize(
        ("data", "available"),
        [
            ('<link itemprop="availability" href="https://schema.org/InStock">', True),
            ('<meta itemprop="availability" content="http://schema.org/OutOfStock">', False),
            ('<span itemprop="availability">In stock</span>', True),
            ('<meta property="product:availability" content="in stock">', True),
            ('<meta property="product:availability" content="oos">', False),
            ('<meta property="og:availability" content="instock">', True),
        ],
    )
    def test_data_in_other_places(self, data, available):
        words = self.BADGE if available else "<p>Buy now!</p>"
        assert self.svc._check_availability(self._make_soup(data + words), {}) is available

    @pytest.mark.parametrize("stated", [None, "", "https://schema.org/", "ask us", 7, ["InStock"], {"@id": "InStock"}])
    def test_data_that_says_neither_leaves_it_to_the_words(self, stated):
        data = self._offers(stated) + '<meta property="product:availability" content="pending">'
        assert self.svc._check_availability(self._make_soup(data), {}) is True
        assert self.svc._check_availability(self._make_soup(data + self.BADGE), {}) is False

    def test_a_related_product_that_is_sold_out_says_nothing_of_this_one(self):
        soup = self._make_soup(self._offers("InStock") + self._offers("OutOfStock"))
        assert self.svc._check_availability(soup, {}) is True

    def test_the_configured_selector_decides_before_the_data(self):
        soup = self._make_soup(self._offers("InStock") + self.BADGE)
        assert self.svc._check_availability(soup, {"out_of_stock_selector": ".price__badge-sold-out"}) is False


# ============================================================
# 6. _extract_from_meta
# ============================================================


class TestExtractFromMeta:
    def setup_method(self):
        self.svc = CompetitorScraperService()

    def _make_soup(self, html):
        from bs4 import BeautifulSoup

        return BeautifulSoup(html, "html.parser")

    def test_og_price(self):
        soup = self._make_soup('<html><head><meta property="og:price:amount" content="29.99"></head></html>')
        price, _raw = self.svc._extract_from_meta(soup)
        assert price == Decimal("29.99")

    def test_product_price(self):
        soup = self._make_soup('<html><head><meta property="product:price:amount" content="49.99"></head></html>')
        price, _raw = self.svc._extract_from_meta(soup)
        assert price == Decimal("49.99")

    def test_no_meta_returns_none(self):
        soup = self._make_soup("<html><head></head></html>")
        price, _raw = self.svc._extract_from_meta(soup)
        assert price is None

    @pytest.mark.parametrize(
        ("amount", "currency", "price"),
        [
            # Shopify's money_without_currency, in the money formats a store can choose
            ("1,299.00", "USD", "1299.00"),
            ("29,99", "EUR", "29.99"),
            ("1.299,00", "EUR", "1299.00"),
            ("1 299,00", "SEK", "1299.00"),
            ("1'299.00", "CHF", "1299.00"),
            ("1.299", "CLP", "1299"),
            ("12.500", "KWD", "12.500"),
            # Whatever the currency says, the amount is the price
            ("29.99", "", "29.99"),
            ("29.99", "$", "29.99"),
            ("29", "999", "29"),
        ],
    )
    def test_the_amount_is_read_as_the_store_writes_it(self, amount, currency, price):
        """BUG-624: "29,99" was read as 2999."""
        soup = self._make_soup(
            f'<meta property="og:price:amount" content="{amount}">'
            f'<meta property="og:price:currency" content="{currency}">'
        )
        assert self.svc._extract_from_meta(soup) == (Decimal(price), amount)


# ============================================================
# 7. _extract_from_json_ld
# ============================================================


class TestExtractFromJsonLd:
    def setup_method(self):
        self.svc = CompetitorScraperService()

    def _make_soup(self, json_ld):
        from bs4 import BeautifulSoup

        html = f'<html><head><script type="application/ld+json">{json_ld}</script></head></html>'
        return BeautifulSoup(html, "html.parser")

    def test_single_offer(self):
        soup = self._make_soup('{"@type": "Product", "offers": {"price": "29.99"}}')
        price, _raw = self.svc._extract_from_json_ld(soup)
        assert price == Decimal("29.99")

    def test_multiple_offers_takes_lowest(self):
        soup = self._make_soup(
            '{"@type": "Product", "offers": [{"price": "49.99"}, {"price": "29.99"}, {"price": "39.99"}]}'
        )
        price, _raw = self.svc._extract_from_json_ld(soup)
        assert price == Decimal("29.99")

    def test_no_product_type(self):
        soup = self._make_soup('{"@type": "Organization", "name": "Test"}')
        price, _raw = self.svc._extract_from_json_ld(soup)
        assert price is None

    def test_invalid_json(self):
        from bs4 import BeautifulSoup

        html = '<html><head><script type="application/ld+json">{invalid json}</script></head></html>'
        soup = BeautifulSoup(html, "html.parser")
        price, _raw = self.svc._extract_from_json_ld(soup)
        assert price is None

    def test_array_wrapper(self):
        soup = self._make_soup('[{"@type": "Product", "offers": {"price": "19.99"}}]')
        price, _raw = self.svc._extract_from_json_ld(soup)
        assert price == Decimal("19.99")

    BREADCRUMBS = {"@type": "BreadcrumbList", "itemListElement": []}
    SALE = {"@type": "UnitPriceSpecification", "price": "18.00", "priceCurrency": "USD"}
    LIST = {**SALE, "price": "20.00", "priceType": "https://schema.org/ListPrice"}

    @pytest.mark.parametrize(
        ("data", "price"),
        [
            # WooCommerce (class-wc-structured-data.php): a "@graph", its first node the breadcrumbs
            (
                {"@graph": [BREADCRUMBS, {"@type": "Product", "offers": [{"@type": "Offer", "price": "18.00"}]}]},
                "18.00",
            ),
            ({"@type": "Product", "offers": [{"@type": "Offer", "priceSpecification": [SALE, LIST]}]}, "18.00"),
            ({"@type": "Product", "offers": [{"@type": "Offer", "priceSpecification": [LIST, SALE]}]}, "18.00"),
            ({"@type": "Product", "offers": {"@type": "Offer", "priceSpecification": SALE}}, "18.00"),
            (
                {
                    "@type": "Product",
                    "offers": [{"@type": "AggregateOffer", "lowPrice": "15.00", "highPrice": "25.00"}],
                },
                "15.00",
            ),
            # Shopify: a product with variants
            (
                {
                    "@type": "ProductGroup",
                    "hasVariant": [
                        {"@type": "Product", "offers": {"@type": "Offer", "price": "39.00"}},
                        {"@type": "Product", "offers": {"@type": "Offer", "price": "29.00"}},
                    ],
                },
                "29.00",
            ),
            # Other spellings of the same
            ([BREADCRUMBS, {"@type": "https://schema.org/Product", "offers": {"price": 29.99}}], "29.99"),
            ({"@type": ["Product", "Book"], "offers": {"price": "29,99"}}, "29.99"),
            ({"@graph": [{"@graph": [{"@type": "Product", "offers": {"price": "12"}}]}]}, "12"),
        ],
    )
    def test_the_shapes_the_store_platforms_write(self, data, price):
        """BUG-626: only a Product at the top, or first in a list, with a `price` in its offers was read."""
        found, raw = self.svc._extract_from_json_ld(self._make_soup(json.dumps(data)))
        assert (found, self.svc._parse_price(raw, data=True)) == (Decimal(price), Decimal(price))

    @pytest.mark.parametrize(
        "data",
        [
            {"@graph": "text"},
            {"@graph": [None, 5, "text", []]},
            {"@type": "Product"},
            {"@type": "Product", "offers": None},
            {"@type": "Product", "offers": [None, "text", {}, {"price": None}, {"price": True}, {"price": 0}]},
            {"@type": "Product", "offers": {"priceSpecification": LIST}},
            {"@type": "Product", "offers": {"priceSpecification": ["text", None]}},
            {"@type": "ProductGroup", "hasVariant": ["text", None, {"offers": "text"}]},
            {"@type": [None, 5], "offers": {"price": "10"}},
            {"@type": "ProductModel", "offers": {"price": "10"}},
        ],
    )
    def test_data_without_a_price_asked_now_gives_none(self, data):
        assert self.svc._extract_from_json_ld(self._make_soup(json.dumps(data))) == (None, None)


class TestTheVariantALinkNames:
    """BUG-684: a link to the large bag ("?variant=3") got the price of the small one, the lowest on the page."""

    PAGE = "https://shop.example/products/bag"

    def _page(self, address="{page}?variant={number}", field="url"):
        """As Shopify writes it: each variant has its price, its stock and its address."""
        variants = [("1", "20.00", "InStock"), ("2", "35.00", "OutOfStock"), ("3", "90.00", "InStock")]
        offers = [
            {
                "@type": "Offer",
                "price": price,
                "availability": f"http://schema.org/{stock}",
                field: address.format(page=self.PAGE, number=number),
            }
            for number, price, stock in variants
        ]
        group = {"@type": "ProductGroup", "hasVariant": [{"@type": "Product", "offers": offer} for offer in offers]}
        return f'<script type="application/ld+json">{json.dumps(group)}</script><p>Buy now!</p>'

    @pytest.mark.parametrize(
        ("query", "price", "available"),
        [
            ("", "20.00", True),
            ("?variant=1", "20.00", True),
            ("?variant=2", "35.00", False),
            ("?variant=3", "90.00", True),
            ("?utm_source=mail&variant=3&_pos=1#details", "90.00", True),
            ("?variant=4", "20.00", True),  # not on the page any more
            ("?variant=", "20.00", True),
            ("?utm_source=mail", "20.00", True),
        ],
    )
    @pytest.mark.parametrize("field", ["url", "@id"])
    def test_its_price_and_its_stock_are_read(self, query, price, available, field):
        read = CompetitorScraperService()._read_page_now(self._page(field=field), {}, self.PAGE + query)
        assert (read.price, read.is_available) == (Decimal(price), available)

    @pytest.mark.parametrize("address", ["{page}", "", "http://[{number}?variant=3", "?variant=3&size={number}"])
    def test_offers_that_name_no_variant_or_another_choice(self, address):
        read = CompetitorScraperService()._read_page_now(self._page(address), {}, f"{self.PAGE}?variant=3")
        assert read.price == Decimal("20.00")

    @pytest.mark.asyncio
    async def test_the_address_after_a_redirect_counts(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = in_turn(redirect("/en-ca/products/bag?variant=3"), page(self._page()))

        result = await scrape("https://shop.example/products/bag", current_price=None)

        assert (result.success, result.price) == (True, Decimal("90.00"))


# ============================================================
# 8. _extract_price (orchestration)
# ============================================================


class TestExtractPrice:
    def setup_method(self):
        self.svc = CompetitorScraperService()

    @pytest.mark.asyncio
    async def test_css_selector_first(self):
        from bs4 import BeautifulSoup

        html = '<html><body><span class="my-price">$42.00</span></body></html>'
        soup = BeautifulSoup(html, "html.parser")
        config = {"price_selector": ".my-price"}
        price, _raw = await self.svc._extract_price(soup, config)
        assert price == Decimal("42.00")

    @pytest.mark.asyncio
    async def test_falls_through_to_json_ld(self):
        from bs4 import BeautifulSoup

        html = '<html><head><script type="application/ld+json">{"@type": "Product", "offers": {"price": "33.00"}}</script></head><body></body></html>'
        soup = BeautifulSoup(html, "html.parser")
        price, _raw = await self.svc._extract_price(soup, {})
        assert price == Decimal("33.00")

    @pytest.mark.asyncio
    async def test_falls_through_to_meta(self):
        from bs4 import BeautifulSoup

        html = '<html><head><meta property="og:price:amount" content="55.00"></head><body></body></html>'
        soup = BeautifulSoup(html, "html.parser")
        price, _raw = await self.svc._extract_price(soup, {})
        assert price == Decimal("55.00")

    @pytest.mark.asyncio
    async def test_common_selector_fallback(self):
        from bs4 import BeautifulSoup

        html = '<html><body><span class="price">$19.99</span></body></html>'
        soup = BeautifulSoup(html, "html.parser")
        price, _raw = await self.svc._extract_price(soup, {})
        assert price == Decimal("19.99")

    @pytest.mark.asyncio
    async def test_data_price_attribute(self):
        from bs4 import BeautifulSoup

        html = '<html><body><span data-price="24.99">some text</span></body></html>'
        soup = BeautifulSoup(html, "html.parser")
        price, _raw = await self.svc._extract_price(soup, {})
        assert price == Decimal("24.99")

    # WooCommerce's wc_format_sale_price(), as a page of it has it
    WOO_SALE = (
        '<p class="price"><del aria-hidden="true"><span class="amount"><bdi><span>$</span>20.00</bdi></span></del> '
        '<span class="screen-reader-text">Original price was: $20.00.</span>'
        '<ins aria-hidden="true"><span class="amount"><bdi><span>$</span>18.00</bdi></span></ins>'
        '<span class="screen-reader-text">Current price is: $18.00.</span></p>'
    )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("config", [{}, {"price_selector": "p.price"}], ids=["common", "configured"])
    @pytest.mark.parametrize(
        ("html", "price"),
        [
            (WOO_SALE, "18.00"),
            ('<p class="price"><s>$50.00</s> $40.00</p>', "40.00"),
            ('<p class="price"><span><strike>50,00 €</strike></span><b>40,00 €</b></p>', "40.00"),
            ('<p class="price">$40.00 <del>$50.00</del></p>', "40.00"),
            # Nothing but a crossed-out price, or an <ins> without one: the text as it is
            ('<p class="price"><s>$50.00</s></p>', "50.00"),
            ('<p class="price"><ins>New</ins> $40.00</p>', "40.00"),
            ('<p class="price"><!-- $99.00 -->$40.00</p>', "40.00"),
        ],
        ids=["woocommerce", "s", "strike", "after", "only-crossed-out", "ins-without-a-price", "comment"],
    )
    async def test_the_price_asked_now_not_the_one_crossed_out(self, html, price, config):
        """BUG-626: a product on sale got the price before the sale, which a page writes first."""
        found, _raw = await self.svc._extract_price(scraper.parse_page(html), config)
        assert found == Decimal(price)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("html", "price"),
        [
            ('<span data-price="2999">$29.99</span>', "29.99"),  # Shopify's {{ product.price }}: in cents
            ('<span data-price="129900">€1.299,00</span>', "1299.00"),
            ('<span data-price="2999">$2,999.00</span>', "2999"),
            ('<span data-price="29.99">$29.99</span>', "29.99"),
            ('<span data-price="29.99">From $35.00</span>', "29.99"),
            ('<span itemprop="price" content="29.99">29,99 €</span>', "29.99"),
            ('<span class="price" content="12.500">12.500 KWD</span>', "12.5"),
        ],
    )
    async def test_a_value_for_scripts(self, html, price):
        """BUG-626: a data-price in cents was read as dollars."""
        found, _raw = await self.svc._extract_price(scraper.parse_page(html), {})
        assert found == Decimal(price)

    @pytest.mark.asyncio
    async def test_no_price_found(self):
        from bs4 import BeautifulSoup

        html = "<html><body><p>No prices here</p></body></html>"
        soup = BeautifulSoup(html, "html.parser")
        price, _raw = await self.svc._extract_price(soup, {})
        assert price is None


def _json_ld(*offers, **more) -> str:
    product = {"@type": "Product", "offers": list(offers), **more}
    return f'<script type="application/ld+json">{json.dumps(product)}</script>'


def _og_currency(code) -> str:
    return f'<meta property="og:price:currency" content="{code}">'


class TestTheCurrencyOfAPrice:
    """BUG-625: every price was stored as US dollars, whatever the page said."""

    @pytest.mark.parametrize(
        ("html", "currency"),
        [
            # Beside the price
            ('<span class="price">29,99 €</span>', "EUR"),
            ('<span class="price">C$29.99</span>' + _og_currency("USD"), "CAD"),
            # A "$" does not say whose: what the page declares
            ('<span class="price">$29.99</span>', None),
            ('<span class="price">$29.99</span>' + _og_currency("AUD"), "AUD"),
            ('<span class="price">$29.99</span><meta itemprop="priceCurrency" content="CAD">', "CAD"),
            ('<span class="price">$29.99</span><span itemprop="priceCurrency">nzd</span>', "NZD"),
            # Structured data: of the offer at that price
            (_json_ld({"price": "29.99", "priceCurrency": "GBP"}), "GBP"),
            (_json_ld({"priceSpecification": [{"price": "29.99", "priceCurrency": "GBP"}]}), "GBP"),
            (_json_ld({"price": "29.99", "priceCurrency": "GBP"}, {"price": "35", "priceCurrency": "EUR"}), "GBP"),
            (_json_ld({"price": "29.99", "priceCurrency": "GBP"}, {"price": "29.99", "priceCurrency": "EUR"}), None),
            (_json_ld({"price": "29.99"}) + _og_currency("CAD"), "CAD"),
            (_json_ld({"price": "29.99", "priceCurrency": "pounds"}), None),
            # Open Graph's own price
            ('<meta property="og:price:amount" content="29,99">' + _og_currency("sek"), "SEK"),
            # An offer at another price, when nothing else is declared
            ('<b id="p">$25.00</b>' + _json_ld({"price": "29.99", "priceCurrency": "CAD"}), "CAD"),
        ],
    )
    def test_it_is_read(self, html, currency):
        config = {"price_selector": "#p"}
        assert CompetitorScraperService()._read_page_now(html, config).currency == currency

    async def test_the_competitors_configuration_says_it_when_the_page_does_not(self):
        svc = CompetitorScraperService()
        svc._fetch_page = AsyncMock(return_value=fetched('<span class="price">$45.00</span>'))
        result = await svc.scrape_price(make_competitor_product(), make_competitor({"currency": "cad"}))
        assert result.currency == "CAD"

    async def test_the_last_price_is_no_measure_for_one_in_another_currency(self):
        # 39.99 dollars, now 52,000 won: "1300x the last price", refused at every scrape.
        svc = CompetitorScraperService()
        svc._fetch_page = AsyncMock(return_value=fetched('<span class="price">₩52,000</span>'))
        result = await svc.scrape_price(make_competitor_product(), make_competitor())
        assert (result.success, result.price, result.currency) == (True, Decimal("52000"), "KRW")
        # Of one whose currency was not known it is still the measure.
        for last in ("KRW", ""):
            again = await svc.scrape_price(make_competitor_product(currency=last), make_competitor())
            assert again.error.startswith("Price anomaly")


# ============================================================
# 9. scrape_price (full orchestration)
# ============================================================


class TestScrapePrice:
    def setup_method(self):
        self.svc = CompetitorScraperService()

    @pytest.mark.asyncio
    async def test_successful_scrape(self):
        cp = make_competitor_product()
        comp = make_competitor()

        # Input changed (2026-12-09): _fetch_page answers with the page as fetched; it is decoded
        # with the parse, off the event loop.
        self.svc._fetch_page = AsyncMock(
            return_value=fetched('<html><body><span class="price">$45.00</span></body></html>')
        )
        result = await self.svc.scrape_price(cp, comp)
        assert result.success is True
        assert result.price == Decimal("45.00")

    @pytest.mark.asyncio
    async def test_fetch_failure(self, dns, net):
        # Input changed (2026-12-01): _fetch_page no longer returns None. It returned None
        # for a URL its check refused; the real fetch now refuses example.com, which does
        # not resolve here, and nothing is sent.
        cp = make_competitor_product()
        comp = make_competitor()

        result = await self.svc.scrape_price(cp, comp)
        assert result.success is False
        assert "Failed to fetch" in result.error
        assert dns.lookups == ["example.com"]
        assert net.requests == []

    @pytest.mark.asyncio
    async def test_no_price_extracted(self):
        cp = make_competitor_product()
        comp = make_competitor()
        self.svc._fetch_page = AsyncMock(return_value=fetched("<html><body><p>No price</p></body></html>"))

        result = await self.svc.scrape_price(cp, comp)
        assert result.success is False
        assert "Could not extract" in result.error

    @pytest.mark.asyncio
    async def test_anomaly_rejected(self):
        cp = make_competitor_product(current_price=Decimal("39.99"))
        comp = make_competitor()
        # Price that's 50x the last known — triggers anomaly
        self.svc._fetch_page = AsyncMock(
            return_value=fetched('<html><body><span class="price">$2000.00</span></body></html>')
        )

        result = await self.svc.scrape_price(cp, comp)
        assert result.success is False
        assert "anomaly" in result.error.lower()

    @pytest.mark.parametrize(
        ("known", "our_currency", "refused"),
        [
            (None, "USD", True),
            (None, None, True),  # a store that has not said its currency
            (Decimal("0"), "USD", True),  # no price either
            (None, "EUR", False),  # 0.99 dollars say nothing about 40.00 euros
            (Decimal("1.05"), "USD", False),  # typed in, or read before: the measure is that one
        ],
    )
    async def test_a_first_price_is_measured_against_ours(self, known, our_currency, refused):
        self.svc._fetch_page = AsyncMock(return_value=fetched('<span class="price">$0.99</span>'))
        result = await self.svc.scrape_price(
            make_competitor_product(current_price=known),
            make_competitor({"currency": "USD"}),
            our_product_price=Decimal("40.00"),
            our_currency=our_currency,
        )
        assert result.success is not refused
        if refused:
            assert result.error.startswith("Price anomaly: Price $0.99 is too far from your price of $40.00")

    @pytest.mark.asyncio
    async def test_timeout_returns_error(self, dns, net):
        # Input changed (2026-12-01): the real fetch runs; the site times out on the wire.
        cp = make_competitor_product()
        comp = make_competitor()
        dns.answers("example.com", [PUBLIC])

        def times_out(request):
            raise httpx.ReadTimeout("timeout", request=request)

        net.handler = times_out

        result = await self.svc.scrape_price(cp, comp)
        assert result.success is False
        assert "timeout" in result.error.lower()

    @pytest.mark.asyncio
    async def test_http_error_returns_error(self, dns, net):
        # Input changed (2026-12-01): the real fetch runs; the site answers 403.
        cp = make_competitor_product()
        comp = make_competitor()
        dns.answers("example.com", [PUBLIC])
        net.handler = lambda request: page("forbidden", status_code=403)

        result = await self.svc.scrape_price(cp, comp)
        assert result.success is False
        assert "403" in result.error


# ============================================================
# 10. create_price_history_record
# ============================================================


class TestCreatePriceHistoryRecord:
    def setup_method(self):
        self.svc = CompetitorScraperService()

    def test_failed_scrape_returns_none(self):
        cp = make_competitor_product()
        sr = ScrapeResult(success=False, error="timeout")
        assert self.svc.create_price_history_record(cp, sr) is None

    def test_no_price_returns_none(self):
        cp = make_competitor_product()
        sr = ScrapeResult(success=True, price=None)
        assert self.svc.create_price_history_record(cp, sr) is None

    def test_same_price_returns_none(self):
        cp = make_competitor_product(current_price=Decimal("39.99"))
        sr = ScrapeResult(success=True, price=Decimal("39.99"))
        assert self.svc.create_price_history_record(cp, sr) is None

    def test_within_tolerance_returns_none(self):
        cp = make_competitor_product(current_price=Decimal("39.99"))
        sr = ScrapeResult(success=True, price=Decimal("39.995"))
        assert self.svc.create_price_history_record(cp, sr) is None

    def test_increase_detected(self):
        cp = make_competitor_product(current_price=Decimal("39.99"))
        sr = ScrapeResult(success=True, price=Decimal("44.99"))
        record = self.svc.create_price_history_record(cp, sr)
        assert record is not None
        assert record.change_type == "increase"
        assert record.new_price == Decimal("44.99")

    def test_decrease_detected(self):
        cp = make_competitor_product(current_price=Decimal("39.99"))
        sr = ScrapeResult(success=True, price=Decimal("35.99"))
        record = self.svc.create_price_history_record(cp, sr)
        assert record is not None
        assert record.change_type == "decrease"

    def test_promotion_detected_over_10_percent_drop(self):
        cp = make_competitor_product(current_price=Decimal("100.00"))
        sr = ScrapeResult(success=True, price=Decimal("85.00"))
        record = self.svc.create_price_history_record(cp, sr)
        assert record is not None
        assert record.change_type == "promotion"
        assert record.detected_promotion is True

    def test_initial_price(self):
        cp = make_competitor_product(current_price=None)
        sr = ScrapeResult(success=True, price=Decimal("29.99"))
        record = self.svc.create_price_history_record(cp, sr)
        assert record is not None
        assert record.change_type == "initial"
        assert record.change_amount is None
        assert record.change_percent is None

    @pytest.mark.parametrize("linked_at", ["45.00", "30.00"])
    def test_the_first_price_a_page_shows_begins_its_history(self, linked_at):
        # Linked at a price from a search, a page that never changed its own read "promotion" (BUG-1040).
        cp = make_competitor_product(current_price=Decimal(linked_at))
        cp.last_price_update = None
        record = self.svc.create_price_history_record(cp, ScrapeResult(success=True, price=Decimal("30.00")))
        assert (record.old_price, record.new_price, record.change_type) == (None, Decimal("30.00"), "initial")

    @pytest.mark.parametrize(
        ("last", "entry"),
        [
            ({}, None),  # the page still has its 30.00
            ({"new_price": Decimal("45.00")}, (Decimal("45.00"), "promotion")),
            ({"new_price": Decimal("20.00"), "currency": ""}, (Decimal("20.00"), "increase")),
            ({"new_price": Decimal("20.00"), "currency": "EUR"}, (None, "initial")),
            ({"new_price": Decimal("20.00"), "scraped_url": "https://example.com/old"}, (None, "initial")),
        ],
        ids=["the same", "more", "less", "in another currency", "another page"],
    )
    def test_what_the_page_showed_last_counts_not_the_stored_price(self, last, entry):
        # 45.00 was typed in, or found by a search, after the page was read (BUG-836).
        cp = make_competitor_product(current_price=Decimal("45.00"))
        fields = {"new_price": Decimal("30.00"), "currency": "USD", "scraped_url": cp.competitor_product_url, **last}
        record = self.svc.create_price_history_record(
            cp, ScrapeResult(success=True, price=Decimal("30.00")), SimpleNamespace(**fields)
        )
        assert (record and (record.old_price, record.change_type)) == entry

    def test_restock_detected(self):
        cp = make_competitor_product(current_price=Decimal("39.99"), price_available=False)
        sr = ScrapeResult(success=True, price=Decimal("42.00"), is_available=True)
        record = self.svc.create_price_history_record(cp, sr)
        assert record is not None
        assert record.change_type == "restock"

    def test_back_in_stock_at_the_same_price(self):
        cp = make_competitor_product(price_available=False)
        record = self.svc.create_price_history_record(cp, ScrapeResult(success=True, price=Decimal("39.99")))
        assert (record.change_type, record.change_percent) == ("restock", 0)

    @pytest.mark.parametrize("price", ["55.00", "50.00"])
    def test_a_price_in_another_currency_starts_afresh(self, price):
        # BUG-625: 50 dollars and 55 euros read "+10%"; 50 euros were no change at all.
        cp = make_competitor_product(current_price=Decimal("50.00"))
        record = self.svc.create_price_history_record(
            cp, ScrapeResult(success=True, price=Decimal(price), currency="EUR")
        )
        assert (record.new_price, record.currency) == (Decimal(price), "EUR")
        assert (record.old_price, record.change_percent, record.change_type) == (None, None, "initial")

    def test_a_price_without_a_currency_is_in_the_last_ones(self):
        cp = make_competitor_product(current_price=Decimal("50.00"), currency="EUR")
        record = self.svc.create_price_history_record(cp, ScrapeResult(success=True, price=Decimal("55.00")))
        assert (record.currency, record.change_type) == ("EUR", "increase")

    def test_a_currency_that_is_read_for_the_first_time_starts_nothing_afresh(self):
        cp = make_competitor_product(current_price=Decimal("50.00"), currency="")
        record = self.svc.create_price_history_record(
            cp, ScrapeResult(success=True, price=Decimal("55.00"), currency="CAD")
        )
        assert (record.old_price, record.currency, record.change_type) == (Decimal("50.00"), "CAD", "increase")
        assert self.svc.create_price_history_record(cp, ScrapeResult(success=True, price=Decimal("50.00"))) is None

    def test_change_percent_calculated(self):
        cp = make_competitor_product(current_price=Decimal("100.00"))
        sr = ScrapeResult(success=True, price=Decimal("110.00"))
        record = self.svc.create_price_history_record(cp, sr)
        assert record.change_percent == Decimal("10.00")

    def test_record_has_correct_metadata(self):
        cp = make_competitor_product(current_price=Decimal("50.00"))
        sr = ScrapeResult(success=True, price=Decimal("55.00"), currency="EUR")
        record = self.svc.create_price_history_record(cp, sr)
        assert record.currency == "EUR"
        assert record.scrape_method == "http"
        assert record.competitor_product_id == cp.id


# ============================================================
# 11. Fetching through core.safe_fetch: legitimate URLs
# ============================================================


async def scrape(url, config=None, current_price=Decimal("39.99"), svc=None):
    svc = svc or CompetitorScraperService()
    return await svc.scrape_price(
        make_competitor_product(url=url, current_price=current_price), make_competitor(config)
    )


class TestLegitimateCompetitorUrls:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stored", "requested"),
        [
            ("https://shop.example/products/widget", "https://shop.example/products/widget"),
            ("http://shop.example/products/widget", "http://shop.example/products/widget"),
            ("https://www.shop.example/products/widget/", "https://www.shop.example/products/widget/"),
            ("https://SHOP.EXAMPLE/Products/Widget?variant=7", "https://shop.example/Products/Widget?variant=7"),
            ("shop.example/products/widget", "https://shop.example/products/widget"),
            ("  https://shop.example/products/widget\n", "https://shop.example/products/widget"),
            ("https://münchen-shop.de/produkt/1", "https://xn--mnchen-shop-thb.de/produkt/1"),
        ],
    )
    async def test_the_page_is_fetched_from_the_address_that_was_checked(self, dns, net, stored, requested):
        for name in ("shop.example", "www.shop.example", "xn--mnchen-shop-thb.de"):
            dns.answers(name, [PUBLIC])
        net.handler = lambda request: page()

        result = await scrape(stored)

        assert result.success is True
        assert result.price == Decimal("45.00")
        assert net.urls == [requested]
        assert net.addresses == [PUBLIC]
        assert net.requests[0].headers["user-agent"] == OUR_NAME
        assert net.requests[0].headers["accept-encoding"] == "identity"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("stored", "location", "final"),
        [
            # the store's primary domain
            (
                "https://shop.example/products/widget",
                "https://www.shop.example/products/widget",
                "https://www.shop.example/products/widget",
            ),
            # https
            ("http://shop.example/products/widget", "https://shop.example/products/widget", None),
            # a locale path, relative
            (
                "https://shop.example/products/widget",
                "/en-us/products/widget",
                "https://shop.example/en-us/products/widget",
            ),
        ],
    )
    async def test_a_store_that_redirects_to_its_primary_domain_or_to_https_is_read(
        self, dns, net, stored, location, final
    ):
        dns.answers("shop.example", [PUBLIC])
        dns.answers("www.shop.example", [OTHER_PUBLIC])
        net.handler = in_turn(redirect(location), page())

        result = await scrape(stored)

        assert result.success is True
        assert result.price == Decimal("45.00")
        assert net.urls == [stored, final or location]

    @pytest.mark.asyncio
    async def test_a_chain_of_as_many_redirects_as_allowed_is_followed(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        hops = [redirect(f"/hop/{i}") for i in range(scraper.MAX_REDIRECTS)]
        net.handler = in_turn(*hops, page())

        result = await scrape("https://shop.example/products/widget")

        assert result.success is True
        assert len(net.requests) == scraper.MAX_REDIRECTS + 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("charset", "codec"), [("windows-1251", "cp1251"), ("ISO-8859-1", "latin-1"), ("Shift_JIS", "shift_jis")]
    )
    async def test_a_page_is_read_in_the_character_set_it_names(self, dns, net, charset, codec):
        label = {"cp1251": "Цена:", "latin-1": "Précio:", "shift_jis": "価格:"}[codec]
        html = f'<html><body><span class="price">{label} $45.00</span></body></html>'
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: httpx.Response(
            200, headers={"Content-Type": f"text/html; charset={charset}"}, content=html.encode(codec)
        )

        result = await scrape("https://shop.example/p")

        assert result.price == Decimal("45.00")
        assert result.raw_price_text == f"{label} $45.00"

    @pytest.mark.asyncio
    async def test_a_configuration_that_is_not_a_dict_is_ignored(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page()
        competitor = make_competitor()
        competitor.scraping_config = ["not", "a", "dict"]

        result = await CompetitorScraperService().scrape_price(
            make_competitor_product(url="https://shop.example/p"), competitor
        )

        assert result.success is True


# ============================================================
# 12. Internal addresses, rebinding, unresolvable names
# ============================================================


class TestOnlyPublicAddressesAreContacted:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1/admin",
            "http://localhost:8080/",
            "http://10.0.0.5:8080/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
            "http://0.0.0.0/",
            "http://internal.shop.example/",
            "file:///etc/passwd",
            "ftp://shop.example/products",
        ],
    )
    async def test_an_internal_or_non_http_url_is_never_requested(self, dns, net, url):
        dns.answers("localhost", ["127.0.0.1"])
        dns.answers("internal.shop.example", ["192.168.1.10"])
        dns.answers("shop.example", [PUBLIC])

        result = await scrape(url)

        assert result.success is False
        assert result.error == scraper.URL_REFUSED
        assert net.requests == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "location",
        [
            "http://10.0.0.5/admin",
            "http://127.0.0.1:6379/",
            "http://[::1]/",
            "http://169.254.169.254/latest/meta-data/iam/",
            "https://internal.shop.example/",
            "//localhost/x",
        ],
    )
    async def test_a_redirect_to_an_internal_address_is_not_followed(self, dns, net, location):
        dns.answers("shop.example", [PUBLIC])
        dns.answers("internal.shop.example", ["192.168.1.10"])
        dns.answers("localhost", ["127.0.0.1"])
        net.handler = in_turn(redirect(location, 302))

        result = await scrape("https://shop.example/products/widget")

        assert result.success is False
        assert result.error == scraper.URL_REFUSED
        assert net.addresses == [PUBLIC]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("location", ["http:127.0.0.1/", "http:\\\\127.0.0.1\\"])
    @pytest.mark.parametrize("status_code", [301, 307])
    async def test_a_redirect_to_a_location_httpx_cannot_complete_is_refused_once(
        self, dns, net, location, status_code
    ):
        # A scheme and no host: httpx completes it with the requested host, which makes no URL
        # here. core.safe_fetch refuses such an answer, and a refused answer is not retried
        # (it was taken for a failed connection, and the store asked three times).
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: redirect(location, status_code)

        result = await scrape("https://shop.example/products/widget")

        assert result.error == scraper.RESPONSE_REFUSED
        assert net.addresses == [PUBLIC]
        assert dns.lookups == ["shop.example"]

    @pytest.mark.asyncio
    async def test_a_name_whose_second_answer_is_internal_is_contacted_only_at_the_address_checked(self, dns, net):
        dns.answers("shop.example", [PUBLIC], ["10.0.0.5"])  # a second lookup would answer internal
        net.handler = lambda request: page()

        result = await scrape("https://shop.example/products/widget")

        assert result.success is True
        assert dns.lookups == ["shop.example"]  # once: nothing resolves the name again
        assert net.addresses == [PUBLIC]

    @pytest.mark.asyncio
    async def test_a_retry_looks_the_name_up_again_and_refuses_an_internal_answer(self, dns, net):
        dns.answers("shop.example", [PUBLIC], ["10.0.0.5"])
        net.handler = lambda request: page("busy", status_code=503)

        result = await scrape("https://shop.example/products/widget")

        assert result.error == scraper.URL_REFUSED
        assert dns.lookups == ["shop.example", "shop.example"]
        assert net.addresses == [PUBLIC]

    @pytest.mark.asyncio
    async def test_competitor_names_are_looked_up_on_threads_of_their_own(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page()

        await scrape("https://shop.example/p")

        assert len(dns.threads) == 1
        assert dns.threads[0].startswith("competitor-page-dns")

    @pytest.mark.asyncio
    async def test_at_most_scrape_slots_fetches_run_at_once(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        waiting, release = [], asyncio.Event()

        async def held(request):
            waiting.append(request)
            await release.wait()
            return page()

        net.handler = held
        scrapes = [asyncio.create_task(scrape("https://shop.example/p")) for _ in range(scraper.SCRAPE_SLOTS + 2)]
        give_up = time.monotonic() + 5
        while len(waiting) < scraper.SCRAPE_SLOTS and time.monotonic() < give_up:
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)  # time for the others to arrive too, were there no limit

        assert len(waiting) == scraper.SCRAPE_SLOTS
        release.set()
        results = await asyncio.gather(*scrapes)
        assert all(result.success for result in results)
        assert len(net.requests) == scraper.SCRAPE_SLOTS + 2

    @pytest.mark.asyncio
    async def test_a_name_that_does_not_resolve_is_refused(self, dns, net):
        result = await scrape("https://nowhere.example/products/widget")

        assert result.success is False
        assert result.error == scraper.HOST_UNRESOLVED
        assert dns.lookups == ["nowhere.example"]  # not retried
        assert net.requests == []


# ============================================================
# 13. Configured headers
# ============================================================


class TestConfiguredHeaders:
    @pytest.mark.asyncio
    async def test_only_the_allowed_headers_are_sent_and_only_to_the_stored_urls_origin(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        dns.answers("www.shop.example", [OTHER_PUBLIC])
        config = {
            "headers": {
                "Cookie": "currency=EUR; consent=yes",
                "accept-language": "de-DE,de;q=0.9",
                "Accept": "text/html",
                "User-Agent": "attacker/1.0",
                "Host": "metadata.google.internal",
                "Authorization": "Bearer stolen",
                "X-Forwarded-For": "127.0.0.1",
                "Metadata-Flavor": "Google",
                "Accept-Encoding": "gzip",
                "Connection": "close",
                "X-Not-A-String": 5,
            }
        }
        net.handler = in_turn(
            redirect("/de/products/widget"),  # same origin: the headers go along
            redirect("https://www.shop.example/de/products/widget"),  # another origin: they do not
            page(),
        )

        result = await scrape("https://shop.example/products/widget", config)

        assert result.success is True
        first, same_origin, other_origin = (request.headers for request in net.requests)
        for headers in (first, same_origin):
            assert headers["host"] == "shop.example"
            assert headers["cookie"] == "currency=EUR; consent=yes"
            assert headers["accept-language"] == "de-DE,de;q=0.9"
            assert headers["accept"] == "text/html"
        assert other_origin["host"] == "www.shop.example"
        assert "cookie" not in other_origin
        assert "accept-language" not in other_origin
        for headers in (first, same_origin, other_origin):
            assert headers["user-agent"] == OUR_NAME
            assert headers["accept-encoding"] == "identity"
            assert "authorization" not in headers
            assert "x-forwarded-for" not in headers
            assert "metadata-flavor" not in headers
            assert "x-not-a-string" not in headers
            assert headers.get("connection") != "close"

    @pytest.mark.asyncio
    async def test_the_default_headers_are_sent_when_none_are_configured(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page()

        await scrape("https://shop.example/p")

        headers = net.requests[0].headers
        assert headers["accept"] == CompetitorScraperService.DEFAULT_HEADERS["Accept"]
        assert headers["accept-language"] == CompetitorScraperService.DEFAULT_HEADERS["Accept-Language"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("our_currency", "cookie"),
        [
            ("USD", "localization=US"),
            ("CAD", "localization=CA"),
            ("EUR", "localization=DE"),
            ("XOF", None),  # eight countries pay in it
            ("$", None),
            (None, None),
        ],
    )
    async def test_a_shopify_shop_is_asked_for_the_prices_of_a_country_with_our_currency(
        self, dns, net, our_currency, cookie
    ):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page()
        listing = make_competitor_product(url="https://shop.example/p", current_price=Decimal("39.99"))

        for config in (None, {"headers": {"Accept-Language": "de-DE", "Cookie": "localization=FR; consent=yes"}}):
            result = await CompetitorScraperService().scrape_price(
                listing, make_competitor(config), our_currency=our_currency
            )
            assert result.success is True

        assert [request.headers.get("cookie") for request in net.requests] == [cookie, "localization=FR; consent=yes"]

    @pytest.mark.asyncio
    async def test_a_header_value_with_a_line_break_is_not_sent(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page()

        result = await scrape("https://shop.example/p", {"headers": {"Cookie": "a=1\r\nX-Injected: yes"}})

        assert result.success is True
        assert "cookie" not in net.requests[0].headers
        assert "x-injected" not in net.requests[0].headers

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "value",
        ["consent=" + "y" * safe_fetch.MAX_HEADER_VALUE_LENGTH, "currency=€", "region=zürich"],
        ids=["longer-than-a-header-value", "not-ascii", "not-ascii-letter"],
    )
    async def test_a_header_value_the_fetch_would_refuse_is_not_sent_and_the_page_is_read(self, dns, net, value):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page()

        result = await scrape("https://shop.example/p", {"headers": {"Cookie": value, "Accept-Language": "de-DE"}})

        assert result.success is True
        assert result.price == Decimal("45.00")
        assert "cookie" not in net.requests[0].headers
        assert net.requests[0].headers["accept-language"] == "de-DE"

    def test_the_configurable_headers_are_these(self):
        assert scraper.CONFIGURABLE_HEADERS == frozenset({"accept", "accept-language", "cookie"})
        assert scraper.CONFIGURABLE_HEADERS <= safe_fetch.ALLOWED_REQUEST_HEADERS


# ============================================================
# 14. Bounds and the retry loop
# ============================================================


class TestBoundsAndRetries:
    @pytest.mark.asyncio
    async def test_a_body_over_the_cap_is_refused_and_not_retried(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page(PRODUCT_PAGE + " " * scraper.MAX_PAGE_BYTES)

        result = await scrape("https://shop.example/p")

        assert result.error == scraper.RESPONSE_REFUSED
        assert len(net.requests) == 1

    @pytest.mark.asyncio
    async def test_a_body_as_large_as_the_cap_is_read(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        body = PRODUCT_PAGE + " " * (scraper.MAX_PAGE_BYTES - len(PRODUCT_PAGE))
        net.handler = lambda request: page(body)

        result = await scrape("https://shop.example/p")

        assert len(body.encode()) == scraper.MAX_PAGE_BYTES
        assert result.success is True

    @pytest.mark.asyncio
    async def test_a_compressed_body_is_refused(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: gzipped_page()

        result = await scrape("https://shop.example/p")

        assert result.error == scraper.RESPONSE_REFUSED
        assert net.requests[0].headers["accept-encoding"] == "identity"

    @pytest.mark.asyncio
    async def test_one_redirect_more_than_allowed_is_refused(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        hops = [redirect(f"/hop/{i}") for i in range(scraper.MAX_REDIRECTS + 1)]
        net.handler = in_turn(*hops, page())

        result = await scrape("https://shop.example/products/widget")

        assert result.error == scraper.RESPONSE_REFUSED
        assert len(net.requests) == scraper.MAX_REDIRECTS + 1

    @pytest.mark.asyncio
    async def test_one_deadline_covers_every_attempt(self, dns, net):
        dns.answers("shop.example", [PUBLIC])

        async def never_answers(request):
            await asyncio.sleep(5)
            return page()

        net.handler = never_answers
        started = time.monotonic()

        result = await scrape("https://shop.example/p", svc=CompetitorScraperService(timeout=0.3))

        assert result.error == scraper.TIMED_OUT
        assert len(net.requests) == 1  # no time left for a second attempt
        assert time.monotonic() - started < 2.0

    @pytest.mark.asyncio
    async def test_a_retry_has_only_the_time_the_attempts_before_it_left(self, dns, net):
        timeout = 0.5
        dns.answers("shop.example", [PUBLIC])

        async def fails_late_then_never_answers(request):
            if len(net.requests) == 1:
                await asyncio.sleep(0.6 * timeout)
                raise httpx.ConnectError("Connection refused", request=request)
            await asyncio.sleep(5)
            return page()

        net.handler = fails_late_then_never_answers
        started = time.monotonic()

        with patch.object(safe_fetch, "fetch", wraps=safe_fetch.fetch) as fetches:
            result = await scrape("https://shop.example/p", svc=CompetitorScraperService(timeout=timeout))

        elapsed = time.monotonic() - started
        assert result.error == scraper.TIMED_OUT
        assert len(net.requests) == 2
        assert fetches.call_args_list[0].kwargs["deadline"] <= timeout
        assert fetches.call_args_list[1].kwargs["deadline"] <= 0.45 * timeout  # what the first attempt left
        # The second attempt is cut off at its deadline, not left to answer in 5 s. (Not a
        # tighter bound: wall-clock time on a busy machine is no measure of the deadlines,
        # which are asserted above.)
        assert elapsed < 4.0

    @pytest.mark.asyncio
    async def test_a_timeout_is_retried(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = in_turn(httpx.ReadTimeout("timed out"), page())

        result = await scrape("https://shop.example/p")

        assert result.success is True
        assert len(net.requests) == 2

    @pytest.mark.asyncio
    async def test_a_failed_connection_is_retried(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = in_turn(httpx.ConnectError("Connection refused"), page())

        result = await scrape("https://shop.example/p")

        assert result.success is True
        assert len(net.requests) == 2

    @pytest.mark.asyncio
    async def test_a_server_error_is_retried_until_the_attempts_run_out(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page("busy", status_code=503)

        result = await scrape("https://shop.example/p")

        assert result.error == "HTTP 503"
        assert len(net.requests) == 3

    @pytest.mark.asyncio
    async def test_a_server_error_then_the_page(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = in_turn(page("busy", status_code=502), page("busy", status_code=503), page())

        result = await scrape("https://shop.example/p")

        assert result.success is True
        assert len(net.requests) == 3

    @pytest.mark.asyncio
    async def test_a_client_error_is_not_retried(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page("gone", status_code=404)

        result = await scrape("https://shop.example/p")

        assert result.error == "HTTP 404"
        assert len(net.requests) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [300, 304])
    async def test_an_answer_that_is_neither_a_page_nor_a_redirect_is_reported_by_its_code(self, dns, net, status_code):
        # Only 301/302/303/307/308 are followed, and only a 2xx body is read.
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page("", status_code=status_code)

        result = await scrape("https://shop.example/p")

        assert result.error == f"HTTP {status_code}"
        assert len(net.requests) == 1

    @pytest.mark.asyncio
    async def test_max_retries_is_the_number_of_attempts(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page("busy", status_code=503)

        result = await scrape("https://shop.example/p", svc=CompetitorScraperService(max_retries=1))

        assert result.error == "HTTP 503"
        assert len(net.requests) == 1

    def test_the_limits_are_the_ones_chosen(self):
        assert scraper.MAX_PAGE_BYTES == 4 * 1024 * 1024
        assert scraper.MAX_PAGE_ELEMENTS == 20_000
        assert scraper.MAX_PAGE_EVENTS == 100_000
        assert scraper.MAX_PAGE_ATTRIBUTES == 40_000
        assert scraper.MAX_PAGE_NAME_CHARACTERS == 400 * 1024
        assert scraper.MAX_PAGE_NON_ASCII_NAME_CHARACTERS == 16 * 1024
        assert scraper.MAX_PAGE_LIST_WORDS == 100_000
        assert scraper.MAX_TAG_CHARACTERS == 512 * 1024
        assert scraper.MAX_PAGE_TAG_REFERENCES == 100_000
        assert scraper.MAX_PAGE_END_TAG_CHARACTERS == 400 * 1024
        assert scraper._TAG_WINDOWS == (2 * 1024, 32 * 1024, scraper.MAX_TAG_CHARACTERS)
        assert scraper.MAX_PRICE_TEXT_CHARACTERS == 64 * 1024
        assert scraper.MAX_JSON_LD_CHARS == 1024 * 1024
        assert scraper.MAX_REDIRECTS == 5
        assert scraper.PAGE_READER_THREADS == 2
        assert scraper.SCRAPE_SLOTS == 4
        assert scraper.LARGEST_PRICE == Decimal("99999999.99")


# ============================================================
# 15. What a failed scrape reports
# ============================================================


FIXED_ERRORS = {
    scraper.FETCH_FAILED,
    scraper.URL_REFUSED,
    scraper.HOST_UNRESOLVED,
    scraper.TIMED_OUT,
    scraper.RESPONSE_REFUSED,
    scraper.CONNECTION_FAILED,
    scraper.PAGE_TOO_LARGE,
    scraper.PAGE_UNREADABLE,
    scraper.SELECTOR_UNUSABLE,
    scraper.NO_PRICE,
    scraper.UNEXPECTED,
}


class TestFixedErrors:
    @pytest.mark.asyncio
    async def test_the_text_of_a_connection_error_is_not_reported(self, dns, net):
        dns.answers("shop.example", [PUBLIC])

        def not_http(request):
            raise httpx.RemoteProtocolError("illegal status line: b'SSH-2.0-OpenSSH_9.6 \\x1b[2J'", request=request)

        net.handler = not_http

        result = await scrape("https://shop.example/p")

        assert result.error == scraper.CONNECTION_FAILED
        assert "SSH" not in result.error

    @pytest.mark.asyncio
    async def test_an_unexpected_failure_reports_a_fixed_message(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page()

        with patch.object(CompetitorScraperService, "_extract_price_now", side_effect=RuntimeError("boom secret-123")):
            result = await scrape("https://shop.example/p")

        assert result.error == scraper.UNEXPECTED
        assert "secret" not in result.error

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("config", "expected"),
        [
            ({"price_selector": "div["}, scraper.SELECTOR_UNUSABLE),
            ({"price_selector": 123}, scraper.SELECTOR_UNUSABLE),
            ({"out_of_stock_selector": "::nonsense("}, scraper.SELECTOR_UNUSABLE),
            # Of the form matched in one pass, but not CSS soupsieve reads (SelectorSyntaxError)
            ({"price_selector": "a#"}, scraper.SELECTOR_UNUSABLE),
            ({"price_selector": "#1"}, scraper.SELECTOR_UNUSABLE),
            ({"out_of_stock_selector": "[x=a b]"}, scraper.SELECTOR_UNUSABLE),
        ],
    )
    async def test_a_configured_selector_that_cannot_be_applied_is_reported_as_such(self, dns, net, config, expected):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page()

        result = await scrape("https://shop.example/p", config)

        assert result.error == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("key", ["price_selector", "out_of_stock_selector"])
    @pytest.mark.parametrize(
        "selector",
        ["div[", 123, "a#", "#1", "a b c d e", "a.b.c [d][e][x]", "#a#b", '[x~="y"]', '[type="a"][rel="b"]'],
        ids=["not-css", "not-text", "a#", "#1", "compounds", "simple-selectors", "ids", "operator", "case"],
    )
    async def test_a_configured_selector_that_cannot_be_applied_is_refused_before_the_page_is_fetched(
        self, dns, net, key, selector
    ):
        # Whatever the page held, the scrape would fail: the name is not looked up, nothing is
        # requested and no page is parsed. ("case": two attribute selectors compared whatever
        # the case, refused with soupsieve 4 only; with 2.8.3 the page is fetched.)
        if selector == '[type="a"][rel="b"]' and soupsieve.__version_info__ < (4,):
            dns.answers("shop.example", [PUBLIC])
            net.handler = lambda request: page()
            result = await scrape("https://shop.example/p", {key: selector})
            assert len(net.requests) == 1
            return

        with patch.object(scraper, "parse_page", side_effect=AssertionError("parsed")):
            result = await scrape("https://shop.example/p", {key: selector})

        assert result.error == scraper.SELECTOR_UNUSABLE
        assert dns.lookups == []
        assert net.requests == []

    @pytest.mark.asyncio
    async def test_a_configured_selector_that_can_be_applied_does_not_stop_the_fetch(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page('<html><body><b class="x">$12.00</b></body></html>')

        result = await scrape("https://shop.example/p", {"price_selector": "body > b.x", "out_of_stock_selector": ".y"})

        assert (result.success, result.price, result.is_available) == (True, Decimal("12.00"), True)
        assert len(net.requests) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "config",
        [{"price_selector": "", "out_of_stock_selector": None}, {"price_selector": None, "out_of_stock_selector": ""}],
    )
    async def test_a_configured_selector_left_empty_is_no_selector(self, dns, net, config):
        # A form saves "" or null for a selector left blank: nothing is checked or applied,
        # and the price is found as on a page with no configuration.
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page('<html><body><span class="price">$45.00</span></body></html>')

        result = await scrape("https://shop.example/p", config, current_price=None)

        assert (result.success, result.price, result.is_available) == (True, Decimal("45.00"), True)

    @pytest.mark.asyncio
    async def test_the_page_is_decoded_off_the_event_loop(self, dns, net):
        # Decoding 4 MiB takes up to 0.14 s of CPU (GB18030); the event loop does none of it.
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: httpx.Response(
            200,
            headers={"Content-Type": "text/html; charset=gb18030"},
            content='<p class="price">¥ 45.00 价格</p>'.encode("gb18030"),
        )
        decoded_on, text = [], safe_fetch.FetchResult.text

        def recording(answer):
            decoded_on.append(threading.current_thread().name)
            return text(answer)

        with patch.object(safe_fetch.FetchResult, "text", recording):
            result = await scrape("https://shop.example/p")

        assert (result.success, result.price) == (True, Decimal("45.00"))
        assert len(decoded_on) == 1
        assert decoded_on[0].startswith("competitor-page-reader")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("url", "answer"),
        [
            ("http://127.0.0.1/", None),
            ("https://nowhere.example/", None),
            ("https://shop.example/p", lambda request: page("x" * 10, status_code=500)),
            ("https://shop.example/p", lambda request: gzipped_page()),
            ("https://shop.example/p", lambda request: page("<html><body>no price</body></html>")),
            ("https://shop.example/p", lambda request: page("<![if x]>" * 3)),
        ],
    )
    async def test_every_failure_is_one_of_the_fixed_messages(self, dns, net, url, answer):
        dns.answers("shop.example", [PUBLIC])
        net.handler = answer

        result = await scrape(url)

        assert result.success is False
        assert result.error in FIXED_ERRORS or re.fullmatch(r"HTTP \d{3}", result.error)


# ============================================================
# 16. Reading the page: linear, off the event loop, bounded
# ============================================================

# Pages html.parser and Beautiful Soup handle in ordinary ways; the linear parser must
# build exactly the same tree from each.
ORDINARY_PAGES = [
    PRODUCT_PAGE,
    '<!doctype html><html><head><meta charset="utf-8"><link rel="stylesheet" href="/a.css">'
    '<script type="application/ld+json">{"@type": "Product", "offers": {"price": "19.99"}}</script></head>'
    '<body><img src="/w.jpg" alt="Widget"><br><input type="hidden" name="id" value="7"><hr/>'
    '<span class="price">$19.99</span></img></br></body></html>',
    "<ul><li>One<li>Two<li>Three</ul><select><option>1<option>2</select><table><tr><td>a<td>b</table>",
    "<p>caf&eacute; &amp; cr&egrave;me &#8364;5 &#x20AC;6 &notanentity; a < b > c</p>",
    "<!-- a comment --><div><!-- another --><p>text</p></div><?php echo 1; ?><![CDATA[x]]>",
    "<script>if (a < b && c > d) { document.write('</p>'); }</script><style>p > a { color: red }</style>",
    '<div class="a b  c" data-price="12.50" id=x>v</div><a href="/p?x=1&y=2">link</a>',
    "",
]

# Pages that end inside a construct, and the tree the html.parser with CPython's fix for
# gh-135462 (CVE-2025-6069; Python 3.13.12, for one) builds from them: what the parse
# stopped at runs to the end of the page. The linear parser builds these trees whichever
# Python runs; an html.parser without the fix (3.13.0) builds others (the second column of
# the first three: "&lt;!-- trailing", "&lt;a href='x", "&lt;/p", text).
END_OF_PAGE = [
    (
        "<html><body><p>Unclosed comment at the end <!-- trailing",
        "<html><body><p>Unclosed comment at the end <!-- trailing--></p></body></html>",
    ),
    (
        "<html><body><p>Unclosed tag at the end <a href='x",
        "<html><body><p>Unclosed tag at the end </p></body></html>",
    ),
    (
        "<html><body><p>Unclosed end tag at the end </p",
        "<html><body><p>Unclosed end tag at the end </p></body></html>",
    ),
    ("<p>Text <!-- t --", "<p>Text <!-- t --></p>"),
    ("<p>Text <!-- t --!", "<p>Text <!-- t --></p>"),
    ("<p>Text <!-- t -", "<p>Text <!-- t --></p>"),
    ("<p>Text <!--", "<p>Text <!-- --></p>"),
    ("<p>Text </", "<p>Text &lt;/</p>"),
    ("<p>Text </ x", "<p>Text <!-- x--></p>"),
    ("<p>Text <!x", "<p>Text <!--x--></p>"),
    ("<p>Text <![CDATA[ x", "<p>Text <![CDATA[ x]]></p>"),
    ("<p>Text <!DOCTYPE html", "<p>Text <!DOCTYPE html>\n</p>"),
    ("<p>Text <?php echo", "<p>Text <?php echo></p>"),
    ("<p>Text <", "<p>Text &lt;</p>"),
    ("<p>Text &#123", "<p>Text {</p>"),
    ("<p>Text &#x41", "<p>Text A</p>"),
    ("<p>Text &copy", "<p>Text ©</p>"),
    ("<p>Text &", "<p>Text &amp;</p>"),
    ("<p>Text &#", "<p>Text &amp;#</p>"),
    ("<script>var a = 1 < 2", "<script>var a = 1 < 2</script>"),
    ("<script>x</script ", "<script>x</script>"),
    ("<style>p > a {}</STYLE/", "<style>p > a {}</style>"),
    ("<title>Shop &amp", "<title>Shop &amp;</title>"),
]


def _html_parser_has_the_end_of_input_fix() -> bool:
    """Whether the running html.parser reads an unterminated comment at the end as a comment (gh-135462)."""
    comments = []

    class Probe(HTMLParser):
        def handle_comment(self, data):
            comments.append(data)

    probe = Probe()
    probe.feed("<!--x")
    probe.close()
    return comments == ["x"]


def _html_parser_reads_a_reference_at_the_end() -> bool:
    """
    Whether the running html.parser reads "&#65" at the end of the input as a character reference
    (gh-140875). Python 3.13.12 does; 3.11.18 has the fix above but not this one, and keeps text.
    """
    references = []

    class Probe(HTMLParser):
        def handle_charref(self, name):
            references.append(name)

    probe = Probe(convert_charrefs=False)
    probe.feed("&#65")
    probe.close()
    return references == ["65"]


# Pages that end inside an end tag cut short within quotes: the ">" in them is inside the
# quotes, so the end tag is not whole. html.parser with CPython's fixes ends the element at
# such an end tag and drops it (these trees); html.parser without them (3.13.0) ends a
# <script> or <style> only at "</script>" or "</style>", and reads such an end tag as the
# element's text, at the end of a page as in mid-page.
END_TAGS_CUT_SHORT_INSIDE_QUOTES = [
    ('<script>x</script a="x>', "<script>x</script>"),
    ("<script>x</script a='x>", "<script>x</script>"),
    ('<script>a</script b=">', "<script>a</script>"),
    ('<p>a</p><script>x</script a="y" b="z>', "<p>a</p><script>x</script>"),
    ("<style>p{}</style a='b>c", "<style>p{}</style>"),
    ('<title>T</title a="x>', "<title>T</title>"),
    ('<textarea>T</textarea x="y>z', "<textarea>T</textarea>"),
]


def _html_parser_ends_raw_text_at_end_tags_with_attributes() -> bool:
    """Whether the running html.parser ends a <script> at '</script a="x">', as the one with CPython's 2025 fixes does, and not only at "</script>"."""
    soup = BeautifulSoup('<script>a</script a="x">b', "html.parser")
    return soup.script.string == "a"


def one_element_with_attributes(count: int, then: str = "id=a") -> str:
    """One element carrying `count` attributes with short distinct names (a0, a1...), then `then`, around a price."""
    return "<b " + " ".join(f"a{i}" for i in range(count)) + f" {then}>$45.00</b>"


def void_elements_then_end_tags(count: int) -> str:
    """Beautiful Soup 4.14 searched a list of every void element so far on every end tag: quadratic."""
    return "<br>" * count + "</i>" * count


def links(root) -> list:
    """Each node of a tree, in the order of its structure, with where its links go (as positions in that order)."""
    nodes, stack = [root], [iter(root.contents)]
    while stack:
        node = next(stack[-1], None)
        if node is None:
            stack.pop()
            continue
        nodes.append(node)
        if isinstance(node, Tag):
            stack.append(iter(node.contents))
    position = {id(node): index for index, node in enumerate(nodes)}
    names = ("parent", "next_element", "previous_element", "next_sibling", "previous_sibling")
    return [
        (
            "the page" if node is root else type(node).__name__,
            [
                None if getattr(node, name) is None else position.get(id(getattr(node, name)), "elsewhere")
                for name in names
            ],
        )
        for node in nodes
    ]


@contextlib.contextmanager
def garbage_collected():
    """What the garbage collector finds unreachable in the block (gc.DEBUG_SAVEALL), as a list."""
    debug = gc.get_debug()
    gc.collect()  # what came before
    kept = len(gc.garbage)
    garbage: list = []
    gc.set_debug(debug | gc.DEBUG_SAVEALL)
    try:
        yield garbage
        gc.collect()
        garbage.extend(gc.garbage[kept:])
    finally:
        gc.set_debug(debug)
        del gc.garbage[kept:]


@contextlib.contextmanager
def collector_paused():
    """No collection in the block (what a test times is not one), and the collector as it was after it."""
    collecting = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if collecting:
            gc.enable()


def left_of_reading(garbage: list, page_characters: int) -> list[str]:
    """
    What of reading a page the garbage holds: nodes of its tree, its parser or builder, frames
    or tracebacks of the code that read it, or a string as long as half the page.
    """
    readers = (scraper.__file__, os.path.dirname(bs4.__file__), html_parser_module.__file__, _markupbase.__file__)
    left = []
    for found in garbage:
        if isinstance(found, TracebackType):
            found = found.tb_frame
        if isinstance(found, FrameType):
            if found.f_code.co_filename.startswith(readers):
                left.append(f"frame of {found.f_code.co_name}")
        elif isinstance(found, (PageElement, HTMLParser, scraper._LinearTreeBuilder)) or (
            isinstance(found, str) and len(found) >= page_characters // 2
        ):
            left.append(type(found).__name__)
    return left


class _Interrupted(BaseException):
    """Not an Exception, as KeyboardInterrupt is not."""


@contextlib.contextmanager
def html_parser_giving_up_at(comment: str, error: type[BaseException] = AssertionError):
    """
    The parser raising `error` at <!--comment-->: AssertionError by default, as an html.parser
    without CPython's fix does at "<![x" (Beautiful Soup turns it into ParserRejectedMarkup).
    """
    handle_comment = scraper._LinearHTMLParser.handle_comment

    def giving_up(parser, data):
        if data == comment:
            raise error("expected name token")
        handle_comment(parser, data)

    with patch.object(scraper._LinearHTMLParser, "handle_comment", giving_up):
        yield


class TestReadingPages:
    def test_ordinary_pages_are_parsed_exactly_as_html_parser_parses_them(self):
        for html in ORDINARY_PAGES:
            assert scraper.parse_page(html).decode() == BeautifulSoup(html, "html.parser").decode(), html

    @pytest.mark.parametrize(("html", "tree"), END_OF_PAGE, ids=[html for html, _tree in END_OF_PAGE])
    def test_the_end_of_a_page_is_read_by_the_rules_of_the_fixed_html_parser(self, html, tree):
        assert scraper.parse_page(html).decode() == tree

    @pytest.mark.skipif(
        not _html_parser_has_the_end_of_input_fix(), reason="this Python's html.parser predates gh-135462"
    )
    def test_where_html_parser_has_the_fix_the_end_of_a_page_is_read_exactly_as_it_reads_it(self):
        pages = [html for html, _tree in END_OF_PAGE]
        if not _html_parser_reads_a_reference_at_the_end():
            pages = [html for html in pages if not re.search(r"&#?\w+$", html)]
        linear = {html: scraper.parse_page(html).decode() for html in pages}
        assert linear == {html: BeautifulSoup(html, "html.parser").decode() for html in pages}

    @pytest.mark.parametrize(
        ("html", "tree"),
        [
            ("<p>a &#q; b <i>x</i></p>", "<p>a &amp;#q; b <i>x</i></p>"),
            (
                '<p>Size &#x; 10</p><span class="price">$45.00</span>',
                '<p>Size &amp;#x; 10</p><span class="price">$45.00</span>',
            ),
        ],
    )
    def test_the_page_after_an_ampersand_hash_that_is_no_reference_is_parsed(self, html, tree):
        # html.parser without CPython's fix stops there as if the page ended, and parses on
        # in close(): so does the linear parser, and the fixed html.parser does not stop.
        assert scraper.parse_page(html).decode() == tree == BeautifulSoup(html, "html.parser").decode()

    @pytest.mark.parametrize("strays", [1, 2, 3])
    def test_a_page_with_ampersand_hashes_that_are_no_references_is_read_as_html_parser_reads_it(self, strays):
        # html.parser without the fix parses on after the first only; the fixed one does not stop.
        html = "<p>a " + "&#q; b " * strays + '<i>x</i></p><span class="price">$45.00</span>'
        assert scraper.parse_page(html).decode() == BeautifulSoup(html, "html.parser").decode()

    @pytest.mark.skipif(
        not _html_parser_ends_raw_text_at_end_tags_with_attributes(),
        reason="this Python's html.parser ends a <script> only at '</script>'",
    )
    @pytest.mark.parametrize(
        ("html", "tree"),
        END_TAGS_CUT_SHORT_INSIDE_QUOTES,
        ids=[html for html, _tree in END_TAGS_CUT_SHORT_INSIDE_QUOTES],
    )
    def test_an_end_tag_cut_short_inside_quotes_ends_the_element_as_html_parser_ends_it(self, html, tree):
        # html.parser stops at such an end tag, so what is left at the end starts with it:
        # it is dropped, not kept as the element's text.
        assert scraper.parse_page(html).decode() == tree == BeautifulSoup(html, "html.parser").decode()

    @pytest.mark.skipif(
        _html_parser_ends_raw_text_at_end_tags_with_attributes(),
        reason="this Python's html.parser ends a <script> at an end tag with attributes",
    )
    @pytest.mark.parametrize("html", [html for html, _tree in END_TAGS_CUT_SHORT_INSIDE_QUOTES])
    def test_without_the_fix_an_end_tag_cut_short_inside_quotes_is_read_as_html_parser_reads_it_mid_page(self, html):
        # This html.parser does not take '</script a="x">' for an end tag: at the end of the
        # page, the linear parser reads it as the page that goes on with the element's end tag.
        element = re.match(r"(?:<p>a</p>)?<(\w+)", html).group(1)
        assert scraper.parse_page(html).decode() == BeautifulSoup(html + f"</{element}>", "html.parser").decode()

    @pytest.mark.asyncio
    @pytest.mark.skipif(
        not _html_parser_ends_raw_text_at_end_tags_with_attributes(),
        reason="this Python's html.parser ends a <script> only at '</script>'",
    )
    @pytest.mark.parametrize("end", ['</script x="y>', "</script x='y>"])
    async def test_json_ld_whose_end_tag_is_cut_short_inside_quotes_gives_its_price(self, dns, net, end):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page(
            '<html><body><h1>Widget</h1></body></html><script type="application/ld+json">'
            '{"@type": "Product", "offers": {"price": "12.50"}}' + end
        )

        result = await scrape("https://shop.example/p", current_price=None)

        assert result.success is True
        assert result.price == Decimal("12.50")

    def test_what_follows_an_end_tag_html_parser_does_not_take_for_one_is_kept(self):
        # html.parser without the fix ends a <script> only at "</script>" (or "</script >"):
        # it reads "</script/>" and what follows as the script's text, the fixed one as the
        # script's end tag. Either way nothing after it is lost (get_text() leaves scripts out).
        soup = scraper.parse_page("<script>a</script/>b<p>c</p>")
        text = soup.get_text() + soup.script.string
        assert "b" in text
        assert "c" in text

    def test_a_character_reference_that_is_no_number_is_text_not_an_error(self):
        # The fixed html.parser hands "38b <b>x</b>" to Beautiful Soup as a number, which
        # raises ValueError: the stock parse of this page fails.
        assert scraper.parse_page("<p>Text &#38b <b>x</b>").decode() == "<p>Text &amp;#38b &lt;b&gt;x&lt;/b&gt;</p>"

    @pytest.mark.parametrize(
        "markup",
        ["<!---->", "<?x>", "<!DOCTYPE x>", "<![CDATA[x]]>", "<i>", "</i>", "</>", "</ x>", "&#38;", "&amp;"],
        ids=[
            "comments",
            "processing-instructions",
            "declarations",
            "cdata-sections",
            "start-tags",
            "end-tags",
            "nameless-end-tags",  # read and reported to no handler
            "bogus-comments",
            "character-references",
            "entity-references",
        ],
    )
    def test_every_kind_of_markup_counts_as_a_parser_event(self, markup):
        with patch.object(scraper, "MAX_PAGE_EVENTS", 50):
            scraper.parse_page(markup * 50)
            with pytest.raises(scraper._PageTooLargeError):
                scraper.parse_page(markup * 51)

    @pytest.mark.parametrize(
        ("html", "bound"),
        [
            # unterminated start tags: 16 KiB took 15 s with html.parser's close()
            ("<a " * (12 * 1024 // 3), 1.0),
            # unterminated comments: 64 KiB took 6 s
            ("<!--" * (64 * 1024 // 4), 1.0),
            # unterminated end tags and processing instructions
            ("</a" * (256 * 1024 // 3), 1.0),
            ("<?" * (192 * 1024 // 2), 1.0),
            # void elements, then end tags: 256 KiB took 17 s with Beautiful Soup's list
            (void_elements_then_end_tags(32 * 1024), 5.0),
            # "&#" that is no reference: html.parser without the fix stops at each one
            ("<p>" + "&#q; x " * (256 * 1024 // 7), 1.0),
            # strings added after the first child of an element 8,000 deep: Beautiful Soup
            # walked up to the top for each (4,000 deep and 16,000 comments took 2.5 s)
            ("<i>t" * 8_000 + "<!--c-->x" * 16_000, 3.0),
        ],
        ids=[
            "start-tags",
            "comments",
            "end-tags",
            "processing-instructions",
            "void-elements",
            "ampersand-hashes",
            "strings-deep-down",
        ],
    )
    def test_a_hostile_page_is_parsed_in_time_linear_in_its_size(self, html, bound):
        # The time of the parse is what is tested here, on pages of a fixed size: the
        # element and event limits do not apply (32,768 <br> are more than a page may hold).
        with patch.object(scraper, "MAX_PAGE_ELEMENTS", 10**6), patch.object(scraper, "MAX_PAGE_EVENTS", 10**6):
            started = time.thread_time()
            scraper.parse_page(html)
            assert time.thread_time() - started < bound

    def test_the_record_of_closed_void_elements_answers_as_a_list_would(self):
        closed = scraper._ClosedEmptyElements()
        assert "br" not in closed
        closed.append("br")
        closed.append("br")
        closed.append("img")
        assert "br" in closed and "img" in closed and "hr" not in closed
        closed.remove("br")
        assert "br" in closed
        closed.remove("br")
        assert "br" not in closed
        with pytest.raises(ValueError):
            closed.remove("br")

    @pytest.mark.asyncio
    async def test_the_page_is_parsed_on_a_thread_of_its_own_not_on_the_event_loop(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page()
        threads = []
        parse = scraper.parse_page

        def recording(html):
            threads.append(threading.current_thread().name)
            return parse(html)

        with patch.object(scraper, "parse_page", side_effect=recording):
            result = await scrape("https://shop.example/p")

        assert result.success is True
        assert len(threads) == 1
        assert threads[0].startswith("competitor-page-reader")
        assert threads[0] != threading.current_thread().name

    @pytest.mark.asyncio
    async def test_waiting_for_a_page_to_be_read_has_a_bound_of_its_own(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page()
        release = threading.Event()

        def stuck(html, config, address):
            release.wait(5)
            return None, None, True

        try:
            with (
                patch.object(scraper, "PAGE_READ_SECONDS", 0.2),
                patch.object(CompetitorScraperService, "_read_page_now", side_effect=stuck),
            ):
                started = time.monotonic()
                result = await scrape("https://shop.example/p")
                elapsed = time.monotonic() - started
        finally:
            release.set()

        assert result.error == scraper.TIMED_OUT
        assert elapsed < 2.0

    @pytest.mark.asyncio
    async def test_at_most_page_reader_threads_pages_are_read_at_once(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page()
        reading, release = [], threading.Event()
        read = CompetitorScraperService._read_page_now

        def held(self, html, config, address):
            reading.append(threading.current_thread().name)
            release.wait(5)
            return read(self, html, config, address)

        try:
            with patch.object(CompetitorScraperService, "_read_page_now", held):
                scrapes = [
                    asyncio.create_task(scrape("https://shop.example/p"))
                    for _ in range(scraper.PAGE_READER_THREADS + 2)
                ]
                give_up = time.monotonic() + 5
                while len(reading) < scraper.PAGE_READER_THREADS and time.monotonic() < give_up:
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.2)  # time for the others to start too, were there more threads
                at_once = len(reading)
                release.set()
                results = await asyncio.gather(*scrapes)
        finally:
            release.set()

        assert at_once == scraper.PAGE_READER_THREADS
        assert all(result.success for result in results)

    @pytest.mark.asyncio
    async def test_markup_html_parser_gives_up_on_is_reported_as_unreadable(self, dns, net):
        # An html.parser without CPython's 2025 fixes raises on some markup ("<![x]>"); the
        # fixed one reads it as a comment. Either way the page is read or reported so.
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page()

        with patch.object(scraper, "parse_page", side_effect=ParserRejectedMarkup("expected name token")):
            result = await scrape("https://shop.example/p")

        assert result.error == scraper.PAGE_UNREADABLE

    def test_a_page_with_more_elements_than_a_product_page_is_refused(self):
        with patch.object(scraper, "MAX_PAGE_ELEMENTS", 100):
            assert len(scraper.parse_page("<i></i>" * 100).find_all("i")) == 100
            with pytest.raises(scraper._PageTooLargeError):
                scraper.parse_page("<i></i>" * 101)

    def test_a_page_with_more_parser_events_than_a_product_page_is_refused(self):
        with patch.object(scraper, "MAX_PAGE_EVENTS", 60):
            scraper.parse_page("x<i></i>" * 20)  # 60 events: text, start tag, end tag
            with pytest.raises(scraper._PageTooLargeError):
                scraper.parse_page("x<i></i>" * 21)
            with pytest.raises(scraper._PageTooLargeError):
                scraper.parse_page("&amp;" * 61)  # entity references are events too

    def test_a_page_with_more_attributes_than_a_product_page_is_refused(self):
        with patch.object(scraper, "MAX_PAGE_ATTRIBUTES", 100):
            scraper.parse_page("<i a b c d></i>" * 25)  # 100 attributes
            with pytest.raises(scraper._PageTooLargeError):
                scraper.parse_page("<i a b c d></i>" * 25 + "<br e>")
            with pytest.raises(scraper._PageTooLargeError):  # on one element too
                scraper.parse_page(one_element_with_attributes(100))
            with pytest.raises(scraper._PageTooLargeError):  # each as html.parser reports it, repeated or not
                scraper.parse_page("<i " + "a " * 101 + "></i>")

    def test_a_page_with_more_characters_of_names_than_a_product_page_is_refused(self):
        with patch.object(scraper, "MAX_PAGE_NAME_CHARACTERS", 100):
            scraper.parse_page("<i></i>" * 100)  # tag names: 100 characters (end tags do not count)
            scraper.parse_page("<i abcd='" + "v" * 500 + "'></i>" * 20)  # and attribute names; values do not count
            with pytest.raises(scraper._PageTooLargeError):
                scraper.parse_page("<i></i>" * 101)
            with pytest.raises(scraper._PageTooLargeError):
                scraper.parse_page("<i abcd></i>" * 20 + "<i z></i>")
            scraper.parse_page("<b " + "x" * 99 + ">")
            with pytest.raises(scraper._PageTooLargeError):
                scraper.parse_page("<b " + "x" * 100 + ">")

    def test_a_page_with_more_class_words_than_a_product_page_is_refused(self):
        with patch.object(scraper, "MAX_PAGE_LIST_WORDS", 100):
            scraper.parse_page("<i class='a b c d'></i>" * 25)  # 100 words
            with pytest.raises(scraper._PageTooLargeError):
                scraper.parse_page("<i class='a b c d'></i>" * 25 + "<br class=e>")
            scraper.parse_page("<b class='" + "w " * 100 + "'>")  # on one element
            with pytest.raises(scraper._PageTooLargeError):
                scraper.parse_page("<b class='" + "w " * 101 + "'>")
            with pytest.raises(scraper._PageTooLargeError):  # each as html.parser reports it, repeated or not
                scraper.parse_page("<b class='" + "w " * 60 + "' class='" + "w " * 41 + "'>")

    @pytest.mark.parametrize(
        ("markup", "words"),
        [
            ("<a rel='nofollow noopener' rev='x'><link rel='a b'>", 5),  # rel and rev are lists on <a> and <link>...
            ("<div rel='nofollow noopener' rev='x'>", 0),  # ...not on <div>
            ("<td headers='h1 h2'><th headers='h3'><form accept-charset='utf-8 latin1'>", 5),
            ("<p accesskey='a b' dropzone='copy move link'>", 5),  # lists on every element, as class is
            (
                "<area rel='c'><output for='d e'><object archive='f'><icon sizes='g h'><iframe sandbox='a b'></iframe>",
                8,
            ),
            ("<i class=''><i class='   '><i class>", 0),
            ("<i class='a\u00a0b\u2003c\u3000d\te\nf\x0bg\x1ch'>", 8),  # white space as Beautiful Soup splits at it
            ("<i id='a b c' title='d e' data-x='f g'>", 0),
        ],
    )
    def test_the_words_counted_are_the_ones_beautiful_soup_makes(self, markup, words):
        soup = BeautifulSoup(markup, "html.parser")
        made = sum(
            len(value) for element in soup.find_all(True) for value in element.attrs.values() if isinstance(value, list)
        )
        assert made == words
        with patch.object(scraper, "MAX_PAGE_LIST_WORDS", words):
            scraper.parse_page(markup)
        if words:
            with patch.object(scraper, "MAX_PAGE_LIST_WORDS", words - 1), pytest.raises(scraper._PageTooLargeError):
                scraper.parse_page(markup)

    def test_the_tree_is_linked_as_beautiful_soup_links_it(self):
        # _LinearSoup leaves out a walk that finds nothing to link to: every node keeps the
        # parent, next and previous element and next and previous sibling it would have had.
        pages = [
            *ORDINARY_PAGES,
            "<i>t" * 50 + "<!--c-->x<b>y</b>z" * 20 + "</i>" * 10 + "w<!--c-->v" * 5,
            "<p>a<p>b <b>c</b> d" * 30 + "tail",
            "<ul>" + "<li><a>x</a> y" * 30 + "</ul> after <br> text<!-- c --><?pi?>",
            "<table><tr><td>a<td>b <b>c</b> d<tr><td>e</table> after <p>p<p>q <br> r",
            "<div>" * 40 + "a<!--c-->b<br>c" * 20 + "</div>" * 15 + "z<!--y-->w" * 5,
        ]
        for html in pages:
            assert links(scraper.parse_page(html)) == links(BeautifulSoup(html, "html.parser")), html

    def test_a_string_added_elsewhere_than_to_the_element_being_parsed_is_linked_by_beautiful_soup(self):
        # The walk is left out only where it finds nothing: for a string added to the element
        # being parsed. Added to an element that is closed (as tree builders that move what
        # they built add them), a string is linked by Beautiful Soup's walk, to what follows.
        html = "<div><p><b>x</b></p><i>y</i></div>"
        ours, theirs = scraper.parse_page(html), BeautifulSoup(html, "html.parser")
        for soup in (ours, theirs):
            soup.object_was_parsed(NavigableString("z"), parent=soup.p, most_recent_element=soup.b.string)
        assert links(ours) == links(theirs)
        assert ours.p.contents[-1].next_element is ours.i

    @pytest.mark.asyncio
    async def test_a_page_over_a_limit_is_reported_as_too_large(self, dns, net):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page("<i></i>" * 101 + PRODUCT_PAGE)

        with patch.object(scraper, "MAX_PAGE_ELEMENTS", 100):
            result = await scrape("https://shop.example/p")

        assert result.error == scraper.PAGE_TOO_LARGE

    @pytest.mark.asyncio
    async def test_a_heavy_retail_page_is_read(self, dns, net):
        # Over 500 KB: 2,500 listing tiles (7 elements each, 17,500 in all), a navigation,
        # inline state: more elements than the heaviest retail pages have (4,000 tiles
        # before MAX_PAGE_ELEMENTS went from 50,000 to 20,000).
        tile = (
            "<li class='tile'><a href='/p/{i}'><img src='/i/{i}.jpg' alt='Item {i}'>"
            "<span class='name'>Item {i}</span></a><div class='rating'><i></i><i></i></div></li>\n"
        )
        tiles = "".join(tile.format(i=i) for i in range(2_500))
        items = ",".join(f'{{"id":{i},"price":"19.99"}}' for i in range(8_000))
        state = "<script>window.__STATE__=[" + items + "]</script>"
        html = (
            "<!doctype html><html><head><title>Widget</title></head><body><nav>"
            + "<a href='/c'>Category</a>" * 300
            + "</nav><main><h1>Widget</h1><span class='price'>$45.00</span><ul>"
            + tiles
            + "</ul>"
            + state
            + "</main></body></html>"
        )
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page(html)

        result = await scrape("https://shop.example/p")

        assert len(html) > 500_000
        assert result.success is True
        assert result.price == Decimal("45.00")

    def test_a_page_read_or_refused_leaves_nothing_of_it_to_the_garbage_collector(self):
        # A tree is a web of references: dropped as it is, it waits for the collector's next
        # collection of all objects, which frees it in one call that holds the GIL, on
        # whichever thread it runs (0.1 s at the page limits). It is taken apart on the
        # reader's thread instead: read, refused after it was parsed, or refused while it
        # was (as far as it was built). And a page the parser gives up on (an html.parser
        # without CPython's fix raises AssertionError at "<![x", and Beautiful Soup keeps the
        # refusal in a frame its traceback leads back to: a cycle) leaves no frame that
        # holds the page, the parser or the tree.
        html = "<div>" + '<p class="x">text<!-- c --><b class="price">$1.00</b></p>' * 2_000 + "</div>"
        service = CompetitorScraperService()
        with garbage_collected() as garbage:
            assert service._read_page_now(html, {})[0] == Decimal("1.00")
            assert service._read_page_now(html, {"price_selector": "div > p b", "out_of_stock_selector": ".x"}) == (
                Decimal("1.00"),
                "$1.00",
                False,
                None,
            )
            with pytest.raises(scraper.ScrapeError, match="selector"):
                service._read_page_now(html, {"price_selector": "p:first-child"})
            with pytest.raises(scraper.ScrapeError, match="more markup"):
                service._read_page_now(html + "<i></i>" * scraper.MAX_PAGE_ELEMENTS, {})
            with pytest.raises(scraper.ScrapeError, match="not readable"):
                service._read_page_now(html + "<p>&#" + "1" * 5_000 + ";</p>", {})
            with html_parser_giving_up_at("x"), pytest.raises(scraper.ScrapeError, match="not readable"):
                service._read_page_now(html + "<!--x-->" + html, {})
            with html_parser_giving_up_at("x", _Interrupted), pytest.raises(_Interrupted):  # whatever stops it
                service._read_page_now(html + "<!--x-->" + html, {})
        assert left_of_reading(garbage, len(html)) == []
        with garbage_collected() as garbage:  # dropped as it is, a tree is the collector's
            scraper.parse_page(html)
        assert len([found for found in garbage if isinstance(found, PageElement)]) > 10_000
        with garbage_collected() as garbage, html_parser_giving_up_at("x"):  # and so is a refusal's cycle
            with pytest.raises(ParserRejectedMarkup):
                BeautifulSoup(html + "<!--x-->" + html, builder=scraper._LinearTreeBuilder())
        assert "frame of __init__" in left_of_reading(garbage, len(html))

    @pytest.mark.asyncio
    async def test_pages_the_parser_gives_up_on_leave_nothing_of_them_to_the_garbage_collector(self, dns, net):
        # As above, read on the reader threads, two at a time: the frames of the refusal would
        # hold each page, decoded, until a collection of all objects.
        html = "<div>" + '<p class="x">text<!-- c --><b class="price">$1.00</b></p>' * 2_000 + "<!--x--></div>"
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page(html)

        with garbage_collected() as garbage, html_parser_giving_up_at("x"):
            results = await asyncio.gather(scrape("https://shop.example/p"), scrape("https://shop.example/p"))

        assert [result.error for result in results] == [scraper.PAGE_UNREADABLE] * 2
        assert left_of_reading(garbage, len(html)) == []

    def test_a_tree_taken_apart_is_freed_as_it_is_unlinked(self):
        soup = scraper.parse_page("<div><p>a<b>$1.00</b><!-- c --></p>t</div>")
        nodes = [weakref.ref(node) for node in soup.descendants] + [weakref.ref(soup)]
        with collector_paused():
            scraper.take_apart(soup)
            del soup
            assert [node() for node in nodes] == [None] * len(nodes)  # without a collection

    @pytest.mark.parametrize(
        "html",
        [
            "<i>" + "<!---->" * (scraper.MAX_PAGE_EVENTS - 10),  # the most nodes a page may hold, side by side
            "<i></i>" * scraper.MAX_PAGE_ELEMENTS,
            "<i>" * scraper.MAX_PAGE_ELEMENTS + "t<!---->" * 30_000,  # and as deep as it may be
        ],
        ids=["strings", "elements", "deep"],
    )
    def test_a_tree_at_the_page_limits_is_taken_apart_in_time_linear_in_it(self, html):
        soup = scraper.parse_page(html)
        with collector_paused():
            started = time.thread_time()
            scraper.take_apart(soup)
            assert time.thread_time() - started < 0.5  # about 0.04 s on an idle machine


# ============================================================
# 17. Price text and JSON-LD from a hostile page
# ============================================================


class TestPriceText:
    def setup_method(self):
        self.svc = CompetitorScraperService()

    @pytest.mark.parametrize(
        "text",
        ["1" * 600, "1," * 300, "9" * 300 + "." + "9" * 300, "$" + "1" * 100_000, "USD " + "1" * 100_000],
        ids=["digits", "digits-and-commas", "decimal", "dollar", "usd-prefix"],
    )
    def test_a_long_number_is_read_in_linear_time(self, text):
        started = time.thread_time()
        assert self.svc._parse_price(text) is None  # longer than a price
        assert time.thread_time() - started < 0.5

    def test_a_number_longer_than_a_price_is_not_a_price(self):
        assert self.svc._parse_price("$" + "9" * 33) is None
        assert self.svc._parse_price("$" + "9" * 32) == Decimal("9" * 32)

    def test_a_price_the_price_columns_cannot_hold_is_an_anomaly(self):
        assert self.svc._validate_price(price=Decimal("100000000.00"), last_price=None)["valid"] is False
        assert self.svc._validate_price(price=Decimal("99999999.99"), last_price=None)["valid"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "json_ld",
        [
            "",
            '["not an object"]',
            '{"@type": "Product", "offers": ["not an object"]}',
            '{"@type": "Product", "offers": "not an object"}',
            "[" * 50_000 + "]" * 50_000,
            '{"@type": "Product", "offers": {"price": ' + "1" * 5_000 + "}}",
            "{not json",
        ],
        ids=["empty", "list-of-text", "offer-text", "offers-text", "deep", "huge-number", "not-json"],
    )
    async def test_unusable_json_ld_is_skipped_for_the_pages_other_data(self, json_ld):
        soup = scraper.parse_page(
            f'<script type="application/ld+json">{json_ld}</script><meta property="og:price:amount" content="12.50">'
        )

        price, _raw = await self.svc._extract_price(soup, {})

        assert price == Decimal("12.50")

    @pytest.mark.asyncio
    async def test_a_json_ld_script_longer_than_its_bound_is_skipped(self):
        json_ld = '{"@type": "Product", "offers": {"price": "10.00"}, "pad": "' + " " * 200 + '"}'
        soup = scraper.parse_page(
            f'<script type="application/ld+json">{json_ld}</script><meta property="og:price:amount" content="12.50">'
        )

        with patch.object(scraper, "MAX_JSON_LD_CHARS", 200):
            price, _raw = await self.svc._extract_price(soup, {})
        assert price == Decimal("12.50")

        with patch.object(scraper, "MAX_JSON_LD_CHARS", len(json_ld)):
            price, _raw = await self.svc._extract_price(soup, {})
        assert price == Decimal("10.00")

    def test_json_ld_scripts_are_read_up_to_their_bound_in_all(self):
        # json.loads holds the GIL for the whole parse: 1 MiB in all, not 1 MiB for each script.
        filler = '{"pad": "' + " " * 150 + '"}'
        product = '{"@type": "Product", "offers": {"price": "10.00"}}'
        soup = scraper.parse_page(
            "".join(f'<script type="application/ld+json">{text}</script>' for text in (filler, product))
        )
        with patch.object(scraper, "MAX_JSON_LD_CHARS", len(filler) + len(product)):
            assert self.svc._extract_from_json_ld(soup) == (Decimal("10.00"), "10.00")
        with patch.object(scraper, "MAX_JSON_LD_CHARS", len(filler) + len(product) - 1):
            assert self.svc._extract_from_json_ld(soup) == (None, None)
        with patch.object(scraper, "MAX_JSON_LD_CHARS", len(product)):  # one that does not fit is skipped, not the rest
            assert self.svc._extract_from_json_ld(soup) == (Decimal("10.00"), "10.00")

    def test_json_ld_scripts_as_long_in_all_as_their_budget_are_read_and_a_script_too_long_is_only_skipped(self):
        # With the budget as chosen: a script exactly as long as the budget left is read, and
        # the scripts after one too long for what is left are still read.
        def page(*texts: str) -> str:
            return "".join(f'<script type="application/ld+json">{text}</script>' for text in texts)

        budget = scraper.MAX_JSON_LD_CHARS
        product = json.dumps({"@type": "Product", "offers": {"price": "10.00"}})
        empty = len(json.dumps({"@type": "WebPage", "pad": ""}))
        first = json.dumps({"@type": "WebPage", "pad": "p" * (budget - 200 - empty)})
        for extra, found in ((0, (Decimal("10.00"), "10.00")), (1, (None, None))):
            second = json.dumps({"@type": "WebPage", "pad": "q" * (budget - len(first) - len(product) + extra - empty)})
            assert len(first) + len(second) + len(product) == budget + extra
            assert self.svc._extract_from_json_ld(scraper.parse_page(page(first, second, product))) == found
        too_long = json.dumps({"@type": "WebPage", "pad": "p" * budget})
        assert self.svc._extract_from_json_ld(scraper.parse_page(page(too_long, product))) == (
            Decimal("10.00"),
            "10.00",
        )

    def test_a_price_is_looked_for_in_the_first_characters_of_a_text_only(self):
        # Each price pattern is one call that holds the GIL: 0.1 s for 4 MiB of text.
        limit = scraper.MAX_PRICE_TEXT_CHARACTERS
        assert self.svc._parse_price("x" * (limit - 5) + "$1.25") == Decimal("1.25")
        assert self.svc._parse_price("x" * (limit - 4) + "$1.25") is None  # not "$1.2": a number is not cut
        assert self.svc._parse_price("x" * (limit - 2) + "123") is None  # not 12
        assert self.svc._parse_price("x" * limit + "$1.25") is None
        assert self.svc._parse_price("$1.25" + "x" * PAGE_BYTES) == Decimal("1.25")
        assert self.svc._parse_price(" " * PAGE_BYTES + "$1.25 " + " " * PAGE_BYTES) == Decimal("1.25")
        started = time.thread_time()
        for text in ("$" * PAGE_BYTES, "1 U" * (PAGE_BYTES // 3), "US" * (PAGE_BYTES // 2)):
            assert self.svc._parse_price(text) is None or text.startswith("1")
        assert time.thread_time() - started < 1.0  # 0.01 s; 1.2 s when the whole text was searched

    def test_the_price_text_ends_where_a_number_ends(self):
        limit = scraper.MAX_PRICE_TEXT_CHARACTERS
        # A number that ends at the cut is whole: it is kept.
        assert scraper._price_text("x" * (limit - 4) + "1.25 more") == "x" * (limit - 4) + "1.25"
        assert self.svc._parse_price("x" * (limit - 4) + "1.25" + " more text") == Decimal("1.25")
        # One that goes on after it is left out, "," and "." included (the patterns read them).
        assert self.svc._parse_price("x" * (limit - 3) + "1,234") is None  # not "1,"
        assert self.svc._parse_price("x" * (limit - 3) + "1.25") is None  # not "1."
        # So is a number from the first character on: there is nothing before it to keep.
        assert scraper._price_text("1" * (limit + 1)) == ""
        assert self.svc._parse_price("1" * (limit + 1)) is None  # not 1
        # A text as long as the limit is kept whole: nothing after it is looked at.
        assert scraper._price_text("y" * (limit - 4) + "1.25") == "y" * (limit - 4) + "1.25"
        assert self.svc._parse_price(" " + "y" * (limit - 4) + "1.25\n") == Decimal("1.25")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "markup",
        ["<p>a&#" + "1" * 5_000 + ";b</p>", '<p title="a&#' + "1" * 5_000 + ';b">t</p>'],
        ids=["in-text", "in-an-attribute"],
    )
    async def test_a_reference_too_long_for_a_number_is_reported_as_unreadable(self, dns, net, markup):
        # int() refuses more than 4,300 digits: html.parser and Beautiful Soup raise ValueError.
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page(markup + PRODUCT_PAGE)

        result = await scrape("https://shop.example/p")

        assert result.error == scraper.PAGE_UNREADABLE


# ============================================================
# 18. CSS selectors matched in time linear in the page
# ============================================================

# soupsieve before 4.0 (measured with 2.8.3) walks the ancestors of every candidate
# for a descendant combinator, and from each that matches, up again for the next one:
# 4,000 nested <span> took 37 s for ".priceView-hero-price span", 2,000 nested
# class="a-offscreen" 15 s for ".a-price .a-offscreen", 500 nested <span> 95 s for a
# configured "x span span". These pages are read in a fraction of that, whatever version.
# soupsieve 4 is linear in the page but proportional to the selector: a configured
# selector outside the form matched here is not used, whatever version.
DEEP_PAGES = {
    "nested-spans": "<span>" * 4_000,
    "nested-offscreen": '<i class="a-offscreen">' * 4_000,
    "nested-price-then-offscreen": '<i class="a-price">' * 2_000 + '<i class="a-offscreen">' * 2_000,
    "nested-hero-then-spans": '<div class="priceView-hero-price">' * 2_000 + "<span>" * 2_000,
}
DEEP_CONFIGS = [
    {},
    {"price_selector": "x span span"},
    {"price_selector": ".a-price .a-offscreen > i", "out_of_stock_selector": "div span"},
    {"price_selector": "span span span, i"},  # "i i i, span span span" before MAX_SELECTOR_COMPOUNDS went to 4
]

TREE_TAGS = ["div", "span", "p", "a", "i", "li", "template", "templates", "x-template"]
TREE_CLASSES = ["a", "b", "price", "a-price", "a-offscreen", "priceView-hero-price"]
COMPOUNDS = [
    "div",
    "span",
    "p",
    "li",
    ".a",
    ".b",
    ".price",
    ".a-price",
    ".a-offscreen",
    "#x",
    "[data-price]",
    "span.a",
    "div#x",
    '[itemprop="price"]',
    "a.b",
    ".a.b",
    "[class~=price]",
    "[class*=pri]",
    "*",
    "*.a",
]


def random_element(generator: random.Random, depth: int) -> str:
    tag = generator.choice(TREE_TAGS)
    attributes = []
    if generator.random() < 0.5:
        attributes.append(f'class="{" ".join(generator.sample(TREE_CLASSES, generator.randint(1, 2)))}"')
    if generator.random() < 0.15:
        attributes.append(f'id="{generator.choice("xy")}"')
    if generator.random() < 0.15:
        attributes.append('data-price="1"')
    if generator.random() < 0.1:
        attributes.append('itemprop="price"')
    children = "".join(random_element(generator, depth + 1) for _ in range(generator.randint(0, 3) if depth < 5 else 0))
    end = "" if tag == "li" and generator.random() < 0.5 else f"</{tag}>"  # html.parser nests what follows
    return f"<{tag}{' ' if attributes else ''}{' '.join(attributes)}>t{children}{end}"


COMMON_TREE_TAGS = ["div", "span", "SPAN", "Span", "p", "b", "i", "li", "template", "templates", "x-template"]
COMMON_TREE_CLASSES = [
    "price",
    "Price",
    "prices",
    "product-price",
    "current-price",
    "price-current",
    "a-price",
    "a-offscreen",
    "priceView-hero-price",
    "priceview-hero-price",
    "pricé",
]
TEMPLATE_MATCHES = {  # an element each common selector matches, its price to fill in
    "[data-price]": '<b data-price="{0}">${0}</b>',
    ".price": '<b class="price">${0}</b>',
    ".product-price": '<b class="product-price">${0}</b>',
    ".current-price": '<b class="current-price">${0}</b>',
    "#price": '<b id="price">${0}</b>',
    '[itemprop="price"]': '<b itemprop="price">${0}</b>',
    ".a-price .a-offscreen": '<span class="a-price"><span class="a-offscreen">${0}</span></span>',
    ".price-current": '<b class="price-current">${0}</b>',
    ".priceView-hero-price span": '<div class="priceView-hero-price"><span>${0}</span></div>',
}
COMMON_TREE_SPACES = [" ", "  ", "\t", "\n", "\u00a0", "\u2003", "\x0b", "\f"]


def random_common_element(generator: random.Random, depth: int) -> str:
    """An element with what the common selectors look for, near misses, and odd spellings of both."""
    tag = generator.choice(COMMON_TREE_TAGS)
    attributes = []
    for _ in range(generator.choice([0, 1, 1, 2])):  # a repeated class attribute: the last one is kept
        words = generator.sample(COMMON_TREE_CLASSES, generator.randint(0, 3))
        words += words if generator.random() < 0.2 else []
        spaces = [generator.choice(COMMON_TREE_SPACES) for _ in range(len(words) + 1)]
        value = "".join(space + word for space, word in zip(spaces, [*words, ""], strict=True))
        attributes.append(f'{generator.choice(["class", "CLASS"])}="{value}"')
    if generator.random() < 0.2:
        attributes.append(f'{generator.choice(["id", "ID"])}="{generator.choice(["price", "Price", "price ", "x"])}"')
    if generator.random() < 0.2:
        attributes.append(generator.choice(["data-price", "DATA-Price", 'data-price="2"', "data-prices"]))
    if generator.random() < 0.15:
        attributes.append(f'itemprop="{generator.choice(["price", "Price", "price ", "x", "price&#10;"])}"')
    children = "".join(
        random_common_element(generator, depth + 1) for _ in range(generator.randint(0, 3) if depth < 5 else 0)
    )
    end = "" if generator.random() < 0.25 else f"</{tag}>"  # html.parser nests what follows
    return f"<{tag}{' ' if attributes else ''}{' '.join(attributes)}>t{children}{end}"


def random_selector(generator: random.Random, compounds: list[str]) -> str:
    alternatives = []
    for _ in range(generator.choice([1, 1, 1, 2])):
        parts = [generator.choice(compounds)]
        for _ in range(generator.randint(0, 3)):
            parts += [generator.choice([" ", " > ", ">", "  "]), generator.choice(compounds)]
        alternatives.append("".join(parts))
    return generator.choice([", ", ","]).join(alternatives)


class TestSelectors:
    @pytest.mark.parametrize("config", DEEP_CONFIGS, ids=["common", "two-descendants", "configured", "lists"])
    @pytest.mark.parametrize("name", list(DEEP_PAGES))
    def test_a_deep_page_is_read_quickly(self, name, config):
        started = time.thread_time()
        price, _raw, _available, _currency = CompetitorScraperService()._read_page_now(DEEP_PAGES[name], config)
        assert price is None
        assert time.thread_time() - started < 3.0  # about 0.5 s on a busy machine

    @pytest.mark.parametrize(
        "html",
        # MAX_PAGE_ELEMENTS, written out (see PAGE_BYTES below): these pages are built when
        # the tests are collected, and one sized from a limit raised by mistake would be as
        # large as the mistake.
        ["<span>" * 20_000, '<i class="a-offscreen">' * 20_000],
        ids=["nested-spans", "nested-offscreen"],
    )
    def test_the_deepest_page_within_the_limits_is_read_within_its_bound(self, html):
        # Linear: 0.5 to 0.9 s of CPU on an idle machine. soupsieve 2.8.3's own matching of the
        # common selectors on these pages would take about a quarter of an hour (quadratic: an
        # hour and a half for the 50,000 elements allowed before).
        elements = len(scraper.parse_page(html).find_all(True))  # not in the assertion: a failing one
        assert elements == scraper.MAX_PAGE_ELEMENTS  # would print the 20,000-deep page, at length
        config = {"price_selector": "x span span", "out_of_stock_selector": ".a-price .a-offscreen"}
        started = time.thread_time()
        CompetitorScraperService()._read_page_now(html, config)
        assert time.thread_time() - started < 20.0

    def test_selectors_are_matched_as_soupsieve_matches_them(self):
        # soupsieve before 4.0 also counts the page itself as an element that "*" matches
        # (the test below): "*" is left out there. The matching is tested here, on selectors
        # longer than a configured one may be (the bounds as they were before 2026-12-01) and
        # with every attribute operator (some are not used: see the tests of _matched_slowly).
        generator = random.Random(20261201)
        compounds = COMPOUNDS if soupsieve.__version_info__ >= (4,) else [c for c in COMPOUNDS if "*" not in c]
        with (
            patch.object(scraper, "MAX_SELECTOR_COMPOUNDS", 8),
            patch.object(scraper, "MAX_ATTRIBUTE_SELECTOR_CHARACTERS", 128),
            patch.object(scraper, "_matched_slowly", lambda written: False),
        ):
            for _ in range(150):
                soup = scraper.parse_page("".join(random_element(generator, 0) for _ in range(generator.randint(1, 3))))
                for _ in range(8):
                    selector = random_selector(generator, compounds)
                    assert scraper._linear_form(selector) is not None, selector
                    assert scraper._select(soup, selector) is soup.select_one(selector), selector

    def test_the_common_selectors_find_what_soupsieve_finds(self):
        # _CommonMatches finds what all but one of their compounds match in one pass, not with soupsieve.
        generator = random.Random(20261202)
        found = 0
        for _ in range(400):
            html = "".join(random_common_element(generator, 0) for _ in range(generator.randint(1, 4)))
            soups = (
                scraper.parse_page(html),
                BeautifulSoup(html, "html.parser"),
                BeautifulSoup(html, "html.parser", multi_valued_attributes=None),  # class as a string
            )
            for soup in soups:
                common = scraper._CommonMatches(soup)
                for selector in scraper.COMMON_PRICE_SELECTORS:
                    element = common.first(selector)
                    assert element is soup.select_one(selector), (selector, html)
                    found += element is not None
        assert found > 1_500  # the pages hold what the selectors look for, not only near misses

    @pytest.mark.parametrize("holder", ["template", "templates", "x-template", "template-x", "templat"])
    @pytest.mark.parametrize("selector", scraper.COMMON_PRICE_SELECTORS)
    def test_the_common_selectors_leave_out_what_a_template_holds_as_soupsieve_does(self, selector, holder):
        # soupsieve 4 leaves the contents of a <template> out of what it matches, as browsers
        # do (they are not part of the page), and so does the pass that stands for it: the
        # price read is the page's own. soupsieve before 4.0 matches them, and the pass too.
        # What an element named otherwise holds, however close the name, is part of the page.
        # The holder holds a comment, an empty and a void element and a CDATA section too: the
        # pass leaves out as many elements as a <template> holds, and counts nothing else.
        element = TEMPLATE_MATCHES[selector]
        held = f"<!--c--><br><i></i><p>{element.format('1.00')}</p><![CDATA[x]]>"
        html = f"<div><{holder}>{held}</{holder}>{element.format('2.00')}</div>"
        soup = scraper.parse_page(html)
        found = scraper._CommonMatches(soup).first(selector)
        assert found is soup.select_one(selector)
        left_out = holder == "template" and scraper._SOUPSIEVE_SKIPS_TEMPLATE_CONTENTS
        assert (found.find_parent(holder) is None) is left_out
        if holder != "template" or left_out:
            price = Decimal("2.00") if left_out else Decimal("1.00")
            assert CompetitorScraperService()._read_page_now(html, {})[0] == price

    def test_soupsieve_is_asked_whether_it_leaves_out_what_a_template_holds(self):
        # soupsieve 4 does, as browsers do; soupsieve before 4.0 does not.
        assert scraper._SOUPSIEVE_SKIPS_TEMPLATE_CONTENTS is (soupsieve.__version_info__ >= (4,))
        assert scraper._soupsieve_skips_template_contents() is scraper._SOUPSIEVE_SKIPS_TEMPLATE_CONTENTS

    def test_the_common_selectors_are_held_to_what_configured_selectors_are_held_to(self):
        # soupsieve reads and matches them as it does configured selectors: one outside the
        # form, the bounds or plain writing (see _plainly_written) would cost what those
        # bound, on every page with no better price.
        for selector in scraper.COMMON_PRICE_SELECTORS:
            assert scraper._bounded_form(selector) == scraper._COMMON_FORMS[selector]
            scraper._check_configured(selector)

    def test_the_compounds_of_the_common_selectors_are_found_in_one_pass_but_one(self):
        compounds = {
            compound for form in scraper._COMMON_FORMS.values() for alternative in form for _, compound in alternative
        }
        assert compounds - scraper._COMMON_COMPOUNDS_FOUND_IN_ONE_PASS == {scraper._ITEMPROP_PRICE}

    @pytest.mark.parametrize(
        ("itemprop", "after", "passes"),
        [
            ("", "", 0),
            (" itemprop=x", "", 1),
            ("", "<template><b itemprop=x>none</b></template>", 0 if scraper._SOUPSIEVE_SKIPS_TEMPLATE_CONTENTS else 1),
        ],
        ids=["no-itemprop", "an-itemprop", "an-itemprop-in-a-template"],
    )
    def test_the_common_selectors_make_no_pass_of_soupsieve_but_one_for_itemprop(self, itemprop, after, passes):
        # Each made one (eleven for a page on which none finds a price), a fifth of a second
        # for 50,000 elements: here each but '[itemprop="price"]' finds an element, none a price.
        # An itemprop where soupsieve does not look (in a <template>, for soupsieve 4) makes none.
        html = (
            '<div class="a-price"><i class="a-offscreen">none</i></div><div class="priceView-hero-price">'
            f'<span>none</span></div><b class="price product-price current-price price-current" id=price{itemprop}>'
            f"none</b><b data-price=none>none</b>{after}"
        )
        made = []
        select, select_one = Tag.select, Tag.select_one

        def counted(method):
            def run(self, selector, *args, **kwargs):
                made.append(selector)
                return method(self, selector, *args, **kwargs)

            return run

        with patch.object(Tag, "select", counted(select)), patch.object(Tag, "select_one", counted(select_one)):
            price, raw, _available, _currency = CompetitorScraperService()._read_page_now(html, {})

        assert (price, raw) == (None, "none")
        assert made == [scraper._ITEMPROP_PRICE] * passes

    @pytest.mark.parametrize("selector", ["* > span", "* span", "* > *", "* *"])
    def test_the_page_itself_is_no_element(self, selector):
        # As soupsieve 4 takes it; soupsieve before 4.0 takes it for an element "*" matches.
        soup = scraper.parse_page('<span class="price">$5</span>')
        assert scraper._select(soup, selector) is None
        assert scraper._select(scraper.parse_page("<html><span>$5</span></html>"), selector).name == "span"
        soup = scraper.parse_page("<span>$1</span><div><span>$2</span></div>")
        assert scraper._select(soup, selector) is soup.div.span

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("config", "html"),
        [
            (
                {"price_selector": "div.product > span.price"},
                '<div class="product"><span class="price">$45.00</span></div><span class="price">$1.00</span>',
            ),
            (
                {"price_selector": ".price ins .amount"},  # WooCommerce: the sale price
                '<p class="price"><del><span class="amount">$60.00</span></del>'
                '<ins><span class="amount">$45.00</span></ins></p>',
            ),
            ({"price_selector": ".sale-price, .regular-price"}, '<b class="regular-price">$45.00</b>'),
            ({"price_selector": "  #main  >  [itemprop='price']  "}, "<div id=main><b itemprop=price>$45.00</b></div>"),
            ({"price_selector": "td[data-label='Price > USD']"}, "<table><tr><td data-label='Price > USD'>$45.00"),
            ({"price_selector": r".md\:price"}, '<b class="md:price">$45.00</b>'),
        ],
        ids=["child", "two-descendants", "list", "spaces", "combinator-in-a-string", "escaped-colon"],
    )
    async def test_configured_selectors_with_combinators_find_the_price(self, dns, net, config, html):
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page(html)

        result = await scrape("https://shop.example/p", config, current_price=None)

        assert result.success is True
        assert result.price == Decimal("45.00")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "selector", ["span > b:first-child", "span b:not(.price)", "b.price ~ span b", "b + span > b", "svg|b"]
    )
    async def test_a_configured_selector_outside_that_form_is_not_used_whatever_soupsieve_is_installed(
        self, dns, net, selector
    ):
        html = '<b class="price">$1.00</b><span><b>$45.00</b></span>'
        dns.answers("shop.example", [PUBLIC])
        net.handler = lambda request: page(html)

        result = await scrape("https://shop.example/p", {"price_selector": selector}, current_price=None)

        assert result.error == scraper.SELECTOR_UNUSABLE
        if selector != "svg|b":  # soupsieve itself would find the price with the others (it cannot read this one)
            assert BeautifulSoup(html, "html.parser").select_one(selector).get_text() == "$45.00"

    @pytest.mark.parametrize("selector", ["a#", "#1", "[x=a b]", "a.1", "b > #1 c", "b, [x=a b]"])
    def test_a_configured_selector_of_that_form_that_soupsieve_cannot_read_is_not_used(self, selector):
        # Of the form matched in one pass, but soupsieve refuses it (SelectorSyntaxError), and
        # it is not written plainly either: it cannot be applied, whichever soupsieve is
        # installed, and is refused as such.
        assert scraper._linear_form(selector) is not None
        assert not all(
            scraper._plainly_written(compound)
            for alternative in scraper._linear_form(selector)
            for _combinator, compound in alternative
        )
        with pytest.raises(soupsieve.SelectorSyntaxError):
            soupsieve.compile(selector)
        soup = scraper.parse_page('<b x="a b">$45.00</b>')
        with pytest.raises(scraper.ScrapeError, match="selector"):
            scraper._check_configured(selector)
        with pytest.raises(scraper.ScrapeError, match="selector"):
            scraper._select_configured(soup, selector)

    @pytest.mark.parametrize("selector", [".price", "b > .price", "b, [itemprop=price]"])
    def test_a_selector_written_plainly_that_soupsieve_refuses_is_not_used(self, selector):
        # None is known, but a soupsieve that refused one (another version of it) would have
        # it refused before the page is fetched all the same, as one that cannot be applied.
        soup = scraper.parse_page('<b class="price" itemprop="price">$45.00</b>')
        refusal = soupsieve.SelectorSyntaxError("refused", selector, 0)
        with patch.object(scraper.soupsieve, "compile", side_effect=refusal) as read:
            with pytest.raises(scraper.ScrapeError, match="selector"):
                scraper._check_configured(selector)
            with pytest.raises(scraper.ScrapeError, match="selector"):
                scraper._select_configured(soup, selector)
        assert read.call_count == 2

    @pytest.mark.parametrize(
        ("selector", "written", "html"),
        [
            (
                "  .sale-price  ,\n .regular-price  ",
                [".sale-price, .regular-price"],
                '<b class="regular-price">$45.00</b>',
            ),
            ("#main  >  [itemprop='price']", ["#main", "[itemprop='price']"], "<div id=main><b itemprop=price>$45.00"),
            ("div \n> b  .price", ["div", "b", ".price"], '<div><b><i class="price">$45.00</i></b></div>'),
            (
                "[data-label='Price  > USD']  ,  b",
                ["[data-label='Price  > USD'], b"],
                "<table><tr><td data-label='Price  > USD'>$45.00</td></tr></table>",
            ),
        ],
        ids=["list", "child", "newline", "blanks-in-a-string"],
    )
    def test_soupsieve_is_handed_the_selector_written_anew_whichever_soupsieve_is_installed(
        self, selector, written, html
    ):
        # soupsieve before 4.0 takes the first of several blanks before a comma or a child
        # combinator for a descendant combinator, and refuses the selector as it is written:
        # it is handed the alternatives with ", " between them, or the compounds one at a
        # time (their strings as they are), and the selector is applied.
        assert scraper._soupsieve_selectors(scraper._linear_form(selector)) == written
        if scraper._SOUPSIEVE_BEFORE_4:
            with pytest.raises(soupsieve.SelectorSyntaxError):
                soupsieve.compile(selector)
        scraper._check_configured(selector)
        assert scraper._select_configured(scraper.parse_page(html), selector).get_text() == "$45.00"

    @pytest.mark.skipif(soupsieve.__version_info__ < (4,), reason="soupsieve before 4.0 compiles them when imported")
    def test_soupsieve_compiles_its_own_patterns_when_the_module_is_imported(self):
        # soupsieve 4 compiles each of its patterns the first time a selector needs it (about
        # 0.2 s of CPU for them all): at import, not on the event loop when the first
        # configured selector is checked before a fetch. (The selector compiled at import is
        # in soupsieve's cache since: the cache is emptied, as it is when a process starts.)
        patterns = [pattern for pattern in soupsieve.css_parser.CSSParser.CSS_TOKENS if hasattr(pattern, "_re_pattern")]
        assert len(patterns) >= 10
        for pattern in patterns:
            pattern._re_pattern = None
        soupsieve.purge()
        spec = importlib.util.spec_from_file_location("competitor_scraper_imported_again", scraper.__file__)
        spec.loader.exec_module(importlib.util.module_from_spec(spec))
        assert [pattern.name for pattern in patterns if pattern._re_pattern is None] == []
        started = time.thread_time()
        for selector in ["a" * 64, ", ".join(["b" * 64] * 4), "." + "c" * 511, '#x > .y [z="w" i]', "*"]:
            soupsieve.purge()
            scraper._check_configured(selector)
        assert time.thread_time() - started < 0.05

    def test_a_long_selector_outside_that_form_is_refused_at_once(self):
        # soupsieve 4 matches it in time proportional to the selector and to the page: 2.8 s of
        # CPU here, 11 s on 8,000 nested elements (soupsieve 4.1.4), about 70 s at the limits.
        soup = scraper.parse_page("<a>" * 2_000)
        selector = "b " + " ".join(["a"] * 170) + ":not(b)"
        started = time.thread_time()
        with pytest.raises(scraper.ScrapeError, match="selector"):
            scraper._select_configured(soup, selector)
        assert time.thread_time() - started < 0.5

    def test_a_configured_selector_with_more_attribute_selector_text_than_the_bound_is_not_used(self):
        soup = scraper.parse_page('<b data-label="' + "p" * 200 + '">$45.00</b>')
        within = '[data-label^="' + "p" * (scraper.MAX_ATTRIBUTE_SELECTOR_CHARACTERS - 16) + '"]'
        assert len(within) == scraper.MAX_ATTRIBUTE_SELECTOR_CHARACTERS
        assert scraper._select_configured(soup, within).name == "b"
        with pytest.raises(scraper.ScrapeError, match="selector"):
            scraper._select_configured(soup, within.replace('"]', 'p"]'))
        # Every attribute selector counts, in every compound and every alternative.
        split = f'{within[:24]}"], b {within[:22]}"]'
        assert scraper._attribute_selector_characters(scraper._linear_form(split)) == 24 + 2 + 22 + 2
        with pytest.raises(scraper.ScrapeError, match="selector"):
            scraper._select_configured(soup, split)
        assert scraper.MAX_ATTRIBUTE_SELECTOR_CHARACTERS == 48  # 128 before 2026-12-01
        # What a configured selector of a store's own test attribute needs is within it.
        assert (
            scraper._select_configured(
                scraper.parse_page('<b data-automation-id="product-price">$45.00</b>'),
                '[data-automation-id="product-price"]',
            ).name
            == "b"
        )

    @pytest.mark.parametrize(
        ("selector", "characters"),
        [
            (".price", 0),
            ("[data-price]", 12),
            ('div[data-x="a > b"].c [y], [z i]', 16 + 3 + 5),
            (r".a\[b", 0),  # an escaped "[" opens no attribute selector
            (r".\31 [x]", 3),
            ("[x='a]b'][y]", 9 + 3),
        ],
    )
    def test_the_attribute_selector_text_of_a_selector(self, selector, characters):
        assert scraper._attribute_selector_characters(scraper._linear_form(selector)) == characters

    def test_attribute_selectors_soupsieve_matches_slowly_are_not_used_and_the_others_are_quick(self):
        # soupsieve tries [x~="..."] at every position of the attribute's value, and soupsieve
        # before 4.0 [x*="..."] and [x$="..."] too, comparing the selector's value at each:
        # one regular expression call, which holds the GIL (0.2 s for a value as long as a tag
        # may be, with 2.8.3; a 4 MiB one took 1.6 s).
        soup = scraper.parse_page('<i x="' + "s" * (scraper.MAX_TAG_CHARACTERS - 64) + '">t</i>')
        value = "s" * (scraper.MAX_ATTRIBUTE_SELECTOR_CHARACTERS - 12) + "#"
        slow_before_4 = [f'[x*="{value}"]', f'[x$="{value}"]', f'[x*="{value[1:]}" i]']
        refused = [f'[x~="{value}"]', "[x~=s]", '[x="a~=b"]']  # "~=" is looked for anywhere
        used = [f'[x="{value}"]', f'[x^="{value}" i]', f'[x|="{value}"]', f'[x!="{value}"]', "[x]"]
        if soupsieve.__version_info__ < (4,):
            refused += slow_before_4
        else:
            used += slow_before_4
        for selector in refused:
            with pytest.raises(scraper.ScrapeError, match="selector"):
                scraper._select_configured(soup, selector)
        started = time.thread_time()
        for selector in used:
            found = scraper._select_configured(soup, selector)
            assert found is (soup.i if selector in ("[x]", f'[x!="{value}"]') else None), selector
        assert time.thread_time() - started < 2.0  # 0.002 s with soupsieve 4.1.4

    @pytest.mark.parametrize("before_4", [True, False], ids=["soupsieve-before-4", "soupsieve-4"])
    def test_the_attribute_operators_soupsieve_matches_slowly(self, before_4):
        with patch.object(scraper, "_SOUPSIEVE_BEFORE_4", before_4):
            assert scraper._matched_slowly('[x~="a"]') is True
            assert scraper._matched_slowly("[x ~= a]") is True  # an operator soupsieve would not read either
            assert scraper._matched_slowly('[title="a ~= b"]') is True
            for operator in ("*=", "$="):
                assert scraper._matched_slowly(f'[x{operator}"a" i]') is before_4
                assert scraper._matched_slowly(f'[x="a{operator}b"]') is before_4  # looked for anywhere,
                assert scraper._matched_slowly(f'[x\\{operator}"a"]') is before_4  # escaped (a name) too
            for selector in ('[x="a"]', '[x^="a"]', '[x|="a"]', '[x!="a"]', "[x]", '[*|x="a"]', "[x='*']", '[x="a~b"]'):
                assert not scraper._matched_slowly(selector), selector  # a "~" alone is no operator
        soup = scraper.parse_page('<i x="a~b">$1.00</i>')
        assert scraper._select_configured(soup, '[x="a~b"]') is soup.i

    def test_soupsieve_before_4_is_told_by_its_version(self):
        assert scraper._SOUPSIEVE_BEFORE_4 is (soupsieve.__version_info__ < (4,))
        for version, before_4 in (("2.8.3", True), ("3.9", True), ("4.1.4", False), ("10.0", False), ("x", True)):
            with patch.object(scraper.soupsieve, "__version__", version):
                assert scraper._soupsieve_before_4() is before_4, version
        with patch.object(scraper, "soupsieve", object()):  # no version: taken for the slower one
            assert scraper._soupsieve_before_4() is True

    def test_a_configured_selector_beyond_the_bounds_is_not_used(self):
        soup = scraper.parse_page('<div class="a">' * 7 + '<span class="price">$45.00</span>' + "</div>" * 7)
        at_the_bound = ".a " * (scraper.MAX_SELECTOR_COMPOUNDS - 1) + "span"
        assert scraper._select_configured(soup, at_the_bound).name == "span"
        with pytest.raises(scraper.ScrapeError, match="selector"):
            scraper._select_configured(soup, ".a " + at_the_bound)
        long = "span" + " " * (scraper.MAX_SELECTOR_LENGTH - 4)
        assert scraper._select_configured(soup, long).name == "span"
        with pytest.raises(scraper.ScrapeError, match="selector"):
            scraper._select_configured(soup, long + " ")
        assert scraper.MAX_SELECTOR_COMPOUNDS == 4  # 8 before 2026-12-01
        assert scraper.MAX_SELECTOR_LENGTH == 512
        # WooCommerce's sale price has four.
        sale = scraper.parse_page(
            '<div class="summary"><p class="price"><del><span class="amount">$60.00</span></del>'
            '<ins><span class="amount">$45.00</span></ins></p></div>'
        )
        assert scraper._select_configured(sale, ".summary .price ins .amount").get_text() == "$45.00"

    @pytest.mark.parametrize(
        ("selector", "used"),
        [
            ("#price", True),
            ("div#main > b#price.x", True),
            ("#main #price, #price", True),
            (r"#price\#2", True),  # an escaped "#" is part of the id
            ("[data-x='#a#b'] b#price", True),  # and a "#" in a value is text
            ("#main#price", False),
            ("#price#price", False),  # the same as "#price", and not used
            ("b#main.x#price", False),
            ("#main #price#x, b", False),
        ],
    )
    def test_a_configured_selector_with_more_than_one_id_in_a_compound_is_not_used(self, selector, used):
        # An element has one id: two in a compound match nothing ("#a#b") or what one does ("#a#a").
        soup = scraper.parse_page(
            '<div id="main" data-x="#a#b"><b id="price" class="x">$45.00</b><b id="price#2">$1.00</b></div>'
        )
        if used:
            assert scraper._select_configured(soup, selector).name == "b"
        else:
            with pytest.raises(scraper.ScrapeError, match="selector"):
                scraper._select_configured(soup, selector)

    def test_a_configured_selector_with_more_id_class_and_attribute_selectors_than_the_bound_is_not_used(self):
        soup = scraper.parse_page(
            '<html><div class="a b" data-e data-f><b id="p" class="c d" data-g data-h data-i>$45.00</b></div></html>'
        )
        for selector in (  # 8 of each were allowed before 2026-12-01
            "b[id][class].c.d",  # 4 in one compound (the type does not count)
            "div.a.b > b.c.d",  # 4 in two compounds
            ".a .c, #p[data-g]",  # 4 in two alternatives
            "* div b",  # "*" and types count for nothing
        ):
            assert scraper._select_configured(soup, selector).name == "b", selector
        for selector in (  # each would find an element
            "b[id][class].c.d#p",
            "div.a.b > b.c.d#p",
            ".a .c, #p[data-g][data-h]",
            ".a.b.a.b.a",
        ):
            assert BeautifulSoup(soup.decode(), "html.parser").select_one(selector) is not None, selector
            with pytest.raises(scraper.ScrapeError, match="selector"):
                scraper._select_configured(soup, selector)

    def test_a_configured_selector_with_more_than_one_attribute_selector_compared_whatever_the_case_is_not_used(
        self,
    ):
        # soupsieve 4 lowers the attribute's whole value for each, on every element that has
        # it (a character at a time for a value that is not all ASCII); before 4.0, none (it
        # compares only the type whatever its case: lang and rel are written as selected).
        soup = scraper.parse_page(
            '<html><div lang="en" data-k="X"><b type="Price" data-v="Prix" rel="nofollow">$45.00</b></div></html>'
        )
        one = [
            '[data-v^="prix" i]',
            '[type="price"]',  # HTML compares the type whatever its case
            '[type="price"][data-v="Prix"]',  # and data-v as it is
            '[type="Price" s][data-v^="PRIX" i]',  # "s": as it is
            '[type][rel][data-v^="prix" i]',  # no value to compare
            'div[data-k="X"] > [type="price"]',
        ]
        more = [
            '[data-v^="prix" i][data-v|="prix" i]',
            '[type="price"][rel="nofollow"]',
            '[lang="en"] [type="price"]',  # in two compounds
            '[type="price"], [data-v="prix" i]',  # in two alternatives
        ]
        for selector in one + more:
            assert BeautifulSoup(soup.decode(), "html.parser").select_one(selector) is not None, selector
        for selector in one:
            assert scraper._select_configured(soup, selector).name == "b", selector
        for selector in more:
            if soupsieve.__version_info__ < (4,):
                assert scraper._select_configured(soup, selector).name == "b", selector
            else:
                with pytest.raises(scraper.ScrapeError, match="selector"):
                    scraper._select_configured(soup, selector)

    @pytest.mark.parametrize(
        ("selector", "found"),
        [
            (".price", 0),
            ("[x]", 0),
            ('[x="a"]', 0),
            ('[x="a" i]', 1),
            ('[x="a" I]', 1),
            ('[x="a" s]', 0),
            ('[type="a"]', 1),
            ('[TYPE="a"]', 1),  # attribute names are lowered
            (r'[ty\70 e="a"]', 1),  # and unescaped, as soupsieve reads them
            ('[type="a" s]', 0),
            ("[type]", 0),
            ('[type!="a"]', 1),
            ('[x="a" i] [y^="b" i] > [z|="c" i], [lang="d"]', 4),
        ],
    )
    def test_the_attribute_selectors_soupsieve_4_compares_by_lowering_the_value(self, selector, found):
        expected = found if soupsieve.__version_info__ >= (4,) else 0
        assert scraper._case_insensitive_attribute_selectors(selector) == expected

    def test_attribute_selectors_are_counted_wherever_soupsieve_puts_them(self):
        # soupsieve 4.1.4 keeps those of the forms used in the compounds of each alternative
        # and in the compounds before a combinator ("relation"); one that nests them in a
        # selector list (as 2.8.3 reads [x!="a"]: :not([x="a"])) has them counted there too,
        # and one that does not say whether it ignores the case is taken to lower every value.
        def compound(*attributes, relation=(), selectors=()):
            return SimpleNamespace(attributes=attributes, relation=relation, selectors=selectors)

        lowered = SimpleNamespace(pattern=re.compile("a"), ignore_case=True)
        kept = SimpleNamespace(pattern=re.compile("a"), ignore_case=False)
        unsaid = SimpleNamespace(pattern=re.compile("a"))
        valueless = SimpleNamespace(pattern=None, ignore_case=True)
        compiled = [
            compound(kept, relation=[compound(lowered, valueless)]),
            compound(selectors=[[compound(lowered, selectors=[[compound(unsaid)]])]]),
        ]
        with (
            patch.object(scraper, "_SOUPSIEVE_BEFORE_4", False),
            patch.object(scraper.soupsieve, "compile", lambda selector: SimpleNamespace(selectors=compiled)),
        ):
            assert scraper._case_insensitive_attribute_selectors("anything") == 3

    def test_the_bounds_on_what_a_configured_selector_tests_are_these(self):
        assert scraper.MAX_SELECTOR_SIMPLE_SELECTORS == 4  # 8 before 2026-12-01
        assert scraper.MAX_IDS_PER_COMPOUND == 1
        assert scraper.MAX_CASE_INSENSITIVE_ATTRIBUTE_SELECTORS == 1

    @pytest.mark.parametrize(
        ("compound", "kinds"),
        [
            ("div", ""),
            ("*", ""),
            ("a#x.b[c]", "#.["),
            ("*.a.b", ".."),
            ("[x][y='1']#z", "[[#"),
            (r".a\.b", "."),  # escaped characters open nothing
            (r"#a\#b\[c\]", "#"),
            (r".\31 23", "."),
            ("[x='#.[' i]", "["),  # nor do characters inside an attribute selector
            ('[x="a]b"].c', "[."),
        ],
    )
    def test_the_simple_selectors_of_a_compound(self, compound, kinds):
        assert scraper._simple_selectors(compound) == kinds

    @pytest.mark.parametrize(
        ("selector", "form"),
        [
            (".price", [[(None, ".price")]]),
            ("div.product > span.price", [[(None, "div.product"), (">", "span.price")]]),
            ("  a   b>c ,d  ", [[(None, "a"), (" ", "b"), (">", "c")], [(None, "d")]]),
            ("a\t\n>\fb", [[(None, "a"), (">", "b")]]),
            ("[data-x='a > b, c'] i", [[(None, "[data-x='a > b, c']"), (" ", "i")]]),
            ('[x="\\"]"]', [[(None, '[x="\\"]"]')]]),
            (r".md\:x .y", [[(None, r".md\:x"), (" ", ".y")]]),
            (r".\31 23 b", [[(None, r".\31 23"), (" ", "b")]]),
            (r".\31 x", [[(None, r".\31 x")]]),
            ("*.prïce #ä", [[(None, "*.prïce"), (" ", "#ä")]]),
            # A hex escape is six digits at most, and the one white space after it is its own:
            (r".\0000411 b", [[(None, r".\0000411"), (" ", "b")]]),
            (r".\00004a b", [[(None, r".\00004a b")]]),
            (".\\31\tb", [[(None, ".\\31\tb")]]),
            (".\\31\nb", [[(None, ".\\31\nb")]]),
            (".\\31\fb", [[(None, ".\\31\fb")]]),
            (".\\31\r\nb", [[(None, ".\\31\r\nb")]]),  # "\r\n" is one
            (".\\31\r\n\nb", [[(None, ".\\31\r\n"), (" ", "b")]]),
            (r".\E9 t", [[(None, r".\E9 t")]]),  # hex digits of either case
            (".\\31\rb", [[(None, ".\\31\rb")]]),  # a lone "\r" too
            # A lone "\r" is white space between compounds too.
            ("a\rb", [[(None, "a"), (" ", "b")]]),
            ("a\r>\rb", [[(None, "a"), (">", "b")]]),
        ],
    )
    def test_the_linear_form_of_a_selector(self, selector, form):
        assert scraper._linear_form(selector) == form

    @pytest.mark.parametrize(
        "selector",
        [
            "a:first-child",
            "a::before",
            "a + b",
            "a ~ b",
            "svg|rect",
            ":has(a b)",
            "a:not(.b)",
            "> a",
            "a >",
            "a > > b",
            "a, , b",
            ",a",
            "a,",
            "[x",
            "[x='a]",
            "a\\",
            "",
            "   ",
            "a(b)",
            "&.x",
        ],
    )
    def test_anything_else_has_no_linear_form(self, selector):
        assert scraper._linear_form(selector) is None

    @pytest.mark.parametrize(
        "compound",
        [
            "div",
            "*",
            "*.price",
            "span#a.b",
            "a-1_b",
            "-x",
            "--x",
            ".--",
            "é#ü.中",
            r".md\:flex",
            r".\31 23",
            r"#\31",
            r".a\-b",
            r"#-\31",
            r".a\ b",
            ".a\\\tb",
            "[x]",
            "[ x ]",
            "[x=y]",
            '[x="y"]',
            "[x='y']",
            '[x=""]',
            "[x=--]",
            '[x="a]b,c > d"]',
            '[x="it\'s"]',
            "[x=a i]",
            '[x="a"i]',
            '[x = "a" s ]',
            "[x^=a]",
            "[x$=a]",
            "[x*=a]",
            "[x|=a]",
            "[x!=a]",
            "[x~=a]",
            '[X="a" I]',
            'b[data-v^="prix" i][data-v|="prix" i]',
            '[x  =  "a"  i  ]',
            '[x="A" S]',
            ".col-9",
            ".col-10",
            "n" * 64,  # MAX_TYPE_SELECTOR_CHARACTERS
            "-" + "n" * 63,
            "*." + "n" * 200,
            r"#\0",  # escapes every soupsieve reads alike
            r".\D7FF",
            r".\E000 a",
            r"#\10FFFF",
        ],
    )
    def test_compound_selectors_written_plainly(self, compound):
        assert scraper._plainly_written(compound)
        soupsieve.compile(compound)  # the installed soupsieve reads it

    @pytest.mark.parametrize(
        "compound",
        [
            "\\31",  # escapes only in #ids and .classes
            "a\\31",
            "\\61 bc",
            "*\\31",
            "**",
            "a*",
            "*a",
            "a#",
            "#",
            ".",
            "#1",
            ".1",
            "#-1",
            ".-",
            "-",
            "a\x85",  # no control character is a name's (soupsieve before 4.0 takes none from U+0080 to U+009F)
            "\x85a",
            ".a\x85",
            "a\x7f",
            "[x",
            "[]",
            "[ ]",
            "[\\31]",
            "[x\\31]",
            "[*|x]",
            "[|x]",
            "[x|y]",
            "[x=\\31]",
            "[x='a\\'b']",
            '[x="a\\"b"]',
            '[x="a\\"]',
            "[x='a\tb']",
            "[x='a\nb']",
            "[x='a\rb']",
            "[x='a\fb']",
            "[x='a\x00b']",
            "[x='a\x7fb']",
            "[x='a\x85b']",
            "[x\t=y]",
            "[x=y\t]",
            "[x=y q]",
            "[x='y' q]",
            "[x='y' i s]",
            "[x=1]",
            "[x=-1]",
            "[x==y]",
            "[x=~y]",
            "[x~y]",
            "[x /**/ =y]",
            "[x=y/**/]",
            "[x='y'",
            "[x='y']z",
            "n" * 65,  # beyond MAX_TYPE_SELECTOR_CHARACTERS
            "-" + "n" * 64,
            "n" * 65 + ".price",
            r"#\D800",  # escapes soupsieve 4 reads as U+FFFD and soupsieve before 4.0 otherwise
            r".\dfff",
            r".a\DFFF b",
            r"#\00D800",
            r"#\110000",
            r".a\FFFFFF",
            ".a\\\nb",  # a backslash before a newline escapes nothing
            ".a\\\rb",
            "#a\\\fb",
            ".a\\",
        ],
    )
    def test_compound_selectors_not_written_plainly(self, compound):
        assert not scraper._plainly_written(compound)

    @pytest.mark.parametrize(
        ("compound", "name"),
        [
            (r"#\0", "�"),
            (r"#\D7FF", "퟿"),
            (r"#\E000", ""),
            (r"#\10FFFF", "\U0010ffff"),
            (r"#\FFFD", "�"),
            (r"#a\31 b", "a1b"),
            ("#a\\31\r\nb", "a1b"),
            ("#a\\31\rb", "a1b"),
            (r"#\-\#", "-#"),
        ],
    )
    def test_an_escape_written_plainly_is_read_alike_by_every_soupsieve(self, compound, name):
        # Run with soupsieve 4 and soupsieve before 4.0, the same name for both.
        assert scraper._plainly_written(compound)
        assert tuple(soupsieve.compile(compound).selectors[0].ids) == (name,)

    def test_every_character_a_name_starts_with_here_starts_one_for_the_installed_soupsieve(self):
        # Every 7th code point below U+3400, every 4099th above, and the edges of the ranges:
        # as a type, a class, an id and an attribute's name and value, read whole.
        codes = set(range(0, 0x3400, 7)) | set(range(0x3400, 0x110000, 4099)) | {0x7F, 0x80, 0x9F, 0xA0, 0x10FFFF}
        for character in sorted(map(chr, codes)):
            if not scraper._name_start(character):
                continue
            for css in (character + "-1", "." + character + "-1", "#" + character, f"[{character}={character}]"):
                compiled = soupsieve.compile(css).selectors[0]
                if css.startswith("."):
                    assert tuple(compiled.classes) == (character + "-1",), hex(ord(character))
                elif css.startswith("#"):
                    assert tuple(compiled.ids) == (character,), hex(ord(character))
            soupsieve.purge()
        assert [scraper._name_start(c) for c in "aZ_\xa0é中\U0001f600"] == [True] * 7
        assert [scraper._name_start(c) for c in "-0 \t\\#.[\x00\x7f\x80\x85\x9f"] == [False] * 13

    @pytest.mark.parametrize(
        "selector",
        [
            "\\31" * 20 + "\\35",  # a type selector of escapes: more than an hour with soupsieve 2.8.3
            "*" + "\\31" * 20,
            "[" + "\\31" * 14 + "]",  # an attribute name of escapes
            '[a="' + "x" * 30 + '\n"]',  # a newline in a string: some 100 s
            '[a="' + "x" * 30 + '\r"]',
            '[a="' + "x" * 30 + '\f"]',
            '[a="' + "x" * 30 + '\r\n"]',
            '[a="' + "x" * 30 + '\\"]',  # an escaped quote, the string left open: minutes
            '[a="' + "x" * 40 + '" q]',  # a string, then a flag soupsieve does not read: days
            '[a="' + "x" * 40 + '"\tq]',
            ".a " + "\\31" * 20,  # in any compound
            "b, " + "\\31" * 20 + "\\35",  # in any alternative
        ],
    )
    def test_a_selector_soupsieve_before_4_reads_in_exponential_time_is_refused_before_soupsieve_reads_it(
        self, selector
    ):
        # soupsieve 2.8.3's regular expressions backtrack on such selectors, in time
        # exponential in them and in one call that holds the GIL (see _plainly_written):
        # refused, whichever soupsieve is installed, before any of it is called.
        soup = scraper.parse_page("<b>$1.00</b>")
        with patch.object(scraper.soupsieve, "compile", side_effect=AssertionError("read by soupsieve")) as read:
            with pytest.raises(scraper.ScrapeError, match="selector"):
                scraper._check_configured(selector)
            with pytest.raises(scraper._SelectorUnusableError):
                scraper._select(soup, selector)
        assert read.call_count == 0
        with collector_paused():
            started = time.thread_time()  # with soupsieve as it is, 2.8.3 included: at once
            with pytest.raises(scraper.ScrapeError, match="selector"):
                scraper._check_configured(selector)
            assert time.thread_time() - started < 0.05

    @pytest.mark.parametrize(
        ("selector", "found"),
        [
            (r".md\:flex", "a"),
            ("[itemprop=price]", "b"),
            ('[itemprop="price" i]', "b"),
            ("[data-label='Price  > USD']", "i"),
            ("#main > [itemprop='price']", "b"),
            ('[ data-label = "Price  > USD" s ]', "i"),
        ],
    )
    def test_selectors_written_plainly_are_applied(self, selector, found):
        soup = scraper.parse_page(
            '<div id="main"><a class="md:flex">$1.00</a><b itemprop="price">$2.00</b>'
            '<i data-label="Price  &gt; USD">$3.00</i></div>'
        )
        scraper._check_configured(selector)
        assert scraper._select_configured(soup, selector).name == found

    @pytest.mark.parametrize(
        ("html", "found"),
        [('<x><i class="y">$1.00</i></x><b>$2.00</b>', "i"), ('<b>$2.00</b><x><i class="y">$1.00</i></x>', "b")],
    )
    def test_a_selector_list_with_and_without_combinators_finds_the_first_match_in_the_page(self, html, found):
        # An alternative with a combinator: each compound handed to soupsieve alone, and the
        # first element either alternative matches, in document order.
        assert scraper._soupsieve_selectors(scraper._linear_form("b, x > .y")) == ["b", "x", ".y"]
        assert scraper._select_configured(scraper.parse_page(html), "b, x > .y").name == found

    @pytest.mark.parametrize(
        "selector", [r"#\110000", r".\110000", r"b .\110000", r".a\FFFFFF", r"#\D800", r"b > .a\DFFF b", r".\00dbff"]
    )
    def test_an_escape_soupsieve_versions_read_apart_is_refused_before_soupsieve_reads_it(self, selector):
        # A hex escape of a number beyond U+10FFFF or of a surrogate: soupsieve 4 reads it as
        # U+FFFD, as CSS does; soupsieve before 4.0 cannot read the first (ValueError) and reads
        # the second as that surrogate, which no page holds. The same selector would pick other
        # elements, or none, with the other: refused whichever is installed, before any of it
        # is called.
        soup = scraper.parse_page('<b id="�" class="�"><i class="�">$1.00</i></b>')
        assert scraper._linear_form(selector) is not None
        with patch.object(scraper.soupsieve, "compile", side_effect=AssertionError("read by soupsieve")) as read:
            with pytest.raises(scraper.ScrapeError, match="selector"):
                scraper._check_configured(selector)
            with pytest.raises(scraper.ScrapeError, match="selector"):
                scraper._select_configured(soup, selector)
        assert read.call_count == 0

    def test_a_type_selector_longer_than_the_bound_is_refused_before_soupsieve_reads_it(self):
        # soupsieve before 4.0 reads a type selector in time quadratic in its length (11 ms of
        # CPU for 512 characters), on the event loop where a configured selector is checked.
        longest = "n" * scraper.MAX_TYPE_SELECTOR_CHARACTERS
        soup = scraper.parse_page(f"<div><{longest}>$1.00</{longest}></div>")
        for selector in (longest, "div > " + longest, "b, " + longest):
            assert scraper._select_configured(soup, selector).get_text() == "$1.00"
        with patch.object(scraper.soupsieve, "compile", side_effect=AssertionError("read by soupsieve")) as read:
            for selector in (longest + "n", "-" + longest, "div > " + longest + "n", longest + "n.price"):
                with pytest.raises(scraper.ScrapeError, match="selector"):
                    scraper._check_configured(selector)
        assert read.call_count == 0
        assert scraper.MAX_TYPE_SELECTOR_CHARACTERS == 64


# ============================================================
# 19. What reading a page costs, whatever the page and the configuration
# ============================================================

# soupsieve finds an element's id, classes or attribute by walking its attributes: a
# configured "#a" * 255 + "#b" walked them 256 times on every element, 55 s of CPU on a
# 4 MiB page whose element carried 537,639 attributes before id=a (soupsieve 4.1.4), and
# minutes with 2.8.3; and soupsieve 2.8.3 copies a class list a word at a time each time it
# walks past it (one class attribute of 2.1 million words: 15 s). The page and the
# configured selectors are bounded instead: what is beyond the bounds is refused at once,
# and the costliest pages and selectors within all of them together are read within a few
# seconds, with either soupsieve (about 4 s of CPU; the assertions leave room for a busy
# machine).
HOSTILE_SELECTORS = [("#a" * 255 + "#b", "id=a"), ("[a]" * 41 + "[b]", "a")]  # and what each tests last
HOSTILE_SELECTOR_IDS = ["ids", "attribute-selectors"]
# The limits these pages are built against, as chosen (pinned in test_the_limits_are_the_ones_chosen).
# Written out, not read from the module: a page sized from a limit raised by mistake would be as
# large as the mistake.
PAGE_BYTES, PAGE_ATTRIBUTES, PAGE_NAME_CHARACTERS = 4 * 1024 * 1024, 40_000, 400 * 1024
PAGE_ELEMENTS, PAGE_EVENTS, PAGE_LIST_WORDS = 20_000, 100_000, 100_000
PAGE_NON_ASCII_NAME_CHARACTERS = 16 * 1024
TAG_CHARACTERS, TAG_REFERENCES, END_TAG_CHARACTERS = 512 * 1024, 100_000, 400 * 1024
SELECTOR_COMPOUNDS, SELECTOR_SIMPLE_SELECTORS, ATTRIBUTE_SELECTOR_CHARACTERS = 4, 4, 48
# Elements every compound of the configured selectors below matches (so that every pass is
# made), and the compounds of the common selectors too, with what they hold of each limit.
MARKERS = (
    "".join(f"<s z{k} y{k} class='c{k} d{k}'>m</s>" for k in range(4))
    + "<s class='a-offscreen a-price priceView-hero-price' itemprop=x>m<span>m</span></s>"
)
MARKED = {"elements": 6, "attributes": 14, "words": 11}
ATTRIBUTE_CHAINS = {
    "price_selector": " ".join(f"[z{k}]" for k in range(SELECTOR_COMPOUNDS)),
    "out_of_stock_selector": " ".join(f"[y{k}]" for k in range(SELECTOR_COMPOUNDS)),
}
CLASS_CHAINS = {
    "price_selector": " ".join(f".c{k}" for k in range(SELECTOR_COMPOUNDS)),
    "out_of_stock_selector": " ".join(f".d{k}" for k in range(SELECTOR_COMPOUNDS)),
}


def one_element_of_size(size: int, then: str) -> str:
    """One element carrying as many short distinct attributes as fill about `size` bytes, then `then`."""
    names, length = [], 0
    while length < size:
        names.append(f"a{len(names)}")
        length += len(names[-1]) + 1
    return "<b " + " ".join(names) + f" {then}>$45.00</b>"


def distinct_long_tag_names(characters: int, width: int = 80) -> str:
    """Elements with distinct tag names of `width` characters, at least `characters` characters of names in all."""
    return "".join(f"<t{i:0{width - 1}x} class=c{i % 8}>" for i in range(-(-characters // (width + 5))))


def distinct_tag_names_not_all_ascii(characters: int, width: int = 24) -> str:
    """
    Elements with distinct tag names of `width` characters, each padded with "é", at least
    `characters` characters in all.
    """
    return "".join(f"<t{i:x}".ljust(width + 1, "é") + ">" for i in range(-(-characters // width)))


def one_class_list(words: int, then: str = "") -> str:
    """The markers, then one element whose class attribute holds `words` words in all with theirs."""
    return "<div>" + MARKERS + '<b class="' + "x " * (words - MARKED["words"]) + f'"{then}>$45.00</b></div>'


def the_costliest_page() -> tuple[str, dict]:
    """
    One of the costliest pages and configured selectors found within all the bounds at once
    (the costliest, in the comment above MAX_PAGE_BYTES, cost 0.2 s more with soupsieve
    4.1.4 and 0.4 s more with 2.8.3):
    elements left open (20,000 deep), with distinct tag names of 8 characters (soupsieve 4
    lowers each in every pass over the page, to tell a <template>), each with two attributes
    of distinct names filling the attribute and name bounds (the first ones not all ASCII,
    up to their bound: soupsieve 4 lowers those a character at a time), the events left as
    comments, a class list of all the words left, and the bytes left in attribute values as
    long as a tag may hold, each with a character that is not ASCII (lowered a character at
    a time too), which the configured selectors search, whatever the case, before three
    compounds of one class each: with the longest value their bound allows, all but found at
    every position, and the costliest operators the installed soupsieve is given ([v*=...]
    and [v$=...] with soupsieve 4; [v^=...] and [v|=...] before, which is not given those).
    """
    needle = "s" * (ATTRIBUTE_SELECTOR_CHARACTERS - len('[v*="" i]') - 1) + "#"
    first, second = ("*=", "$=") if soupsieve.__version_info__ >= (4,) else ("^=", "|=")
    config = {
        "price_selector": " ".join([f'[v{first}"{needle}" i]'] + [f".c{k}" for k in range(1, SELECTOR_COMPOUNDS)]),
        "out_of_stock_selector": " ".join(
            [f'[v{second}"{needle}" i]'] + [f".d{k}" for k in range(1, SELECTOR_COMPOUNDS)]
        ),
    }
    spare = {"elements": MARKED["elements"] + 24, "attributes": MARKED["attributes"] + 24}
    elements = PAGE_ELEMENTS - spare["elements"]
    tags = [f"t{i:x}".ljust(8, "q") for i in range(elements)]
    width = (PAGE_NAME_CHARACTERS - 2048 - 8 * elements) // (2 * elements)
    not_ascii = PAGE_NON_ASCII_NAME_CHARACTERS // width  # names, each padded with a character that is not ASCII
    names = (f"n{i:x}".ljust(width, "é" if i < not_ascii else "q") for i in range(2 * elements))
    body = "".join(f"<{tag} {next(names)} {next(names)}>t" for tag in tags)
    assert 2 * elements <= PAGE_ATTRIBUTES - spare["attributes"]
    assert len(set(tags)) == elements and all(len(tag) == 8 for tag in tags)
    comments = "<!---->" * (PAGE_EVENTS - 2 * elements - 512)
    words = '<p class="' + "x " * (PAGE_LIST_WORDS - MARKED["words"]) + '">t</p>'
    head = "<div>" + MARKERS + f'<s v="{needle}">m</s>' + body + comments + words
    tail = "</div>"
    left, values = PAGE_BYTES - len(head.encode()) - len(tail) - 64, []
    while left > 4096:
        size = min(TAG_CHARACTERS - 64, left - 16)
        values.append('<b v="' + ("s" * 39 + "-") * ((size - 17) // 40) + 'é">$</b>')
        left -= len(values[-1].encode())
    assert len(values) <= 24
    return head + "".join(values) + tail, config


class ScanRecorder:
    """
    In place of one of html.parser's regular expressions for the end of a tag: records how
    far each match could read. None of its parts reads a ">" but a quoted value, so a match
    reads no further than the first ">" with no quote before it, and otherwise as far as the
    text goes.
    """

    def __init__(self, pattern: re.Pattern[str]) -> None:
        self.pattern, self.farthest = pattern, 0

    def match(self, string: str, pos: int = 0, endpos: int = sys.maxsize):
        string = string[:endpos]
        end = string.find(">", pos)
        unquoted = end >= 0 and '"' not in string[pos:end] and "'" not in string[pos:end]
        self.farthest = max(self.farthest, (end + 1 if unquoted else len(string)) - pos)
        return self.pattern.match(string, pos)


@contextlib.contextmanager
def tag_patterns_recorded():
    """html.parser's patterns for the end of a tag (with and without CPython's fix), recorded."""
    names = [name for name in ("locatetagend", "locatestarttagend_tolerant") if hasattr(html_parser_module, name)]
    recorders = [ScanRecorder(getattr(html_parser_module, name)) for name in names]
    with contextlib.ExitStack() as stack:
        for name, recorder in zip(names, recorders, strict=True):
            stack.enter_context(patch.object(html_parser_module, name, recorder))
        yield recorders


# Pieces of tags, and of pages, for the windows _LinearHTMLParser shows html.parser a tag through.
TAG_PIECES = [
    *("<", ">", "/", "=", "'", '"', " ", "a", "b", "\x00", "&", "-", "\n", "\t", "x", "==", "= ", " =", "/>"),
    *("<a", "</a", "<b ", "</", "</>", "a='", 'a="', "a=", " a", '"x"', "'y'", ">>", "//", "<!", "<?", "&#1;"),
    "&amp;",
]
START_TAG_OPENINGS = ["<a", "<b ", "<a/", "<ab'", '<a"', "<a\x00", "<a\n", "<a=", "<a b", "<a b=", "<a b='", '<a b="']
END_TAG_OPENINGS = ["</a", "</a ", "</", "</>", "</ ", "</a/", "</a b", "</a b=", '</a b="', "</a b='", "</1", "</a="]
PAGE_PIECES = [
    *TAG_PIECES,
    *("<script>", "</script>", "<style>", "</style", "<title>", "</title>", "<textarea>", "</textarea >"),
    *("<!--", "-->", "<br>", "<p class='c d'>", "</p>", "<![CDATA[", "]]>", "<!doctype x>", "<?pi>", "t", "&nbsp"),
]


class EndTagReader(HTMLParser):
    """html.parser's own reading of an end tag: where it ends, and what it reports."""

    def __init__(self, text: str, cdata: str | None) -> None:
        super().__init__(convert_charrefs=False)
        self.rawdata, self.calls = text, []
        if cdata:
            self.set_cdata_mode(cdata)

    def handle_endtag(self, tag):
        self.calls.append(("end", tag))

    def handle_data(self, data):
        self.calls.append(("data", data))

    def handle_comment(self, data):
        self.calls.append(("comment", data))


class RecordingLinearParser(scraper._LinearHTMLParser):
    """The linear parser, recording what it reports instead of building a tree."""

    def handle_endtag(self, tag, check_already_closed=True):
        self.calls.append(("end", tag))

    def handle_data(self, data):
        self.calls.append(("data", data))

    def handle_comment(self, data):
        self.calls.append(("comment", data))


def a_linear_parser(text: str, parser_class=scraper._LinearHTMLParser, cdata: str | None = None):
    builder = scraper._LinearTreeBuilder()
    args, kwargs = builder.parser_args
    parser = parser_class(scraper._LinearSoup("", builder=builder), *args, **kwargs)
    parser.rawdata, parser.calls = text, []
    if cdata:
        parser.set_cdata_mode(cdata)
    return parser


def answer(method, *args):
    """What a parser's method answers, "refused" for a tag longer than the windows allow."""
    try:
        return method(*args)
    except scraper._PageTooLargeError:
        return "refused"
    except AssertionError:
        return "assertion"


def windows_around(generator: random.Random, stock, smallest: int) -> tuple[int, ...]:
    """Three windows of a few characters, half the time with the largest at the tag's own length or one off it."""
    if isinstance(stock, int) and stock > 4 and generator.random() < 0.5:
        largest = stock + generator.choice([-1, 0, 1])
        return tuple(sorted({max(3, largest // 3), max(3, largest // 2), largest}))
    return tuple(sorted(generator.sample(range(smallest, 40), 3)))


def as_shown_alone(stock, characters: int, largest: int):
    """What the windows must answer: html.parser's answer if the tag ends within them, "refused" if not."""
    if stock == "assertion" or characters <= largest or 0 < stock <= largest:
        return stock
    return "refused"


def a_tree(html: str):
    def nodes(node):
        if isinstance(node, Tag):
            return (node.name, list(node.attrs.items()), [nodes(child) for child in node.contents])
        return (type(node).__name__, str(node))

    try:
        return nodes(scraper.parse_page(html))
    except scraper._PageTooLargeError:
        return "refused"
    except (ParserRejectedMarkup, ValueError) as error:
        return type(error).__name__


def tags_shown_alone_answer_as_on_the_whole_page(generator: random.Random, rounds: int) -> bool:
    """
    _LinearHTMLParser, shown each tag through windows of a few characters (_TAG_WINDOWS
    patched), answers as html.parser answers on the whole page for a tag that ends within the
    largest window (where it ends, and what it reports), and refuses the others; and a page
    read so is read as it is with no windows.
    """
    for _ in range(rounds):
        text = generator.choice(START_TAG_OPENINGS) + "".join(
            generator.choice(TAG_PIECES) for _ in range(generator.randint(0, 30))
        )
        whole = HTMLParser(convert_charrefs=False)
        whole.rawdata = text
        stock = answer(whole.check_for_whole_start_tag, 0)
        windows = windows_around(generator, stock, 2)
        parser = a_linear_parser(text)
        with patch.object(scraper, "_TAG_WINDOWS", windows):
            got = answer(parser.check_for_whole_start_tag, 0)
        assert parser.rawdata is text
        assert got == as_shown_alone(stock, len(text), windows[-1]), (text, windows, stock, got)
    for _ in range(rounds):
        text = generator.choice(END_TAG_OPENINGS) + "".join(
            generator.choice(TAG_PIECES) for _ in range(generator.randint(0, 30))
        )
        cdata = generator.choice([None, None, "script", "a", "title"])
        whole = EndTagReader(text, cdata)
        stock = answer(whole.parse_endtag, 0)
        windows = windows_around(generator, stock, 3)
        parser = a_linear_parser(text, RecordingLinearParser, cdata)
        with patch.object(scraper, "_TAG_WINDOWS", windows):
            got = answer(parser.parse_endtag, 0)
        assert parser.rawdata is text
        assert got == as_shown_alone(stock, len(text), windows[-1]), (text, windows, cdata, stock, got)
        assert parser.calls == (whole.calls if got != "refused" else []), (text, windows, parser.calls)
    for _ in range(rounds // 3):
        html = "".join(generator.choice(PAGE_PIECES) for _ in range(generator.randint(1, 60)))
        with patch.object(scraper, "_TAG_WINDOWS", (10**9,)):
            read_whole = a_tree(html)
        with patch.object(scraper, "_TAG_WINDOWS", tuple(sorted(generator.sample(range(3, 60), 3)))):
            read_alone = a_tree(html)
        assert read_alone in (read_whole, "refused"), html
    return True


class TestBoundedWork:
    @pytest.mark.parametrize(("selector", "then"), HOSTILE_SELECTORS, ids=HOSTILE_SELECTOR_IDS)
    @pytest.mark.parametrize(
        "page",
        ["the-byte-cap", "one-attribute-too-many", "names-over-their-bound", "names-not-all-ascii"],
    )
    def test_a_page_beyond_the_attribute_or_name_bounds_is_refused_at_once(self, page, selector, then):
        if page == "the-byte-cap":  # one start tag of about 537,000 attributes: longer than a tag may be
            html = one_element_of_size(PAGE_BYTES - 64, then)
        elif page == "one-attribute-too-many":  # 229,000 characters of names: within their bound
            html = one_element_with_attributes(PAGE_ATTRIBUTES, then)
        elif page == "names-over-their-bound":  # no attribute but class
            html = distinct_long_tag_names(PAGE_NAME_CHARACTERS + 1) + one_element_with_attributes(1, then)
        else:  # 399 KiB of names, within the bound of all names, none all ASCII (17,024 elements)
            html = distinct_tag_names_not_all_ascii(PAGE_NAME_CHARACTERS - 1024) + one_element_with_attributes(1, then)
        assert len(html.encode()) <= scraper.MAX_PAGE_BYTES
        config = {"price_selector": selector, "out_of_stock_selector": selector}

        started = time.thread_time()
        with pytest.raises(scraper.ScrapeError) as refused:
            CompetitorScraperService()._read_page_now(html, config)

        assert str(refused.value) == scraper.PAGE_TOO_LARGE
        assert time.thread_time() - started < 5.0  # a fraction of a second

    @pytest.mark.parametrize("config", [ATTRIBUTE_CHAINS, CLASS_CHAINS], ids=["attribute-selectors", "classes"])
    @pytest.mark.parametrize("words", ["the-byte-cap", "one-word-too-many"])
    def test_a_class_list_beyond_the_word_bound_is_refused_at_once(self, words, config):
        # One element whose class attribute fills the page (2.1 million words): soupsieve 2.8.3
        # copied it on every walk past it, 15 s of CPU with these selectors. Its tag is longer
        # than a tag may be; the class list of one word too many is not.
        if words == "the-byte-cap":
            html = one_class_list((PAGE_BYTES - 1024) // 2)
        else:
            html = one_class_list(PAGE_LIST_WORDS + 1)
        assert len(html.encode()) <= scraper.MAX_PAGE_BYTES

        started = time.thread_time()
        with pytest.raises(scraper.ScrapeError) as refused:
            CompetitorScraperService()._read_page_now(html, config)

        assert str(refused.value) == scraper.PAGE_TOO_LARGE
        assert time.thread_time() - started < 5.0  # 0.02 s for the 4 MiB page

    @pytest.mark.parametrize("config", [ATTRIBUTE_CHAINS, CLASS_CHAINS], ids=["attribute-selectors", "classes"])
    def test_a_class_list_as_long_as_the_word_bound_allows_is_read_within_a_few_seconds(self, config):
        # About 0.3 s of CPU with soupsieve 2.8.3 and 0.03 s with 4.1.4, on an idle machine.
        html = one_class_list(PAGE_LIST_WORDS)

        started = time.thread_time()
        price, raw, available, _currency = CompetitorScraperService()._read_page_now(html, config)

        assert time.thread_time() - started < 10.0
        assert (price, raw, available) == (None, "m", True)  # the chains need nested elements

    @pytest.mark.parametrize(
        ("where", "position"),
        [
            ("tag-names", "end"),
            ("tag-names", "middle"),
            ("tag-names", "one"),
            ("attribute-names", "end"),
            ("attribute-names", "middle"),
            ("attribute-names", "start"),  # a tag's name starts with an ASCII letter
            ("attribute-names", "first"),
            ("attribute-names", "one"),
        ],
    )
    def test_names_not_all_ascii_as_long_in_all_as_their_bound_allows_are_read_and_one_character_more_is_refused(
        self, where, position
    ):
        # soupsieve 4 lowers a name that is not all ASCII a character at a time, once in each
        # pass over the page: 400 KiB of them (within the bound of all names) added 1 s of CPU
        # to the costliest page. Such a name counts whole, wherever its characters that are
        # not ASCII are, one of them as all, as html.parser reports it (lowered); ASCII names
        # do not count, however many.
        ascii_names = "<div " + " ".join(f"a{i:x}".ljust(16, "q") for i in range(4096)) + ">"

        def nth_name(i: int) -> str:  # 128 characters: all but four of them not ASCII, or only one
            number = f"{i:03x}"
            return {
                "end": "X" + number + "É" * 124,
                "middle": "X" + "É" * 62 + number + "É" * 62,
                "start": "É" * 124 + "X" + number,
                "first": "É" + "X" + number + "q" * 123,
                "one": "X" + number + "q" * 123 + "É",
            }[position]

        def page(extra: int) -> str:  # 128 such names, the last one longer
            names = [nth_name(i) for i in range(PAGE_NON_ASCII_NAME_CHARACTERS // 128)]
            names[-1] += "é" * extra
            if where == "tag-names":
                return ascii_names + "".join(f"<{name}>t" for name in names) + "<p>$45.00</p></div>"
            return ascii_names + "<b " + " ".join(names) + ">$45.00</b></div>"

        soup = scraper.parse_page(page(0))
        found = soup.find_all(True)[1:-1] if where == "tag-names" else list(soup.b.attrs)
        assert len(found) == PAGE_NON_ASCII_NAME_CHARACTERS // 128
        names = [element.name for element in found] if where == "tag-names" else found
        assert sum(map(len, names)) == PAGE_NON_ASCII_NAME_CHARACTERS
        assert names[0] == nth_name(0).lower()  # as html.parser reports it
        assert (soup.p if where == "tag-names" else soup.b).string == "$45.00"
        with pytest.raises(scraper._PageTooLargeError):
            scraper.parse_page(page(1))

    def test_a_page_with_more_elements_or_events_than_the_bounds_allow_is_refused(self):
        within = "<i></i>" * PAGE_ELEMENTS
        elements = len(scraper.parse_page(within).find_all("i"))
        assert elements == PAGE_ELEMENTS
        with pytest.raises(scraper._PageTooLargeError):
            scraper.parse_page(within + "<i></i>")
        events = "<i>" + "<!---->" * (PAGE_EVENTS - 1)
        scraper.parse_page(events)
        with pytest.raises(scraper._PageTooLargeError):
            scraper.parse_page(events + "<!---->")

    def test_nameless_end_tags_are_parser_events(self):
        # html.parser reads "</>" and reports it to no handler: 4 MiB of them were read whole
        # (3.5 s of CPU) as no event at all.
        within = "<i>" + "</>" * (PAGE_EVENTS - 1)
        scraper.parse_page(within)
        with pytest.raises(scraper._PageTooLargeError):
            scraper.parse_page(within + "</>")

    def test_a_page_of_nameless_end_tags_is_refused_at_once(self):
        started = time.thread_time()
        with pytest.raises(scraper.ScrapeError) as refused:
            CompetitorScraperService()._read_page_now("</>" * (PAGE_BYTES // 3), {})
        assert str(refused.value) == scraper.PAGE_TOO_LARGE
        assert time.thread_time() - started < 5.0  # about 0.3 s: refused after MAX_PAGE_EVENTS of them

    @pytest.mark.parametrize("then", ["", "<p>" + "t" * TAG_CHARACTERS + "</p>"], ids=["at-the-end", "mid-page"])
    @pytest.mark.parametrize("quote", ['"', "'", ""], ids=["double-quoted", "single-quoted", "unquoted"])
    def test_a_start_tag_as_long_as_the_bound_allows_is_read_and_a_longer_one_refused(self, quote, then):
        def tag(length: int) -> str:
            return f"<b v={quote}" + "x" * (length - 6 - 2 * len(quote)) + f"{quote}>"

        assert len(tag(TAG_CHARACTERS)) == TAG_CHARACTERS
        soup = scraper.parse_page(tag(TAG_CHARACTERS) + "$45.00</b>" + then)
        assert len(soup.b["v"]) == TAG_CHARACTERS - 6 - 2 * len(quote)
        assert soup.b.string == "$45.00"
        with pytest.raises(scraper._PageTooLargeError):
            scraper.parse_page(tag(TAG_CHARACTERS + 1) + "$45.00</b>" + then)

    @pytest.mark.parametrize("quote", ['"', "'"], ids=["double-quoted", "single-quoted"])
    def test_a_start_tag_with_a_quoted_gt_near_its_start_is_bounded_like_any_other(self, quote):
        # The ">" in the value is within the first window, after a quote: html.parser reads on
        # to the value's end, so the tag is shown through the windows, and one longer than a
        # tag may be is refused.
        def page(length: int) -> str:
            return f"<p>t</p><b v={quote}>" + "x" * (length - 9) + f"{quote}>$45.00</b><p>u</p>"

        soup = scraper.parse_page(page(TAG_CHARACTERS))
        assert soup.b["v"] == ">" + "x" * (TAG_CHARACTERS - 9)
        assert soup.b.string == "$45.00"
        with pytest.raises(scraper._PageTooLargeError):
            scraper.parse_page(page(TAG_CHARACTERS + 1))

    @pytest.mark.parametrize("quote", ['"', "'", ""], ids=["double-quoted", "single-quoted", "unquoted"])
    def test_a_start_tag_cut_short_at_the_end_of_the_page_is_dropped_up_to_the_tag_bound(self, quote):
        # One the page ends in, as long as a tag may be, is html.parser's to answer (not ended:
        # dropped at the end of the page); one character longer is refused.
        cut = f"<b v={quote}" + "x" * (TAG_CHARACTERS - 5 - len(quote))
        assert len(cut) == TAG_CHARACTERS
        soup = scraper.parse_page("<p>t</p>" + cut)
        assert soup.p.string == "t"
        assert soup.b is None
        with pytest.raises(scraper._PageTooLargeError):
            scraper.parse_page("<p>t</p>" + cut + "x")

    def test_a_start_tag_ended_by_the_character_after_it_is_read_up_to_the_tag_bound(self):
        # html.parser without CPython's fix ends a start tag whose name runs into a NUL at the
        # NUL, having read it: a tag as long as a tag may be so ended is read (as text) as on
        # the whole page, which takes the character after the tag's last one. With the fix,
        # the name goes on through the NUL to the next ">": longer than a tag may be, refused.
        html = "<p>t</p><a" + "b" * (TAG_CHARACTERS - 2) + "\x00<p>u</p>" + "w" * TAG_CHARACTERS
        if hasattr(html_parser_module, "locatetagend"):  # the fix (gh-135462)
            with pytest.raises(scraper._PageTooLargeError):
                scraper.parse_page(html)
        else:
            soup = scraper.parse_page(html)
            assert [p.string for p in soup.find_all("p")] == ["t", "u"]
            assert soup.decode() == BeautifulSoup(html, "html.parser").decode()

    @pytest.mark.parametrize(
        ("characters", "read"),
        [(300 * 1024, True), (END_TAG_CHARACTERS + 1, False), (TAG_CHARACTERS + 1, False)],
        ids=["within-the-bounds", "beyond-the-end-tag-characters", "longer-than-a-tag"],
    )
    def test_an_end_tag_is_read_within_the_bounds_and_refused_beyond_them(self, characters, read):
        # html.parser with CPython's fix reads what follows an end tag's name with the regular
        # expression of start tags: one end tag of 4 MiB of one-letter attributes took 1 s.
        html = "<b>t</b" + " " * (characters - 4) + "><p>" + "t" * TAG_CHARACTERS + "</p>"
        if read:
            soup = scraper.parse_page(html)
            assert soup.b.string == "t"
            assert soup.p.parent is not soup.b
        else:
            with pytest.raises(scraper._PageTooLargeError):
                scraper.parse_page(html)

    def test_references_in_start_tags_beyond_their_bound_are_refused(self):
        # html.parser decodes every reference in an attribute value, a few microseconds each: a
        # million "&#9;" in one value of one element (4 MiB) took 2.6 s of CPU.
        within = '<b v="' + "&amp;" * (TAG_REFERENCES - 1) + '">t</b><i v="&amp;">t</i>'
        soup = scraper.parse_page(within)
        assert soup.b["v"] == "&" * (TAG_REFERENCES - 1)
        assert soup.i["v"] == "&"
        with pytest.raises(scraper._PageTooLargeError):
            scraper.parse_page(within + "<i v='&'>")  # each "&", a reference or not
        assert scraper.parse_page(within + "</i a='&'>&amp;").i is not None  # in end tags and text they do not count

    def test_an_ampersand_right_after_a_start_tag_is_not_one_of_its_references(self):
        # The "&" of a start tag are those between its "<" and its ">": with the text after
        # it, the page holds as many in start tags as allowed, and is read.
        within = '<b v="' + "&amp;" * (TAG_REFERENCES - 1) + '">t</b><i v="&amp;">&amp;</i>'
        soup = scraper.parse_page(within)
        assert (soup.i["v"], soup.i.string) == ("&", "&")

    def test_end_tags_as_long_in_all_as_their_bound_allows_are_read_and_one_character_more_is_refused(self):
        def page(characters: int) -> str:  # of end tags: "</p>", 1,000 "</i>" and one long "</b ... >"
            long = characters - len("</p>") - 1000 * len("</i>")
            return "<p>t</p>" + "<i></i>" * 1000 + "<b>u</b" + " " * (long - 4) + ">"

        soup = scraper.parse_page(page(END_TAG_CHARACTERS))
        assert (soup.p.string, soup.b.string, len(soup.find_all("i"))) == ("t", "u", 1000)
        with pytest.raises(scraper._PageTooLargeError):
            scraper.parse_page(page(END_TAG_CHARACTERS + 1))

    def test_a_bogus_comment_is_not_counted_as_end_tag_characters(self):
        # "</1...>" is a comment to html.parser (no letter after "</"), not an end tag.
        soup = scraper.parse_page("<p>t</p></1" + "x" * (END_TAG_CHARACTERS + 1024) + "><p>u</p>")
        assert [p.string for p in soup.find_all("p")] == ["t", "u"]

    def test_a_quote_right_after_the_characters_shown_closes_a_value_as_on_the_whole_page(self):
        # A start tag is shown through the first window with one character more (2 KiB + 1):
        # the quote right after them is one the page holds further on. Without it, the value
        # '"x>' left open would be read as ending the tag at its ">".
        shown = 2 * 1024 + 1  # the first of _TAG_WINDOWS, written out
        html = '<a b= "x>' + "y" * (shown - 9) + '">t</a>'
        assert html.index('"', 7) == shown
        soup = scraper.parse_page(html)
        assert soup.a["b"] == "x>" + "y" * (shown - 9)
        assert soup.decode() == BeautifulSoup(html, "html.parser").decode()

    def test_the_quotes_are_looked_for_again_in_each_text_html_parser_parses(self):
        # html.parser without CPython's fix stops after an "&#" that is no reference, and the
        # parse goes on in close() from a new text: the quotes after a tag are that text's, not
        # the first one's (which would show a '"' after every window of the open value '"x>',
        # and refuse the page). With the fix, the page is parsed once.
        html = (
            '<b v="t">x</b>'  # a tag shown through the windows: the quotes of the first text are found
            + "z" * (TAG_CHARACTERS + 1024)
            + "&#q;"
            + '<a b= "x>'
            + "y" * 100
            + "</a>"
            + "w" * (TAG_CHARACTERS + 1024)
        )
        soup = scraper.parse_page(html)
        assert soup.a is not None
        assert soup.a.get_text().startswith("y" * 100)

    def test_only_a_tag_that_ends_within_the_first_window_is_read_on_the_page_as_it_is(self):
        # Any other is shown through the windows: html.parser is never asked to look further
        # than one of them for a ">" (with the largest window instead of the first, 45,000
        # "<a" + NUL then 400 KiB of text took about 0.8 s of CPU instead of 0.3 s on 3.13.0).
        shown = []
        tag_alone = scraper._LinearHTMLParser._tag_alone

        def recording(parser, stock, i, characters):
            shown.append(characters)
            return tag_alone(parser, stock, i, characters)

        with (
            patch.object(scraper, "_TAG_WINDOWS", (16, 64, TAG_CHARACTERS)),
            patch.object(scraper._LinearHTMLParser, "_tag_alone", recording),
        ):
            soup = scraper.parse_page("<p>t</p><b " + "c " * 20 + ">u</b><i>" + "w" * 100 + "</i>")
        assert (soup.p.string, soup.b.string, soup.i.string) == ("t", "u", "w" * 100)
        assert shown == [17, 65]  # the <b>: not ended within 16 + 1 characters, then within 64 + 1

    def test_the_content_of_a_meta_content_type_is_kept_as_it_is(self):
        # Beautiful Soup's HTML tree builder would make it a value it can write out in another
        # encoding, with a regular expression that is quadratic in a value of newlines, in one
        # call that holds the GIL: 32 KB took 5 s of CPU (64 KB, 22 s).
        html = '<meta http-equiv="Content-Type" content="' + "\n" * 32 * 1024 + '"><p class="price">$10.00</p>'
        assert type(scraper.parse_page('<meta http-equiv="content-type" content="x">').meta["content"]) is str

        started = time.thread_time()
        price, raw, available, _currency = CompetitorScraperService()._read_page_now(html, {})

        assert time.thread_time() - started < 0.5
        assert (price, raw, available) == (Decimal("10.00"), "$10.00", True)

    @pytest.mark.parametrize(
        "html",
        [
            "<a" + " a" * (PAGE_BYTES // 2 - 8) + ">",
            '<a b="x"' + " a" * (PAGE_BYTES // 2 - 8) + ">",
            "<a></a" + " a" * (PAGE_BYTES // 2 - 8) + ">",
            '<p>t</p><a b="' + "x" * (PAGE_BYTES - 64),
            "<p>" * 100 + '<a b="x" c=\'' + "y" * (PAGE_BYTES - 1024),
        ],
        ids=["start-tag", "start-tag-after-a-quoted-value", "end-tag", "value-never-closed", "after-other-tags"],
    )
    def test_html_parser_reads_no_more_of_the_page_for_the_end_of_a_tag_than_a_tag_may_hold(self, html):
        # The end of a tag is found with one call of a regular expression, which holds the GIL
        # (the event loop waits as long): 1.5 s for a start tag of 4 MiB of one-letter
        # attributes, 1 s for such an end tag (html.parser with CPython's fix).
        with tag_patterns_recorded() as recorders, pytest.raises(scraper._PageTooLargeError):
            scraper.parse_page(html)
        assert recorders
        assert max(recorder.farthest for recorder in recorders) <= TAG_CHARACTERS + 3

    @pytest.mark.parametrize("seed", range(3))
    def test_html_parser_shown_a_tag_alone_answers_as_on_the_whole_page(self, seed):
        # With windows of a few characters, so that tags of every kind run past them.
        generator = random.Random(20261204 + seed)
        assert tags_shown_alone_answer_as_on_the_whole_page(generator, rounds=3_000)

    @pytest.mark.parametrize(("selector", "then"), HOSTILE_SELECTORS, ids=HOSTILE_SELECTOR_IDS)
    def test_selectors_testing_more_than_the_bounds_allow_are_refused_at_once(self, selector, then):
        html = one_element_with_attributes(PAGE_ATTRIBUTES - 1, then)  # as many attributes as allowed
        soup = scraper.parse_page(html)

        started = time.thread_time()
        with pytest.raises(scraper.ScrapeError, match="selector"):
            scraper._select_configured(soup, selector)
        assert time.thread_time() - started < 0.5

        for key in ("price_selector", "out_of_stock_selector"):
            with pytest.raises(scraper.ScrapeError) as refused:
                CompetitorScraperService()._read_page_now(html, {key: selector})
            assert str(refused.value) == scraper.SELECTOR_UNUSABLE

    @pytest.mark.parametrize(
        ("beyond", "within"),
        [
            ("a b c d e", "a b c e"),  # one compound too many
            ("a.b.c [d][e][x]", "a.b.c [d][e]"),  # one #id, .class or [attribute] selector too many
            (  # one character of attribute selector too many
                '[x^="' + "y" * (ATTRIBUTE_SELECTOR_CHARACTERS - 6) + '"]',
                '[x^="' + "y" * (ATTRIBUTE_SELECTOR_CHARACTERS - 7) + '"]',
            ),
        ],
        ids=["compounds", "simple-selectors", "attribute-selector-characters"],
    )
    def test_a_configured_selector_one_beyond_a_bound_is_not_used(self, beyond, within):
        soup = scraper.parse_page("<a class='b c'><b d e x='" + "y" * 50 + "'><c><d><e>$45.00</e></d></c></b></a>")
        with pytest.raises(scraper.ScrapeError, match="selector"):
            scraper._select_configured(soup, beyond)
        assert soup.select_one(beyond) is not None  # what soupsieve would have found
        assert scraper._select_configured(soup, within) is not None

    def test_values_compared_whatever_their_case_are_lowered_no_more_than_once_for_each_configured_selector(self):
        # Values as long as a tag may be, none all ASCII, in a page as long as allowed (1 byte
        # a character in windows-1252): soupsieve 4 lowers a value a character at a time for
        # each attribute selector that compares it whatever the case, on every element. Four
        # in each configured selector lowered them 8 times (2.4 s of CPU more than the
        # costliest page): refused, before any is tried. One each: read (about 1.4 s).
        value = "€" * (TAG_CHARACTERS - 64)
        html = "<div>" + "".join(f'<b v="{value}">$</b>' for _ in range(8)) + "</div>"
        assert len(html.encode("cp1252")) <= scraper.MAX_PAGE_BYTES
        four = '[v^="€" i][v^="€" i][v^="€" i][v^="€x" i]'
        first, second = ("*=", "$=") if soupsieve.__version_info__ >= (4,) else ("^=", "|=")  # see the_costliest_page
        one_each = {"price_selector": f'[v{first}"€x" i]', "out_of_stock_selector": f'[v{second}"x€" i]'}

        for key in ("price_selector", "out_of_stock_selector"):
            started = time.thread_time()
            if soupsieve.__version_info__ >= (4,):
                with pytest.raises(scraper.ScrapeError) as refused:
                    CompetitorScraperService()._read_page_now(html, {key: four})
                assert str(refused.value) == scraper.SELECTOR_UNUSABLE
            else:  # soupsieve before 4.0 lowers no value: used (it finds nothing)
                CompetitorScraperService()._read_page_now(html, {key: four})
            assert time.thread_time() - started < 2.0  # the page is parsed (0.03 s), no value lowered

        started = time.thread_time()
        price, _raw, available, _currency = CompetitorScraperService()._read_page_now(html, one_each)
        assert time.thread_time() - started < 8.0
        assert (price, available) == (None, True)

    def test_the_costliest_configured_selectors_within_the_bounds_are_read_within_a_few_seconds(self):
        # One element carrying as many attributes as allowed, the ones tested last: each of the
        # 4 compounds of each selector walks through all of them, and so does the common
        # '[itemprop="price"]' (0.6 s of CPU with soupsieve 4.1.4 and with 2.8.3, on an idle
        # machine; with the bounds as they were, 8 compounds and 100,000 attributes, 2.4 s and 3.6 s).
        tested = [f"{kind}{k}" for kind in "zy" for k in range(SELECTOR_COMPOUNDS)]
        html = one_element_with_attributes(PAGE_ATTRIBUTES - len(tested) - 1, " ".join(tested) + " itemprop=x")

        started = time.thread_time()
        price, _raw, available, _currency = CompetitorScraperService()._read_page_now(html, ATTRIBUTE_CHAINS)

        assert time.thread_time() - started < 10.0
        assert (price, available) == (None, True)  # a chain of descendants needs more than one element

    def test_distinct_long_names_within_their_bound_are_read_within_a_few_seconds(self):
        # soupsieve 2.8.3 lowers every name it compares, a character at a time: 400 KiB of
        # distinct 80-character tag names and 8 compounds configured took 0.8 s of CPU (0.15 s
        # with no configuration); with 4.1.4, 0.3 s (0.2 s), on an idle machine.
        html = distinct_long_tag_names(PAGE_NAME_CHARACTERS - 1024)
        classes = " ".join(f".c{k}" for k in range(SELECTOR_COMPOUNDS))
        config = {"price_selector": classes, "out_of_stock_selector": classes.replace(".", "*.")}

        started = time.thread_time()
        price, _raw, available, _currency = CompetitorScraperService()._read_page_now(html, config)

        assert time.thread_time() - started < 10.0
        assert (price, available) == (None, False)  # the availability selector finds an element

    def test_the_costliest_page_within_all_the_bounds_at_once_is_read_within_a_few_seconds(self):
        # See the_costliest_page: about 4 s of CPU with either soupsieve (4.0 s with 4.1.4 and
        # 3.7 s with 2.8.3; with 4.1.4, 3 s when its values were all ASCII, and 3.7 s when its
        # tag names were of one letter and its names all ASCII). With the bounds as they
        # were (2.5 times higher, 8 compounds), a page like it took 10.6 s and 23.5 s (the
        # verifier's, with a class list of 2 million words); with four attribute selectors
        # compared whatever the case in each configured selector, 5.5 s with soupsieve 4.1.4.
        html, config = the_costliest_page()
        assert len(html.encode()) <= scraper.MAX_PAGE_BYTES

        started = time.thread_time()
        price, raw, available, _currency = CompetitorScraperService()._read_page_now(html, config)

        assert time.thread_time() - started < 20.0
        assert (price, raw, available) == (None, "m", True)  # read, within every bound
