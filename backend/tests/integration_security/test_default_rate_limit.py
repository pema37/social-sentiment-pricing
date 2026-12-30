"""
The limiter's default limit in main.py's application (BUG-708).

main.py installs slowapi's SlowAPIMiddleware: an HTTP route without @limiter.limit takes
core.rate_limit's default, 100 requests a minute per client address and URL path. Left out, with
@limiter.exempt, are the routes whose timing Shopify, the payment service or the platform decides,
and the sync status, which every open tab of the Integrations page asks every 2 seconds while a
store syncs. The four lists that a page reads whole, one request per 100 rows, take 600 a minute.

The application is main.py's, built from the real modules (conftest.py), its database replaced by
SQLite, as in test_error_contract.py. Nothing is sent over the network but to a port of this machine.
The limits when Redis fails are in test_limits_without_redis.py.
"""

import importlib
import logging
import re
import socket
from collections import Counter
from unittest.mock import MagicMock, patch

import httpx
import pytest
import pytest_asyncio
import structlog
from fastapi.routing import APIRoute
from slowapi import Limiter
from sqlmodel import SQLModel

_REAL_ASYNC_CLIENT = httpx.AsyncClient  # kept before any test replaces it (see conftest.network)

pytestmark = pytest.mark.timeout(300)  # the first test imports the whole application

BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL
PAGE = "https://app.actualprice.test"  # conftest.FRONTEND_URL
RATE_LIMITED = {"detail": "Too many requests. Please try again later."}

A_STORE = "00000000-0000-4000-8000-000000000000"

# (method, path) of the routes that others call at their own pace, or the app polls.
NOT_LIMITED = [
    ("GET", "/health"),
    ("GET", "/health/live"),
    ("GET", "/health/ready"),
    ("GET", "/api/v1/integrations/shopify/install"),
    ("GET", "/api/v1/integrations/shopify/install/products"),
    ("GET", "/api/v1/integrations/oauth/callback"),
    ("POST", "/api/v1/integrations/shopify/gdpr/customers/data_request"),
    ("POST", "/api/v1/integrations/shopify/gdpr/customers/redact"),
    ("POST", "/api/v1/integrations/shopify/gdpr/shop/redact"),
    ("POST", "/api/v1/integrations/shopify/billing/webhook/subscriptions-update"),
    ("POST", "/api/v1/integrations/shopify/billing/webhook/app-uninstalled"),
    ("POST", "/api/v1/payments/webhook/mnee"),
    ("GET", "/api/v1/integrations/sync/status/all"),
    ("GET", f"/api/v1/integrations/{A_STORE}/sync/status"),
]

# (path, handler) of the lists that a page reads whole (frontend: lib/api/all-pages.ts).
READ_WHOLE = [
    ("/api/v1/products", "api.v1.routes.products.list_products"),
    ("/api/v1/competitors/", "api.v1.routes.competitors.crud.list_competitors"),
    ("/api/v1/competitors/products/", "api.v1.routes.competitors.products.list_competitor_products"),
    ("/api/v1/pricing/rules", "api.v1.routes.pricing.rules.list_rules"),
]


@pytest.fixture(scope="module")
def production(real_application_modules):
    """main.py's application, as in test_r3b_authfix_default_rate_limit.py."""
    root_logger = logging.getLogger()
    handlers, level = list(root_logger.handlers), root_logger.level
    structlog_config = structlog.get_config() if structlog.is_configured() else None
    try:
        try:
            with patch("sentry_sdk.init"):
                main = importlib.import_module("main")
        finally:
            root_logger.handlers[:] = handlers
            root_logger.setLevel(level)
        yield main.app
    finally:
        if structlog_config is None:
            structlog.reset_defaults()
        else:
            structlog.configure(**structlog_config)


@pytest.fixture
def rate_limit(production):
    return importlib.import_module("core.rate_limit")


@pytest_asyncio.fixture
async def client(production, session_factory, rate_limit):
    get_session = importlib.import_module("db.session").get_session

    async def _get_session():
        async with session_factory() as session:
            yield session

    production.dependency_overrides[get_session] = _get_session
    rate_limit.limiter.reset()
    api = _REAL_ASYNC_CLIENT(
        transport=httpx.ASGITransport(app=production, raise_app_exceptions=False),
        base_url=BACKEND,
        headers={"X-Real-IP": "198.51.100.23"},
    )
    try:
        yield api
    finally:
        await api.aclose()
        production.dependency_overrides.clear()
        rate_limit.limiter.reset()


@pytest_asyncio.fixture
async def signed_in(client, sqlite, tables, db):
    """A merchant's bearer token; the tables of the lists that conftest.sqlite leaves out are made too."""
    more = [("competitor", "Competitor"), ("competitor_product", "CompetitorProduct"), ("pricing_rule", "PricingRule")]
    more_tables = [getattr(importlib.import_module(f"models.{module}"), name).__table__ for module, name in more]
    async with sqlite.engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=more_tables)
    merchant = tables.User(email="merchant@example.com", hashed_password="x", is_active=True)
    db.add(merchant)
    await db.commit()
    token = importlib.import_module("core.security").create_access_token({"sub": str(merchant.id)})
    return {"Authorization": f"Bearer {token}"}


@pytest_asyncio.fixture
async def visit(client, production):
    """
    A visitor's request to a route with the default limit, as Railway passes it on (seen on
    2026-12-29): the edge connects from an inner address and writes the visitor's own in X-Real-IP;
    X-Forwarded-For ends with one of its proxies. Returns the answer's status.
    """

    async def send(
        visitor: str,
        *,
        route: tuple[str, str] = ("POST", "/api/v1/auth/logout"),
        edge: str = "100.64.0.3",
        proxy: str = "152.233.40.1",
        **sent: str,
    ) -> int:
        async with _REAL_ASYNC_CLIENT(
            transport=httpx.ASGITransport(app=production, raise_app_exceptions=False, client=(edge, 40000)),
            base_url=BACKEND,
        ) as railway:
            headers = {**sent, "X-Real-IP": visitor, "X-Forwarded-For": f"{visitor}, {proxy}"}
            return (await railway.request(*route, headers=headers)).status_code

    return send


@pytest.fixture
def three_a_minute(rate_limit, monkeypatch):
    """The default limit at 3 a minute, to keep the test short."""
    small = Limiter(key_func=rate_limit.limiter._key_func, default_limits=["3/minute"])
    monkeypatch.setattr(rate_limit.limiter, "_default_limits", small._default_limits)


class TestWhomTheLimitsCount:
    """The visitor, not the proxy it comes through (BUG-1109)."""

    async def test_visitors_who_come_through_one_proxy_have_their_own_counts(self, visit, three_a_minute):
        assert [await visit("203.0.113.7") for _ in range(4)] == [200, 200, 200, 429]
        assert await visit("203.0.113.8") == 200

    async def test_a_visitor_has_one_count_through_every_proxy(self, visit, three_a_minute):
        ways = [("100.64.0.3", "152.233.40.1"), ("100.64.0.9", "152.233.41.7"), ("10.213.4.5", "152.233.40.1")]
        codes = [await visit("203.0.113.7", edge=edge, proxy=proxy) for edge, proxy in [*ways, ways[0]]]
        assert codes == [200, 200, 200, 429]

    async def test_the_headers_that_railway_leaves_as_sent_give_no_new_count(self, visit, three_a_minute):
        sent = [
            {"Forwarded": "for=198.51.100.1"},
            {"X_Real_IP": "198.51.100.2"},
            {"CF-Connecting-IP": "198.51.100.3"},
            {"X-Client-IP": "198.51.100.4"},
        ]
        codes = [await visit("203.0.113.7", **header) for header in sent]
        assert codes == [200, 200, 200, 429]

    async def test_a_new_address_of_an_ipv6_network_gives_no_new_count(self, visit, three_a_minute):
        codes = [await visit(f"2001:db8:1:2::{number}") for number in range(1, 5)]
        assert codes == [200, 200, 200, 429]

    async def test_a_cloudflare_worker_gets_no_count_by_the_address_it_names(self, visit, three_a_minute):
        """Neither a new count with a new address, nor the count of the visitor whose address it names."""
        named = ["203.0.113.7", "203.0.113.7", "203.0.113.7", "203.0.113.8"]
        codes = [await visit(one, **{"CF-Connecting-IP": one, "CF-Worker": "worker.example"}) for one in named]
        assert codes == [200, 200, 200, 429]
        assert await visit("203.0.113.7") == 200

    @pytest.mark.parametrize("route", [("POST", "/api/v1/auth/logout"), ("GET", "/api/v1/market-trends/health")])
    async def test_the_log_shows_a_refused_request_and_no_address(self, visit, three_a_minute, caplog, route):
        """slowapi logs its key, the visitor's address, with every refusal (BUG-166): its line is off."""
        caplog.set_level(logging.INFO)
        assert [await visit("203.0.113.7", route=route) for _ in range(4)] == [200, 200, 200, 429]

        lines = [record.getMessage() for record in caplog.records]
        assert [line for line in lines if "429" in line and route[1] in line]
        assert not [line for line in lines if "203.0.113" in line]


class TestTheDefaultLimit:
    async def test_the_101st_request_to_a_route_without_a_limit_is_refused(self, client):
        answers = [await client.post("/api/v1/auth/logout") for _ in range(101)]

        assert Counter(answer.status_code for answer in answers) == {200: 100, 429: 1}
        assert answers[-1].status_code == 429
        assert answers[-1].json() == RATE_LIMITED
        assert answers[-1].headers["Retry-After"] == "60"

    async def test_a_refusal_keeps_its_cors_headers_and_correlation_id(self, client, three_a_minute, production):
        cors = next(m for m in production.user_middleware if m.cls.__name__ == "CORSMiddleware")
        origin = next(iter(cors.kwargs["allow_origins"]))
        for _ in range(3):
            await client.post("/api/v1/auth/logout", headers={"Origin": origin})
        refused = await client.post("/api/v1/auth/logout", headers={"Origin": origin})

        assert refused.status_code == 429
        assert refused.headers["access-control-allow-origin"] in (origin, "*")
        assert refused.headers["X-Correlation-ID"]

    async def test_another_address_and_another_path_have_their_own_count(self, client, three_a_minute):
        for _ in range(4):
            last = await client.post("/api/v1/auth/logout")
        assert last.status_code == 429

        other_address = await client.post("/api/v1/auth/logout", headers={"X-Real-IP": "198.51.100.24"})
        assert other_address.status_code == 200
        assert (await client.get("/api/v1/products")).status_code == 401

    async def test_a_route_with_its_own_limit_keeps_it(self, client, three_a_minute):
        """Five a minute, not the default's three."""
        answers = [(await client.post("/api/v1/auth/refresh")).status_code for _ in range(6)]
        assert answers == [401] * 5 + [429]

    @pytest.mark.parametrize(("method", "path"), NOT_LIMITED, ids=[f"{m} {p}" for m, p in NOT_LIMITED])
    async def test_a_route_called_or_polled_at_its_own_pace_is_not_limited(self, client, three_a_minute, method, path):
        codes = [(await client.request(method, path)).status_code for _ in range(5)]
        assert 429 not in codes
        assert 404 not in codes, "the path is not a route: the test would prove nothing"

    @pytest.mark.parametrize(("path", "handler"), READ_WHOLE, ids=[path for path, _handler in READ_WHOLE])
    async def test_a_list_that_a_page_reads_whole_has_a_higher_limit(
        self, client, three_a_minute, signed_in, rate_limit, path, handler
    ):
        """With 5,000 products a page asks 50 times: two views would have used up the default's 100."""
        pages = [await client.get(path, params={"page": page}, headers=signed_in) for page in range(1, 6)]
        assert [page.status_code for page in pages] == [200] * 5

        assert [str(own.limit) for own in rate_limit.limiter._route_limits[handler]] == ["600 per 1 minute"]

    def test_no_webhook_takes_the_default(self, production, rate_limit):
        """A shop, a payment service or Shopify sends them at its own pace: a new one is exempt or has its own limit."""
        limiter, forgotten, seen = rate_limit.limiter, [], 0
        for route in production.routes:
            if isinstance(route, APIRoute) and "POST" in route.methods and re.search(r"/webhooks?/|/gdpr/", route.path):
                seen += 1
                name = f"{route.endpoint.__module__}.{route.endpoint.__name__}"
                if name not in limiter._exempt_routes and name not in limiter._route_limits:
                    forgotten.append(f"{route.path} ({name})")
        assert seen >= 8
        assert forgotten == []


async def test_a_lost_redis_leaves_the_default_limit_counted_in_memory(rate_limit, three_a_minute):
    """A route that only the middleware limits, on core.rate_limit's limiter for a Redis that is gone after the start."""
    import redis
    from fastapi import FastAPI
    from slowapi.errors import RateLimitExceeded
    from slowapi.middleware import SlowAPIMiddleware

    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        url = f"redis://127.1:{free.getsockname()[1]}/0"  # core.rate_limit skips Redis on "localhost" and 127.0.0.1
    clients = [MagicMock()]  # the ping at the start is answered, nothing after it
    real = redis.from_url

    def from_url(*args, **options):
        return clients.pop() if clients else real(*args, **options)

    with patch.object(rate_limit.settings, "REDIS_URL", url), patch("redis.from_url", side_effect=from_url):
        limiter = rate_limit._create_limiter()
    assert type(limiter.limiter.storage).__name__ == "RedisOrMemoryStorage"
    limiter._default_limits = rate_limit.limiter._default_limits  # three_a_minute

    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    app.add_middleware(SlowAPIMiddleware)

    @app.get("/plain")
    async def plain():
        return {"ok": True}

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url=BACKEND) as api:
        assert [(await api.get("/plain")).status_code for _ in range(4)] == [200] * 3 + [429]
