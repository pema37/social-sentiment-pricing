"""
HTTP-level tests for the public prospect audit routes
(api/v1/routes/prospect_audit.py).

Both endpoints answered HTTP 500 on every single call for months and no test
noticed, because nothing exercised them through the framework: the handlers
were only reachable via slowapi's decorator, FastAPI's body parsing and
Starlette's response building, and each of those layers hid a bug.

  * slowapi looks the request up by the parameter name `request`; the routes
    had given that name to the Pydantic body.
  * the PDF generator raised on any character outside Latin-1 and returned a
    bytearray, which Starlette's Response rejects.
  * the company name went into the Content-Disposition header unescaped.

So these tests go through a real app, the real rate limiter and real responses.
Only the two outbound calls are replaced: the CRM lead capture by a mock, and,
for the store fetch, the network underneath the service's own HTTP client (the
`remote_store` fixture), so that what a remote host answers reaches the real
fetching and parsing code.
"""

import asyncio
import codecs
import http.cookiejar
import importlib.util
import json
import re
import socket
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import idna
import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from slowapi.errors import RateLimitExceeded

import core.safe_fetch as safe_fetch
from tests.test_audit_pdf_generator import drawn_text

BACKEND_DIR = Path(__file__).resolve().parents[1]
ROUTES_FILE = BACKEND_DIR / "api" / "v1" / "routes" / "prospect_audit.py"

AUDIT = "/api/v1/prospect/audit"
AUDIT_PDF = "/api/v1/prospect/audit/pdf"

PRODUCTS = [
    {"name": "Blue Widget", "price": "19.99"},
    {"name": "Blue Widget Pro", "price": "49.99"},
    {"name": "Blue Widget Mini", "price": "9.99"},
]
MAX_ERRORS_REPORTED = 25  # core/exception_handlers.py
PDF_BODY = {"email": "lead@example.com", "company_name": "Acme Co", "products": PRODUCTS}
SAFE_DISPOSITION = re.compile(r'^attachment; filename="pricing-audit-[a-z0-9]+(-[a-z0-9]+)*\.pdf"$')

# What the two routes answer when a store URL yields no products, whatever the reason.
EMPTY_TEASER = {
    "total_products_found": 0,
    "products_with_market_data": 0,
    "currency": None,
    "estimated_monthly_impact": "0",
    "products_overpriced": 0,
    "products_underpriced": 0,
    "avg_gap_percent": None,
    "top_products": [],
    "remaining_products_count": 0,
    "assumed_daily_units": 3,
}
NO_PRODUCTS = {"detail": "Could not fetch products from the provided store URL."}

SHOP = "https://shop.example"  # the one public host `remote_store` knows
GOOD_ROW = {"title": "Good Product", "variants": [{"price": "10.00", "sku": "GOOD-1"}]}


@pytest.fixture(scope="module")
def routes():
    """
    The route module, loaded straight from its file.

    Importing it as `api.v1.routes.prospect_audit` would first execute the package
    __init__, which imports every router in the application. This file needs only
    this one module, and loading it under a private name keeps its rate-limit
    registrations separate from the real app's.
    """
    spec = importlib.util.spec_from_file_location("prospect_audit_routes_under_test", ROUTES_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def client(routes):
    from core.exception_handlers import validation_exception_handler
    from core.rate_limit import rate_limit_exceeded_handler
    from core.request_body import BodyLimitMiddleware

    app = FastAPI()
    app.state.limiter = routes.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)  # as main.py does
    app.add_middleware(BodyLimitMiddleware)
    app.include_router(routes.router, prefix="/api/v1")

    routes.limiter.reset()  # every test starts with an empty rate-limit window
    with patch.object(routes, "capture_lead", new=AsyncMock(return_value=True)) as capture_lead:
        test_client = TestClient(app, raise_server_exceptions=False)
        test_client.capture_lead = capture_lead
        yield test_client
    routes.limiter.reset()


class RemoteStore:
    """What the internet answers when the service fetches a store's /products.json."""

    def __init__(self):
        self.body: str | bytes = '{"products": []}'
        self.pages: dict[str, str] = {}  # of other paths
        self.delay = 0.0  # seconds before the answer
        self.urls: list[str] = []
        self.addresses: list[str] = []
        self.lookups: list[str] = []

    def serve(self, *products) -> None:
        self.body = json.dumps({"products": list(products)})

    async def answer(self, request: httpx.Request) -> httpx.Response:
        # The request goes out to the address that was checked; its Host header names the store.
        self.urls.append(f"{request.url.scheme}://{request.headers['host']}{request.url.raw_path.decode('ascii')}")
        self.addresses.append(request.url.host)
        if self.delay:
            await asyncio.sleep(self.delay)
        return httpx.Response(200, content=self.pages.get(request.url.path, self.body))

    def getaddrinfo(self, host, *args, **kwargs):
        self.lookups.append(host)
        if host == "shop.example":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        raise socket.gaierror(f"no such host: {host}")


@pytest.fixture
def remote_store():
    """
    The network underneath the store fetch.

    The service still runs its own code, through core.safe_fetch: its own client, the
    DNS check and the pinning to the checked address. Only what opens connections is an
    httpx.MockTransport, and names are resolved from a table (shop.example is public,
    nothing else resolves). Nothing leaves the process.
    """
    store = RemoteStore()

    with (
        patch("core.safe_fetch._wire_transport", side_effect=lambda verify: httpx.MockTransport(store.answer)),
        patch("core.url_validation.socket.getaddrinfo", side_effect=store.getaddrinfo),
    ):
        yield store


def post_json(client, path: str, raw_body: str):
    """POST a body exactly as written (json= would re-serialise it: 1e27 would be sent as 1e+27)."""
    return client.post(path, content=raw_body, headers={"Content-Type": "application/json"})


# ---------------------------------------------------------------------------
# POST /prospect/audit
# ---------------------------------------------------------------------------


class TestAuditTeaser:
    def test_products_return_a_teaser(self, client):
        response = client.post("/api/v1/prospect/audit", json={"products": PRODUCTS})

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["total_products_found"] == 3
        assert body["assumed_daily_units"] == 3
        assert len(body["top_products"]) == 3

    def test_body_is_the_bare_model_not_wrapped_in_a_key(self, client):
        """The frontend posts {store_url|products}; renaming the handler parameter must not change that."""
        wrapped = client.post("/api/v1/prospect/audit", json={"payload": {"products": PRODUCTS}})

        assert wrapped.status_code == 422  # neither store_url nor products at the top level

    def test_missing_input_is_a_422(self, client):
        response = client.post("/api/v1/prospect/audit", json={})

        assert response.status_code == 422
        assert "store_url" in response.text

    def test_too_many_products_are_rejected(self, client):
        rows = [{"name": f"Product {i}", "price": "10.00"} for i in range(1001)]

        response = client.post("/api/v1/prospect/audit", json={"products": rows})

        assert response.status_code == 422

    @pytest.mark.parametrize("price", ["1e27", '"1e27"', "1e9", "100000000.01"])
    def test_absurd_pasted_price_is_a_422_not_a_500(self, client, price):
        """Without an upper bound, 1e27 overflowed Decimal.quantize() deep inside the analysis."""
        response = post_json(client, AUDIT, f'{{"products": [{{"name": "a", "price": {price}}}]}}')

        assert response.status_code == 422, response.text
        assert [(error["type"], error["loc"]) for error in response.json()["detail"]] == [
            ("less_than_equal", ["body", "products", 0, "price"])
        ]

    def test_largest_pasted_price_is_still_accepted(self, client):
        rows = [{"name": "Yacht", "price": 100000000}, {"name": "Dinghy", "price": "950.00"}]

        response = client.post(AUDIT, json={"products": rows})

        assert response.status_code == 200, response.text
        assert response.json()["total_products_found"] == 2

    def test_rate_limit_is_enforced(self, client):
        """10/minute: proves the limiter really wraps the handler (and can find the request)."""
        statuses = [client.post("/api/v1/prospect/audit", json={"products": PRODUCTS}).status_code for _ in range(11)]

        assert statuses == [200] * 10 + [429]

    def test_internal_store_url_is_not_fetched(self, client, remote_store):
        remote_store.serve(GOOD_ROW)

        response = client.post("/api/v1/prospect/audit", json={"store_url": "http://169.254.169.254"})

        assert response.status_code == 200
        assert response.json()["total_products_found"] == 0
        assert remote_store.urls == []

    def test_public_store_url_is_fetched(self, client, remote_store):
        remote_store.serve(GOOD_ROW)

        response = client.post("/api/v1/prospect/audit", json={"store_url": "shop.example"})

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["store_name"] == "Shop"
        assert body["total_products_found"] == 1
        assert body["top_products"][0]["name"] == "Good Product"
        assert body["top_products"][0]["sku"] == "GOOD-1"
        assert remote_store.urls == ["https://shop.example/products.json?limit=250"]
        assert remote_store.lookups == ["shop.example"]
        assert remote_store.addresses == ["93.184.216.34"]  # connected where the check said, no second lookup


# ---------------------------------------------------------------------------
# POST /prospect/audit/pdf
# ---------------------------------------------------------------------------


class TestAuditPdf:
    def test_returns_a_pdf_and_captures_the_lead(self, client):
        response = client.post("/api/v1/prospect/audit/pdf", json=PDF_BODY)

        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "application/pdf"
        assert response.content.startswith(b"%PDF-")
        said = "Estimated pricing gap over 30 days, assuming 3 sales a day of each product"
        assert said in drawn_text(response.content)
        assert response.headers["content-disposition"] == 'attachment; filename="pricing-audit-acme-co.pdf"'
        client.capture_lead.assert_awaited_once()
        assert client.capture_lead.await_args.kwargs["email"] == "lead@example.com"

    def test_counts_at_most_all_assumed_sales_as_lost(self, client):
        """BUG-740: at ten times the usual price of the shop, 37 sales a day were lost out of 3."""
        rows = [{"name": "Gold ring", "price": 1000}, *({"name": f"Ring {n}", "price": 10} for n in "abcdefghi")]
        response = client.post("/api/v1/prospect/audit/pdf", json={**PDF_BODY, "products": rows})

        assert response.status_code == 200, response.text
        assert "Lost Revenue: $90,000" in drawn_text(response.content)  # 3 x 1,000 x 30 days

    def test_the_amounts_of_a_store_are_in_its_currency(self, client, remote_store):
        """BUG-687: pounds were shown with a "$"."""
        rows = [{"title": "Gold ring", "handle": "gold-ring", "variants": [{"price": "1000.00"}]}]
        rows += [{"title": f"Ring {name}", "variants": [{"price": "10.00"}]} for name in "abcdefghi"]
        remote_store.serve(*rows)
        variant = {"price": "1000.00", "price_currency": "GBP"}
        remote_store.pages["/products/gold-ring.json"] = json.dumps({"product": {"variants": [variant]}})

        teaser, pdf = audit_both(client, SHOP)

        assert teaser.json()["currency"] == "GBP"
        shown = drawn_text(pdf.content)
        assert "Lost Revenue: 90,000 GBP" in shown
        assert not any("$" in line for line in shown)

    @pytest.mark.parametrize(
        "company_name",
        [
            "Joe\u2019s Caf\u00e9 \u65e5\u672c",  # curly apostrophe, accent, CJK
            "Smith \u2013 Jones",  # en dash
            "\u0141\u00f3d\u017a Sklep",
            "\u20acuro Deals",
            "Rocket \U0001f680 Shop",
            'The "Best" Shop',  # quotes would break out of the quoted filename
            "Line\r\nBreak: injected-header",  # CR/LF must never reach a header
            "\u65e5\u672c\u8a9e",  # nothing ASCII left: falls back to "store"
            "---",
            "",
            None,
            "x" * 255,
        ],
    )
    def test_any_company_name_yields_a_safe_ascii_filename(self, client, company_name):
        """A raw company name in the header used to raise UnicodeEncodeError, i.e. a 500."""
        response = client.post("/api/v1/prospect/audit/pdf", json={**PDF_BODY, "company_name": company_name})

        assert response.status_code == 200, response.text
        disposition = response.headers["content-disposition"]
        assert SAFE_DISPOSITION.match(disposition), disposition
        assert len(disposition) <= len('attachment; filename="pricing-audit-.pdf"') + 30

    def test_product_names_outside_latin1_do_not_break_the_pdf(self, client):
        rows = [
            {"name": "Caf\u00e9 \u201cDeluxe\u201d Grinder\u2122", "price": "89.00"},
            {"name": "\u65e5\u672c\u8a9e\u306e\u5546\u54c1 \U0001f680", "price": "45.00"},
            {"name": "Men\u2019s Jacket \u2014 Navy", "price": "120.00"},
        ]

        response = client.post("/api/v1/prospect/audit/pdf", json={**PDF_BODY, "products": rows})

        assert response.status_code == 200, response.text
        assert response.content.startswith(b"%PDF-")

    def test_all_zero_prices_are_a_422_not_a_500(self, client):
        rows = [{"name": "Free Sample", "price": 0}, {"name": "Giveaway", "price": "0.00"}]

        response = client.post("/api/v1/prospect/audit/pdf", json={**PDF_BODY, "products": rows})

        assert response.status_code == 422
        assert "price" in response.text.lower()

    def test_missing_input_is_a_422(self, client):
        response = client.post("/api/v1/prospect/audit/pdf", json={"email": "lead@example.com"})

        assert response.status_code == 422

    def test_email_is_required(self, client):
        response = client.post("/api/v1/prospect/audit/pdf", json={"products": PRODUCTS})

        assert response.status_code == 422
        client.capture_lead.assert_not_awaited()

    def test_too_many_products_are_rejected(self, client):
        rows = [{"name": f"Product {i}", "price": "10.00"} for i in range(1001)]

        response = client.post("/api/v1/prospect/audit/pdf", json={**PDF_BODY, "products": rows})

        assert response.status_code == 422
        client.capture_lead.assert_not_awaited()

    def test_rate_limit_is_enforced(self, client):
        statuses = [client.post("/api/v1/prospect/audit/pdf", json=PDF_BODY).status_code for _ in range(6)]

        assert statuses == [200] * 5 + [429]

    def test_internal_store_url_is_not_fetched(self, client, remote_store):
        remote_store.serve(GOOD_ROW)

        response = client.post(AUDIT_PDF, json={"email": "lead@example.com", "store_url": "http://169.254.169.254"})

        assert response.status_code == 422
        assert response.json() == NO_PRODUCTS
        assert remote_store.urls == []

    @pytest.mark.parametrize("price", ["1e27", '"1e27"', "1e9", "100000000.01"])
    def test_absurd_pasted_price_is_a_422_not_a_500(self, client, price):
        """Without an upper bound, 1e27 overflowed Decimal.quantize() deep inside the analysis."""
        response = post_json(
            client, AUDIT_PDF, f'{{"email": "lead@example.com", "products": [{{"name": "a", "price": {price}}}]}}'
        )

        assert response.status_code == 422, response.text
        assert [(error["type"], error["loc"]) for error in response.json()["detail"]] == [
            ("less_than_equal", ["body", "products", 0, "price"])
        ]
        client.capture_lead.assert_not_awaited()

    def test_largest_pasted_price_is_still_accepted(self, client):
        rows = [{"name": "Yacht", "price": 100000000}, {"name": "Dinghy", "price": "950.00"}]

        response = client.post(AUDIT_PDF, json={**PDF_BODY, "products": rows})

        assert response.status_code == 200, response.text
        assert response.content.startswith(b"%PDF-")


# ---------------------------------------------------------------------------
# store_url: neither what the caller types nor what the remote host answers
# may turn into a 500
# ---------------------------------------------------------------------------
#
# Both endpoints are public, and on /audit/pdf the lead has already been pushed
# to the CRM by the time the store is fetched: a 500 there is a captured lead
# who got an error page.


def audit_both(client, store_url: str):
    """The same store URL through both endpoints."""
    teaser = client.post(AUDIT, json={"store_url": store_url})
    pdf = client.post(AUDIT_PDF, json={"email": "lead@example.com", "store_url": store_url})
    return teaser, pdf


def assert_store_without_products(teaser, pdf, *, store_name):
    """Exactly what the routes answer for a store URL that yields nothing."""
    assert teaser.status_code == 200, teaser.text
    body = teaser.json()
    assert body.pop("cta_message")
    assert body == {"store_name": store_name, **EMPTY_TEASER}
    assert pdf.status_code == 422, pdf.text
    assert pdf.json() == NO_PRODUCTS


def assert_only_the_good_product(teaser, pdf):
    assert teaser.status_code == 200, teaser.text
    body = teaser.json()
    assert body["total_products_found"] == 1
    assert [product["name"] for product in body["top_products"]] == ["Good Product"]
    assert pdf.status_code == 200, pdf.text
    assert pdf.content.startswith(b"%PDF-")


def catalogue_with(entry: str) -> str:
    """A /products.json body holding `entry` (raw JSON) followed by one well-formed product."""
    return f'{{"products": [{entry}, {json.dumps(GOOD_ROW)}]}}'


class TestStoreUrlShapes:
    @pytest.mark.parametrize(
        "store_url",
        [
            # URLs the service has always declined: the reference for "unusable"
            "ftp://example.com",
            "x://",
            # malformed brackets, for which urlparse() raises ValueError
            "[",
            "https://[",
            "https://[x]",
            "]",
            "http://[::1",
            "a]b",
        ],
    )
    def test_malformed_url_answers_like_any_other_unusable_url(self, client, remote_store, store_url):
        remote_store.serve(GOOD_ROW)

        teaser, pdf = audit_both(client, store_url)

        assert_store_without_products(teaser, pdf, store_name=None)
        assert remote_store.urls == []
        assert remote_store.lookups == []


class TestStoreAddress:
    def test_a_name_whose_next_answer_is_internal_is_contacted_where_it_was_checked(self, client, remote_store):
        """No second lookup: what the check resolved is what the request connects to."""
        remote_store.serve(GOOD_ROW)
        answers = iter(["93.184.216.34", "127.0.0.1", "127.0.0.1"])

        def rebinding(host, *args, **kwargs):
            remote_store.lookups.append(host)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (next(answers), 0))]

        with patch("core.url_validation.socket.getaddrinfo", side_effect=rebinding):
            response = client.post(AUDIT, json={"store_url": "rebind.example"})

        assert response.status_code == 200, response.text
        assert response.json()["total_products_found"] == 1
        assert remote_store.lookups == ["rebind.example"]
        assert remote_store.addresses == ["93.184.216.34"]
        assert remote_store.urls == ["https://rebind.example/products.json?limit=250"]

    def test_a_name_that_does_not_resolve_is_never_requested(self, client, remote_store):
        remote_store.serve(GOOD_ROW)

        teaser, pdf = audit_both(client, "https://no-such-store.example")

        assert_store_without_products(teaser, pdf, store_name="No-Such-Store")
        assert remote_store.lookups == ["no-such-store.example"] * 2
        assert remote_store.urls == []

    def test_an_internationalised_store_domain_is_fetched_again(self, client, remote_store):
        """Round 1 refused every non-ASCII domain; now it is converted once, as httpx converts it."""
        remote_store.serve(GOOD_ROW)

        def resolver(host, *args, **kwargs):
            remote_store.lookups.append(host)
            if host == "xn--mnchen-shop-thb.de":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
            raise socket.gaierror(f"no such host: {host}")

        with patch("core.url_validation.socket.getaddrinfo", side_effect=resolver):
            response = client.post(AUDIT, json={"store_url": "m\u00fcnchen-shop.de"})

        assert response.status_code == 200, response.text
        assert response.json()["store_name"] == "M\u00fcnchen-Shop"
        assert response.json()["total_products_found"] == 1
        assert remote_store.urls == ["https://xn--mnchen-shop-thb.de/products.json?limit=250"]
        assert remote_store.lookups == ["xn--mnchen-shop-thb.de"]

    def test_a_redirect_to_a_host_no_name_could_have_costs_next_to_nothing(self, client, remote_store):
        """
        httpx reads the Location of a redirect and converts the host it names with the idna
        package, on the event loop, in time quadratic in a label's length. A store answering
        302 to 5,000 different CJK characters (15 KB) held the loop for 17 s through this
        endpoint, with idna 3.11 (newer releases bound the
        cost, so the CPU time alone proves nothing there: what reaches idna is recorded too).
        """
        long_host = "".join(chr(0x4E00 + i) for i in range(5000)) + ".example"
        location = f"http://{long_host}/products.json".encode()

        async def redirecting(request: httpx.Request) -> httpx.Response:
            remote_store.urls.append(f"{request.url.scheme}://{request.headers['host']}{request.url.raw_path.decode()}")
            return httpx.Response(302, headers=[(b"Location", location)])

        remote_store.answer = redirecting
        converted: list[str] = []
        encode, decode = idna.encode, idna.decode

        def recording(convert):
            def record(name, *args, **kwargs):
                converted.append(name)
                return convert(name, *args, **kwargs)

            return record

        with patch("idna.encode", side_effect=recording(encode)), patch("idna.decode", side_effect=recording(decode)):
            started = time.process_time()
            teaser, pdf = audit_both(client, SHOP)
            spent = time.process_time() - started

        assert_store_without_products(teaser, pdf, store_name="Shop")
        assert remote_store.urls == ["https://shop.example/products.json?limit=250"] * 2  # the redirect: not followed
        assert all(len(name) <= 254 for name in converted)  # httpx was never handed the long host
        assert spent < 2.0

    def test_a_store_whose_cookies_no_parser_could_bear_costs_next_to_nothing(self, client, remote_store):
        """
        httpx hands every answer its client gets to the client's cookie jar, on the event
        loop, and http.cookiejar parses a Set-Cookie2 header (when a Set-Cookie header comes
        with it) in time quadratic in its length. A store answering 302, 302 and 200, each
        with a 96 KB one ending in a 4-byte UTF-8 character, held the loop for 8 s a
        request, and the audit still succeeded. The fetch now parses no cookie at all.
        """
        set_cookie2 = b"a," * 47_998 + "\N{GRINNING FACE}".encode()
        next_hop = {"/products.json": "/second.json", "/second.json": "/third.json"}

        async def setting_cookies(request: httpx.Request) -> httpx.Response:
            remote_store.urls.append(f"{request.url.scheme}://{request.headers['host']}{request.url.raw_path.decode()}")
            headers = [(b"Set-Cookie", b"session=remote; Path=/"), (b"Set-Cookie2", set_cookie2)]
            if request.url.path in next_hop:
                return httpx.Response(302, headers=[*headers, (b"Location", next_hop[request.url.path].encode())])
            return httpx.Response(200, headers=headers, json={"products": [GOOD_ROW]})

        remote_store.answer = setting_cookies
        parsed: list[list[str]] = []

        def recording(parse):
            def record(values):
                parsed.append(list(values))
                return parse(values)

            return record

        with (
            patch("http.cookiejar.split_header_words", side_effect=recording(http.cookiejar.split_header_words)),
            patch("http.cookiejar.parse_ns_headers", side_effect=recording(http.cookiejar.parse_ns_headers)),
        ):
            started = time.process_time()
            teaser, pdf = audit_both(client, SHOP)
            spent = time.process_time() - started

        assert_only_the_good_product(teaser, pdf)
        hops = [f"{SHOP}/products.json?limit=250", f"{SHOP}/second.json", f"{SHOP}/third.json"]
        assert remote_store.urls == hops * 2
        assert parsed == []  # no cookie reached http.cookiejar's parsers
        assert spent < 1.0  # two requests, three answers each: 16 s of CPU before

    @pytest.mark.asyncio
    async def test_a_store_whose_redirects_no_parser_could_bear_costs_the_loop_next_to_nothing(
        self, client, remote_store
    ):
        """
        The fetch hands every Location it follows to urllib, which normalises a host part
        that is not ASCII (NFKC) in time quadratic in a run of combining marks: three parses
        a redirect. A store answering 302 three times, with Locations whose userinfo was
        8,160 marks that stand for two each (U+0344, U+0F75), then 200, held the event loop
        6 s a request through either endpoint (7 s with a fourth redirect). Such a Location
        is now refused before urllib parses it.

        The app runs in this test's own event loop (ASGITransport), so that the CPU time of
        this thread is the loop's.
        """
        next_hop = {"/products.json": "/h2", "/h2": "/h3", "/h3": "/h4"}

        async def redirecting(request: httpx.Request) -> httpx.Response:
            remote_store.urls.append(f"{request.url.scheme}://{request.headers['host']}{request.url.raw_path.decode()}")
            path = next_hop.get(request.url.path)
            if path is None:
                return httpx.Response(200, json={"products": [GOOD_ROW]})
            room = safe_fetch.MAX_LOCATION_LENGTH - len(f"https://a@shop.example{path}")
            first = 3 * room // 7
            marks = "\N{COMBINING GREEK DIALYTIKA TONOS}" * first + "\N{TIBETAN VOWEL SIGN UU}" * (room - first)
            return httpx.Response(302, headers=[(b"Location", f"https://a{marks}@shop.example{path}".encode())])

        remote_store.answer = redirecting
        safe_fetch._tls_context()  # built once per thread, as the API's loop does once: not what is measured
        requests = ((AUDIT, {"store_url": SHOP}), (AUDIT_PDF, {"email": "lead@example.com", "store_url": SHOP}))
        responses, spent = [], []
        in_this_loop = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=in_this_loop, base_url="http://testserver") as api:
            for path, body in requests:
                started = time.thread_time()
                responses.append(await api.post(path, json=body))
                spent.append(time.thread_time() - started)

        teaser, pdf = responses
        assert_store_without_products(teaser, pdf, store_name="Shop")
        assert remote_store.urls == [f"{SHOP}/products.json?limit=250"] * 2  # the first Location: not followed
        assert max(spent) < 0.2, spent  # 6 s each before

    def test_a_store_that_redirects_to_a_path_that_is_not_ascii_is_still_read(self, client, remote_store):
        async def redirecting(request: httpx.Request) -> httpx.Response:
            remote_store.urls.append(f"{request.url.scheme}://{request.headers['host']}{request.url.raw_path.decode()}")
            if request.url.path == "/products.json":
                return httpx.Response(302, headers=[(b"Location", "/de/produkte/übersicht.json".encode())])
            return httpx.Response(200, json={"products": [GOOD_ROW]})

        remote_store.answer = redirecting

        teaser, pdf = audit_both(client, SHOP)

        assert_only_the_good_product(teaser, pdf)
        assert remote_store.urls == [f"{SHOP}/products.json?limit=250", f"{SHOP}/de/produkte/%C3%BCbersicht.json"] * 2


class TestRemoteStoreAnswers:
    @pytest.mark.parametrize(
        "body",
        [
            # JSON, but not an object
            "[]",
            f"[{json.dumps(GOOD_ROW)}]",
            '"products"',
            "5",
            "null",
            "true",
            # not JSON
            "",
            "<!doctype html><title>Opening soon</title>",
            '{"products": [',
            # an object without a list of products
            "{}",
            '{"errors": "Not Found"}',
            '{"products": null}',
            '{"products": "abc"}',
            '{"products": 7}',
            '{"products": true}',
            f'{{"products": {{"0": {json.dumps(GOOD_ROW)}}}}}',
        ],
    )
    def test_body_that_is_not_a_catalogue_is_a_store_without_products(self, client, remote_store, body):
        remote_store.body = body

        teaser, pdf = audit_both(client, SHOP)

        assert_store_without_products(teaser, pdf, store_name="Shop")
        assert remote_store.urls == ["https://shop.example/products.json?limit=250"] * 2

    @pytest.mark.asyncio
    async def test_a_store_answering_in_utf_16_costs_next_to_nothing(self, client, remote_store):
        """
        Handed bytes, json.loads takes UTF-16 and UTF-32 as well as UTF-8, and decodes each
        with an error handler that runs once for every lone surrogate. A store answering
        10 MiB of them in UTF-16 (not a single JSON value, so nothing for the value bound to
        count) held the event loop 2 to 3 s a request, through either endpoint. A body must
        now be UTF-8, and is refused at its first byte that is not.

        The app runs in this test's own event loop (ASGITransport). Process CPU: the body
        is parsed in a worker thread, which holds the GIL, and the loop with it.
        """
        remote_store.body = codecs.BOM_UTF16_LE + b"\x00\xd8" * (5 * 1024 * 1024 - 1)  # 10 MiB, the byte cap
        safe_fetch._tls_context()  # built once per thread, as the API's loop does once: not what is measured
        requests = ((AUDIT, {"store_url": SHOP}), (AUDIT_PDF, {"email": "lead@example.com", "store_url": SHOP}))
        responses, spent = [], []
        in_this_loop = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=in_this_loop, base_url="http://testserver") as api:
            for path, body in requests:
                started = time.process_time()
                responses.append(await api.post(path, json=body))
                spent.append(time.process_time() - started)

        teaser, pdf = responses
        assert_store_without_products(teaser, pdf, store_name="Shop")
        assert remote_store.urls == [f"{SHOP}/products.json?limit=250"] * 2
        assert max(spent) < 0.2, spent  # 2 to 3 s each before

    @pytest.mark.parametrize(
        "entry",
        [
            # not an object
            "5",
            "null",
            '"a product"',
            "[1, 2]",
            "true",
            # no usable first variant
            '{"title": "Odd"}',
            '{"title": "Odd", "variants": null}',
            '{"title": "Odd", "variants": []}',
            '{"title": "Odd", "variants": "abc"}',
            '{"title": "Odd", "variants": 5}',
            '{"title": "Odd", "variants": [null]}',
            '{"title": "Odd", "variants": ["10.00"]}',
            '{"title": "Odd", "variants": [["10.00"]]}',
            '{"title": "Odd", "variants": [{}]}',
            '{"title": "Odd", "variants": {"0": {"price": "10.00"}}}',
            # text that could not be sent back as UTF-8 (lone surrogates)
            '{"title": "Odd \\ud800", "variants": [{"price": "10.00"}]}',
            '{"title": "Odd", "variants": [{"price": "10.00", "sku": "\\udfff"}]}',
        ],
    )
    def test_entry_that_is_not_a_product_is_skipped(self, client, remote_store, entry):
        remote_store.body = catalogue_with(entry)

        teaser, pdf = audit_both(client, SHOP)

        assert_only_the_good_product(teaser, pdf)

    @pytest.mark.parametrize(
        "price",
        [
            # JSON numbers (Python's parser takes NaN and Infinity, and reads 1e400 as infinity)
            "NaN",
            "Infinity",
            "-Infinity",
            "1e400",
            "1e30",
            "100000000.01",
            "-5",
            "0",
            # strings, which is how Shopify sends a price
            '"NaN"',
            '"sNaN"',
            '"Infinity"',
            '"1e400"',
            '"1e30"',
            '"100000000.01"',
            '"-5"',
            '"0.00"',
            '"abc"',
            '""',
            # not a price
            "null",
            "true",
            "[10]",
            '{"amount": "10.00"}',
        ],
    )
    def test_row_with_an_unusable_price_is_skipped(self, client, remote_store, price):
        remote_store.body = catalogue_with(f'{{"title": "Odd", "variants": [{{"price": {price}}}]}}')

        teaser, pdf = audit_both(client, SHOP)

        assert_only_the_good_product(teaser, pdf)

    @pytest.mark.parametrize("price", ['"100000000"', "100000000", '"0.01"', "29.99", '"1e2"'])
    def test_row_with_a_usable_price_is_kept(self, client, remote_store, price):
        remote_store.body = catalogue_with(f'{{"title": "Fine", "variants": [{{"price": {price}}}]}}')

        teaser, pdf = audit_both(client, SHOP)

        assert teaser.status_code == 200, teaser.text
        assert teaser.json()["total_products_found"] == 2
        assert pdf.status_code == 200, pdf.text

    @pytest.mark.parametrize(
        ("sku", "kept_as"),
        [
            ('"' + "S" * 101 + '"', "S" * 100),  # Shopify allows 255 characters, the schema 100
            ('"' + "S" * 100 + '"', "S" * 100),
            ("12345", "12345"),  # a number in the remote JSON
            ("0", "0"),
            ("-7", "-7"),
            ("9" * 30, "9" * 30),  # as many digits as a number may have to be taken
            ("-" + "9" * 30, "-" + "9" * 30),
            ("null", None),
            # Anything else is no SKU (turning a long number into text costs time quadratic in its digits).
            ("1" + "0" * 30, None),
            ("-1" + "0" * 30, None),
            ("[1, 2]", None),
            ('{"code": "A"}', None),
            ("true", None),
            ("1.5", None),
        ],
    )
    def test_sku_is_made_to_fit_the_schema_and_the_row_kept(self, client, remote_store, sku, kept_as):
        remote_store.body = f'{{"products": [{{"title": "Mug", "variants": [{{"price": "12.50", "sku": {sku}}}]}}]}}'

        teaser, pdf = audit_both(client, SHOP)

        assert teaser.status_code == 200, teaser.text
        assert [(product["name"], product["sku"]) for product in teaser.json()["top_products"]] == [("Mug", kept_as)]
        assert pdf.status_code == 200, pdf.text

    @pytest.mark.parametrize(
        ("title", "name"),
        [
            ('"' + "T" * 600 + '"', "T" * 500),
            ('" "', " "),
            ("null", "Unknown"),
            ('""', "Unknown"),
            # A title is text: anything else is no title (it was turned into text, at a cost
            # quadratic in the digits of a long number).
            ("12345", "Unknown"),
            ("[1, 2]", "Unknown"),
            ('{"en": "Mug"}', "Unknown"),
            ("true", "Unknown"),
            ("1.5", "Unknown"),
        ],
    )
    def test_title_is_made_to_fit_the_schema_and_the_row_kept(self, client, remote_store, title, name):
        remote_store.body = f'{{"products": [{{"title": {title}, "variants": [{{"price": "12.50"}}]}}]}}'

        teaser, pdf = audit_both(client, SHOP)

        assert teaser.status_code == 200, teaser.text
        assert [product["name"] for product in teaser.json()["top_products"]] == [name]
        assert pdf.status_code == 200, pdf.text

    def test_remote_with_5000_products_yields_250_rows(self, client, remote_store):
        """The 1000-row cap on the request body does not apply here: the remote host decides."""
        remote_store.serve(*[{"title": f"Product {i}", "variants": [{"price": str(10 + i % 7)}]} for i in range(5000)])

        teaser, pdf = audit_both(client, SHOP)

        assert teaser.status_code == 200, teaser.text
        assert teaser.json()["total_products_found"] == 250
        assert teaser.json()["remaining_products_count"] == 245
        assert pdf.status_code == 200, pdf.text
        assert pdf.content.startswith(b"%PDF-")

    def test_store_slower_than_the_deadline_is_a_store_without_products(
        self, client, routes, remote_store, monkeypatch
    ):
        # Patched where the fetch reads it: the globals of the function that runs.
        fetch_globals = routes.ProspectAuditService._get_public_json.__globals__
        monkeypatch.setitem(fetch_globals, "STORE_FETCH_DEADLINE_SECONDS", 0.3)
        remote_store.serve(GOOD_ROW)
        remote_store.delay = 5.0  # never waited for: the fetch is cancelled at the deadline

        teaser, pdf = audit_both(client, SHOP)

        assert_store_without_products(teaser, pdf, store_name="Shop")


# ---------------------------------------------------------------------------
# Request bodies: bounded, and never sent back
# ---------------------------------------------------------------------------
#
# FastAPI reads and validates the body before the rate limiter is reached, and
# its stock 422 repeats every rejected value. On these public endpoints that
# meant megabytes echoed for megabytes posted, and a 500 whenever the body held
# something JSON cannot carry back: NaN, Infinity, a lone surrogate, bytes that
# are not UTF-8.

ENDPOINTS = [
    pytest.param(AUDIT, "", id="teaser"),
    pytest.param(AUDIT_PDF, '"email": "lead@example.com", ', id="pdf"),
]


def assert_rejected_without_an_echo(response, status_code: int = 422) -> list[dict]:
    assert response.status_code == status_code, response.text
    errors = response.json()["detail"]
    assert errors
    for error in errors:
        assert set(error) == {"type", "loc", "msg"}  # where and why; never "input" or "ctx"
    return errors


class TestRejectedBodies:
    @pytest.mark.parametrize(("path", "email"), ENDPOINTS)
    @pytest.mark.parametrize(
        "fields",
        [
            # numbers Python's JSON parser accepts and JSON cannot carry back
            '"products": [{"name": "a", "price": NaN}]',
            '"products": [{"name": "a", "price": Infinity}]',
            '"products": [{"name": "a", "price": -Infinity}]',
            '"products": [{"name": "a", "price": 1e400}]',  # read as infinity
            '"products": [{"name": "a", "price": -1e400}]',
            '"products": NaN',
            '"store_url": NaN',
            # text that cannot be encoded as UTF-8: a lone surrogate, written as an escape
            '"products": [{"name": "\\ud800", "price": 1}]',
            '"products": [{"name": "a", "price": 1, "sku": "\\udfff"}]',
            '"store_url": "\\ud83d"',
        ],
    )
    def test_value_that_json_cannot_carry_back_is_a_422_not_a_500(self, client, path, email, fields):
        response = post_json(client, path, "{" + email + fields + "}")

        assert_rejected_without_an_echo(response)
        client.capture_lead.assert_not_awaited()

    @pytest.mark.parametrize(("path", "email"), ENDPOINTS)
    @pytest.mark.parametrize("body", ["NaN", "[NaN]", '"\\ud800"', "Infinity", "-1e400"])
    def test_body_that_is_not_a_request_at_all_is_a_422_not_a_500(self, client, path, email, body):
        assert_rejected_without_an_echo(post_json(client, path, body))

    def test_unusable_value_next_to_a_missing_field_is_a_422_not_a_500(self, client):
        """The NaN here is in a key nobody reads; it only mattered once the 422 for the missing email repeated it."""
        response = post_json(client, AUDIT_PDF, '{"products": [{"name": "a", "price": 1, "note": NaN}]}')

        errors = assert_rejected_without_an_echo(response)
        assert [(error["type"], error["loc"]) for error in errors] == [("missing", ["body", "email"])]

    @pytest.mark.parametrize(("path", "email"), ENDPOINTS)
    @pytest.mark.parametrize(
        ("content_type", "status_code"),
        [
            ("text/plain", 422),  # not JSON: FastAPI validates the raw bytes, and used to repeat them
            ("application/octet-stream", 422),
            ("application/json", 400),  # FastAPI's own "There was an error parsing the body"
        ],
    )
    def test_bytes_that_are_not_utf8_are_a_client_error(self, client, path, email, content_type, status_code):
        response = client.post(path, content=b'{"store_url": "\xff\xfe\xfd"}', headers={"Content-Type": content_type})

        assert response.status_code == status_code, response.text
        response.json()  # and the answer itself is sound JSON

    @pytest.mark.parametrize(("path", "email"), ENDPOINTS)
    def test_megabytes_of_rejected_input_are_not_sent_back(self, client, path, email):
        raw_body = "{" + email + '"products": [' + "{}," * 350_000 + "{}]}"  # about 1 MB
        assert len(raw_body) > 1_000_000

        response = post_json(client, path, raw_body)

        errors = assert_rejected_without_an_echo(response)
        assert len(errors) <= MAX_ERRORS_REPORTED
        assert len(response.content) < 4096
        client.capture_lead.assert_not_awaited()

    @pytest.mark.parametrize(("path", "email"), ENDPOINTS)
    def test_only_the_first_errors_of_a_body_full_of_them_are_reported(self, client, path, email):
        """1000 rows is within the limit, and every one of these lacks both its name and its price."""
        raw_body = "{" + email + '"products": [' + "{}," * 999 + "{}]}"

        response = post_json(client, path, raw_body)

        errors = assert_rejected_without_an_echo(response)
        assert len(errors) == MAX_ERRORS_REPORTED
        assert [(error["type"], error["loc"]) for error in errors[:2]] == [
            ("missing", ["body", "products", 0, "name"]),
            ("missing", ["body", "products", 0, "price"]),
        ]
        assert len(response.content) < 4096

    def test_what_was_wrong_is_still_reported_the_way_the_frontend_reads_it(self, client):
        """frontend/lib/api/errors.ts takes `loc` and `msg` from each entry of `detail`."""
        response = client.post(AUDIT, json={"products": [{"name": "n" * 501, "price": "abc"}, {"price": -1}]})

        errors = assert_rejected_without_an_echo(response)
        assert [(error["type"], error["loc"]) for error in errors] == [
            ("string_too_long", ["body", "products", 0, "name"]),
            ("decimal_parsing", ["body", "products", 0, "price"]),
            ("missing", ["body", "products", 1, "name"]),
            ("greater_than_equal", ["body", "products", 1, "price"]),
        ]
        assert errors[0]["msg"] == "String should have at most 500 characters"

    @pytest.mark.parametrize(("path", "email"), ENDPOINTS)
    def test_body_over_the_size_limit_is_a_413(self, client, routes, path, email):
        document = ("{" + email + '"products": [{"name": "a", "price": 1}]}').encode()
        too_large = document + b" " * (routes.MAX_PROSPECT_BODY_BYTES + 1 - len(document))  # valid JSON, one byte over

        response = client.post(path, content=too_large, headers={"Content-Type": "application/json"})

        assert response.status_code == 413
        assert response.json() == {"detail": "This request is too large: 4 MB is the most that can be sent here."}
        client.capture_lead.assert_not_awaited()

    @pytest.mark.parametrize(("path", "email"), ENDPOINTS)
    def test_body_of_exactly_the_size_limit_is_accepted(self, client, routes, path, email):
        document = ("{" + email + '"products": [{"name": "a", "price": 1}, {"name": "b", "price": 2}]}').encode()
        largest = document + b" " * (routes.MAX_PROSPECT_BODY_BYTES - len(document))

        response = client.post(path, content=largest, headers={"Content-Type": "application/json"})

        assert response.status_code == 200, response.text[:300]

    @pytest.mark.parametrize(("path", "email"), ENDPOINTS)
    def test_declared_size_over_the_limit_is_refused_without_reading_the_body(self, client, routes, path, email):
        declared = str(routes.MAX_PROSPECT_BODY_BYTES + 1)
        headers = {"Content-Type": "application/json", "Content-Length": declared}

        response = client.post(path, content=b"{}", headers=headers)  # what follows the headers is not looked at

        assert response.status_code == 413

    @pytest.mark.parametrize(("path", "email"), ENDPOINTS)
    def test_the_limit_holds_when_no_size_is_declared(self, client, routes, path, email):
        """A body sent with chunked transfer encoding has no Content-Length: what is read is what counts."""
        document = ("{" + email + '"products": [{"name": "a", "price": 1}]}').encode()
        padding = routes.MAX_PROSPECT_BODY_BYTES + 1 - len(document)

        response = client.post(
            path, content=iter([document, b" " * padding]), headers={"Content-Type": "application/json"}
        )

        assert "content-length" not in response.request.headers
        assert response.status_code == 413
        client.capture_lead.assert_not_awaited()

    @pytest.mark.parametrize("declared", ["many", "-5", "", "9" * 5000])
    def test_size_that_is_not_a_number_is_no_excuse_for_a_500(self, client, declared):
        headers = {"Content-Type": "application/json", "Content-Length": declared}

        response = client.post(AUDIT, content=json.dumps({"products": PRODUCTS}).encode(), headers=headers)

        assert response.status_code == 200, response.text
        assert response.json()["total_products_found"] == 3

    def test_size_limit_is_about_what_the_schemas_can_describe(self, routes):
        from schemas.prospect_audit import MAX_PROSPECT_PRODUCTS

        # 500-character names and 100-character SKUs of 4-byte characters, 40 bytes of JSON around them.
        largest_row = 500 * 4 + 100 * 4 + 40
        assert MAX_PROSPECT_PRODUCTS * largest_row < routes.MAX_PROSPECT_BODY_BYTES <= 8 * 1024 * 1024


# ---------------------------------------------------------------------------
# filename helper
# ---------------------------------------------------------------------------


class TestFilenameSlug:
    @pytest.mark.parametrize(
        ("raw", "slug"),
        [
            ("Acme Co", "acme-co"),
            ("  Acme   &   Sons, Ltd.  ", "acme-sons-ltd"),
            ("Caf\u00e9 Z\u00fcrich", "cafe-zurich"),
            ("Joe\u2019s", "joes"),
            ("\u65e5\u672c\u8a9e", "store"),
            ("", "store"),
            (None, "store"),
            ("A" * 100, "a" * 30),
            ("abc-" * 20, "abc-abc-abc-abc-abc-abc-abc-ab"),
        ],
    )
    def test_slug(self, routes, raw, slug):
        assert routes._filename_slug(raw) == slug
