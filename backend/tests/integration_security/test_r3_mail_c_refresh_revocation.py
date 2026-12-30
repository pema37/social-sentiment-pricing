"""
Sign Out ends the session for refreshing: a refresh token of a signed-out session is refused
(the follow-up of BUG-385).

Until 2026-12-11 POST /auth/logout only deleted the session cookies, and POST /auth/refresh
renewed every refresh token that was signed and unexpired. A copy of a refresh token (taken
from the browser, a log, a backup) outlived Sign Out, and each refresh gave a new 7-day
token, so the copy could be renewed indefinitely.

Now every refresh token names its session (its "family", the `fid` claim), and each refresh
hands the family on to the tokens it mints. Sign Out puts the family on a denylist in Redis
(core.token_revocation), and /refresh refuses every token of it: the token signed out with,
the ones before it, and a chain a thief refreshed from a copy. The merchant's other devices,
and other accounts, keep their sessions. A token minted before families existed is revoked
by a hash of its signed part (header and payload), together with every other spelling of it
and every token refreshed from it; and the session it started keeps its expiry.

When Redis cannot be asked, /refresh answers 503 and keeps the cookies (fail closed), and
/logout deletes the cookies all the same (best effort). Access tokens are not revoked: a copy
works until it expires (up to 60 minutes), which TestTheAccessTokenIsNotRevoked pins.

Real auth routes on a real AsyncSession (in-memory SQLite, conftest.py); Redis is replaced by
FakeRedis, in memory. Nothing is sent over the network.
"""

import asyncio
import hashlib
import importlib
import importlib.util
import logging
import math
import re
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import redis.exceptions
from fastapi import FastAPI
from jose import jwt
from redis.backoff import NoBackoff
from slowapi.errors import RateLimitExceeded
from sqlmodel import select

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

AUTH_ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "auth.py"
BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL
COOKIE_DOMAIN = "api.actualprice.test"
FRONTEND = "https://app.actualprice.test"  # conftest.FRONTEND_URL

LOGIN = "/api/v1/auth/login"
FORM_LOGIN = "/api/v1/auth/login/oauth"
REFRESH = "/api/v1/auth/refresh"
LOGOUT = "/api/v1/auth/logout"
ME = "/api/v1/auth/me"

PASSWORD = "Correct-Horse-7"
SESSION_COOKIES = {"ssp_access_token", "ssp_refresh_token"}
# The attributes both session cookies are set and deleted with outside development (test_login_csrf.py).
CROSS_SITE_COOKIE = {"httponly": "", "path": "/", "samesite": "none", "secure": ""}

# A refused refresh token: the API's error body (its correlation id left out, see api_error).
REFUSED = (
    401,
    {"detail": "Invalid or expired refresh token", "error": "Invalid or expired refresh token", "status_code": 401},
)
UNAVAILABLE_TEXT = "The session could not be refreshed right now. Please try again."
UNAVAILABLE = (503, {"detail": UNAVAILABLE_TEXT, "error": UNAVAILABLE_TEXT, "status_code": 503})

FAMILY_KEY = "auth:revoked:family:"
# A refresh token's lifetime (7 days) and a minute.
WEEK_AND_A_MINUTE = 7 * 24 * 60 * 60 + 60

# The host in the error FakeRedis raises when it is down: no log line may carry it.
REDIS_HOST = "redis.internal.actualprice.test"


# ---------------------------------------------------------------------------
# Redis, in memory
# ---------------------------------------------------------------------------


class FakeRedis:
    """
    Redis as core.token_revocation uses it: SET with EX, and MGET. Entries expire against
    `now` (seconds, moved by the tests). `down` makes every command fail as an unreachable
    Redis does, `stalled` makes every command wait for ever. `calls` records the commands.
    """

    def __init__(self):
        self.now = 0.0
        self.entries: dict[str, tuple[object, float]] = {}
        self.calls: list[tuple] = []
        self.down = False
        self.stalled = False

    async def _send(self, *command) -> None:
        self.calls.append(command)
        if self.stalled:
            await asyncio.Event().wait()
        if self.down:
            raise redis.exceptions.ConnectionError(f"Error 111 connecting to {REDIS_HOST}:6379. Connection refused.")

    async def set(self, name, value, ex=None):
        await self._send("SET", name, value, ex)
        self.entries[name] = (value, math.inf if ex is None else self.now + ex)
        return True

    async def mget(self, *names):
        """The values as Redis gives them: bytes, and None for a key it does not have."""
        await self._send("MGET", *names)
        held = [self.entries.get(name, (None, 0)) for name in names]
        return [str(value).encode() if expiry > self.now else None for value, expiry in held]

    def revoked_families(self) -> frozenset[str]:
        """The families on the denylist now."""
        return frozenset(
            name.removeprefix(FAMILY_KEY)
            for name, (_, expiry) in self.entries.items()
            if name.startswith(FAMILY_KEY) and expiry > self.now
        )


# ---------------------------------------------------------------------------
# The application
# ---------------------------------------------------------------------------


@pytest.fixture
def revocation(real_application_modules):
    return importlib.import_module("core.token_revocation")


@pytest.fixture
def store(revocation, monkeypatch):
    """FakeRedis in place of the Redis client of core.token_revocation."""
    fake = FakeRedis()
    monkeypatch.setattr(revocation, "_get_client", lambda: fake)
    return fake


@pytest.fixture(scope="module")
def auth_routes(real_application_modules):
    """api/v1/routes/auth.py, loaded from its file (as test_login_csrf.py loads it)."""
    spec = importlib.util.spec_from_file_location("refresh_revocation_auth_routes", AUTH_ROUTES)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def password_hash(real_application_modules):
    """One bcrypt hash for every account here: hashing takes a quarter of a second."""
    return importlib.import_module("core.security").hash_password(PASSWORD)


@pytest_asyncio.fixture
async def site(auth_routes, store, session_factory, settings, monkeypatch):
    """
    The sign-in routes as the frontend calls them. `site.browser()` is a new browser (its own
    cookie jar and its own client address, so that no test meets the rate limit of
    /login or /refresh); `site.browser(None)` an API client, which sends no Origin.
    """
    monkeypatch.setattr(settings, "CORS_ORIGINS", FRONTEND)
    rate_limit = importlib.import_module("core.rate_limit")
    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    app.include_router(auth_routes.router, prefix="/api/v1")

    async def _get_session():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[auth_routes.get_session] = _get_session
    clients = []
    addresses = iter(range(1, 255))

    def browser(origin: str | None = FRONTEND, **headers) -> httpx.AsyncClient:
        headers = {"X-Real-IP": f"203.0.113.{next(addresses)}", **headers}
        if origin:
            headers["Origin"] = origin
        client = _REAL_ASYNC_CLIENT(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=BACKEND, headers=headers
        )
        clients.append(client)
        return client

    rate_limit.limiter.reset()
    yield SimpleNamespace(app=app, browser=browser)
    for client in clients:
        await client.aclose()
    rate_limit.limiter.reset()


@pytest_asyncio.fixture
async def people(db, tables, password_hash):
    """A merchant, and another merchant with an account of their own."""

    async def account(name):
        user = tables.User(email=f"{name}@example.com", hashed_password=password_hash, is_active=True, role="USER")
        db.add(user)
        await db.commit()
        return SimpleNamespace(id=user.id, email=user.email)

    return SimpleNamespace(merchant=await account("merchant"), other=await account("other.merchant"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def credentials(person) -> dict[str, str]:
    return {"email": person.email, "password": PASSWORD}


async def signed_in(site, person, origin: str | None = FRONTEND) -> tuple[httpx.AsyncClient, dict]:
    """A browser signed in as `person` with POST /login, and the tokens of the answer."""
    browser = site.browser(origin)
    response = await browser.post(LOGIN, json=credentials(person))
    assert response.status_code == 200, response.text
    return browser, response.json()


def holding(site, refresh_token: str) -> httpx.AsyncClient:
    """Another browser, whose refresh cookie is `refresh_token` (a copy, or a token minted elsewhere)."""
    browser = site.browser()
    browser.cookies.set("ssp_refresh_token", refresh_token, domain=COOKIE_DOMAIN)
    return browser


def claims(token: str) -> dict:
    return jwt.get_unverified_claims(token)


def old_refresh_token(person, expires_delta: timedelta | None = None) -> str:
    """A refresh token as the routes minted them before sessions: sub and role only, no fid, jti or iat."""
    return importlib.import_module("core.security").create_refresh_token(
        {"sub": str(person.id), "role": "USER"}, expires_delta=expires_delta
    )


def legacy_family(token: str) -> str:
    """The family of a token without fid: named after its signed part (header and payload)."""
    return "legacy-" + hashlib.sha256(token.rsplit(".", 1)[0].encode()).hexdigest()


_BASE64URL = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
RE_SPELLINGS = ["padded", "other-unused-bits", "text-after-the-padding", "characters-outside-base64"]


def re_spelled(token: str) -> dict[str, str]:
    """
    Other texts of `token` that python-jose verifies as the token itself: its signature segment
    spelled differently, the same bytes once decoded (jose decodes base64 leniently). An HS256
    signature is 32 bytes, 43 characters, the last of which has two bits that carry nothing.
    Only characters a cookie may carry.
    """
    signed, signature = token.rsplit(".", 1)
    last = _BASE64URL.index(signature[-1])
    return {
        "padded": f"{signed}.{signature}=",
        "other-unused-bits": f"{signed}.{signature[:-1]}{_BASE64URL[last ^ 1]}",
        "text-after-the-padding": f"{signed}.{signature}=AAAA",
        "characters-outside-base64": f"{signed}.{signature[:20]}~~{signature[20:]}",
    }


def set_cookies(response) -> dict[str, str]:
    """name -> the whole Set-Cookie header, for every cookie the response sets (or deletes)."""
    return {header.split("=", 1)[0]: header for header in response.headers.get_list("set-cookie")}


def cookie_attributes(header: str) -> dict[str, str]:
    _cookie, *attributes = header.split(";")
    pairs = (attribute.partition("=") for attribute in attributes)
    return {name.strip().lower(): value.strip().lower() for name, _, value in pairs}


def deleted(response) -> dict[str, str]:
    """name -> Max-Age, for every cookie the response sets: "0" for a deletion."""
    return {name: cookie_attributes(header).get("max-age") for name, header in set_cookies(response).items()}


def deleted_as_set(response) -> bool:
    """Both session cookies deleted, with the attributes they were set with."""
    lasting = {
        name: {key: value for key, value in cookie_attributes(header).items() if key not in ("max-age", "expires")}
        for name, header in set_cookies(response).items()
    }
    return deleted(response) == dict.fromkeys(SESSION_COOKIES, "0") and lasting == dict.fromkeys(
        SESSION_COOKIES, CROSS_SITE_COOKIE
    )


def api_error(response) -> tuple[int, dict]:
    """The status and the error body of an answer, its correlation id (checked) left out."""
    body = response.json()
    correlation_id = body.pop("correlation_id", None)
    # The names only: an answer that should have been an error may hold tokens.
    assert isinstance(correlation_id, str) and correlation_id, (response.status_code, sorted(body))
    return response.status_code, body


def logged(caplog) -> str:
    return "\n".join(record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# Sign Out revokes the session's refresh tokens
# ---------------------------------------------------------------------------


class TestSignOutEndsTheSession:
    async def test_a_copy_of_the_refresh_cookie_is_refused_after_sign_out(self, site, people, store):
        """The bug: a copy of the refresh cookie kept renewing the session after Sign Out."""
        browser, _ = await signed_in(site, people.merchant)
        copy = browser.cookies.get("ssp_refresh_token")

        logout = await browser.post(LOGOUT)
        refreshed = await holding(site, copy).post(REFRESH)

        assert logout.status_code == 200
        assert deleted_as_set(logout)
        assert api_error(refreshed) == REFUSED
        assert deleted_as_set(refreshed)

    async def test_an_api_client_signs_out_with_the_token_in_the_body(self, site, people, store):
        """API clients keep the refresh token of the login answer and send it in the body, to /refresh and /logout."""
        login = await site.browser(None).post(LOGIN, json=credentials(people.merchant))
        token = login.json()["refresh_token"]

        logout = await site.browser(None).post(LOGOUT, json={"refresh_token": token})
        in_the_body = await site.browser(None).post(REFRESH, json={"refresh_token": token})
        in_a_cookie = await holding(site, token).post(REFRESH)

        assert logout.status_code == 200
        assert api_error(in_the_body) == api_error(in_a_cookie) == REFUSED

    async def test_every_token_of_the_session_is_refused(self, site, people, store):
        """
        The token signed out with, the tokens before it, and a chain refreshed from a stolen
        copy of one of them all belong to the session, and none renews it any more.
        """
        browser, login = await signed_in(site, people.merchant)
        first = login["refresh_token"]
        assert (await browser.post(REFRESH)).status_code == 200
        latest = browser.cookies.get("ssp_refresh_token")
        thief = holding(site, first)
        assert (await thief.post(REFRESH)).status_code == 200
        thiefs = thief.cookies.get("ssp_refresh_token")

        logout = await browser.post(LOGOUT)
        answers = [await holding(site, token).post(REFRESH) for token in (first, latest, thiefs)]

        assert logout.status_code == 200
        assert [api_error(answer) for answer in answers] == [REFUSED] * 3
        assert all(deleted_as_set(answer) for answer in answers)

    async def test_other_sessions_keep_working(self, site, people, store):
        """Signing out on one device leaves the merchant's other devices, and other accounts, signed in."""
        laptop, _ = await signed_in(site, people.merchant)
        phone, _ = await signed_in(site, people.merchant)
        colleague, _ = await signed_in(site, people.other)
        laptops = laptop.cookies.get("ssp_refresh_token")

        logout = await laptop.post(LOGOUT)
        refused = await holding(site, laptops).post(REFRESH)
        renewed = [await browser.post(REFRESH) for browser in (phone, colleague, phone)]

        assert logout.status_code == 200
        assert api_error(refused) == REFUSED
        assert [response.status_code for response in renewed] == [200, 200, 200], renewed[0].text
        assert all(set(set_cookies(response)) == SESSION_COOKIES for response in renewed)
        assert len(store.revoked_families()) == 1

    async def test_every_token_presented_is_signed_out(self, site, people, store):
        """The cookie's session and the body's: holding a refresh token is the right to end its session."""
        browser, here = await signed_in(site, people.merchant)
        _, elsewhere = await signed_in(site, people.merchant)

        logout = await browser.post(LOGOUT, json={"refresh_token": elsewhere["refresh_token"]})

        assert logout.status_code == 200
        assert store.revoked_families() == {
            claims(here["refresh_token"])["fid"],
            claims(elsewhere["refresh_token"])["fid"],
        }
        for token in (here["refresh_token"], elsewhere["refresh_token"]):
            assert api_error(await holding(site, token).post(REFRESH)) == REFUSED

    async def test_signing_out_again_or_without_a_session_answers_the_same(self, site, people, store):
        browser, login = await signed_in(site, people.merchant)

        first = await browser.post(LOGOUT)
        again = await holding(site, login["refresh_token"]).post(LOGOUT)
        without_a_session = await site.browser().post(LOGOUT)

        for response in (first, again, without_a_session):
            assert (response.status_code, response.json()) == (200, {"message": "Logged out"})
            assert deleted_as_set(response)
        assert store.revoked_families() == {claims(login["refresh_token"])["fid"]}

    async def test_the_form_login_session_can_be_signed_out(self, site, people, store):
        """POST /login/oauth (Swagger UI) starts a session too; its refresh token, sent in the body, ends it."""
        login = await site.browser(None).post(
            FORM_LOGIN, data={"username": people.merchant.email, "password": PASSWORD}
        )
        tokens = login.json()

        await site.browser(None).post(LOGOUT, json={"refresh_token": tokens["refresh_token"]})
        refreshed = await site.browser(None).post(REFRESH, json={"refresh_token": tokens["refresh_token"]})

        assert login.status_code == 200, login.text
        assert claims(tokens["access_token"])["fid"] == claims(tokens["refresh_token"])["fid"]
        assert api_error(refreshed) == REFUSED

    async def test_a_re_spelled_copy_is_refused_after_sign_out(self, site, people, store):
        """The fid is in the signed payload: another spelling of the signature is the same session."""
        security = importlib.import_module("core.security")
        browser, login = await signed_in(site, people.merchant)
        copies = re_spelled(login["refresh_token"])

        await browser.post(LOGOUT)
        answers = [await holding(site, copies[spelling]).post(REFRESH) for spelling in RE_SPELLINGS]

        for copy in copies.values():
            assert security.decode_refresh_token(copy) == security.decode_refresh_token(login["refresh_token"])
        assert [api_error(answer) for answer in answers] == [REFUSED] * len(RE_SPELLINGS)


class TestTheTokensNameTheirSession:
    async def test_fid_jti_and_iat(self, site, people, store):
        """
        One session from sign-in on: a refresh hands its fid on. Every token has a jti of its
        own (two tokens minted in the same second were identical) and the time it was issued.
        """
        before = time.time()
        browser, login = await signed_in(site, people.merchant)
        refreshed = (await browser.post(REFRESH)).json()
        _, another_login = await signed_in(site, people.merchant)
        after = time.time()

        tokens = [login["access_token"], login["refresh_token"], refreshed["access_token"], refreshed["refresh_token"]]
        session = [claims(token) for token in tokens]

        assert [token["type"] for token in session] == ["access", "refresh", "access", "refresh"]
        assert {token["sub"] for token in session} == {str(people.merchant.id)}
        assert {token["fid"] for token in session} == {session[0]["fid"]}
        assert re.fullmatch(r"[A-Za-z0-9_-]{22}", session[0]["fid"])
        assert len({token["jti"] for token in session}) == 4
        assert all(isinstance(token["iat"], float) and before <= token["iat"] <= after for token in session)
        assert claims(another_login["refresh_token"])["fid"] != session[0]["fid"]

    async def test_no_token_is_ever_stored(self, site, people, store):
        """The denylist holds the session's id only: never a token, nor a hash of a current one."""
        browser, login = await signed_in(site, people.merchant)
        old = old_refresh_token(people.merchant)

        await browser.post(LOGOUT)
        await holding(site, old).post(LOGOUT)

        stored = " ".join(f"{name} {value}" for name, (value, _) in store.entries.items())
        assert len(store.entries) == 2
        for token in (login["access_token"], login["refresh_token"], old):
            assert token not in stored
            for part in token.split("."):
                assert part not in stored


class TestTheAccessTokenIsNotRevoked:
    async def test_a_copy_of_the_access_token_works_until_it_expires(self, site, people, store):
        """
        The documented limit: Sign Out revokes refresh tokens. An access token is checked by
        its signature and expiry only (core.deps.get_current_user), so a copy keeps working
        until it expires (ACCESS_TOKEN_EXPIRE_MINUTES, 60).
        """
        browser, login = await signed_in(site, people.merchant)

        await browser.post(LOGOUT)
        me = await site.browser(**{"Authorization": f"Bearer {login['access_token']}"}).get(ME)

        assert (me.status_code, me.json()["email"]) == (200, people.merchant.email)


# ---------------------------------------------------------------------------
# Tokens minted before sessions existed (no fid)
# ---------------------------------------------------------------------------


class TestTokensFromBeforeSessions:
    async def test_an_old_token_is_signed_out_by_its_hash(self, site, people, store):
        old = old_refresh_token(people.merchant)

        logout = await holding(site, old).post(LOGOUT)
        refreshed = await holding(site, old).post(REFRESH)

        assert logout.status_code == 200
        assert api_error(refreshed) == REFUSED
        assert store.revoked_families() == {legacy_family(old)}

    @pytest.mark.parametrize("signed_out_with", ["the-old-token", "a-token-refreshed-from-it"])
    async def test_the_session_refreshed_from_an_old_token_ends_with_it(self, site, people, store, signed_out_with):
        """/refresh hands the old token's family on, so either end of the chain signs all of it out."""
        old = old_refresh_token(people.merchant)
        browser = holding(site, old)
        assert (await browser.post(REFRESH)).status_code == 200
        new = browser.cookies.get("ssp_refresh_token")

        token = {"the-old-token": old, "a-token-refreshed-from-it": new}[signed_out_with]
        await holding(site, token).post(LOGOUT)
        answers = [await holding(site, each).post(REFRESH) for each in (old, new)]

        assert claims(new)["fid"] == legacy_family(old)
        assert [api_error(answer) for answer in answers] == [REFUSED] * 2

    async def test_another_old_token_keeps_working(self, site, people, store):
        signed_out = old_refresh_token(people.merchant)
        another = old_refresh_token(people.merchant, expires_delta=timedelta(days=6))

        await holding(site, signed_out).post(LOGOUT)
        refreshed = await holding(site, another).post(REFRESH)

        assert refreshed.status_code == 200, refreshed.text

    @pytest.mark.parametrize("presented_in", ["cookie", "body"])
    @pytest.mark.parametrize("spelling", RE_SPELLINGS)
    async def test_a_re_spelled_copy_of_an_old_token_is_signed_out_with_it(
        self, site, people, store, spelling, presented_in
    ):
        """
        The signature of a JWT has other spellings that python-jose verifies as the token itself.
        An old token's family is named after the part the signature binds byte for byte (its
        header and payload), so every spelling is the same session. It was named after the
        whole text: a re-spelled copy escaped the Sign Out, and the chain it started was a
        family of its own that no Sign Out could reach.
        """
        security = importlib.import_module("core.security")
        old = old_refresh_token(people.merchant)
        copy = re_spelled(old)[spelling]

        await holding(site, old).post(LOGOUT)
        if presented_in == "cookie":
            refreshed = await holding(site, copy).post(REFRESH)
        else:
            refreshed = await site.browser(None).post(REFRESH, json={"refresh_token": copy})

        assert copy != old and security.decode_refresh_token(copy) == security.decode_refresh_token(old)
        assert api_error(refreshed) == REFUSED

    @pytest.mark.parametrize("spelling", RE_SPELLINGS)
    async def test_signing_out_with_a_re_spelled_old_token_ends_its_session(self, site, people, store, spelling):
        old = old_refresh_token(people.merchant)

        logout = await site.browser(None).post(LOGOUT, json={"refresh_token": re_spelled(old)[spelling]})
        refreshed = await holding(site, old).post(REFRESH)

        assert logout.status_code == 200
        assert store.revoked_families() == {legacy_family(old)}
        assert api_error(refreshed) == REFUSED

    async def test_a_session_from_an_old_token_ends_when_the_old_token_would_have(self, site, people, store):
        """
        A refresh hands an old token's expiry on, with its family: whoever holds a copy, the
        session ends when the old token would have, at most 7 days after the deploy. Each
        refresh gave such a session 7 days more, so a copy that no Sign Out reached (a copy of a
        token that was refreshed before the deploy is a family of its own) was renewed
        indefinitely, as before sessions existed. A session started since keeps 7 days at each
        refresh.
        """
        copy = old_refresh_token(people.merchant, expires_delta=timedelta(hours=1))
        thief = holding(site, copy)
        chain = [await thief.post(REFRESH), await thief.post(REFRESH)]
        browser, _ = await signed_in(site, people.merchant)
        renewed = await browser.post(REFRESH)

        assert [response.status_code for response in (*chain, renewed)] == [200, 200, 200], chain[0].text
        for response in chain:
            token = claims(response.json()["refresh_token"])
            assert abs(token["exp"] - claims(copy)["exp"]) <= 2, token["exp"] - claims(copy)["exp"]
            assert token["fid"] == legacy_family(copy)
        assert abs(claims(renewed.json()["refresh_token"])["exp"] - (time.time() + 7 * 24 * 60 * 60)) <= 60


# ---------------------------------------------------------------------------
# When Redis cannot be asked
# ---------------------------------------------------------------------------


class TestWhenTheDenylistCannotBeAsked:
    @pytest.mark.parametrize("presented_in", ["cookie", "body"])
    async def test_refresh_answers_503_and_keeps_the_session(self, site, people, store, caplog, presented_in):
        """
        Fail closed: a refresh token that may have been signed out is not renewed. The cookies
        stay (the session is not refused, only not renewed now), and the answer is not
        raised: main.py's handler would log it at ERROR, an event that carries the body.
        """
        caplog.set_level(logging.DEBUG)
        browser, login = await signed_in(site, people.merchant)
        store.down = True

        if presented_in == "cookie":
            response = await browser.post(REFRESH)
        else:
            response = await site.browser(None).post(REFRESH, json={"refresh_token": login["refresh_token"]})

        assert api_error(response) == UNAVAILABLE
        assert response.headers.get_list("set-cookie") == []
        assert set(browser.cookies.keys()) >= SESSION_COOKIES
        warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 1 and "503" in warnings[0].getMessage(), logged(caplog)
        assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []
        for secret in (login["refresh_token"], login["access_token"], REDIS_HOST):
            assert secret not in logged(caplog)

    async def test_a_denylist_that_does_not_answer_is_given_up_on(self, site, people, store, revocation, monkeypatch):
        monkeypatch.setattr(revocation, "STORE_CALL_TIMEOUT_SECONDS", 0.2)
        browser, _ = await signed_in(site, people.merchant)
        store.stalled = True

        started = time.monotonic()
        response = await browser.post(REFRESH)

        assert api_error(response) == UNAVAILABLE
        assert time.monotonic() - started < 5

    async def test_sign_out_still_deletes_the_cookies(self, site, people, store, caplog):
        """Best effort: the browser is signed out; the session's refresh tokens last until they expire."""
        caplog.set_level(logging.DEBUG)
        browser, login = await signed_in(site, people.merchant)
        store.down = True

        response = await browser.post(LOGOUT)

        assert (response.status_code, response.json()) == (200, {"message": "Logged out"})
        assert deleted_as_set(response)
        assert not SESSION_COOKIES & set(browser.cookies.keys())
        warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
        assert len(warnings) == 1, logged(caplog)
        assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []
        for secret in (login["refresh_token"], login["access_token"], REDIS_HOST):
            assert secret not in logged(caplog)
        # Nothing was revoked: the documented limit of the best effort.
        store.down = False
        assert (await holding(site, login["refresh_token"]).post(REFRESH)).status_code == 200

    async def test_refusals_that_need_no_denylist_are_unchanged(self, site, people, store, db, tables):
        """A dead token, a token of an account that is gone or deactivated: refused as before, without Redis."""
        store.down = True
        security = importlib.import_module("core.security")
        dead = await holding(site, "not-a-token").post(REFRESH)
        gone = await holding(site, security.create_refresh_token({"sub": str(uuid4()), "role": "USER"})).post(REFRESH)
        user = (await db.execute(select(tables.User).where(tables.User.id == people.merchant.id))).scalar_one()
        user.is_active = False
        await db.commit()
        deactivated = await holding(site, old_refresh_token(people.merchant)).post(REFRESH)

        assert [response.status_code for response in (dead, gone, deactivated)] == [401, 401, 403]
        assert all(deleted_as_set(response) for response in (dead, gone, deactivated))
        assert store.calls == []


# ---------------------------------------------------------------------------
# Sign Out takes any body
# ---------------------------------------------------------------------------


class TestSignOutTakesAnyBody:
    @pytest.mark.parametrize(
        "body, content_type",
        [
            pytest.param(b"", None, id="none"),
            pytest.param(b"{}", "application/json", id="empty-object"),
            pytest.param(b"[]", "application/json", id="a-list"),
            pytest.param(b"null", "application/json", id="null"),
            pytest.param(b"not json", "application/json", id="not-json"),
            pytest.param(b'{"refresh_token": 5}', "application/json", id="a-number"),
            pytest.param(b'{"refresh_token": "not-a-token"}', "application/json", id="not-a-token"),
            # JSON can spell text that has no UTF-8 form (a lone surrogate); python-jose raised on it.
            pytest.param(b'{"refresh_token": "\\ud800"}', "application/json", id="not-unicode"),
            pytest.param(b"refresh_token=abc", "application/x-www-form-urlencoded", id="a-form"),
            pytest.param(b"x" * 100_000, "text/plain", id="large-text"),
        ],
    )
    async def test_sign_out_never_fails_on_its_body(self, site, people, store, body, content_type):
        """
        Sign Out must not fail for the browser: whatever the body, the cookies are deleted and
        the cookie's session is revoked (before 2026-12-11 the route read no body at all).
        """
        browser, login = await signed_in(site, people.merchant)

        response = await browser.post(
            LOGOUT, content=body, headers={"Content-Type": content_type} if content_type else {}
        )

        assert (response.status_code, response.json()) == (200, {"message": "Logged out"})
        assert deleted_as_set(response)
        assert store.revoked_families() == {claims(login["refresh_token"])["fid"]}

    async def test_refresh_refuses_a_body_token_that_is_not_unicode(self, site, store):
        """
        JSON can spell text that has no UTF-8 form, and python-jose raised UnicodeEncodeError on
        it, outside its own errors: /refresh answered 500. It is refused as no token.
        """
        response = await site.browser(None).post(
            REFRESH, content=b'{"refresh_token": "\\ud800"}', headers={"Content-Type": "application/json"}
        )

        assert response.status_code == 401, response.text
        assert api_error(response) == REFUSED
        assert deleted_as_set(response)
        assert store.calls == []


# ---------------------------------------------------------------------------
# core.token_revocation
# ---------------------------------------------------------------------------


class Failing:
    """A Redis client whose every command raises `error`."""

    def __init__(self, error: BaseException):
        self.error = error

    async def set(self, *args, **kwargs):
        raise self.error

    async def mget(self, *args, **kwargs):
        raise self.error


class TestTheDenylist:
    async def test_an_entry_lasts_a_refresh_tokens_lifetime_and_a_minute(self, revocation, store):
        """From the sign-out: the newest token of the family was minted before it, and lives at most 7 days."""
        security = importlib.import_module("core.security")

        await revocation.revoke_family("family-1")

        assert store.calls == [("SET", f"{FAMILY_KEY}family-1", "1", WEEK_AND_A_MINUTE)]
        assert revocation.FAMILY_REVOCATION_SECONDS == security.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 60 * 60 + 60
        store.now = WEEK_AND_A_MINUTE - 1
        assert await revocation.read_marks("family-1", "user-1") == (True, None)
        store.now = WEEK_AND_A_MINUTE
        assert await revocation.read_marks("family-1", "user-1") == (False, None)

    async def test_only_the_family_revoked_is_on_it(self, revocation, store):
        await revocation.revoke_family("family-1")

        assert await revocation.read_marks("family-1", "user-1") == (True, None)
        assert await revocation.read_marks("family-2", "user-1") == (False, None)
        assert store.calls[-1] == ("MGET", f"{FAMILY_KEY}family-2", "auth:valid_after:user-1")

    def test_the_family_of_a_token(self, revocation):
        """
        Its fid claim; for a token without one (or a malformed one), a name derived from a hash
        of the token's signed part, its header and payload: the signature has other spellings.
        """
        raw = "header.payload.signature"

        assert revocation.family_of({"fid": "abc_DEF-123"}, raw) == "abc_DEF-123"
        assert revocation.family_of({"fid": "legacy-" + "0" * 64}, raw) == "legacy-" + "0" * 64
        for malformed in ({}, {"fid": None}, {"fid": ""}, {"fid": 12}, {"fid": ["a"]}, {"fid": "x" * 129}):
            assert revocation.family_of(malformed, raw) == legacy_family(raw)
        assert legacy_family(raw) == "legacy-" + hashlib.sha256(b"header.payload").hexdigest()
        for signature in ("signature=", "signaturf", "signature=AAAA", "sig~~nature", ""):
            assert revocation.family_of({}, f"header.payload.{signature}") == legacy_family(raw)
        for other in ("header.payload2.signature", "header2.payload.signature", " header.payload.signature"):
            assert revocation.family_of({}, other) != legacy_family(raw)
        # /refresh keeps the expiry of the token a session from before families started from.
        assert revocation.is_legacy_family(revocation.family_of({}, raw))
        assert not revocation.is_legacy_family(revocation.family_of({"fid": "abc_DEF-123"}, raw))
        assert not revocation.is_legacy_family(revocation.new_family_id())

    def test_new_family_ids(self, revocation):
        """128 random bits, URL-safe text: never the same twice."""
        ids = {revocation.new_family_id() for _ in range(1000)}

        assert len(ids) == 1000
        assert all(re.fullmatch(r"[A-Za-z0-9_-]{22}", family) for family in ids)

    @pytest.mark.parametrize(
        "error",
        [
            redis.exceptions.ConnectionError(f"Error 111 connecting to {REDIS_HOST}:6379. Connection refused."),
            redis.exceptions.TimeoutError("Timeout reading from socket"),
            redis.exceptions.AuthenticationError("invalid username-password pair"),
            redis.exceptions.ResponseError("OOM command not allowed"),
            OSError("Network is unreachable"),
            RuntimeError("Event loop is closed"),
        ],
        ids=lambda error: type(error).__name__,
    )
    async def test_every_failure_fails_closed(self, revocation, monkeypatch, error):
        """Any failure raises RevocationStoreError, whose text is the class of the failure only."""
        monkeypatch.setattr(revocation, "_get_client", lambda: Failing(error))

        for call in (
            revocation.read_marks("family-1", "user-1"),
            revocation.revoke_family("family-1"),
            revocation.end_sessions("user-1"),
        ):
            with pytest.raises(revocation.RevocationStoreError) as raised:
                await call
            assert str(raised.value) == type(error).__name__

    async def test_a_store_that_does_not_answer(self, revocation, store, monkeypatch):
        monkeypatch.setattr(revocation, "STORE_CALL_TIMEOUT_SECONDS", 0.05)
        store.stalled = True

        for call in (
            revocation.read_marks("family-1", "user-1"),
            revocation.revoke_family("family-1"),
            revocation.end_sessions("user-1"),
        ):
            started = time.monotonic()
            with pytest.raises(revocation.RevocationStoreError):
                await call
            assert time.monotonic() - started < 2

    def test_one_redis_client_per_event_loop_with_short_timeouts(self, revocation, settings, monkeypatch):
        """
        Made from settings.REDIS_URL on first use (no connection until a command), one per event
        loop (a connection belongs to the loop that opened it), with 1-second socket timeouts
        and one immediate retry (without a retry policy redis-py tries once).
        """
        monkeypatch.setattr(settings, "REDIS_URL", "redis://redis.example.invalid:6390/3")
        monkeypatch.setattr(revocation, "_client", None)
        monkeypatch.setattr(revocation, "_client_loop", None)

        async def twice():
            return revocation._get_client(), revocation._get_client()

        first, again = asyncio.run(twice())
        other, _ = asyncio.run(twice())

        assert first is again
        assert other is not first
        kwargs = first.connection_pool.connection_kwargs
        assert (kwargs["host"], kwargs["port"], kwargs["db"]) == ("redis.example.invalid", 6390, 3)
        assert kwargs["socket_timeout"] == kwargs["socket_connect_timeout"] == revocation.STORE_TIMEOUT_SECONDS == 1.0
        assert kwargs["retry"]._retries == 1
        assert isinstance(kwargs["retry"]._backoff, NoBackoff)
        assert revocation.STORE_TIMEOUT_SECONDS < revocation.STORE_CALL_TIMEOUT_SECONDS <= 3
