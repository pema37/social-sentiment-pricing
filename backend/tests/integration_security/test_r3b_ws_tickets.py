"""
A WebSocket is opened with a one-time ticket, not with the access token (BUG-372).

A browser cannot set a header on a WebSocket handshake, so the frontend put the access JWT in
the handshake URL (?token=<jwt>): a credential that calls the whole API for 60 minutes, in the
URL that uvicorn's handshake line, the proxies on the way and the browser's own tools record.

Now POST /api/v1/ws/ticket (signed in like any other API call: the session cookie from a
frontend origin, or the bearer token) answers a random ticket, and the handshake presents it
as ?ticket=<ticket>. What a ticket in a log is worth: it opens one socket, once; for 30
seconds; from the Origin that asked for it; and it is not the session, so it calls nothing.
Redis holds its SHA-256 only, and gives it up in the step that reads it (MULTI, GET, DEL,
EXEC), so two handshakes cannot both redeem it.

Without Redis nothing is handed out or accepted: the POST answers 503 and a handshake with a
ticket is refused (fail closed). A ticket that is present and not good is refused whatever
else the handshake carries: no fallback to ?token= or to the cookie. ?token= itself still
opens the sockets until the frontends that send it are gone (to be removed after 2026-12-29);
each such handshake is logged as deprecated, with the user id and never the token. The cookie
path is unchanged (test_websocket_origin.py).

The real route modules (api/v1/routes/websockets.py and the visual-pricing WebSocket) and the
real get_current_user on a real AsyncSession (in-memory SQLite, opened on the application's
event loop), driven by Starlette's TestClient. Redis is replaced by FakeRedis, in memory.
Nothing leaves the process.
"""

import asyncio
import hashlib
import importlib
import json
import logging
import re
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import redis.exceptions
from fastapi import FastAPI, HTTPException
from redis.backoff import NoBackoff
from slowapi.errors import RateLimitExceeded
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

pytestmark = pytest.mark.timeout(120)

BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL
FRONTEND = "https://app.actualprice.test"  # conftest.FRONTEND_URL
LOCAL_FRONTEND = "http://localhost:3000"
ATTACKER_SITE = "https://evil.example"

TICKET = "/api/v1/ws/ticket"
PRICES = "/api/v1/ws/prices"
ALERTS = "/api/v1/ws/alerts"
SENTIMENT = "/api/v1/ws/sentiment/prod-1"
ANALYZE = "/api/v1/visual-pricing/ws/analyze"
SOCKETS = [
    pytest.param(PRICES, id="prices"),
    pytest.param(ALERTS, id="alerts"),
    pytest.param(SENTIMENT, id="sentiment"),
    pytest.param(ANALYZE, id="visual-pricing"),
]

# The decision, written out here independently of the code under test.
TICKET_KEY = "ws:ticket:"
TICKET_SECONDS = 30
TICKET_FORMAT = re.compile(r"[A-Za-z0-9_-]{43}")
UNAVAILABLE_TEXT = "Live updates are unavailable right now."
UNAVAILABLE = (503, {"detail": UNAVAILABLE_TEXT, "error": UNAVAILABLE_TEXT, "status_code": 503})

REFUSED_TICKET = (1008, "Invalid or expired ticket")
REFUSED_ORIGIN = (1008, "Origin not allowed")

# The host in the error FakeRedis raises when it is down: no answer and no log line may carry it.
REDIS_HOST = "redis.internal.actualprice.test"

# The Origin a page of another site may send (browsers send one): another site, a sandboxed
# frame or a redirect ("null"), an empty value, and look-alikes that a prefix, suffix or
# case-blind comparison would let through.
FOREIGN_ORIGINS = [
    pytest.param(ATTACKER_SITE, id="another-site"),
    pytest.param("null", id="null"),
    pytest.param("", id="empty"),
    pytest.param(f"{FRONTEND}.evil.example", id="frontend-as-prefix"),
    pytest.param("http://app.actualprice.test", id="other-scheme"),
    pytest.param(f"{FRONTEND}/", id="trailing-slash"),
    pytest.param("HTTPS://APP.ACTUALPRICE.TEST", id="other-case"),
]

# The Origin headers of a handshake that does not come from the page a ticket was issued to
# (the frontend's): the above, the frontend's other origin, two headers, and none at all (a
# client that is not a browser, with a ticket that a browser asked for).
OTHER_ORIGINS = [
    *(pytest.param([origin.values[0]], id=origin.id) for origin in FOREIGN_ORIGINS),
    pytest.param([LOCAL_FRONTEND], id="the-frontends-other-origin"),
    pytest.param([FRONTEND, ATTACKER_SITE], id="two-headers-foreign-last"),
    pytest.param([ATTACKER_SITE, FRONTEND], id="two-headers-foreign-first"),
    pytest.param([FRONTEND, FRONTEND], id="the-origin-twice"),
    pytest.param([], id="no-origin"),
]

ORIGIN_NOT_ALLOWED = (403, {"detail": "Origin not allowed", "error": "Origin not allowed", "status_code": 403})


# ---------------------------------------------------------------------------
# Redis, in memory
# ---------------------------------------------------------------------------


class FakeRedis:
    """
    Redis as core.ws_tickets may use it: SET with EX and NX, GET, DEL, and a pipeline of GET and
    DEL, between MULTI and EXEC when it is a transaction. Entries expire against `now` (seconds,
    moved by the tests). `down` makes every round trip fail as an unreachable Redis does,
    `stalled` makes it wait for ever. `commands` records what was sent, in order.

    Every round trip lets other tasks run first, as a network call does, and only the commands
    of one transaction are applied in one step. So a redeem written as GET, then DEL (two round
    trips, or a pipeline that is no transaction) lets two handshakes read the same ticket, and
    the test of two handshakes at once fails.
    """

    def __init__(self, decode_responses: bool = False):
        self.now = 0.0
        self.entries: dict[str, tuple[str, float]] = {}
        self.commands: list[tuple] = []
        self.down = False
        self.stalled = False
        self.decode_responses = decode_responses

    def stored(self) -> dict[str, dict]:
        """key -> the claims stored under it, for the entries that have not expired."""
        return {name: json.loads(value) for name, (value, expiry) in self.entries.items() if expiry > self.now}

    async def _round_trip(self, *commands: tuple) -> None:
        self.commands.extend(commands)
        await asyncio.sleep(0)
        if self.stalled:
            await asyncio.Event().wait()
        if self.down:
            raise redis.exceptions.ConnectionError(f"Error 111 connecting to {REDIS_HOST}:6379. Connection refused.")

    def _apply(self, command: tuple):
        verb, name = command[0], command[1]
        value, expiry = self.entries.get(name, (None, 0.0))
        live = value is not None and expiry > self.now
        if verb == "GET":
            if not live:
                return None
            return value if self.decode_responses else value.encode()
        if verb == "DEL":
            self.entries.pop(name, None)
            return int(live)
        raise AssertionError(f"FakeRedis does not know {verb}")

    async def set(self, name, value, ex=None, nx=False):
        await self._round_trip(("SET", name, value, {"ex": ex, "nx": nx}))
        _, expiry = self.entries.get(name, (None, 0.0))
        if nx and expiry > self.now:
            return None
        self.entries[name] = (value, float("inf") if ex is None else self.now + ex)
        return True

    async def get(self, name):
        await self._round_trip(("GET", name))
        return self._apply(("GET", name))

    async def delete(self, name):
        await self._round_trip(("DEL", name))
        return self._apply(("DEL", name))

    def pipeline(self, transaction: bool = True):
        return FakePipeline(self, transaction)


class FakePipeline:
    """client.pipeline(): commands are staged; execute() sends them and answers their results."""

    def __init__(self, server: FakeRedis, transaction: bool):
        self._server = server
        self._transaction = transaction
        self._staged: list[tuple] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        self._staged = []

    def get(self, name):
        self._staged.append(("GET", name))
        return self

    def delete(self, name):
        self._staged.append(("DEL", name))
        return self

    async def execute(self):
        staged, self._staged = self._staged, []
        if self._transaction:
            await self._server._round_trip(("MULTI",), *staged, ("EXEC",))
            return [self._server._apply(command) for command in staged]  # one step: nothing runs in between
        results = []
        for command in staged:  # no transaction: another client's commands may run between these
            await self._server._round_trip(command)
            results.append(self._server._apply(command))
        return results


def key_of(ticket: str) -> str:
    """Where a ticket's claims are kept: under its SHA-256, never under the ticket."""
    return TICKET_KEY + hashlib.sha256(ticket.encode()).hexdigest()


# ---------------------------------------------------------------------------
# The application
# ---------------------------------------------------------------------------


@pytest.fixture
def tickets(real_application_modules):
    return importlib.import_module("core.ws_tickets")


@pytest.fixture
def store(tickets, monkeypatch):
    """FakeRedis in place of the Redis client of core.ws_tickets."""
    fake = FakeRedis()
    monkeypatch.setattr(tickets, "_get_client", lambda: fake)
    return fake


@pytest.fixture(scope="module")
def socket_routes(real_application_modules):
    """The two route modules, imported the way main.py imports them (visual_pricing uses websockets')."""
    return (
        importlib.import_module("api.v1.routes.websockets"),
        importlib.import_module("api.v1.routes.visual_pricing"),
    )


async def _open_database(user_table) -> SimpleNamespace:
    """In-memory SQLite with the users table, opened on the application's event loop (the TestClient's)."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=[user_table.__table__])
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def get_session():
        async with sessions() as session:
            yield session

    async def add(name: str, is_active: bool) -> str:
        async with sessions() as session:
            user = user_table(email=f"{name}@example.com", hashed_password="-", is_active=is_active, role="USER")
            session.add(user)
            await session.commit()
            return str(user.id)

    return SimpleNamespace(engine=engine, get_session=get_session, add=add)


@pytest.fixture
def site(socket_routes, store, tables, settings, monkeypatch):
    """
    The WebSocket routes, the ticket route among them, as main.py mounts them, with the error
    handlers and the rate limiter main.py registers. `site.client` is the TestClient;
    `site.merchant`, `site.other` and `site.inactive` are the ids of three accounts.
    """
    pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
    monkeypatch.setattr(settings, "CORS_ORIGINS", f"{FRONTEND},{LOCAL_FRONTEND}")
    websockets, visual_pricing = socket_routes
    rate_limit = importlib.import_module("core.rate_limit")
    deps = importlib.import_module("core.deps")
    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    app.add_exception_handler(HTTPException, importlib.import_module("core.exception_handlers").http_exception_handler)
    app.include_router(websockets.router, prefix="/api/v1")
    app.include_router(visual_pricing.router, prefix="/api/v1")

    rate_limit.limiter.reset()
    with TestClient(app, base_url=BACKEND) as client:
        database = client.portal.call(_open_database, tables.User)
        app.dependency_overrides[deps.get_session] = database.get_session
        try:
            yield SimpleNamespace(
                app=app,
                client=client,
                store=store,
                merchant=client.portal.call(database.add, "merchant", True),
                other=client.portal.call(database.add, "other.merchant", True),
                inactive=client.portal.call(database.add, "left", False),
            )
        finally:
            client.portal.call(database.engine.dispose)
    rate_limit.limiter.reset()


@pytest.fixture
def manager(socket_routes):
    return importlib.import_module("core.websocket").manager


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def session_of(user_id: str) -> str:
    """An access token of the account, as sign-in mints it (the session cookie's value, or the bearer token)."""
    return importlib.import_module("core.security").create_access_token({"sub": user_id})


def ask(site, *, cookie: str | None = None, bearer: str | None = None, origins=(FRONTEND,), client: str = "1"):
    """POST /api/v1/ws/ticket from a page of `origins` (none: a client that is not a browser)."""
    headers = [("Origin", origin) for origin in origins]
    headers.append(("X-Forwarded-For", f"203.0.113.{client}"))
    if cookie is not None:
        headers.append(("Cookie", f"ssp_access_token={cookie}"))
    if bearer is not None:
        headers.append(("Authorization", f"Bearer {bearer}"))
    return site.client.post(TICKET, headers=httpx.Headers(headers))


def ticket_of(site, user_id: str, origins=(FRONTEND,)) -> str:
    """A ticket for the account, asked for as the frontend asks: the session cookie, from its origin."""
    response = ask(site, cookie=session_of(user_id), origins=origins)
    assert response.status_code == 200, response.text
    return response.json()["ticket"]


def handshake(origins=(FRONTEND,), cookie: str | None = None) -> httpx.Headers:
    """The handshake's headers; httpx.Headers keeps a repeated Origin header as two headers."""
    headers = [("Origin", origin) for origin in origins]
    if cookie is not None:
        headers.append(("Cookie", f"ssp_access_token={cookie}"))
    return httpx.Headers(headers)


def refusal(site, url: str, headers: httpx.Headers) -> tuple[int, str]:
    """The close code and reason of a handshake that is refused (it raises when the connection is entered)."""
    with pytest.raises(WebSocketDisconnect) as refused:
        with site.client.websocket_connect(url, headers=headers):
            pass
    return refused.value.code, refused.value.reason


def connected(socket, path: str) -> dict:
    """What an accepted socket answers first: subscribe on the channels, a refused request on analyze."""
    if path == SENTIMENT:
        return socket.receive_json()
    if path == ANALYZE:
        socket.send_text(json.dumps({}))  # refused before any analysis: no image
        return socket.receive_json()
    socket.send_text(json.dumps({"type": "subscribe"}))
    return socket.receive_json()


FIRST_ANSWER = {
    PRICES: {"type": "subscribed", "channel": "prices", "message": "Subscribed to price updates"},
    ALERTS: {"type": "subscribed", "channel": "alerts", "message": "Subscribed to alert notifications"},
    SENTIMENT: {
        "type": "connected",
        "channel": "sentiment",
        "product_id": "prod-1",
        "message": "Subscribed to sentiment updates for product prod-1",
    },
    ANALYZE: {"error": "image_base64 is required"},
}


def registered(manager, user_id: str) -> int:
    channels = [*manager.active_connections.values(), *manager.sentiment_connections.values()]
    return sum(len(users.get(user_id, [])) for users in channels)


def api_error(response) -> tuple[int, dict]:
    """The status and the error body of an answer, its correlation id (checked) left out."""
    body = response.json()
    correlation_id = body.pop("correlation_id", None)
    assert isinstance(correlation_id, str) and correlation_id, body
    return response.status_code, body


# ---------------------------------------------------------------------------
# The ticket store (core.ws_tickets)
# ---------------------------------------------------------------------------


class TestTheTicketStore:
    async def test_redis_holds_the_sha256_of_a_ticket_for_30_seconds(self, tickets, store):
        ticket = await tickets.issue("user-1", FRONTEND)

        assert TICKET_FORMAT.fullmatch(ticket)
        [(verb, name, value, options)] = store.commands
        assert (verb, name, options) == ("SET", key_of(ticket), {"ex": TICKET_SECONDS, "nx": True})
        assert json.loads(value) == {"sub": "user-1", "origin": FRONTEND}
        assert ticket not in name and ticket not in value
        assert tickets.TICKET_TTL_SECONDS == TICKET_SECONDS

    async def test_a_ticket_asked_for_without_an_origin_is_bound_to_none(self, tickets, store):
        ticket = await tickets.issue("user-1", None)

        assert store.stored() == {key_of(ticket): {"sub": "user-1", "origin": None}}
        assert await tickets.redeem(ticket) == tickets.TicketClaims(user_id="user-1", origin=None)

    async def test_every_ticket_is_another_one(self, tickets, store):
        handed_out = {await tickets.issue("user-1", FRONTEND) for _ in range(50)}

        assert len(handed_out) == 50
        assert len(store.stored()) == 50

    @pytest.mark.parametrize("decode_responses", [False, True], ids=["bytes", "text"])
    async def test_a_ticket_is_redeemed_once(self, tickets, store, decode_responses):
        store.decode_responses = decode_responses
        ticket = await tickets.issue("user-1", FRONTEND)
        store.commands.clear()

        first = await tickets.redeem(ticket)
        second = await tickets.redeem(ticket)

        assert first == tickets.TicketClaims(user_id="user-1", origin=FRONTEND)
        assert second is None
        assert store.entries == {}
        # Read and deleted in one transaction, each time.
        taken = [("MULTI",), ("GET", key_of(ticket)), ("DEL", key_of(ticket)), ("EXEC",)]
        assert store.commands == taken + taken

    async def test_two_handshakes_at_once_redeem_a_ticket_once(self, tickets, store):
        ticket = await tickets.issue("user-1", FRONTEND)

        outcomes = await asyncio.gather(*(tickets.redeem(ticket) for _ in range(5)))

        assert sorted(outcome is not None for outcome in outcomes) == [False, False, False, False, True]

    @pytest.mark.parametrize(("age", "alive"), [(29.9, True), (30.0, False), (31.0, False), (3600.0, False)])
    async def test_a_ticket_lives_30_seconds(self, tickets, store, age, alive):
        ticket = await tickets.issue("user-1", FRONTEND)

        store.now += age

        assert (await tickets.redeem(ticket) is not None) is alive

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("", id="empty"),
            pytest.param("not-a-ticket", id="short"),
            pytest.param("A" * 42, id="one-character-short"),
            pytest.param("A" * 44, id="one-character-long"),
            pytest.param("A" * 43 + "\n", id="a-line-break-after-it"),
            pytest.param("A" * 42 + "=", id="padding"),
            pytest.param("A" * 42 + "+", id="not-url-safe"),
            pytest.param("A" * 42 + "é", id="not-ascii"),
            pytest.param("A" * 42 + "٣", id="another-alphabets-digit"),
            pytest.param("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1In0.c2lnbmF0dXJl", id="a-jwt"),
            pytest.param("A" * 100_000, id="very-long"),
        ],
    )
    async def test_what_cannot_be_a_ticket_is_refused_without_asking_redis(self, tickets, store, text):
        assert await tickets.redeem(text) is None
        assert store.commands == []

    async def test_a_ticket_nobody_was_given_is_refused(self, tickets, store):
        assert await tickets.redeem("A" * 43) is None

    async def test_without_redis_no_ticket_is_handed_out(self, tickets, store):
        store.down = True

        with pytest.raises(tickets.TicketStoreError) as refused:
            await tickets.issue("user-1", FRONTEND)

        # The class of the failure only: its own text names the Redis host.
        assert str(refused.value) == "ConnectionError"

    async def test_without_redis_no_ticket_is_accepted(self, tickets, store, caplog):
        ticket = await tickets.issue("user-1", FRONTEND)
        store.down = True

        with caplog.at_level(logging.DEBUG):
            claims = await tickets.redeem(ticket)

        assert claims is None
        [warning] = [record for record in caplog.records if record.name == "core.ws_tickets"]
        assert warning.levelno == logging.WARNING
        assert "ConnectionError" in warning.getMessage()
        assert ticket not in caplog.text and REDIS_HOST not in caplog.text

    async def test_a_redis_that_does_not_answer_is_given_up_on(self, tickets, store, monkeypatch):
        monkeypatch.setattr(tickets, "STORE_CALL_TIMEOUT_SECONDS", 0.05)
        ticket = await tickets.issue("user-1", FRONTEND)
        store.stalled = True

        async with asyncio.timeout(5):
            with pytest.raises(tickets.TicketStoreError) as refused:
                await tickets.issue("user-1", FRONTEND)
            claims = await tickets.redeem(ticket)

        assert str(refused.value) == "TimeoutError"
        assert claims is None

    async def test_a_ticket_never_replaces_another_ones_claims(self, tickets, store, monkeypatch):
        """SET NX: should two tickets ever be the same text, the second is not handed out."""
        monkeypatch.setattr(tickets.secrets, "token_urlsafe", lambda nbytes: "B" * 43)
        first = await tickets.issue("user-1", FRONTEND)

        with pytest.raises(tickets.TicketStoreError):
            await tickets.issue("user-2", ATTACKER_SITE)

        assert await tickets.redeem(first) == tickets.TicketClaims(user_id="user-1", origin=FRONTEND)

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param("not json", id="not-json"),
            pytest.param('"a text"', id="not-an-object"),
            pytest.param('{"origin": null}', id="no-user"),
            pytest.param('{"sub": "", "origin": null}', id="an-empty-user"),
            pytest.param('{"sub": 7, "origin": null}', id="a-user-that-is-no-text"),
            pytest.param(
                '{"sub": "user-1", "origin": ["https://app.actualprice.test"]}', id="an-origin-that-is-no-text"
            ),
        ],
    )
    async def test_claims_that_cannot_be_read_open_nothing(self, tickets, store, value):
        ticket = "C" * 43
        store.entries[key_of(ticket)] = (value, float("inf"))

        assert await tickets.redeem(ticket) is None
        assert store.entries == {}

    async def test_the_redis_client_is_made_once_per_event_loop_with_short_timeouts(self, tickets, monkeypatch):
        monkeypatch.setattr(tickets, "_client", None)
        monkeypatch.setattr(tickets, "_client_loop", None)

        client = tickets._get_client()
        try:
            again = tickets._get_client()
            elsewhere = await asyncio.to_thread(lambda: asyncio.run(_client_on_this_loop(tickets)))
            options = client.connection_pool.connection_kwargs

            assert again is client
            assert elsewhere is not client
            assert options["socket_connect_timeout"] == options["socket_timeout"] == tickets.STORE_TIMEOUT_SECONDS
            assert 0 < tickets.STORE_TIMEOUT_SECONDS <= tickets.STORE_CALL_TIMEOUT_SECONDS <= 2
            # One immediate retry, not redis-py's three with backoff: a handshake is waiting.
            assert options["retry"]._retries == 1
            assert isinstance(options["retry"]._backoff, NoBackoff)
        finally:
            await client.aclose()


async def _client_on_this_loop(tickets):
    client = tickets._get_client()
    await client.aclose()
    return client


# ---------------------------------------------------------------------------
# POST /api/v1/ws/ticket
# ---------------------------------------------------------------------------


class TestAskingForATicket:
    def test_the_frontend_gets_a_ticket_with_the_session_cookie(self, site):
        response = ask(site, cookie=session_of(site.merchant), origins=[FRONTEND])

        assert response.status_code == 200, response.text
        body = response.json()
        assert set(body) == {"ticket", "expires_in"}
        assert TICKET_FORMAT.fullmatch(body["ticket"])
        assert body["expires_in"] == TICKET_SECONDS
        assert response.headers["cache-control"] == "no-store"
        assert site.store.stored() == {key_of(body["ticket"]): {"sub": site.merchant, "origin": FRONTEND}}

    @pytest.mark.parametrize("origin", FOREIGN_ORIGINS)
    def test_a_page_of_another_site_gets_none_with_the_session_cookie(self, site, origin):
        """core.deps.get_current_user's rule for every request that is not a GET, HEAD or OPTIONS."""
        response = ask(site, cookie=session_of(site.merchant), origins=[origin])

        assert api_error(response) == ORIGIN_NOT_ALLOWED
        assert site.store.commands == []

    def test_an_api_client_gets_a_ticket_that_is_bound_to_no_origin(self, site):
        """A client that is not a browser sends no Origin: with the bearer token, or with the cookie."""
        with_bearer = ask(site, bearer=session_of(site.merchant), origins=[])
        with_cookie = ask(site, cookie=session_of(site.other), origins=[])

        assert (with_bearer.status_code, with_cookie.status_code) == (200, 200)
        assert site.store.stored() == {
            key_of(with_bearer.json()["ticket"]): {"sub": site.merchant, "origin": None},
            key_of(with_cookie.json()["ticket"]): {"sub": site.other, "origin": None},
        }

    def test_a_page_that_holds_the_bearer_token_gets_a_ticket_bound_to_its_own_origin(self, site):
        """As with ?token= before: a page can only send a token it holds. Its ticket opens sockets from that page only."""
        response = ask(site, bearer=session_of(site.merchant), origins=[ATTACKER_SITE])

        assert response.status_code == 200, response.text
        assert site.store.stored() == {
            key_of(response.json()["ticket"]): {"sub": site.merchant, "origin": ATTACKER_SITE}
        }

    @pytest.mark.parametrize("origins", [[FRONTEND, ATTACKER_SITE], [FRONTEND, FRONTEND], [FRONTEND, LOCAL_FRONTEND]])
    @pytest.mark.parametrize("credential", ["cookie", "bearer"])
    def test_a_request_with_two_origin_headers_gets_none(self, site, origins, credential):
        """No browser sends two: there is no one Origin to bind the ticket to."""
        response = ask(site, **{credential: session_of(site.merchant)}, origins=origins)

        assert api_error(response) == ORIGIN_NOT_ALLOWED
        assert site.store.commands == []

    def test_nobody_gets_a_ticket_without_signing_in(self, site):
        refresh_token = importlib.import_module("core.security").create_refresh_token({"sub": site.merchant})
        answers = {
            "no credential": ask(site),
            "not a token": ask(site, bearer="not-a-jwt"),
            "a refresh token": ask(site, bearer=refresh_token),
            "an account that does not exist": ask(site, bearer=session_of(str(uuid4()))),
            "a deactivated account": ask(site, cookie=session_of(site.inactive)),
        }

        assert {case: response.status_code for case, response in answers.items()} == {
            "no credential": 401,
            "not a token": 401,
            "a refresh token": 401,
            "an account that does not exist": 401,
            "a deactivated account": 403,
        }
        assert site.store.commands == []

    def test_a_ticket_is_not_handed_out_to_a_get(self, site):
        """A GET is what a link, an image tag or a prefetch sends, with the cookie and without an Origin."""
        response = site.client.get(TICKET, headers=handshake([], cookie=session_of(site.merchant)))

        assert response.status_code == 405
        assert site.store.commands == []

    def test_the_read_rate_limit_applies(self, site):
        session = session_of(site.merchant)

        statuses = [ask(site, cookie=session, client="77").status_code for _ in range(101)]
        elsewhere = ask(site, cookie=session, client="78")

        assert statuses == [200] * 100 + [429]
        assert elsewhere.status_code == 200

    def test_without_redis_the_answer_is_503(self, site, caplog):
        site.store.down = True

        with caplog.at_level(logging.DEBUG):
            response = ask(site, cookie=session_of(site.merchant))

        assert api_error(response) == UNAVAILABLE
        assert response.headers["cache-control"] == "no-store"
        assert REDIS_HOST not in response.text and REDIS_HOST not in caplog.text
        [warning] = [record for record in caplog.records if record.name == "api.v1.routes.websockets"]
        assert warning.levelno == logging.WARNING and "ConnectionError" in warning.getMessage()

    def test_the_route_is_documented_for_the_generated_types(self, site):
        schema = site.app.openapi()
        answer = schema["paths"][TICKET]["post"]["responses"]["200"]["content"]["application/json"]["schema"]
        model = schema["components"]["schemas"][answer["$ref"].rsplit("/", 1)[-1]]

        assert sorted(model["required"]) == ["expires_in", "ticket"]
        assert {name: field["type"] for name, field in model["properties"].items()} == {
            "ticket": "string",
            "expires_in": "integer",
        }


# ---------------------------------------------------------------------------
# The handshake with ?ticket=
# ---------------------------------------------------------------------------


class TestOpeningASocketWithATicket:
    @pytest.mark.parametrize("path", SOCKETS)
    def test_a_ticket_opens_the_socket_of_its_account(self, site, manager, path):
        """The ticket alone: the handshake carries no cookie and no token."""
        ticket = ticket_of(site, site.merchant)

        with site.client.websocket_connect(f"{path}?ticket={ticket}", headers=handshake([FRONTEND])) as socket:
            assert connected(socket, path) == FIRST_ANSWER[path]
            if path != ANALYZE:
                assert registered(manager, site.merchant) == 1
                assert registered(manager, site.other) == 0

    @pytest.mark.parametrize("path", SOCKETS)
    def test_a_ticket_opens_one_socket_only(self, site, manager, path):
        ticket = ticket_of(site, site.merchant)
        url = f"{path}?ticket={ticket}"

        with site.client.websocket_connect(url, headers=handshake([FRONTEND])) as socket:
            assert connected(socket, path) == FIRST_ANSWER[path]
            # A copy of the URL (from a log, from the browser's history), while the socket is open and after.
            assert refusal(site, url, handshake([FRONTEND])) == REFUSED_TICKET
        assert refusal(site, url, handshake([FRONTEND])) == REFUSED_TICKET
        assert registered(manager, site.merchant) == 0

    @pytest.mark.parametrize(("age", "alive"), [(29.0, True), (30.0, False), (600.0, False)])
    def test_a_ticket_opens_a_socket_for_30_seconds(self, site, age, alive):
        ticket = ticket_of(site, site.merchant)
        site.store.now += age

        if alive:
            with site.client.websocket_connect(f"{PRICES}?ticket={ticket}", headers=handshake([FRONTEND])) as socket:
                assert connected(socket, PRICES) == FIRST_ANSWER[PRICES]
        else:
            assert refusal(site, f"{PRICES}?ticket={ticket}", handshake([FRONTEND])) == REFUSED_TICKET

    @pytest.mark.parametrize("origins", OTHER_ORIGINS)
    @pytest.mark.parametrize("path", [pytest.param(ALERTS, id="alerts"), pytest.param(ANALYZE, id="visual-pricing")])
    def test_a_ticket_opens_no_socket_from_another_origin_and_is_spent(self, site, manager, path, origins):
        ticket = ticket_of(site, site.merchant, origins=[FRONTEND])
        url = f"{path}?ticket={ticket}"

        assert refusal(site, url, handshake(origins)) == REFUSED_ORIGIN
        # Spent by that attempt: not even the page it was issued to can use it now.
        assert refusal(site, url, handshake([FRONTEND])) == REFUSED_TICKET
        assert registered(manager, site.merchant) == 0
        assert site.store.entries == {}

    def test_a_ticket_of_the_frontends_other_origin_is_bound_to_that_one(self, site):
        ticket = ticket_of(site, site.merchant, origins=[LOCAL_FRONTEND])

        with site.client.websocket_connect(f"{ALERTS}?ticket={ticket}", headers=handshake([LOCAL_FRONTEND])) as socket:
            assert connected(socket, ALERTS) == FIRST_ANSWER[ALERTS]

    @pytest.mark.parametrize(
        "origins", [[], [FRONTEND], [ATTACKER_SITE]], ids=["no-origin", "frontend", "another-site"]
    )
    def test_a_ticket_bound_to_no_origin_opens_a_socket_from_anywhere(self, site, manager, origins):
        """
        Only a client that is not a browser gets one (a browser sends an Origin with every POST),
        and such a client writes its own Origin header anyway: the rule ?token= had.
        """
        response = ask(site, bearer=session_of(site.merchant), origins=[])
        ticket = response.json()["ticket"]

        with site.client.websocket_connect(f"{PRICES}?ticket={ticket}", headers=handshake(origins)) as socket:
            assert connected(socket, PRICES) == FIRST_ANSWER[PRICES]
            assert registered(manager, site.merchant) == 1

    @pytest.mark.parametrize("bad", ["malformed", "empty", "unknown", "used", "expired", "another-origin"])
    @pytest.mark.parametrize("path", SOCKETS)
    def test_a_ticket_that_is_not_good_never_falls_back_to_the_token_or_the_cookie(self, site, manager, path, bad):
        """
        The handshake also carries a valid ?token= and the session cookie, from the frontend:
        without the ticket either of them opens the socket.
        """
        session = session_of(site.merchant)
        ticket, expected = self.bad_ticket(site, bad)

        outcome = refusal(site, f"{path}?token={session}&ticket={ticket}", handshake([FRONTEND], cookie=session))

        assert outcome == expected
        assert registered(manager, site.merchant) == 0
        with site.client.websocket_connect(
            f"{path}?token={session}", headers=handshake([FRONTEND], cookie=session)
        ) as socket:
            assert connected(socket, path) == FIRST_ANSWER[path]

    @staticmethod
    def bad_ticket(site, kind: str) -> tuple[str, tuple[int, str]]:
        """A ticket that opens nothing from the frontend's page, and how its handshake is refused."""
        if kind == "malformed":
            return "not-a-ticket", REFUSED_TICKET
        if kind == "empty":
            return "", REFUSED_TICKET
        if kind == "unknown":
            return "A" * 43, REFUSED_TICKET
        if kind == "another-origin":
            return ticket_of(site, site.merchant, origins=[LOCAL_FRONTEND]), REFUSED_ORIGIN
        ticket = ticket_of(site, site.merchant)
        if kind == "used":
            with site.client.websocket_connect(f"{PRICES}?ticket={ticket}", headers=handshake([FRONTEND])):
                pass
        else:
            assert kind == "expired"
            site.store.now += TICKET_SECONDS
        return ticket, REFUSED_TICKET

    @pytest.mark.parametrize("path", SOCKETS)
    def test_without_redis_a_ticket_opens_nothing_and_nothing_else_is_tried(self, site, manager, path, caplog):
        session = session_of(site.merchant)
        ticket = ticket_of(site, site.merchant)
        site.store.down = True

        with caplog.at_level(logging.DEBUG):
            outcome = refusal(site, f"{path}?ticket={ticket}&token={session}", handshake([FRONTEND], cookie=session))

        assert outcome == REFUSED_TICKET
        assert registered(manager, site.merchant) == 0
        assert [record.levelno for record in caplog.records if record.name == "core.ws_tickets"] == [logging.WARNING]
        assert ticket not in caplog.text and session not in caplog.text and REDIS_HOST not in caplog.text

    def test_no_log_line_holds_a_ticket(self, site, caplog):
        with caplog.at_level(logging.DEBUG):
            ticket = ticket_of(site, site.merchant)
            with site.client.websocket_connect(f"{ALERTS}?ticket={ticket}", headers=handshake([FRONTEND])) as socket:
                assert connected(socket, ALERTS) == FIRST_ANSWER[ALERTS]
            again = refusal(site, f"{ALERTS}?ticket={ticket}", handshake([FRONTEND]))
            elsewhere = refusal(site, f"{ALERTS}?ticket={ticket_of(site, site.merchant)}", handshake([ATTACKER_SITE]))

        assert (again, elsewhere) == (REFUSED_TICKET, REFUSED_ORIGIN)
        assert ticket not in caplog.text and key_of(ticket) not in caplog.text
        assert ATTACKER_SITE not in caplog.text  # the header is whatever the page wrote


# ---------------------------------------------------------------------------
# The credentials from before: ?token= (deprecated) and the cookie
# ---------------------------------------------------------------------------


class TestTheOlderCredentials:
    @pytest.mark.parametrize("path", SOCKETS)
    def test_a_token_in_the_query_string_still_opens_the_socket_and_is_logged_as_deprecated(
        self, site, manager, path, caplog
    ):
        """Frontends deployed before the tickets send it. To be removed after 2026-12-29, with this test."""
        session = session_of(site.merchant)

        with caplog.at_level(logging.INFO, logger="api.v1.routes.websockets"):
            with site.client.websocket_connect(f"{path}?token={session}", headers=handshake([ATTACKER_SITE])) as socket:
                assert connected(socket, path) == FIRST_ANSWER[path]
                if path != ANALYZE:
                    assert registered(manager, site.merchant) == 1

        [line] = [record for record in caplog.records if record.name == "api.v1.routes.websockets"]
        assert line.levelno == logging.INFO
        assert "deprecated" in line.getMessage().lower() and site.merchant in line.getMessage()
        assert session not in caplog.text
        # The line reaches the logs as it is: the token redaction of core.logging finds no token in it.
        assert importlib.import_module("core.logging").redact_tokens(line.getMessage()) == line.getMessage()
        assert site.store.commands == []  # Redis is not asked

    @pytest.mark.parametrize("path", SOCKETS)
    def test_a_token_that_is_refused_is_not_logged_as_a_deprecated_handshake(self, site, path, caplog):
        with caplog.at_level(logging.INFO, logger="api.v1.routes.websockets"):
            outcome = refusal(site, f"{path}?token=not-a-jwt", handshake([FRONTEND]))

        assert outcome == (1008, "Invalid or expired token")
        assert [record for record in caplog.records if record.name == "api.v1.routes.websockets"] == []

    @pytest.mark.parametrize("path", SOCKETS)
    def test_the_session_cookie_still_opens_the_socket_also_without_redis(self, site, manager, path, caplog):
        site.store.down = True

        with caplog.at_level(logging.INFO, logger="api.v1.routes.websockets"):
            with site.client.websocket_connect(
                path, headers=handshake([FRONTEND], cookie=session_of(site.merchant))
            ) as socket:
                assert connected(socket, path) == FIRST_ANSWER[path]

        assert site.store.commands == []
        assert [record for record in caplog.records if record.name == "api.v1.routes.websockets"] == []

    @pytest.mark.parametrize("path", SOCKETS)
    def test_without_a_credential_the_handshake_is_refused_as_before(self, site, path):
        assert refusal(site, path, handshake([FRONTEND])) == (1008, "Missing authentication token")
        assert site.store.commands == []
