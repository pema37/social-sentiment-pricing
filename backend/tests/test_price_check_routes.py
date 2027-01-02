"""
Route-level tests for the public Price Check stream (api/v1/routes/price_check.py), and
for the ip_hash of the public prospect-analytics event route
(api/v1/routes/prospect_analytics.py), through the real routers.

GET /api/v1/audit/price-check/stream is unauthenticated and scans whatever store URL it
is given. What is pinned here: an internal store URL is never requested, a redirect to an
internal address is not followed, a name whose next DNS answer is internal is contacted at
exactly the address that was checked; the rate limit counts per visitor (an IPv6
client per /64), and its in-memory fallback stays bounded (idle clients forgotten first,
then the oldest); audit_requests.ip_hash holds a keyed hash, never the address; store_url
and email are bounded by their columns, the store name made from the host cut to its own;
no exception text, no status code and nothing the caller typed raw reaches the stream or a
log line (quoted, and cut).

The code under test is the real one: the route modules loaded from their files, the
orchestrator, the store scanner, core.safe_fetch with its pinning, the rate limiters, the
real settings. Four things are replaced: Redis (a recording stand-in, or none at all: the
route's in-memory fallback), the database (a recording session), the network beneath
core.safe_fetch (names from a table, core.url_validation.socket.getaddrinfo; an
httpx.MockTransport underneath the pinning, core.safe_fetch._wire_transport), and the
Scout step's competitor search, CompetitorMatchingService.find_competitors (the
no_competitor_search fixture: it finds nothing unless a test gives it an answer;
tests/test_audit_orchestrator_scout.py covers the search itself). The orchestrator's
process-wide search budget is an ample one of each test's own (ample_search_budget).
Nothing leaves the process.
"""

import asyncio
import contextlib
import hashlib
import hmac
import importlib
import importlib.util
import json
import socket
import sys
import time
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from slowapi.errors import RateLimitExceeded

BACKEND_DIR = Path(__file__).resolve().parents[1]
ROUTES_DIR = BACKEND_DIR / "api" / "v1" / "routes"

STREAM = "/api/v1/audit/price-check/stream"
EVENT = "/api/v1/prospect/analytics/event"
PUBLIC = "93.184.216.34"
SHOP = "https://shop.example"
SHOPIFY = "/products.json?limit=30"
WOO = "/wp-json/wc/store/products?per_page=30"
EMAIL = "lead@example.com"

# Written out here, independently of the code under test: the hash key is
# HMAC-SHA256(JWT_SECRET_KEY, this label), and the hash HMAC-SHA256(key, address).
JWT_SECRET = "price-check-test-jwt-secret-0123456789abcdef"
KEY_LABEL = b"ActualPrice: client address hash key, v1"

DETECTION_FAILED = (
    "Could not detect a Shopify or WooCommerce store at this URL. "
    "Make sure the store is public and not password-protected."
)
RATE_LIMITED = "Rate limit exceeded. Please try again in an hour."


def keyed_hash(address: str, secret: str = JWT_SECRET) -> str:
    key = hmac.new(secret.encode(), KEY_LABEL, hashlib.sha256).digest()
    return hmac.new(key, address.encode(), hashlib.sha256).hexdigest()


# ── The real application modules ──────────────────────────────────────


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: the code under test reads the real settings."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: the real core.logging."""


# Everything first-party except models.*: a SQLModel table can be defined only once per process.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {name: module for name, module in sys.modules.items() if name.split(".", 1)[0] in _APPLICATION_PACKAGES}


@pytest.fixture(scope="module", autouse=True)
def real_application_modules():
    """
    Import the application modules from disk for this file, and put the cached ones back
    afterwards (the approach of tests/test_api_health.py and tests/integration_security):
    modules another test file imported while its fakes were installed keep the fakes they
    bound. Import application modules inside fixtures and tests only.
    """
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost: never here.
        with patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")):
            importlib.import_module("core.rate_limit")
        yield
    finally:
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


def _load_route_module(name: str):
    """A route module loaded from its file (importing api.v1.routes would import every router)."""
    spec = importlib.util.spec_from_file_location(f"price_check_tests_{name}", ROUTES_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def price_check(real_application_modules):
    return _load_route_module("price_check")


@pytest.fixture(scope="module")
def prospect_analytics(real_application_modules):
    return _load_route_module("prospect_analytics")


@pytest.fixture(scope="module")
def client_address(real_application_modules):
    return importlib.import_module("services.audit.client_address")


@pytest.fixture(autouse=True)
def jwt_secret(monkeypatch, real_application_modules):
    """The real settings object, with the secret the hashes are keyed from pinned."""
    monkeypatch.setattr(importlib.import_module("core.config").settings, "JWT_SECRET_KEY", JWT_SECRET)
    return JWT_SECRET


@pytest.fixture(autouse=True)
def no_competitor_search(monkeypatch, real_application_modules):
    """
    The Scout step's competitor search finds nothing. These tests are about the store scan;
    since BUG-322 was fixed (2026-12-10) the scan is followed by real searches, which would
    look the search providers' hosts up through the stand-in network below
    (tests/test_audit_orchestrator_scout.py covers the search).
    """
    service = importlib.import_module("services.competitor_matching.service")
    schemas = importlib.import_module("services.competitor_matching.schemas")

    async def find_competitors(self, **kwargs):
        return schemas.MatchSearchResponse(status=schemas.MatchStatus.SUCCESS)

    monkeypatch.setattr(service.CompetitorMatchingService, "find_competitors", find_competitors)


@pytest.fixture(autouse=True)
def ample_search_budget(monkeypatch, real_application_modules):
    """
    The orchestrator's budget of competitor searches is the process's (20 a minute, five at
    once): these tests' scans would wait for their turns. Each test has an ample one of its own.
    """
    orchestrator = importlib.import_module("services.audit.audit_orchestrator")
    budget = orchestrator._SearchBudget(per_minute=60_000, burst=1_000, per_day=1_000_000)
    monkeypatch.setattr(orchestrator, "_search_budget", budget)


# ── The network beneath core.safe_fetch ───────────────────────────────


def requested_url(request: httpx.Request) -> str:
    """The URL a request was sent for: it goes to the checked address, and its Host header names the host."""
    return f"{request.url.scheme}://{request.headers['host']}{request.url.raw_path.decode('ascii')}"


class Internet:
    """
    Names from a table (each entry a list of answers, one per lookup, the last repeating:
    a hostile DNS server answers differently each time), pages by URL (404 otherwise).
    Every lookup and every request is recorded.
    """

    def __init__(self):
        self.names: dict[str, list] = {"shop.example": [[PUBLIC]], "localhost": [["127.0.0.1"]]}
        self.pages: dict[str, object] = {}
        self.lookups: list[str] = []
        self.requests: list[httpx.Request] = []

    def resolve(self, name: str, *answers) -> None:
        self.names[name] = list(answers)

    def page(self, url: str, answer) -> None:
        self.pages[url] = answer

    def getaddrinfo(self, host, *args, **kwargs):
        self.lookups.append(host)
        answers = self.names.get(host)
        if answers is None:
            raise socket.gaierror(socket.EAI_NONAME, "no such host in the test's table")
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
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


def catalogue(*titles: str):
    products = [
        {"title": title, "handle": f"p-{i}", "variants": [{"price": f"{10 + i}.00"}]} for i, title in enumerate(titles)
    ]
    return lambda request: httpx.Response(200, json={"products": products})


def redirect_to(location: str, status_code: int = 302):
    return lambda request: httpx.Response(status_code, headers=[(b"Location", location.encode())])


# ── Redis and the database ────────────────────────────────────────────


class FakeRedis:
    """The transaction the route sends, on a dict."""

    def __init__(self):
        self.counts: dict[str, int] = {}
        self.expiries: dict[str, int] = {}
        self._answers: list[int | bool | None] = []

    @contextlib.contextmanager
    def pipeline(self):
        self._answers = []
        yield self

    def set(self, key: str, value: int, *, ex: int, nx: bool) -> None:
        new = not (nx and key in self.counts)
        if new:
            self.counts[key], self.expiries[key] = value, ex
        self._answers.append(new or None)

    def incr(self, key: str) -> None:
        self.counts[key] = self.counts.get(key, 0) + 1
        self._answers.append(self.counts[key])

    def execute(self) -> list[int | bool | None]:
        return self._answers


class LeadTable:
    """Stands in for db.session.get_session in the route: records every statement with its parameters."""

    def __init__(self):
        self.statements: list[tuple[str, dict]] = []

    async def get_session(self):
        yield self

    async def execute(self, statement, parameters=None):
        self.statements.append((" ".join(str(statement).split()), dict(parameters or {})))

    async def commit(self) -> None:
        pass

    @property
    def inserts(self) -> list[dict]:
        return [parameters for sql, parameters in self.statements if sql.startswith("INSERT INTO audit_requests")]

    @property
    def updates(self) -> list[dict]:
        return [parameters for sql, parameters in self.statements if sql.startswith("UPDATE audit_requests")]


@pytest.fixture
def leads(price_check, monkeypatch):
    table = LeadTable()
    monkeypatch.setattr(price_check, "get_session", table.get_session)
    return table


@pytest.fixture
def api(price_check, leads, monkeypatch):
    """The real router in an app of its own. Redis is a stand-in (never a real server); see limit_store."""
    monkeypatch.setattr(price_check, "_redis_client", FakeRedis())
    price_check._rate_limit_store.clear()
    app = FastAPI()
    app.include_router(price_check.router, prefix="/api/v1")
    yield TestClient(app)
    price_check._rate_limit_store.clear()


@pytest.fixture(params=["redis", "memory"])
def limit_store(request, api, price_check, monkeypatch):
    """Where the route counts requests: Redis (a stand-in), or its in-memory fallback when Redis is unreachable."""
    if request.param == "redis":
        fake = FakeRedis()
        monkeypatch.setattr(price_check, "_redis_client", fake)
        yield fake
    else:
        monkeypatch.setattr(price_check, "_redis_client", None)
        with patch("redis.from_url", side_effect=ConnectionError("Redis is down in this test")):
            yield price_check._rate_limit_store


def stream(api, store_url: str = SHOP, email: str = EMAIL, client: str | None = None, **params) -> list[dict]:
    """GET the stream and return its events. `client`: the visitor's address, as Railway passes it on."""
    headers = {} if client is None else {"X-Real-IP": client, "X-Forwarded-For": f"{client}, 152.233.40.1"}
    response = api.get(STREAM, params={"store_url": store_url, "email": email, **params}, headers=headers)
    return events_of(response)


def events_of(response: httpx.Response) -> list[dict]:
    """The events of a stream response, each in the shape the marketing site reads."""
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    chunks = response.text.split("\n\n")
    assert chunks[-1] == ""
    events = []
    for chunk in chunks[:-1]:
        assert chunk.startswith("data: "), chunk
        events.append(json.loads(chunk[len("data: ") :]))
    for event in events:
        assert set(event) == {"agent", "status", "message", "data"}  # the shape the marketing site reads
    return events


def errors(events: list[dict]) -> list[str]:
    return [event["message"] for event in events if event["agent"] == "error"]


def logged(caplog) -> list[str]:
    """Every log message, but the test client's own line about the request it sent (that URL is the test's)."""
    return [
        record.getMessage()
        for record in caplog.records
        if not (record.name in ("httpx", "httpx2") and "http://testserver/" in record.getMessage())
    ]


# ── Where the scan goes ───────────────────────────────────────────────


class TestTheScanReachesNoInternalAddress:
    @pytest.mark.parametrize(
        "store_url",
        [
            "http://169.254.169.254/latest/meta-data/",
            "http://127.0.0.1:6379",
            "localhost:8000",
            "http://10.0.0.5:8080/admin?x=",
            "http://[::1]/",
            "http://0.0.0.0",
        ],
    )
    def test_an_internal_store_url_is_never_requested(self, api, internet, leads, store_url):
        events = stream(api, store_url)

        assert [(event["agent"], event["status"]) for event in events] == [("scout", "started"), ("error", "error")]
        assert errors(events) == [DETECTION_FAILED]
        assert internet.requests == []
        assert [lead["store_url"] for lead in leads.inserts] == [store_url]  # still a lead, as before

    def test_a_store_name_that_does_not_resolve_is_never_requested(self, api, internet, leads):
        """The check fails closed: a name with no address to judge is refused, not sent on for httpx to look up again."""
        events = stream(api, "https://no-such-store.example")

        assert errors(events) == [DETECTION_FAILED]
        assert internet.lookups == ["no-such-store.example"]  # once: the WooCommerce URL is on the same host
        assert internet.requests == []
        assert [lead["store_url"] for lead in leads.inserts] == ["https://no-such-store.example"]

    def test_a_redirect_to_an_internal_address_is_not_followed(self, api, internet):
        internet.page(f"{SHOP}{SHOPIFY}", redirect_to("http://169.254.169.254/latest/meta-data/iam/"))
        internet.page(f"{SHOP}{WOO}", redirect_to("http://127.0.0.1:2375/containers/json"))

        events = stream(api)

        assert errors(events) == [DETECTION_FAILED]
        assert internet.urls == [f"{SHOP}{SHOPIFY}"]
        assert internet.addresses == [PUBLIC]

    def test_a_name_that_resolves_to_a_public_address_for_the_check_is_contacted_at_exactly_that_address(
        self, api, internet, leads
    ):
        internet.resolve("rebind.example", [PUBLIC], ["127.0.0.1"])
        internet.page(f"https://rebind.example{SHOPIFY}", catalogue("Blue Widget", "Red Widget"))

        events = stream(api, "rebind.example")

        assert errors(events) == []
        # The second is for the question about the currency, which is not sent to the address it gives.
        assert internet.lookups == ["rebind.example"] * 2
        assert internet.addresses == [PUBLIC]
        assert [request.headers["host"] for request in internet.requests] == ["rebind.example"]
        assert events[-1]["agent"] == "complete"
        assert events[-1]["data"]["products_scanned"] == 2

    def test_a_name_whose_second_answer_is_internal_is_never_contacted_there(self, api, internet):
        """A WooCommerce request, after Shopify's 404, looks the name up again: the internal answer is refused."""
        internet.resolve("rebind.example", [PUBLIC], ["10.0.0.9"])

        events = stream(api, "https://rebind.example")

        assert errors(events) == [DETECTION_FAILED]
        assert internet.addresses == [PUBLIC]
        assert internet.urls == [f"https://rebind.example{SHOPIFY}"]


# ── The stream of a legitimate scan ───────────────────────────────────


class TestALegitimateScan:
    def test_a_shopify_store_streams_the_pipeline_and_the_report_is_stored(self, api, internet, leads):
        internet.page(f"{SHOP}{SHOPIFY}", catalogue("Blue Widget", "Red Widget", "Green Widget"))

        events = stream(api, "Shop.Example/collections/all", category="Widgets")

        assert errors(events) == []
        assert events[0] == {
            "agent": "scout",
            "status": "started",
            "message": "Scanning your storefront...",
            "data": None,
        }
        assert events[1]["message"] == "Found 3 products on Shopify store"
        assert [event["agent"] for event in events if event["status"] == "done"] == [
            "scout",
            "analyst",
            "strategist",
            "complete",
        ]
        report = events[-1]["data"]
        assert report["store_name"] == "Shop Example"
        assert report["store_url"] == "Shop.Example/collections/all"
        assert report["products_scanned"] == 3
        assert report["email"] == EMAIL
        assert internet.urls == [f"{SHOP}{SHOPIFY}", f"{SHOP}/products/p-0.json"]
        assert leads.inserts[0]["category"] == "Widgets"
        assert [update["products_scanned"] for update in leads.updates] == [3]
        assert json.loads(leads.updates[0]["report_data"]) == report

    def test_a_woocommerce_store_is_scanned(self, api, internet):
        rows = [{"name": "Mug", "prices": {"price": "1250", "regular_price": "1500"}, "permalink": "javascript:x"}]
        internet.page(f"{SHOP}{WOO}", lambda request: httpx.Response(200, json=rows))

        events = stream(api)

        assert events[1]["message"] == "Found 1 products on Woocommerce store"
        assert events[-1]["data"]["products_scanned"] == 1

    def test_a_report_with_competitor_prices_is_streamed_and_stored(self, api, internet, leads, monkeypatch):
        """The competitor step with matches found, through the SSE encoder and the stored report (json.dumps)."""
        service = importlib.import_module("services.competitor_matching.service")
        schemas = importlib.import_module("services.competitor_matching.schemas")

        def offer(url: str, price: str, merchant: str) -> object:
            return schemas.MatchedProduct(title="A widget", url=url, price=Decimal(price), merchant=merchant)

        answers = {
            "Blue Widget": [
                offer("https://www.walmart.com/ip/blue-widget/1", "9.00", "Walmart"),
                offer("https://rival.example/p/blue", "10.50", "Rival"),
            ],
            "Red Widget": [offer("https://rival.example/p/red", "12.00", "Rival")],
        }
        searched = []

        async def find_competitors(self, product_name, **kwargs):
            searched.append((product_name, kwargs["providers"]))
            return schemas.MatchSearchResponse(status=schemas.MatchStatus.SUCCESS, products=answers[product_name])

        monkeypatch.setattr(service.CompetitorMatchingService, "find_competitors", find_competitors)
        internet.page(f"{SHOP}{SHOPIFY}", catalogue("Blue Widget", "Red Widget"))  # $10.00 and $11.00

        events = stream(api)

        assert errors(events) == []
        assert searched == [
            ("Red Widget", [schemas.SearchProvider.DUCKDUCKGO]),  # the dearer product first
            ("Blue Widget", [schemas.SearchProvider.DUCKDUCKGO]),
        ]
        scout = [event["message"] for event in events if event["agent"] == "scout"]
        assert "Found 3 competitor price points" in scout
        assert "Scanned 2 products · 2 competitors found · 3 price comparisons" in scout
        report = events[-1]["data"]
        assert report["competitor_matches"] == [
            {
                "competitor_name": "rival.example",
                "competitor_url": "https://rival.example/p/red",
                "product_name": "Red Widget",
                "competitor_price": 12.0,
                "your_price": 11.0,
                "gap_percent": -8.3,
            },
            {
                "competitor_name": "Walmart",
                "competitor_url": "https://www.walmart.com/ip/blue-widget/1",
                "product_name": "Blue Widget",
                "competitor_price": 9.0,
                "your_price": 10.0,
                "gap_percent": 11.1,
            },
            {
                "competitor_name": "rival.example",
                "competitor_url": "https://rival.example/p/blue",
                "product_name": "Blue Widget",
                "competitor_price": 10.5,
                "your_price": 10.0,
                "gap_percent": -4.8,
            },
        ]
        assert report["competitors_found"] == 2
        assert sorted(opportunity["product_name"] for opportunity in report["opportunities"]) == [
            "Blue Widget",
            "Red Widget",
        ]
        [update] = leads.updates
        assert update["competitors_found"] == 2
        assert json.loads(update["report_data"]) == report
        # The store's catalogue, its currency, and nothing else
        assert internet.urls == [f"{SHOP}{SHOPIFY}", f"{SHOP}/products/p-0.json"]


# ── The rate limit ────────────────────────────────────────────────────


def refused(events: list[dict]) -> bool:
    return errors(events) == [RATE_LIMITED]


class TestRateLimit:
    def test_the_limit_counts_per_visitor(self, api, internet, limit_store):
        """Behind the proxy every request came from the proxy's address: all visitors shared 10 an hour."""
        first = [refused(stream(api, "http://127.0.0.1", client="203.0.113.7")) for _ in range(10)]

        assert first == [False] * 10
        assert refused(stream(api, "http://127.0.0.1", client="203.0.113.7"))
        assert not refused(stream(api, "http://127.0.0.1", client="198.51.100.9"))

    def test_without_an_address_from_the_proxy_the_peer_counts(self, api, internet, limit_store):
        outcomes = [refused(stream(api, "http://127.0.0.1")) for _ in range(11)]

        assert outcomes == [False] * 10 + [True]

    def test_an_ipv6_client_counts_per_64(self, api, internet, limit_store):
        """Such a client may pick any address in its /64 for every request."""
        outcomes = [refused(stream(api, "http://127.0.0.1", client=f"2001:db8:1:2::{i:x}")) for i in range(1, 12)]

        assert outcomes == [False] * 10 + [True]
        assert refused(stream(api, "http://127.0.0.1", client="2001:db8:1:2:ffff:ffff:ffff:ffff"))
        assert not refused(stream(api, "http://127.0.0.1", client="2001:db8:1:3::1"))

    def test_a_refused_request_stores_nothing_and_fetches_nothing(self, api, internet, leads, limit_store):
        for _ in range(10):
            stream(api, "http://127.0.0.1", client="203.0.113.7")
        stored = len(leads.inserts)

        events = stream(api, SHOP, client="203.0.113.7")

        assert events == [{"agent": "error", "status": "error", "message": RATE_LIMITED, "data": None}]
        assert len(leads.inserts) == stored
        assert internet.requests == []

    def test_no_address_is_kept_where_requests_are_counted(self, api, internet, limit_store):
        stream(api, "http://127.0.0.1", client="203.0.113.7")

        keys = list(limit_store.counts if isinstance(limit_store, FakeRedis) else limit_store)
        assert len(keys) == 1
        assert "203.0.113.7" not in keys[0]
        assert keys[0].endswith(keyed_hash("203.0.113.7"))

    def test_the_in_memory_store_stays_bounded(self, api, internet, price_check, monkeypatch):
        monkeypatch.setattr(price_check, "_redis_client", None)
        monkeypatch.setattr(price_check, "MAX_TRACKED_CLIENTS", 20)
        with patch("redis.from_url", side_effect=ConnectionError("Redis is down in this test")):
            for i in range(60):
                stream(api, "", client=f"198.51.100.{i}")

        assert len(price_check._rate_limit_store) <= 20

    def test_the_full_in_memory_store_forgets_idle_clients_first_then_the_oldest(
        self, api, internet, price_check, monkeypatch
    ):
        monkeypatch.setattr(price_check, "_redis_client", None)
        monkeypatch.setattr(price_check, "MAX_TRACKED_CLIENTS", 10)
        store = price_check._rate_limit_store
        active = [f"198.51.100.{i}" for i in range(9)]
        idle = keyed_hash("192.0.2.1")

        with patch("redis.from_url", side_effect=ConnectionError("Redis is down in this test")):
            for address in active[:4]:
                stream(api, "", client=address)
            store[idle] = [time.time() - price_check.RATE_LIMIT_WINDOW - 60]  # its last request: before the window
            for address in active[4:]:
                stream(api, "", client=address)
            assert list(store) == [keyed_hash(a) for a in active[:4]] + [idle] + [keyed_hash(a) for a in active[4:]]

            stream(api, "", client="203.0.113.1")  # the store is full: the idle client makes room
            after_idle = list(store)
            stream(api, "", client="203.0.113.2")  # full again and no one idle: the oldest makes room
            after_oldest = list(store)

        assert after_idle == [keyed_hash(a) for a in active] + [keyed_hash("203.0.113.1")]
        assert after_oldest == [keyed_hash(a) for a in active[1:]] + [keyed_hash(f"203.0.113.{i}") for i in (1, 2)]

    def test_the_full_in_memory_store_makes_room_for_a_tenth_at_once(self, api, internet, price_check, monkeypatch):
        """
        A newcomer to a full store makes room down to nine tenths of it, not for itself alone:
        the newcomers after it come in without another pass over every client in the store.
        """
        monkeypatch.setattr(price_check, "_redis_client", None)
        monkeypatch.setattr(price_check, "MAX_TRACKED_CLIENTS", 20)
        store = price_check._rate_limit_store
        clients = [f"198.51.100.{i}" for i in range(22)]

        with patch("redis.from_url", side_effect=ConnectionError("Redis is down in this test")):
            for address in clients[:20]:
                stream(api, "", client=address)
            full = list(store)
            stream(api, "", client=clients[20])  # the store is full and no one idle: the two oldest make room
            after_first = list(store)
            stream(api, "", client=clients[21])  # there is room: no one is forgotten
            after_second = list(store)

        assert full == [keyed_hash(a) for a in clients[:20]]
        assert after_first == [keyed_hash(a) for a in clients[2:21]]
        assert after_second == [keyed_hash(a) for a in clients[2:22]]
        assert (len(after_first), len(after_second)) == (19, 20)

    def test_the_documented_bound_of_the_fallback_store(self, price_check):
        """The value the module declares: the tests above prove the bound works with it patched, none pins it."""
        assert price_check.MAX_TRACKED_CLIENTS == 10_000


# ── What is stored ────────────────────────────────────────────────────


class TestWhatIsStored:
    def test_the_stored_ip_hash_is_a_keyed_hash_of_the_visitors_address(self, api, internet, leads):
        stream(api, "http://127.0.0.1", client="203.0.113.7")

        stored = leads.inserts[0]["ip_hash"]
        assert stored == keyed_hash("203.0.113.7")
        assert len(stored) == 64
        assert "203.0.113.7" not in stored
        assert stored != hashlib.sha256(b"203.0.113.7").hexdigest()  # what anyone can compute for every address
        assert stored != hmac.new(JWT_SECRET.encode(), b"203.0.113.7", hashlib.sha256).hexdigest()  # not the JWT key

    def test_the_hash_is_stable_per_address_and_changes_with_the_secret(self, api, internet, leads, monkeypatch):
        stream(api, "http://127.0.0.1", client="203.0.113.7")
        stream(api, "http://127.0.0.1", client="::ffff:203.0.113.7")  # the same address, written another way
        monkeypatch.setattr(importlib.import_module("core.config").settings, "JWT_SECRET_KEY", "another-secret-" * 3)
        stream(api, "http://127.0.0.1", client="203.0.113.7")

        first, second, third = (lead["ip_hash"] for lead in leads.inserts)
        assert first == second == keyed_hash("203.0.113.7")
        assert third == keyed_hash("203.0.113.7", secret="another-secret-" * 3)

    def test_an_ipv6_clients_ip_hash_is_the_keyed_hash_of_its_whole_address(self, api, internet, leads):
        """The rate limit counts an IPv6 client per /64; what is stored is the hash of its address, as for IPv4."""
        stream(api, "http://127.0.0.1", client="2001:db8:1:2::7")

        [lead] = leads.inserts
        assert lead["ip_hash"] == keyed_hash("2001:db8:1:2::7")
        assert lead["ip_hash"] != keyed_hash("2001:db8:1:2::/64")  # the rate limit's key is not what is stored

    def test_the_category_is_stored_stripped_as_before(self, api, internet, leads):
        stream(api, "http://127.0.0.1", category="  Widgets  ")

        [lead] = leads.inserts
        assert lead["category"] == "Widgets"

    def test_store_url_and_email_up_to_their_column_sizes_are_stored(self, api, internet, leads):
        store_url = "https://shop.example/" + "a" * (500 - len("https://shop.example/"))
        email = "a" * (255 - len("@example.com")) + "@example.com"

        stream(api, f"  {store_url}  ", f" {email} ", category="c" * 150)

        assert len(store_url) == 500 and len(email) == 255
        [lead] = leads.inserts
        assert (lead["store_url"], lead["email"], lead["category"]) == (store_url, email, "c" * 100)

    def test_a_store_name_longer_than_its_column_is_stored_cut(self, api, internet, leads):
        """
        The name is made from the host, and title case lengthens some letters ("ΐ" is three
        characters in title case): this valid host, 247 characters spelled in ASCII, gives a
        427-character name, and audit_requests.store_name holds 255. Uncut, the UPDATE
        failed and the lead kept no report.
        """
        host = ".".join(["ΐ1" * 26] * 4) + ".example"
        spelled = importlib.import_module("core.url_validation").ascii_host(host)
        assert len(spelled) == 247
        internet.resolve(spelled, [PUBLIC])
        internet.page(f"https://{spelled}{SHOPIFY}", catalogue("Blue Widget"))

        events = stream(api, host)

        report = events[-1]["data"]
        assert len(report["store_name"]) == 427  # what the stream carries is unchanged
        [update] = leads.updates
        assert update["store_name"] == report["store_name"][:255]

    @pytest.mark.parametrize(
        ("store_url", "email", "message"),
        [
            ("https://shop.example/" + "a" * 480, EMAIL, "Store URL is too long."),
            ("x" * 16_000, EMAIL, "Store URL is too long."),  # about what a server's request line allows
            (SHOP, "a" * 244 + "@example.com", "Email is too long."),
            ("", EMAIL, "Store URL is required."),
            ("   ", EMAIL, "Store URL is required."),
            (SHOP, "", "Email is required."),
            (SHOP, " \t ", "Email is required."),
            ("", "", "Store URL is required."),  # the store URL is checked first, as before
            ("https://shop.example/" + "a" * 480, "", "Store URL is too long."),
        ],
    )
    def test_a_value_that_does_not_fit_is_refused_before_anything_is_stored_or_fetched(
        self, api, internet, leads, store_url, email, message
    ):
        events = stream(api, store_url, email)

        assert events == [{"agent": "error", "status": "error", "message": message, "data": None}]
        assert leads.statements == []
        assert internet.requests == [] and internet.lookups == []


# ── What the caller is told ───────────────────────────────────────────

SECRET = "SECRET-\x1b[2J-detail"


class TestWhatTheCallerIsTold:
    @pytest.mark.parametrize("status_code", [401, 403, 500, 503])
    def test_no_status_code_of_the_store_reaches_the_stream(self, api, internet, status_code):
        internet.page(f"{SHOP}{SHOPIFY}", lambda request: httpx.Response(status_code, text=SECRET))
        internet.page(f"{SHOP}{WOO}", lambda request: httpx.Response(status_code, text=SECRET))

        events = stream(api)

        assert errors(events) == [DETECTION_FAILED]
        assert str(status_code) not in json.dumps(events)

    def test_no_exception_text_of_a_failed_connection_reaches_the_stream(self, api, internet):
        def refuse(request):
            raise httpx.ConnectError(f"{SECRET} All connection attempts failed")

        internet.page(f"{SHOP}{SHOPIFY}", refuse)
        internet.page(f"{SHOP}{WOO}", refuse)

        events = stream(api)

        assert errors(events) == [DETECTION_FAILED]
        assert "SECRET" not in json.dumps(events)

    def test_no_exception_text_of_a_failed_scan_reaches_the_stream(self, api, internet, monkeypatch, caplog):
        orchestrator = importlib.import_module("services.audit.audit_orchestrator")

        async def broken(store_url):
            raise RuntimeError(SECRET)

        monkeypatch.setattr(orchestrator, "scan_store", broken)

        with caplog.at_level("DEBUG"):
            events = stream(api)

        assert errors(events) == ["Could not scan the store. Please try again."]
        assert "SECRET" not in json.dumps(events)
        messages = logged(caplog)
        assert "Scout: store scan failed: RuntimeError" in messages  # its type, not its text (BUG-711)
        assert all(message.isprintable() for message in messages), [m for m in messages if not m.isprintable()]

    def test_no_exception_text_of_a_failed_pipeline_reaches_the_stream(
        self, api, internet, price_check, monkeypatch, caplog
    ):
        async def failing(store_url, email, category=None):
            yield {"agent": "scout", "status": "started", "message": "Scanning your storefront...", "data": None}
            raise RuntimeError(SECRET)

        monkeypatch.setattr(price_check, "run_price_check", failing)

        with caplog.at_level("DEBUG"):
            events = stream(api)

        assert events[-1] == {
            "agent": "error",
            "status": "error",
            "message": "An unexpected error occurred. Please try again.",
            "data": None,
        }
        assert "SECRET" not in json.dumps(events)
        messages = logged(caplog)
        assert "Price check stream error: RuntimeError" in messages  # its type, not its text (BUG-711)
        assert all(message.isprintable() for message in messages), [m for m in messages if not m.isprintable()]

    def test_a_completed_scan_logs_the_typed_url_quoted_and_cut(self, api, internet, leads, caplog):
        """Both lines that name the lead (stored, then given its report) quote the URL the caller typed, cut at 100."""
        internet.page(f"{SHOP}{SHOPIFY}", catalogue("Blue Widget"))
        typed = "https://shop.example/\x1b[2J?x=\x1b]0;t\x07"
        typed += "a" * (500 - len(typed))

        with caplog.at_level("DEBUG"):
            events = stream(api, typed)

        assert events[-1]["agent"] == "complete"
        assert [update["store_url"] for update in leads.updates] == [typed]
        messages = logged(caplog)
        assert f"Stored price check lead for {typed[:100]!r}" in messages
        assert f"Updated price check report for {typed[:100]!r}" in messages
        assert all(message.isprintable() for message in messages), [m for m in messages if not m.isprintable()]

    def test_a_store_name_holding_a_joiner_is_logged_quoted(self, api, internet, caplog):
        """
        IDNA allows a zero-width joiner after a virama, so a host that is scanned may hold
        one, and the store name is made from the host: logged quoted, like everything the
        caller typed.
        """
        host = "क्‌ष.example"
        spelled = importlib.import_module("core.url_validation").ascii_host(host)
        internet.resolve(spelled, [PUBLIC])
        internet.page(f"https://{spelled}{SHOPIFY}", catalogue("Blue Widget"))

        with caplog.at_level("DEBUG"):
            events = stream(api, host)

        store_name = events[-1]["data"]["store_name"]
        assert "‌" in store_name
        messages = logged(caplog)
        assert f"Generated report for {store_name!r}: 1 products, 0 competitors, $0/mo impact" in messages
        assert all(message.isprintable() for message in messages), [m for m in messages if not m.isprintable()]

    def test_nothing_the_caller_typed_reaches_a_log_line_raw_and_the_email_none_at_all(
        self, api, internet, price_check, caplog
    ):
        def refuse(request):
            raise httpx.ConnectError(SECRET)

        internet.page(f"{SHOP}{SHOPIFY}", refuse)
        email = "le\x1bad@example.com"

        with caplog.at_level("DEBUG"):
            stream(api, "https://shop.example/\x1b[2J?x=\x1b]0;title\x07", email)
            stream(api, "http://sho\x1bp.example", email)

        messages = logged(caplog)
        assert messages
        assert all(message.isprintable() for message in messages), [m for m in messages if not m.isprintable()]
        assert not any("le\\x1bad" in message or "@example.com" in message for message in messages)

    def test_a_product_title_from_the_store_reaches_no_log_line_raw(self, api, internet, caplog, monkeypatch):
        """Titles are the store's text. The pipeline logs one when its competitor search fails: quoted."""
        service = importlib.import_module("services.competitor_matching.service")

        async def failing_search(self, **kwargs):
            raise RuntimeError("search provider down")

        monkeypatch.setattr(service.CompetitorMatchingService, "find_competitors", failing_search)
        internet.page(f"{SHOP}{SHOPIFY}", catalogue("Blue\x1b[2J Widget\r\nINFO forged line", "Red Widget"))

        with caplog.at_level("DEBUG"):
            events = stream(api)

        assert events[-1]["agent"] == "complete"
        messages = logged(caplog)
        assert any("Blue" in message for message in messages)  # it is logged, as the line it belongs to
        assert all(message.isprintable() for message in messages), [m for m in messages if not m.isprintable()]

    def test_a_failed_insert_or_update_logs_neither_the_email_nor_the_url(self, api, internet, leads, caplog):
        """A database error's text repeats the statement's parameters, as SQLAlchemy's do: only its type is logged."""

        async def failing(statement, parameters=None):
            raise RuntimeError(f"[SQL: {statement}] [parameters: {parameters!r}]")

        leads.execute = failing
        internet.page(f"{SHOP}{SHOPIFY}", catalogue("Blue Widget"))

        with caplog.at_level("DEBUG"):
            events = stream(api, "https://shop.example/?ref=\x1b[2J", "le\x1bad@example.com")

        assert events[-1]["agent"] == "complete"  # storing the lead is best-effort: the scan goes on
        messages = logged(caplog)
        assert "Failed to store a price check lead: RuntimeError" in messages
        assert "Failed to update a price check lead's report: RuntimeError" in messages
        assert not any("example.com" in message or "\x1b" in message for message in messages)


# ── The headers of every stream ───────────────────────────────────────

ORIGIN = "https://www.getactualprice.com"
# What the route sets on every stream it answers: the marketing site reads it cross-origin, through EventSource.
STREAM_HEADERS = {
    "access-control-allow-origin": ORIGIN,  # an allowed origin, echoed
    "vary": "Origin",
    "cache-control": "no-cache",
    "connection": "keep-alive",
    "x-accel-buffering": "no",
}


def stream_headers(response: httpx.Response) -> dict:
    return {name: response.headers.get(name) for name in STREAM_HEADERS}


class TestTheHeadersOfEveryStream:
    @pytest.mark.parametrize(
        ("store_url", "email", "message"),
        [
            (SHOP, EMAIL, None),  # the scan's own stream
            ("", EMAIL, "Store URL is required."),
            ("https://shop.example/" + "a" * 480, EMAIL, "Store URL is too long."),
            (SHOP, "", "Email is required."),
            (SHOP, "a" * 244 + "@example.com", "Email is too long."),
        ],
    )
    def test_every_stream_carries_the_sse_and_cors_headers_as_before(self, api, internet, store_url, email, message):
        internet.page(f"{SHOP}{SHOPIFY}", catalogue("Blue Widget"))

        response = api.get(STREAM, params={"store_url": store_url, "email": email}, headers={"Origin": ORIGIN})

        events = events_of(response)
        assert stream_headers(response) == STREAM_HEADERS
        if message is None:
            assert errors(events) == [] and events[-1]["agent"] == "complete"
        else:
            assert events == [{"agent": "error", "status": "error", "message": message, "data": None}]

    def test_a_rate_limited_stream_carries_them_too(self, api, internet):
        for _ in range(10):
            stream(api, "", client="203.0.113.7")

        response = api.get(
            STREAM,
            params={"store_url": SHOP, "email": EMAIL},
            headers={"Origin": ORIGIN, "X-Real-IP": "203.0.113.7"},
        )

        assert events_of(response) == [{"agent": "error", "status": "error", "message": RATE_LIMITED, "data": None}]
        assert stream_headers(response) == STREAM_HEADERS


# ── POST /api/v1/prospect/analytics/event ────────────────────────────


class RecordingSession:
    def __init__(self):
        self.added: list = []

    def add(self, row) -> None:
        self.added.append(row)

    async def commit(self) -> None:
        pass


@pytest.fixture
def analytics(prospect_analytics):
    rate_limit = importlib.import_module("core.rate_limit")
    session = RecordingSession()

    async def get_session():
        yield session

    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    app.include_router(prospect_analytics.router, prefix="/api/v1")
    app.dependency_overrides[prospect_analytics.get_session] = get_session
    rate_limit.limiter.reset()
    client = TestClient(app)
    client.session = session
    yield client
    rate_limit.limiter.reset()


class TestProspectAnalyticsEvent:
    def test_the_stored_ip_hash_is_the_keyed_hash_of_the_visitors_address(self, analytics):
        response = analytics.post(
            EVENT,
            json={"event_type": "audit_started", "store_url": "shop.example"},
            headers={"X-Real-IP": "203.0.113.7", "X-Forwarded-For": "203.0.113.7, 152.233.40.1"},  # on Railway
        )

        assert response.json() == {"ok": True}
        [event] = analytics.session.added
        assert event.ip_hash == keyed_hash("203.0.113.7")
        assert event.ip_hash != hashlib.sha256(b"203.0.113.7").hexdigest()[:16]  # what it was: reversible
        assert event.ip_hash not in (keyed_hash("testclient"), keyed_hash("152.233.40.1"))  # no proxy's

    def test_an_ipv6_clients_ip_hash_is_the_keyed_hash_of_its_whole_address(self, analytics):
        """As in the price-check route: the hash of the address, not of the /64 a rate limit would count."""
        response = analytics.post(EVENT, json={"event_type": "page_view"}, headers={"X-Real-IP": "2001:db8:1:2::7"})

        assert response.json() == {"ok": True}
        [event] = analytics.session.added
        assert event.ip_hash == keyed_hash("2001:db8:1:2::7")
        assert event.ip_hash != keyed_hash("2001:db8:1:2::/64")

    def test_the_same_helper_as_the_price_check_route(self, analytics, api, internet, leads):
        analytics.post(EVENT, json={"event_type": "page_view"}, headers={"X-Real-IP": "198.51.100.4"})
        stream(api, "http://127.0.0.1", client="198.51.100.4")

        assert analytics.session.added[0].ip_hash == leads.inserts[0]["ip_hash"]

    def test_what_the_caller_sent_is_logged_quoted(self, analytics):
        structlog = pytest.importorskip("structlog")

        store_url = "sho\x1bp.example/" + "a" * 300
        input_mode = "u\x1b" + "x" * 8  # 10 characters, as many as the field takes

        with structlog.testing.capture_logs() as logged:
            analytics.post(
                EVENT, json={"event_type": "audit_started", "store_url": store_url, "input_mode": input_mode}
            )

        [entry] = [entry for entry in logged if entry["event"].startswith("Prospect event tracked")]
        assert entry["store_url"] == repr(store_url[:200])  # quoted, and cut
        assert entry["input_mode"] == repr(input_mode)
        assert all(str(value).isprintable() for value in entry.values())


# ── The helper ────────────────────────────────────────────────────────


class TestClientAddressHelper:
    def test_the_hash_is_the_documented_keyed_hash(self, client_address):
        assert client_address.KEY_LABEL == KEY_LABEL
        assert client_address.address_hash("203.0.113.7") == keyed_hash("203.0.113.7")

    def test_the_label_can_never_be_what_a_jwt_signs(self, client_address):
        """A JWT signs base64url "." base64url: a label with other characters is never one."""
        base64url = set(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.")
        assert set(client_address.KEY_LABEL) - base64url

    @pytest.mark.parametrize(
        ("written", "address"),
        [
            (" 203.0.113.7 ", "203.0.113.7"),
            ("::FFFF:203.0.113.7", "203.0.113.7"),
            ("2001:DB8::0001", "2001:db8::1"),
            ("testclient", "testclient"),
        ],
    )
    def test_one_address_has_one_hash_however_it_is_written(self, client_address, written, address):
        assert client_address.address_hash(written) == keyed_hash(address)

    def test_an_ipv6_client_is_its_64(self, client_address):
        key = client_address.client_key
        assert key("2001:db8:1:2::1") == key("2001:db8:1:2:ffff:ffff:ffff:ffff") == keyed_hash("2001:db8:1:2::/64")
        assert key("2001:db8:1:3::1") != key("2001:db8:1:2::1")
        assert key("203.0.113.7") == keyed_hash("203.0.113.7")
        assert key("203.0.113.8") != key("203.0.113.7")

    def test_any_text_is_hashed_without_an_error(self, client_address):
        for text in ("", "x" * 20_000, "\x00\x1b", "\ud800", "fe80::1%eth0"):
            assert len(client_address.address_hash(text)) == 64
            assert len(client_address.client_key(text)) == 64
