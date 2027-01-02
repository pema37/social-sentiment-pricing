"""
POST /api/v1/competitors/products/{competitor_product_id}/scrape, through the real route.

The route scrapes the competitor URL a signed-in user stored (registration is open, and
the site at that URL may be the user's own). Before 2026-12-01 only the first URL was
checked, redirects were followed unchecked, and the text of any exception went back in
the 502 and into competitors.last_error. Checked here, against the real route module
(loaded from its file, behind the real rate limiter, with the real scraper and the real
core.safe_fetch):

  * an internal URL is never requested, nor a redirect to an internal address; a redirect
    whose Location httpx cannot complete is refused once; a name whose second DNS answer
    is internal is contacted only at the address checked; a name that does not resolve
    is refused;
  * the 502 and competitors.last_error carry a fixed message, never exception or remote
    text;
  * an ordinary competitor page is scraped and its price recorded.

Replaced: the database session (a stand-in that hands the route its two rows and
records what it is given), who is signed in (no session cookie, so no Origin rule
applies), name resolution (a table) and the wire under safe_fetch (a stand-in that fails
the test on any request it was not prepared for). Nothing leaves the process. What the
price history holds after several reads: tests/test_competitor_page_price.py, on a real session.

The route module is imported from the real settings, like tests/test_api_health.py
does: run with test values in the environment and without backend/.env, as CI does.
"""

import asyncio
import contextlib
import importlib
import importlib.util
import socket
import sys
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from slowapi.errors import RateLimitExceeded

# The first test pays for importing the models, the database layer and the services.
pytestmark = pytest.mark.timeout(180)

ROUTE_FILE = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "competitors" / "scraping.py"
PUBLIC = "93.184.216.34"
PAGE = '<html><head><title>Widget</title></head><body><span class="price">$45.00</span></body></html>'


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: the route is loaded on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: the route is loaded on the real core.logging."""


# Everything first-party except models.*: a SQLModel table can be defined only once per
# process, so the table modules that are already imported are reused.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {name: module for name, module in sys.modules.items() if name.split(".", 1)[0] in _APPLICATION_PACKAGES}


@pytest.fixture(scope="module")
def route():
    """scraping.py on freshly imported application modules (other test files' copies may hold their stand-ins)."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost. Not
        # here, whatever the environment says: without Redis it uses its memory store.
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            rate_limit = importlib.import_module("core.rate_limit")
        spec = importlib.util.spec_from_file_location("competitor_scrape_route_tests_scraping", ROUTE_FILE)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield SimpleNamespace(
            scraping=module,
            rate_limit=rate_limit,
            scraper=importlib.import_module("services.competitor_scraper"),
            Competitor=importlib.import_module("models.competitor").Competitor,
            CompetitorProduct=importlib.import_module("models.competitor_product").CompetitorProduct,
        )
    finally:
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


# ---------------------------------------------------------------------------
# The network
# ---------------------------------------------------------------------------


class Resolver:
    """getaddrinfo() from a table; an entry lists one answer per lookup, the last repeating."""

    def __init__(self):
        self.table: dict[str, list] = {}
        self.lookups: list[str] = []

    def answers(self, name: str, *answers) -> None:
        self.table[name] = list(answers)

    def getaddrinfo(self, host, *args, **kwargs):
        self.lookups.append(host)
        answers = self.table.get(host)
        if answers is None:
            raise socket.gaierror(socket.EAI_NONAME, "no such host in the test's table")
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0)) for address in answer]


@pytest.fixture
def dns(route):
    resolver = Resolver()
    with patch("core.url_validation.socket.getaddrinfo", side_effect=resolver.getaddrinfo):
        yield resolver


class Network:
    """The wire under core.safe_fetch: answers with `handler`; a request while none is set fails the test."""

    def __init__(self):
        self.handler = None
        self.requests: list[httpx.Request] = []
        self.unexpected: list[str] = []

    def wire(self, verify):
        return httpx.MockTransport(self._handle)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.handler is None:
            self.unexpected.append(f"{request.method} {request.headers.get('host')}")
            raise AssertionError("a request this test prepared no answer for")
        answer = self.handler(request)
        if asyncio.iscoroutine(answer):
            answer = await answer
        return answer

    @property
    def addresses(self) -> list[str]:
        return [request.url.host for request in self.requests]


@pytest.fixture
def net(route):
    network = Network()
    with patch("core.safe_fetch._wire_transport", side_effect=network.wire):
        yield network
    assert network.unexpected == [], f"requests nothing was prepared for: {network.unexpected}"


def page(html: str = PAGE, status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, headers={"Content-Type": "text/html; charset=utf-8"}, content=html.encode())


def redirect(location: str) -> httpx.Response:
    return httpx.Response(302, headers=[(b"Location", location.encode())])


# ---------------------------------------------------------------------------
# The database and the application
# ---------------------------------------------------------------------------


class Rows:
    """
    Stands in for the request's AsyncSession: the route's six SELECTs get the product link, the competitor, the
    newest entry of the price history and our product's price, and once the page is read the link and that entry again (the
    currency of the merchant's store is not asked for: see `scrape`). Of its two commits the first gives the connection back before the page is read (BUG-726), the second saves
    what came of it.
    """

    def __init__(self, *rows):
        self._rows = list(rows)
        self.added: list = []
        self.commits = 0

    async def execute(self, statement):
        row = self._rows.pop(0)
        return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: row), scalar=lambda: row)

    def add(self, obj) -> None:
        self.added.append(obj)

    async def commit(self) -> None:
        self.commits += 1

    async def refresh(self, obj) -> None:
        return None


@pytest.fixture
def stored(route):
    """A competitor and one of its product links, as the route reads them."""
    user_id = uuid.uuid4()
    competitor = route.Competitor(user_id=user_id, name="Rival", scraping_config={})
    link = route.CompetitorProduct(
        product_id=uuid.uuid4(),
        competitor_id=competitor.id,
        competitor_product_name="Widget",
        competitor_product_url="https://shop.example/products/widget",
        current_price=Decimal("39.99"),
        last_price_update=datetime(2026, 12, 1, tzinfo=UTC),  # the page has shown it before
        price_available=True,
    )
    return SimpleNamespace(user=SimpleNamespace(id=user_id), competitor=competitor, link=link)


@pytest.fixture
async def scrape(route, stored, monkeypatch):
    """scrape(url) -> (response, Rows): POST the scrape route for a link storing `url`."""
    clients = []

    async def not_known(_db, _product_ids):
        return {}

    monkeypatch.setattr(route.scraping.competitor_prices, "product_currencies", not_known)

    async def call(url: str):
        stored.link.competitor_product_url = url
        rows = Rows(stored.link, stored.competitor, None, Decimal("40.00"), stored.link, None)
        app = FastAPI()
        app.state.limiter = route.rate_limit.limiter
        app.add_exception_handler(RateLimitExceeded, route.rate_limit.rate_limit_exceeded_handler)
        app.include_router(route.scraping.router, prefix="/api/v1/competitors")
        app.dependency_overrides[route.scraping.get_session] = lambda: rows
        app.dependency_overrides[route.scraping.get_current_user] = lambda: stored.user
        route.rate_limit.limiter.reset()
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="https://api.actualprice.test"
        )
        clients.append(client)
        response = await client.post(f"/api/v1/competitors/products/{stored.link.id}/scrape")
        return response, rows

    yield call
    for client in clients:
        await client.aclose()
    route.rate_limit.limiter.reset()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data/iam/security-credentials/",
        "http://127.0.0.1:6379/",
        "http://localhost:8000/api/v1/admin",
        "http://[::1]/",
        "http://10.0.0.5:8080/",
    ],
)
async def test_an_internal_url_is_never_requested_and_a_fixed_error_is_stored(route, stored, dns, net, scrape, url):
    dns.answers("localhost", ["127.0.0.1"])

    response, rows = await scrape(url)

    assert response.status_code == 502
    assert response.json() == {"detail": f"Scrape failed: {route.scraper.URL_REFUSED}"}
    assert stored.competitor.last_error == route.scraper.URL_REFUSED
    assert stored.competitor.consecutive_failures == 1
    assert rows.commits == 2
    assert net.requests == []


@pytest.mark.asyncio
async def test_a_link_without_a_url_is_no_failure_of_the_competitor(stored, net, scrape):
    response, rows = await scrape("")

    assert response.status_code == 400
    assert response.json() == {"detail": "This competitor product has no URL to read its price from."}
    assert (stored.competitor.consecutive_failures, stored.competitor.last_error, rows.commits) == (0, None, 0)
    assert net.requests == []


@pytest.mark.asyncio
async def test_a_redirect_to_an_internal_address_is_not_followed(route, stored, dns, net, scrape):
    dns.answers("shop.example", [PUBLIC])
    net.handler = lambda request: redirect("http://10.0.0.5/admin")

    response, _rows = await scrape("https://shop.example/products/widget")

    assert response.status_code == 502
    assert response.json() == {"detail": f"Scrape failed: {route.scraper.URL_REFUSED}"}
    assert net.addresses == [PUBLIC]


@pytest.mark.asyncio
async def test_a_redirect_to_a_location_httpx_cannot_complete_is_refused_once(route, stored, dns, net, scrape):
    # "http:127.0.0.1/": a scheme and no host. It was taken for a failed connection (three
    # requests, "the connection to the site failed"); core.safe_fetch now refuses it.
    dns.answers("shop.example", [PUBLIC])
    net.handler = lambda request: redirect("http:127.0.0.1/")

    response, rows = await scrape("https://shop.example/products/widget")

    assert response.status_code == 502
    assert response.json() == {"detail": f"Scrape failed: {route.scraper.RESPONSE_REFUSED}"}
    assert stored.competitor.last_error == route.scraper.RESPONSE_REFUSED
    assert rows.commits == 2
    assert net.addresses == [PUBLIC]


@pytest.mark.asyncio
async def test_a_name_whose_second_answer_is_internal_is_contacted_only_at_the_address_checked(
    route, stored, dns, net, scrape
):
    dns.answers("shop.example", [PUBLIC], ["10.0.0.5"])
    net.handler = lambda request: page()

    response, rows = await scrape("https://shop.example/products/widget")

    assert response.status_code == 200
    assert Decimal(response.json()["new_price"]) == Decimal("45.00")
    assert dns.lookups == ["shop.example"]
    assert net.addresses == [PUBLIC]
    assert stored.competitor.last_error is None
    assert stored.link.current_price == Decimal("45.00")
    assert rows.commits == 2


@pytest.mark.asyncio
async def test_a_name_that_does_not_resolve_is_refused(route, stored, dns, net, scrape):
    response, _rows = await scrape("https://nowhere.example/products/widget")

    assert response.status_code == 502
    assert response.json() == {"detail": f"Scrape failed: {route.scraper.HOST_UNRESOLVED}"}
    assert stored.competitor.last_error == route.scraper.HOST_UNRESOLVED
    assert net.requests == []


@pytest.mark.asyncio
async def test_no_exception_or_remote_text_reaches_the_caller_or_the_database(route, stored, dns, net, scrape):
    dns.answers("shop.example", [PUBLIC])

    def not_http(request):
        raise httpx.RemoteProtocolError("illegal status line: b'SSH-2.0-OpenSSH_9.6 secret-banner'", request=request)

    net.handler = not_http

    response, _rows = await scrape("https://shop.example/products/widget")

    assert response.status_code == 502
    assert response.json() == {"detail": f"Scrape failed: {route.scraper.CONNECTION_FAILED}"}
    assert stored.competitor.last_error == route.scraper.CONNECTION_FAILED
    assert "secret" not in response.text
    assert len(net.requests) == 3  # the retry loop: three attempts


@pytest.mark.asyncio
async def test_a_page_that_answers_with_an_error_status_is_reported_by_its_code(route, stored, dns, net, scrape):
    dns.answers("shop.example", [PUBLIC])
    net.handler = lambda request: page("<html>Forbidden: secret-detail</html>", status_code=403)

    response, _rows = await scrape("https://shop.example/products/widget")

    assert response.status_code == 502
    assert response.json() == {"detail": "Scrape failed: HTTP 403"}
    assert stored.competitor.last_error == "HTTP 403"


@pytest.mark.asyncio
async def test_an_ordinary_competitor_page_is_scraped_and_its_price_recorded(route, stored, dns, net, scrape):
    dns.answers("shop.example", [PUBLIC])
    dns.answers("www.shop.example", [PUBLIC])
    net.handler = lambda request: (
        redirect("https://www.shop.example/products/widget") if request.headers["host"] == "shop.example" else page()
    )

    response, rows = await scrape("https://shop.example/products/widget")

    assert response.status_code == 200
    body = response.json()
    assert Decimal(body["old_price"]) == Decimal("39.99")
    assert Decimal(body["new_price"]) == Decimal("45.00")
    assert body["change_type"] == "increase"
    assert stored.competitor.consecutive_failures == 0
    assert stored.competitor.last_error is None
    assert [request.headers["host"] for request in net.requests] == ["shop.example", "www.shop.example"]
    history = [row for row in rows.added if type(row).__name__ == "CompetitorPriceHistory"]
    assert len(history) == 1
    assert history[0].new_price == Decimal("45.00")
    assert history[0].scraped_url == "https://shop.example/products/widget"
    assert rows.commits == 2


@pytest.mark.asyncio
async def test_a_product_sold_out_at_an_unchanged_price_is_no_longer_available(route, stored, dns, net, scrape):
    """Only a changed price saved anything: the product stayed "available", its price as old as before."""
    dns.answers("shop.example", [PUBLIC])
    net.handler = lambda request: page('<span class="price">€39.99</span> Sold out')
    stored.link.currency = "EUR"
    before = stored.link.last_price_update

    response, rows = await scrape("https://shop.example/products/widget")

    body = response.json()
    assert (body["change_type"], body["was_available"], body["is_available"]) == ("no_change", True, False)
    assert stored.link.price_available is False
    assert stored.link.last_price_update != before
    assert not [row for row in rows.added if type(row).__name__ == "CompetitorPriceHistory"]


@pytest.mark.asyncio
async def test_the_currency_of_the_page_is_stored_with_the_price(route, stored, dns, net, scrape):
    """BUG-625: "€39.99" was stored as US dollars, and 39.99 as an unchanged price."""
    stored.link.currency = "USD"
    dns.answers("shop.example", [PUBLIC])
    net.handler = lambda request: page('<span class="price">€39.99</span>')

    response, _rows = await scrape("https://shop.example/products/widget")

    body = response.json()
    assert (body["currency"], body["change_type"], body["change_percent"]) == ("EUR", "initial", None)
    assert (stored.link.currency, stored.link.current_price) == ("EUR", Decimal("39.99"))
