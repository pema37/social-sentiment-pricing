"""
Fixtures for the integration-layer security tests: the Shopify OAuth callback and
install route, the Shopify host rule, WooCommerce store URLs, deletes on a real session.

What runs in these tests is the real code: route modules loaded from their files, the
real services, the real settings object. Three things are replaced.

  * The network (`network`). While a test uses it, host names are resolved from a
    table (a name that is not in it does not resolve; shop hosts excepted, see
    Network.getaddrinfo), and every httpx.AsyncClient that application code builds
    sends to an httpx.MockTransport: a client on core.safe_fetch.PinnedTransport (the
    store API clients) keeps that transport, which looks the host up in the table and
    sends to the mock what it would send to the address it checked; any other client
    gets the mock as its transport. A request the test prepared no answer for is
    recorded and fails the test when it ends. Nothing leaves the process.
  * The database. `untouched_db` fails the test if anything at all is asked of it.
    `db` is a real AsyncSession on in-memory SQLite; it needs the aiosqlite driver
    (requirements-dev.txt) and the tests that use it are skipped where that is missing.
  * Who is logged in: `make_app(..., user=...)` overrides get_current_user.

The application modules are imported from the real settings, like tests/test_api_health.py
does: run with test values in the environment and without backend/.env, as CI does.
"""

import asyncio
import contextlib
import hashlib
import hmac
import importlib
import importlib.util
import logging
import re
import socket
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from fastapi import FastAPI
from slowapi.errors import RateLimitExceeded
from sqlalchemy import JSON, DateTime, Uuid, event
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

BACKEND_DIR = Path(__file__).resolve().parents[2]
INTEGRATION_ROUTES = BACKEND_DIR / "api" / "v1" / "routes" / "integrations"

CLIENT_ID = "test-client-id"
CLIENT_SECRET = "test-client-secret-for-hmac"
FRONTEND_URL = "https://app.actualprice.test"
BACKEND_URL = "https://api.actualprice.test"

PUBLIC_IP = "93.184.216.34"

# The class itself, kept before any test replaces httpx.AsyncClient (see `network`).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

# ---------------------------------------------------------------------------
# The real application, not other test files' stand-ins
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: these tests need the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: these tests need the real core.logging."""


# Everything first-party except models.*: a SQLModel table can be defined only once per
# process, so the table modules that are already imported have to be reused.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {name: module for name, module in sys.modules.items() if name.split(".", 1)[0] in _APPLICATION_PACKAGES}


@pytest.fixture(scope="module", autouse=True)
def real_application_modules():
    """
    Import the application modules from disk for the tests of one file.

    Many test files import services while their own stand-ins are in sys.modules
    (tests/test_shopify_service.py imports ShopifyService on top of a fake base class,
    a fake RetryableClient and a mocked retry helper). tests/conftest.py takes the
    stand-ins out again, but the modules imported in the meantime stay cached and keep
    the fakes they bound. A security test that ran on those would prove nothing. So
    the cached copies are set aside, the tests import real ones, and the cached ones
    are put back afterwards for the files that made them (the approach of
    tests/test_api_health.py).

    Consequence for the test files in this directory: import application modules
    inside fixtures and tests, never at the top of the file.
    """
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost. Not
        # here, whatever the environment says: without Redis it uses its memory store.
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            importlib.import_module("core.rate_limit")
        yield
    finally:
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


class _Routes:
    """
    The route modules of api/v1/routes/integrations, each loaded straight from its
    file on first use: `routes.oauth`, `routes.shopify_install`, `routes.crud`, ...

    Importing one as api.v1.routes.integrations.<name> would run the package __init__
    files first, and those import every router of the application.
    """

    def __init__(self):
        self._loaded = {}

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        if name not in self._loaded:
            path = INTEGRATION_ROUTES / f"{name}.py"
            spec = importlib.util.spec_from_file_location(f"integration_security_{name}_routes", path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            self._loaded[name] = module
        return self._loaded[name]


@pytest.fixture(scope="module")
def routes(real_application_modules):
    return _Routes()


@pytest.fixture(autouse=True)
def settings(monkeypatch):
    """The real settings object, with the values these tests depend on pinned (for every test here)."""
    real = importlib.import_module("core.config").settings
    monkeypatch.setattr(real, "SHOPIFY_CLIENT_ID", CLIENT_ID)
    monkeypatch.setattr(real, "SHOPIFY_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setattr(real, "FRONTEND_URL", FRONTEND_URL)
    monkeypatch.setattr(real, "BACKEND_URL", BACKEND_URL)
    return real


# ---------------------------------------------------------------------------
# Shopify's signature
# ---------------------------------------------------------------------------


def shopify_hmac(params: dict[str, str], secret: str = CLIENT_SECRET) -> str:
    """
    The hmac Shopify computes for a redirect carrying `params`.

    Written out here independently of the code under test, from Shopify's description:
    every parameter except hmac as name=value, sorted by name, joined with "&",
    HMAC-SHA256 keyed with the client secret, hex digest.
    """
    message = "&".join(f"{name}={params[name]}" for name in sorted(params) if name != "hmac")
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


@pytest.fixture
def signed():
    """signed(params) -> params plus the hmac Shopify would add (signed(params, secret) for another key)."""

    def sign(params: dict[str, str], secret: str = CLIENT_SECRET) -> dict[str, str]:
        return {**params, "hmac": shopify_hmac(params, secret)}

    return sign


# ---------------------------------------------------------------------------
# The network
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Connection:
    """
    Where one request went. address: the IP address it was sent to (None for a client that
    is not pinned, unless the test asked for its connect-time lookup, see
    Network.unpinned_clients_resolve); host: its Host header; sni: the name given to TLS
    (None for a client that is not pinned); pinned: sent through
    core.safe_fetch.PinnedTransport.
    """

    address: str | None
    host: str
    sni: str | None
    pinned: bool


# Shopify's DNS answers for every shop host; so does this one (see Network.getaddrinfo).
_SHOP_HOST = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\.myshopify\.com")

# Shopify's token endpoint refuses a form-encoded request, the only kind the app sends, with an
# HTML page unless the request asks for JSON (BUG-823; measured by another developer:
# https://github.com/PostHog/posthog/pull/86474). Network does the same to a prepared answer.
_TOKEN_ENDPOINT = "/admin/oauth/access_token"
_TOKEN_ERROR_PAGE = "<!DOCTYPE html><html><head><title>Oauth error</title></head><body>Oauth error</body></html>"


def _refused_in_html(request: httpx.Request, answer: httpx.Response) -> bool:
    asks_for_json = "application/json" in request.headers.get("accept", "")
    return request.url.path == _TOKEN_ENDPOINT and answer.is_client_error and not asks_for_json


class Network:
    """What the internet answers. Every request, every connection and every name lookup is recorded."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.connections: list[Connection] = []
        self.unexpected: list[str] = []
        self.lookups: list[str] = []
        # True: a client that is not pinned looks the host up again when it connects, as
        # httpx does, and its Connection records that answer. For tests that show what a
        # second lookup would reach; off by default (it is one more lookup per request).
        self.unpinned_clients_resolve = False
        self._answers: dict[tuple[str, str], object] = {}
        self._addresses: dict[str, list] = {}

    # -- preparing a test -------------------------------------------------
    def answer(self, method: str, url: str, response) -> None:
        """`response`: an httpx.Response, an exception to raise, or a callable taking the request."""
        self._answers[(method.upper(), url)] = response

    def resolve(self, host: str, address: str = PUBLIC_IP) -> None:
        """`host` answers every lookup with `address`."""
        self.resolve_in_turn(host, [address])

    def resolve_in_turn(self, host: str, *answers) -> None:
        """
        `host` answers each lookup with the next of `answers`, the last one repeating, as a
        DNS server may answer differently each time it is asked. An answer is a list of
        addresses, or an exception the lookup raises.
        """
        self._addresses[host] = list(answers)

    def answer_webhook_registration(self, store: str) -> None:
        """
        The WooCommerce store at `store` has no webhook yet and takes new ones: what registering
        its webhooks asks (WooCommerceService.register_webhooks), the list and a POST per topic.
        Its keys may write, which is asked before they are saved (WooCommerceService.may_write).
        """
        self.answer("POST", f"{store}/wp-json/wc/v3/products/batch", httpx.Response(200, json=[]))
        webhooks = f"{store}/wp-json/wc/v3/webhooks"
        self.answer(
            "GET", f"{webhooks}?per_page=100&page=1", httpx.Response(200, json=[], headers={"X-WP-TotalPages": "1"})
        )
        self.answer("POST", webhooks, lambda _request: httpx.Response(201, json={"id": 7}))

    # -- what the code under test did --------------------------------------
    @property
    def sent(self) -> list[tuple[str, str]]:
        return [(request.method, str(request.url)) for request in self.requests]

    # -- plumbing -----------------------------------------------------------
    async def handle(self, request: httpx.Request) -> httpx.Response:
        """A request from a client that is not pinned (it is sent to the name in its URL)."""
        address = None
        if self.unpinned_clients_resolve:
            try:
                address = self.getaddrinfo(request.url.host)[0][4][0]
            except socket.gaierror as exc:  # what httpx makes of a failed lookup
                raise httpx.ConnectError("name resolution failed", request=request) from exc
        self.connections.append(Connection(address, request.url.netloc.decode("ascii"), None, pinned=False))
        return await self._answer(request)

    async def handle_pinned(self, request: httpx.Request) -> httpx.Response:
        """
        What PinnedTransport sends: a request for the checked address, the name in its Host
        header and in its sni_hostname extension. Recorded with both, then answered as the
        request for the name it is (as the store at that address would).
        """
        host = request.headers["host"]
        sni = request.extensions.get("sni_hostname")
        self.connections.append(Connection(request.url.host, host, sni, pinned=True))
        url = f"{request.url.scheme}://{host}{request.url.raw_path.decode('ascii')}"
        return await self._answer(httpx.Request(request.method, url, headers=request.headers, content=request.content))

    async def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self._answers.get((request.method, str(request.url)))
        if answer is None:
            self.unexpected.append(f"{request.method} {request.url}")
            return httpx.Response(599, text="unexpected request in a test")
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer):
            answer = answer(request)
        if _refused_in_html(request, answer):
            answer = httpx.Response(answer.status_code, html=_TOKEN_ERROR_PAGE)
        # A copy per request: one prepared answer may be asked for several times (retries).
        return httpx.Response(answer.status_code, headers=answer.headers, content=answer.content)

    def getaddrinfo(self, host, *args, **kwargs):
        """
        The table's answer for `host`. A shop host (<name>.myshopify.com) not in the table
        answers PUBLIC_IP: Shopify's DNS answers for every shop, and every Shopify request
        now looks its host up (PinnedTransport). Any other name not in the table does not
        resolve.
        """
        self.lookups.append(host)
        answers = self._addresses.get(host)
        if answers is None and _SHOP_HOST.fullmatch(host):
            answers = [[PUBLIC_IP]]
        if answers is None:
            raise socket.gaierror(f"no such host in this test: {host}")
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, BaseException):
            raise answer
        return [
            (socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))
            for address in answer
        ]


@pytest.fixture
def network(monkeypatch):
    """
    Replaces the network for one test and fails it if the code under test made a
    request the test did not prepare an answer for.

    httpx.AsyncClient is replaced where every module looks it up (the httpx module),
    so clients built anywhere in the application send to the mock. Application code
    keeps its own client construction, timeouts and request building. A client on
    core.safe_fetch.PinnedTransport keeps it: the transport looks the host up (in the
    table: socket.getaddrinfo is replaced), judges the addresses, and hands what it
    sends to the mock instead of a connection (core.safe_fetch._wire_transport, the seam
    core/safe_fetch.py documents). Any other client gets the mock as its transport. The
    retry helper's pauses are skipped, and so are the rate-limit tracker's
    (RateLimitTracker.wait_if_needed, which still returns the pause): a test that left a
    store rate limited (THROTTLED, a nearly empty cost bucket, a 429) slept for it, up to
    rate_limit.MAX_WAIT_SECONDS. A test that records those pauses sets its own stand-in for
    rate_limit.asyncio after this fixture (`sleeps`, `waits`).
    """
    net = Network()
    safe_fetch = importlib.import_module("core.safe_fetch")

    def client(*args, **kwargs):
        if not isinstance(kwargs.get("transport"), safe_fetch.PinnedTransport):
            kwargs["transport"] = httpx.MockTransport(net.handle)
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    monkeypatch.setattr(socket, "getaddrinfo", net.getaddrinfo)
    monkeypatch.setattr(safe_fetch, "_wire_transport", lambda verify: httpx.MockTransport(net.handle_pinned))
    retry = importlib.import_module("services.integration.retry")
    monkeypatch.setattr(retry, "calculate_backoff_delay", lambda *args, **kwargs: 0)
    rate_limit = importlib.import_module("services.integration.rate_limit")
    monkeypatch.setattr(rate_limit, "asyncio", SimpleNamespace(sleep=AsyncMock(), Lock=asyncio.Lock))
    # What RetryableClient remembers per store, across requests: every test starts without it.
    importlib.import_module("services.integration.circuit_breaker").circuit_breaker_registry._breakers.clear()
    rate_limit.rate_limit_tracker._states.clear()

    yield net

    assert net.unexpected == [], f"requests nothing was prepared for: {net.unexpected}"


# ---------------------------------------------------------------------------
# The database
# ---------------------------------------------------------------------------


class UntouchedSession:
    """Stands in for the AsyncSession of a request that must be refused: any use is recorded and raises."""

    def __init__(self):
        self.used: list[str] = []

    def __getattr__(self, name):
        self.used.append(name)
        raise AssertionError(f"the database session was used: .{name}")


@pytest.fixture
def untouched_db():
    return UntouchedSession()


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    """Text column: a column declared UUID has NUMERIC affinity in SQLite and mangles all-digit ids."""
    return "CHAR(32)"


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    """SQLite has no JSONB; its JSON type stores the same documents."""
    return "JSON"


class _TimestampTZ(SQLITE_DATETIME):
    """DateTime(timezone=True) the way Postgres returns it: aware, in UTC (SQLite returns naive values)."""

    def bind_processor(self, dialect):
        process = super().bind_processor(dialect)

        def to_utc(value):
            if isinstance(value, datetime) and value.tzinfo is not None:
                value = value.astimezone(UTC)
            return process(value)

        return to_utc if self.timezone else process

    def result_processor(self, dialect, coltype):
        process = super().result_processor(dialect, coltype)

        def as_utc(value):
            value = process(value)
            return value if value is None else value.replace(tzinfo=UTC)

        return as_utc if self.timezone else process


@compiles(ARRAY, "sqlite")
def _array_on_sqlite(type_, compiler, **kw):
    """The alert tables have lists in ARRAY columns; SQLite has none (see SQLITE_TYPES)."""
    return "JSON"


class _UuidOrText(Uuid):
    """A UUID column takes an id as text too, as on Postgres: the trend analysis sends text."""

    def bind_processor(self, dialect):
        process = super().bind_processor(dialect)
        return lambda value: process(UUID(value) if isinstance(value, str) else value)


# For the dialect.colspecs of an engine whose database has every table of the application.
SQLITE_TYPES = {DateTime: _TimestampTZ, Uuid: _UuidOrText, ARRAY: JSON}


@pytest.fixture(scope="module")
def tables():
    """The table classes these tests store rows in (imported once per process, see above)."""
    integration = importlib.import_module("models.integration")
    return SimpleNamespace(
        User=importlib.import_module("models.user").User,
        Product=importlib.import_module("models.product").Product,
        Subscription=importlib.import_module("models.subscription").Subscription,
        Integration=integration.Integration,
        IntegrationSyncLog=integration.IntegrationSyncLog,
        ProductIntegrationLink=integration.ProductIntegrationLink,
        EcommercePlatform=integration.EcommercePlatform,
        IntegrationStatus=integration.IntegrationStatus,
        Sentiment=importlib.import_module("models.sentiment").Sentiment,
        SocialMention=importlib.import_module("models.social_mention").SocialMention,
    )


@pytest_asyncio.fixture
async def sqlite(tables):
    """
    A fresh in-memory SQLite database per test, with the tables above.

    `sqlite.engine` is the engine; `sqlite.statements` lists every statement sent to
    the database since the tables were created, in order.
    """
    pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
    eng = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    # Instance-level colspecs: only this engine adapts DateTime to _TimestampTZ.
    eng.dialect.colspecs = {**eng.dialect.colspecs, DateTime: _TimestampTZ}
    statements: list[str] = []

    @event.listens_for(eng.sync_engine, "connect")
    def _postgres_functions(dbapi_connection, _record):
        # The routes serialise per store with a Postgres advisory lock; SQLite has none.
        dbapi_connection.create_function("pg_advisory_xact_lock", 1, lambda _key: None)

    @event.listens_for(eng.sync_engine, "before_cursor_execute")
    def _record_statement(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    model_tables = [
        tables.User.__table__,
        tables.Product.__table__,
        tables.Subscription.__table__,
        tables.Integration.__table__,
        tables.IntegrationSyncLog.__table__,
        tables.ProductIntegrationLink.__table__,
        tables.Sentiment.__table__,
        tables.SocialMention.__table__,
    ]
    async with eng.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all, tables=model_tables)
    statements.clear()
    yield SimpleNamespace(engine=eng, statements=statements)
    await eng.dispose()


@pytest.fixture
def session_factory(sqlite):
    """
    Sessions configured like the application's (db/session.py: expire_on_commit=False).

    All sessions share the one connection that holds the in-memory database
    (StaticPool), so they are not isolated from each other: commit before looking at a
    row through another session.
    """
    return async_sessionmaker(sqlite.engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture
async def db(session_factory):
    """The session the test itself uses to prepare and to inspect rows."""
    async with session_factory() as session:
        yield session


@pytest.fixture
def user_id():
    return uuid4()


# ---------------------------------------------------------------------------
# An application around one or more routers
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def make_app():
    """
    make_app(route_module, ..., session=<session or session factory>, user=<current user>)
    returns an httpx client that talks to a FastAPI app holding the routers of the
    given modules, mounted where the real application mounts them.

    The client is built from the real httpx.AsyncClient before `network` replaces it
    (ask for `make_app` first, or it does not matter: the class is looked up here),
    and server errors come back as 500 responses instead of exceptions.
    """
    rate_limit = importlib.import_module("core.rate_limit")
    clients = []

    def build(*route_modules, session=None, user=None):
        app = FastAPI()
        app.state.limiter = rate_limit.limiter
        app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)

        async def _get_session():
            if callable(session):  # a session factory: one session per request, like the application
                async with session() as request_session:
                    yield request_session
            else:
                yield session

        async def _get_current_user():
            return user

        for module in route_modules:
            app.include_router(module.router, prefix="/api/v1/integrations")
            app.dependency_overrides[module.get_session] = _get_session
            for name in ("get_current_user", "get_user_and_release_connection"):  # both of core/deps.py
                if user is not None and hasattr(module, name):
                    app.dependency_overrides[getattr(module, name)] = _get_current_user

        rate_limit.limiter.reset()
        client = _REAL_ASYNC_CLIENT(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url=BACKEND_URL,
        )
        clients.append(client)
        return client

    yield build

    for client in clients:
        await client.aclose()
    rate_limit.limiter.reset()


# ---------------------------------------------------------------------------
# The whole application, on a database behind a pool like the API's
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def production(real_application_modules):
    """main.py's application. Its import sets up logging (put back) and Sentry (not started): see test_error_contract.py."""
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


@pytest_asyncio.fixture
async def engine(production, tmp_path, monkeypatch):
    """
    The database behind the application's own get_session: a SQLite file, with a pool of
    db/session.py's class and size. A request waits 10 seconds for a connection, not 30.
    """
    pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
    session_module = importlib.import_module("db.session")
    pool = session_module.engine.pool
    test_engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        poolclass=type(pool),
        pool_size=pool.size(),
        max_overflow=pool._max_overflow,
        pool_timeout=10,
    )
    test_engine.dialect.colspecs = {**test_engine.dialect.colspecs, **SQLITE_TYPES}

    @event.listens_for(test_engine.sync_engine, "connect")
    def _postgres_functions(dbapi_connection, _record):
        dbapi_connection.create_function("pg_advisory_xact_lock", 1, lambda _key: None)

    async with test_engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)
    sessions = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(session_module, "async_session", sessions)
    yield test_engine
    await test_engine.dispose()


@pytest.fixture
def account(engine, tables):
    """account() -> a new account, with an AI budget of its own: its id, and the headers that sign it in."""
    sessions = importlib.import_module("db.session").async_session
    create_access_token = importlib.import_module("core.security").create_access_token

    async def create():
        user = tables.User(email=f"{uuid4()}@example.com", hashed_password="x", is_active=True)
        async with sessions() as db:
            db.add(user)
            await db.commit()
        return SimpleNamespace(
            id=user.id, headers={"Authorization": f"Bearer {create_access_token({'sub': str(user.id)})}"}
        )

    return create


@pytest_asyncio.fixture
async def api(production, engine, network):
    """A client of the application, with an empty rate limit."""
    limiter = importlib.import_module("core.rate_limit").limiter
    limiter.reset()
    transport = httpx.ASGITransport(app=production, raise_app_exceptions=False)
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url=BACKEND_URL) as client:
        yield client
    limiter.reset()
