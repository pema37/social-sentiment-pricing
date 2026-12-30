"""
No page on another site can sign a browser in (login CSRF), and so none can steer a
shop's Shopify token to an account of its choosing.

The OAuth callback gives a shop's token to an integration that a user started only when
the browser completing OAuth is signed in as that user (test_shopify_account_linking.py).
Until 2026-11-30 that session could be planted. The session cookies are SameSite=None,
and POST /api/v1/auth/login/oauth took an HTML form, which any site can submit without a
CORS preflight, and set them. One visit to an attacker's page signed the visitor's
browser in as the attacker; the visitor's next Shopify connection or install then put
the shop's token into the attacker's integration of that shop.

Now /login/oauth sets no cookie, and /login, /refresh and /logout refuse a request whose
Origin is not one of the frontend origins (settings.cors_origins_list). Requests without
an Origin (curl, servers) and the frontend's own requests, which arrive cross-site with
an allowed Origin, work as before.

The integration routes that act as the user of the session cookie (POST /oauth/init,
/woocommerce/connect, /{id}/claim) apply the same rule to requests carrying the cookie:
a page of another site could make a signed-in merchant's browser claim an integration of
the page owner's shop, or restart OAuth for the merchant's own shop and so empty its token.
So do the admin routes of users.py that change an account (PATCH /users/{id}/deactivate
and /activate), which read the session cookie since 2026-12-10.

Signing out deletes the session cookies with the attributes they were set with: deleted as
SameSite=Lax without Secure (until 2026-12-10), the deletion in the answer to the
frontend's cross-site request was ignored by browsers and the session survived Sign Out.

Real routes (auth, users, install, OAuth, billing), a real AsyncSession on SQLite, real
sign-in (the cookie or bearer token get_current_user reads), the network replaced
(conftest.py). A "browser" is an httpx client with its own cookie jar.
"""

import importlib
import importlib.util
import json
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from slowapi.errors import RateLimitExceeded
from sqlmodel import select

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

AUTH_ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "auth.py"
BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL

LOGIN = "/api/v1/auth/login"
FORM_LOGIN = "/api/v1/auth/login/oauth"
REFRESH = "/api/v1/auth/refresh"
LOGOUT = "/api/v1/auth/logout"
REGISTER = "/api/v1/auth/register"
ME = "/api/v1/auth/me"
CALLBACK = "/api/v1/integrations/oauth/callback"
INSTALL = "/api/v1/integrations/shopify/install"
INIT = "/api/v1/integrations/oauth/init"
CANCEL = "/api/v1/integrations/shopify/billing/cancel"
USERS = "/api/v1/users/"

FRONTEND = "https://app.actualprice.test"  # conftest.FRONTEND_URL
LOCAL_FRONTEND = "http://localhost:3000"
LOCAL_BACKEND = "http://localhost:8000"
ATTACKER_SITE = "https://evil.example"

SESSION_COOKIES = {"ssp_access_token", "ssp_refresh_token"}
# By this one the account knows the browser again (test_wrong_passwords_per_account.py). It is no session.
BROWSER_COOKIE = "ssp_browser"
PASSWORD = "Correct-Horse-7"

# The attributes of both session cookies (expiry aside), as set and as deleted. Outside
# development the frontend calls the API from another site: SameSite=None, which browsers
# accept only with Secure. In development both run on localhost, one site.
CROSS_SITE_COOKIE = {"httponly": "", "path": "/", "samesite": "none", "secure": ""}
DEVELOPMENT_COOKIE = {"httponly": "", "path": "/", "samesite": "lax"}

SHOP = "victim-store.myshopify.com"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
CODE = "c0de4the5hop1ssued8y5hopify"
HOST = "YWRtaW4uc2hvcGlmeS5jb20vc3RvcmUvdmljdGltLXN0b3Jl"
MERCHANTS_TOKEN = "shpat_the_merchants_real_offline_token"
OLD_TOKEN = "shpat_the_merchants_earlier_token"

# Origins a browser may send that are not the frontend's: another site, a sandboxed frame
# or a redirect ("null"), and look-alikes that a prefix, suffix or case-blind comparison
# would let through.
OTHER_ORIGINS = [
    pytest.param(ATTACKER_SITE, id="another-site"),
    pytest.param("null", id="null"),
    pytest.param("", id="empty"),
    pytest.param(f"{FRONTEND}.evil.example", id="frontend-as-prefix"),
    pytest.param(f"https://evil.example/{FRONTEND}", id="frontend-in-path"),
    pytest.param("https://evil-app.actualprice.test", id="other-subdomain"),
    pytest.param("http://app.actualprice.test", id="other-scheme"),
    pytest.param(f"{FRONTEND}:8443", id="other-port"),
    pytest.param(f"{FRONTEND}/", id="trailing-slash"),
    pytest.param("HTTPS://APP.ACTUALPRICE.TEST", id="other-case"),
]


# ---------------------------------------------------------------------------
# The application
# ---------------------------------------------------------------------------


def load_auth_routes(name: str):
    """api/v1/routes/auth.py, loaded from its file like the integration route modules (conftest._Routes)."""
    spec = importlib.util.spec_from_file_location(name, AUTH_ROUTES)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def auth_routes(real_application_modules):
    return load_auth_routes("integration_security_auth_routes")


@pytest.fixture(scope="module")
def users_routes(real_application_modules):
    """
    api/v1/routes/users.py, imported the way main.py imports it: it takes require_role from
    api.v1.routes.auth, and importing that runs the package __init__ files (every router).
    """
    return importlib.import_module("api.v1.routes.users")


@pytest.fixture(scope="module")
def password_hash(real_application_modules):
    """One bcrypt hash for every account here: hashing takes a quarter of a second."""
    return importlib.import_module("core.security").hash_password(PASSWORD)


@pytest.fixture(autouse=True)
def signed_out_sessions(real_application_modules, monkeypatch) -> set[str]:
    """
    The list of signed-out sessions (core.token_revocation), in memory instead of Redis: since
    2026-12-11 POST /logout writes to it and POST /refresh reads it, and without it these tests
    would use the Redis of settings.REDIS_URL (a developer's own, CI's in CI) or, without one,
    get 503 from /refresh. Signing out itself is tested in test_r3_mail_c_refresh_revocation.py.
    """
    revoked: set[str] = set()

    class InMemory:
        async def set(self, name, value, ex=None):
            revoked.add(name)
            return True

        async def mget(self, *names):
            return [b"1" if name in revoked else None for name in names]

    monkeypatch.setattr(importlib.import_module("core.token_revocation"), "_get_client", InMemory)
    return revoked


def graphql(request: httpx.Request) -> httpx.Response:
    """The shop's Admin API: webhook registration and the billing calls the attacker would make."""
    query = json.loads(request.content)["query"]
    subscription = {"id": "gid://shopify/AppSubscription/55", "name": "ActualPrice Professional", "status": "ACTIVE"}
    if "webhookSubscriptionCreate" in query:
        data = {"webhookSubscriptionCreate": {"webhookSubscription": {"id": "gid://shopify/W/1"}, "userErrors": []}}
    elif "appSubscriptionCancel" in query:
        data = {"appSubscriptionCancel": {"appSubscription": {**subscription, "status": "CANCELLED"}, "userErrors": []}}
    elif "currentAppInstallation" in query:
        data = {"currentAppInstallation": {"activeSubscriptions": [{**subscription, "lineItems": []}]}}
    else:
        data = {"node": subscription}
    return httpx.Response(200, json={"data": data})


@pytest_asyncio.fixture
async def site(auth_routes, users_routes, routes, network, session_factory, settings, monkeypatch):
    """
    The sign-in routes, the account routes of users.py and the Shopify install, OAuth and
    billing routes in one application, as the browser sees them. The frontend's origins
    are pinned. `site.browser(**headers)` is a new browser with an empty cookie jar.
    """
    monkeypatch.setattr(settings, "CORS_ORIGINS", f"{FRONTEND}, {LOCAL_FRONTEND}")
    network.answer(
        "POST", TOKEN_URL, httpx.Response(200, json={"access_token": MERCHANTS_TOKEN, "scope": "read_products"})
    )
    network.answer("POST", GRAPHQL_URL, graphql)

    rate_limit = importlib.import_module("core.rate_limit")
    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    app.include_router(auth_routes.router, prefix="/api/v1")
    app.include_router(users_routes.router, prefix="/api/v1")
    integration_routes = (routes.shopify_install, routes.oauth, routes.shopify_billing)
    for module in integration_routes:
        app.include_router(module.router, prefix="/api/v1/integrations")

    async def _get_session():
        async with session_factory() as session:
            yield session

    for module in (auth_routes, users_routes, *integration_routes):
        app.dependency_overrides[module.get_session] = _get_session

    clients = []

    def browser(**headers) -> httpx.AsyncClient:
        client = _REAL_ASYNC_CLIENT(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=BACKEND, headers=headers
        )
        clients.append(client)
        return client

    rate_limit.limiter.reset()
    yield SimpleNamespace(app=app, browser=browser, network=network)
    for client in clients:
        await client.aclose()
    rate_limit.limiter.reset()


@pytest_asyncio.fixture
async def people(db, tables, password_hash):
    """
    The merchant who owns the shop, an attacker with an account of their own, and an
    administrator (role ADMIN: the admin routes of users.py). All can sign in.
    """

    async def account(name, role="USER"):
        email = f"{name}@example.com"
        user = tables.User(email=email, hashed_password=password_hash, is_active=True, role=role)
        db.add(user)
        await db.commit()
        return SimpleNamespace(id=user.id, email=email)

    return SimpleNamespace(
        merchant=await account("merchant"), attacker=await account("attacker"), admin=await account("admin", "ADMIN")
    )


@pytest_asyncio.fixture
async def development_site(real_application_modules, session_factory, settings, monkeypatch):
    """
    The sign-in routes as auth.py loads where ENVIRONMENT is development (it fixes the cookie
    attributes when it loads), served at http://localhost:8000 as the frontend at
    http://localhost:3000 calls it. `development_site.browser(**headers)` as for `site`.
    """
    monkeypatch.setattr(settings, "CORS_ORIGINS", f"{FRONTEND}, {LOCAL_FRONTEND}")
    with monkeypatch.context() as development:
        development.setattr(settings, "ENVIRONMENT", "development")
        auth = load_auth_routes("integration_security_auth_routes_development")

    rate_limit = importlib.import_module("core.rate_limit")
    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    app.include_router(auth.router, prefix="/api/v1")

    async def _get_session():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[auth.get_session] = _get_session
    clients = []

    def browser(**headers) -> httpx.AsyncClient:
        client = _REAL_ASYNC_CLIENT(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url=LOCAL_BACKEND,
            headers=headers,
        )
        clients.append(client)
        return client

    rate_limit.limiter.reset()
    yield SimpleNamespace(app=app, browser=browser)
    for client in clients:
        await client.aclose()
    rate_limit.limiter.reset()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def set_cookies(response) -> dict[str, str]:
    """name -> the whole Set-Cookie header, for every cookie the response sets (or clears)."""
    return {header.split("=", 1)[0]: header for header in response.headers.get_list("set-cookie")}


def cookie_attributes(header: str) -> dict[str, str]:
    """The attributes of one Set-Cookie header, by lower-case name: {"secure": "", "max-age": "0", ...}."""
    _cookie, *attributes = header.split(";")
    pairs = (attribute.partition("=") for attribute in attributes)
    return {name.strip().lower(): value.strip().lower() for name, _, value in pairs}


def lasting(header: str) -> dict[str, str]:
    """
    What a browser matches and checks a cookie by: its attributes except its expiry (Max-Age,
    Expires). A deletion is a cookie that expires at once; a browser applies it only if it
    would accept the same cookie (SameSite=Lax is refused in an answer to a cross-site
    request) and it replaces the stored cookie of the same name, domain and path.
    """
    return {name: value for name, value in cookie_attributes(header).items() if name not in ("max-age", "expires")}


def deleted(response) -> dict[str, str]:
    """name -> Max-Age, for every cookie the response sets: "0" for a deletion."""
    return {name: cookie_attributes(header).get("max-age") for name, header in set_cookies(response).items()}


def credentials(person) -> dict[str, str]:
    return {"email": person.email, "password": PASSWORD}


def untyped(document) -> bytes:
    """
    A JSON document sent without a Content-Type: what fetch() sends for a Blob or an
    ArrayBuffer body. Such a request needs no CORS preflight, and FastAPI reads a body
    without a Content-Type as JSON.
    """
    return json.dumps(document).encode()


def bearer(person) -> dict[str, str]:
    token = importlib.import_module("core.security").create_access_token({"sub": str(person.id)})
    return {"Authorization": f"Bearer {token}"}


def refresh_token_of(person, expires_delta: timedelta | None = None) -> str:
    return importlib.import_module("core.security").create_refresh_token(
        {"sub": str(person.id), "role": "USER"}, expires_delta=expires_delta
    )


def signed_in_as(person) -> str:
    return importlib.import_module("core.security").create_access_token({"sub": str(person.id)})


def decrypt(ciphertext: bytes) -> str:
    return importlib.import_module("core.encryption").decrypt_token(ciphertext)


def encrypt(plaintext: str) -> bytes:
    return importlib.import_module("core.encryption").encrypt_token(plaintext)


def location(response) -> SimpleNamespace:
    parts = urlsplit(response.headers["location"])
    return SimpleNamespace(
        origin=f"{parts.scheme}://{parts.netloc}", path=parts.path, query=dict(parse_qsl(parts.query))
    )


async def integrations(db, tables) -> list:
    db.expire_all()
    return list((await db.execute(select(tables.Integration))).scalars().all())


def holding(rows, token: str) -> list:
    """The integrations whose stored token is `token`."""
    return [
        row
        for row in rows
        if row.access_token_encrypted not in (b"pending", b"revoked", b"")
        and decrypt(row.access_token_encrypted) == token
    ]


# ---------------------------------------------------------------------------
# POST /login/oauth: Swagger UI's form login sets no cookie
# ---------------------------------------------------------------------------


class TestFormLogin:
    @pytest.mark.parametrize("encoding", ["form", "multipart"])
    @pytest.mark.parametrize("origin", [None, FRONTEND, ATTACKER_SITE], ids=["no-origin", "frontend", "another-site"])
    async def test_answers_with_the_tokens_and_sets_no_cookie(self, site, people, encoding, origin):
        browser = site.browser(**({"Origin": origin} if origin is not None else {}))
        form = {"username": people.attacker.email, "password": PASSWORD}
        body = (
            {"data": form} if encoding == "form" else {"files": {name: (None, value) for name, value in form.items()}}
        )

        response = await browser.post(FORM_LOGIN, **body)

        assert response.status_code == 200, response.text
        assert response.json()["token_type"] == "bearer"
        decoded = importlib.import_module("core.security").decode_access_token(response.json()["access_token"])
        assert decoded["sub"] == str(people.attacker.id)  # Swagger UI's bearer token, as before
        assert response.headers.get_list("set-cookie") == []
        assert dict(browser.cookies) == {}


# ---------------------------------------------------------------------------
# The routes that set the session cookies refuse other sites
# ---------------------------------------------------------------------------


class TestOtherSitesCannotSetTheSession:
    @pytest.mark.parametrize("origin", OTHER_ORIGINS)
    @pytest.mark.parametrize("body", ["json", "untyped"])
    async def test_login(self, site, people, origin, body):
        browser = site.browser(Origin=origin, **{"Sec-Fetch-Site": "cross-site"})
        sent = (
            {"json": credentials(people.attacker)}
            if body == "json"
            else {"content": untyped(credentials(people.attacker))}
        )

        response = await browser.post(LOGIN, **sent)

        assert response.status_code == 403, response.text
        assert response.json() == {"detail": "Origin not allowed"}
        assert response.headers.get_list("set-cookie") == []
        assert dict(browser.cookies) == {}

    @pytest.mark.parametrize("origin", OTHER_ORIGINS)
    async def test_refresh_with_a_token_in_the_body(self, site, people, origin):
        """A browser without a refresh cookie took the body's token: the attacker's own, sent by the attacker's page."""
        browser = site.browser(Origin=origin)

        response = await browser.post(REFRESH, content=untyped({"refresh_token": refresh_token_of(people.attacker)}))

        assert response.status_code == 403, response.text
        assert response.headers.get_list("set-cookie") == []
        assert dict(browser.cookies) == {}

    async def test_refresh_with_the_browsers_own_cookie(self, site, people):
        browser = site.browser(Origin=ATTACKER_SITE)
        browser.cookies.set("ssp_refresh_token", refresh_token_of(people.merchant), domain="api.actualprice.test")

        response = await browser.post(REFRESH)

        assert response.status_code == 403, response.text
        assert response.headers.get_list("set-cookie") == []

    @pytest.mark.parametrize("origin", OTHER_ORIGINS)
    async def test_logout(self, site, origin):
        browser = site.browser(Origin=origin)

        response = await browser.post(LOGOUT)

        assert response.status_code == 403, response.text
        assert response.headers.get_list("set-cookie") == []

    async def test_the_refusal_comes_before_the_password_is_checked(self, site, people):
        """A wrong password from another site is a 403 too: nothing about the account is looked at."""
        browser = site.browser(Origin=ATTACKER_SITE)

        response = await browser.post(LOGIN, json={"email": people.merchant.email, "password": "wrong"})

        assert response.status_code == 403

    @pytest.mark.parametrize("origin", ["null", ""], ids=["null", "empty"])
    async def test_null_and_empty_are_refused_even_when_configured(self, site, people, settings, monkeypatch, origin):
        """
        A list that names "null", or ends in a comma (an empty entry), still lets no such
        request in: neither to the sign-in routes nor, with the session cookie, to the
        integration routes.
        """
        monkeypatch.setattr(settings, "CORS_ORIGINS", f"{FRONTEND},null,")
        assert {"null", ""} <= set(settings.cors_origins_list)
        merchant = site.browser()
        merchant.cookies.set("ssp_access_token", signed_in_as(people.merchant), domain="api.actualprice.test")
        start = {"platform": "shopify", "store_url": SHOP}

        refused = await site.browser(Origin=origin).post(LOGIN, json=credentials(people.attacker))
        allowed = await site.browser(Origin=FRONTEND).post(LOGIN, json=credentials(people.merchant))
        refused_with_the_cookie = await merchant.post(INIT, json=start, headers={"Origin": origin})
        allowed_with_the_cookie = await merchant.post(INIT, json=start, headers={"Origin": FRONTEND})

        assert (refused.status_code, allowed.status_code) == (403, 200)
        assert refused.headers.get_list("set-cookie") == []
        assert (refused_with_the_cookie.status_code, allowed_with_the_cookie.status_code) == (403, 200)

    @pytest.mark.parametrize(
        "origins", [[FRONTEND, ATTACKER_SITE], [ATTACKER_SITE, FRONTEND]], ids=["foreign-last", "foreign-first"]
    )
    async def test_one_foreign_origin_among_several_is_enough(self, site, people, origins):
        """Browsers send one Origin. Two headers are not a browser's request, and a foreign one is refused."""
        headers = [("Origin", origin) for origin in origins]

        response = await site.browser().post(LOGIN, json=credentials(people.attacker), headers=headers)

        assert response.status_code == 403
        assert response.headers.get_list("set-cookie") == []

    async def test_a_wildcard_in_the_configuration_lets_no_other_site_in(self, site, people, settings, monkeypatch):
        """
        CORS_ORIGINS='*' (allowed outside production, see main.py) is compared like any
        other entry: it is not an origin, and it does not turn the check off.
        """
        monkeypatch.setattr(settings, "CORS_ORIGINS", "*")
        merchant = site.browser()
        merchant.cookies.set("ssp_access_token", signed_in_as(people.merchant), domain="api.actualprice.test")

        for origin in (ATTACKER_SITE, "null"):
            browser = site.browser(Origin=origin)
            responses = [
                await browser.post(LOGIN, json=credentials(people.attacker)),
                await browser.post(REFRESH, json={"refresh_token": refresh_token_of(people.attacker)}),
                await browser.post(LOGOUT),
                await merchant.post(INIT, json={"platform": "shopify", "store_url": SHOP}, headers={"Origin": origin}),
            ]

            assert [response.status_code for response in responses] == [403] * 4
            assert [response.headers.get_list("set-cookie") for response in responses] == [[]] * 4
        assert (await site.browser().post(LOGIN, json=credentials(people.merchant))).status_code == 200


# ---------------------------------------------------------------------------
# The frontend, and clients that send no Origin, sign in as before
# ---------------------------------------------------------------------------


class TestTheFrontendStillSignsIn:
    @pytest.mark.parametrize("origin", [FRONTEND, LOCAL_FRONTEND])
    async def test_login_refresh_and_logout_from_the_frontend(self, site, people, origin):
        """
        The frontend calls the API from another site (NEXT_PUBLIC_API_URL) with
        credentials: 'include', so its requests are cross-site and carry its Origin.
        """
        browser = site.browser(Origin=origin, **{"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors"})

        login = await browser.post(LOGIN, json=credentials(people.merchant))

        assert login.status_code == 200, login.text
        cookies = set_cookies(login)
        assert set(cookies) == SESSION_COOKIES | {BROWSER_COOKIE}
        for header in cookies.values():
            assert "HttpOnly" in header and "Secure" in header and "samesite=none" in header.lower()
        assert {name: lasting(header) for name, header in cookies.items()} == {
            **dict.fromkeys(SESSION_COOKIES, CROSS_SITE_COOKIE),
            BROWSER_COOKIE: {**CROSS_SITE_COOKIE, "path": LOGIN},
        }
        assert set(browser.cookies.keys()) == SESSION_COOKIES | {BROWSER_COOKIE}

        refreshed = await browser.post(REFRESH)  # with the refresh cookie, as lib/api/client.ts does

        assert refreshed.status_code == 200, refreshed.text
        assert set(set_cookies(refreshed)) == SESSION_COOKIES
        decoded = importlib.import_module("core.security").decode_access_token(refreshed.json()["access_token"])
        assert decoded["sub"] == str(people.merchant.id)

        logout = await browser.post(LOGOUT)

        assert logout.status_code == 200
        assert deleted(logout) == dict.fromkeys(SESSION_COOKIES, "0")
        # Deleted with the attributes they were set with: Secure, HttpOnly, SameSite=None. A
        # browser ignores a SameSite=Lax cookie in the answer to this cross-site request
        # (Starlette's default for a deletion, which left the session in place until 2026-12-10).
        assert {name: lasting(header) for name, header in set_cookies(logout).items()} == dict.fromkeys(
            SESSION_COOKIES, CROSS_SITE_COOKIE
        )
        assert set(browser.cookies.keys()) == {BROWSER_COOKIE}

    async def test_a_client_without_an_origin_signs_in_and_refreshes(self, site, people):
        """curl, a server, a script: no Origin header, as before."""
        client = site.browser()

        login = await client.post(LOGIN, json=credentials(people.merchant))
        refreshed = await site.browser().post(REFRESH, json={"refresh_token": login.json()["refresh_token"]})
        logout = await site.browser().post(LOGOUT)

        assert (login.status_code, refreshed.status_code, logout.status_code) == (200, 200, 200)
        assert set(set_cookies(login)) - {BROWSER_COOKIE} == set(set_cookies(refreshed)) == SESSION_COOKIES

    @pytest.mark.parametrize("origin", [None, FRONTEND])
    async def test_register(self, site, origin):
        """Registering sets no cookie and keeps answering everyone."""
        browser = site.browser(**({"Origin": origin} if origin else {}))

        response = await browser.post(
            REGISTER, json={"email": "new.merchant@example.com", "password": PASSWORD, "full_name": "New"}
        )

        assert response.status_code == 201, response.text
        assert response.json()["email"] == "new.merchant@example.com"

    async def test_who_am_i_with_the_session_cookie_or_the_bearer_token(self, site, people):
        """
        GET /auth/me reads the session cookie, as every other route does. Until 2026-12-10
        auth.py had its own bearer-only get_current_user: after a page reload (the access
        token lives in memory only) /me answered 401 and the frontend got through only by
        refreshing and retrying.
        """
        browser = site.browser(Origin=FRONTEND)
        await browser.post(LOGIN, json=credentials(people.merchant))

        with_the_cookie = await browser.get(ME)
        with_the_token = await site.browser(**bearer(people.merchant)).get(ME)
        with_neither = await site.browser(Origin=FRONTEND).get(ME)

        assert (with_the_cookie.status_code, with_the_cookie.json()["email"]) == (200, people.merchant.email)
        assert (with_the_token.status_code, with_the_token.json()["email"]) == (200, people.merchant.email)
        assert with_neither.status_code == 401

    async def test_the_role_routes_read_the_session_cookie_too(self, site, people):
        """require_role (auth.py, and the admin routes of users.py: TestTheAdminRoutesOfUsers) uses the same dependency."""
        browser = site.browser(Origin=FRONTEND)
        await browser.post(LOGIN, json=credentials(people.merchant))

        user_data = await browser.get("/api/v1/auth/user/data")
        admin_data = await browser.get("/api/v1/auth/admin/data")

        assert user_data.status_code == 200
        assert (admin_data.status_code, admin_data.json()) == (403, {"detail": "Forbidden: insufficient permissions"})


# ---------------------------------------------------------------------------
# Signing out, and a dead refresh token, delete the session cookies
# ---------------------------------------------------------------------------


def api_error(response) -> tuple[int, dict]:
    """
    The status and body of an error the route answers itself: the body main.py's handler
    (core.exception_handlers) gives every HTTPException, its correlation id left out.
    """
    body = response.json()
    correlation_id = body.pop("correlation_id")
    assert isinstance(correlation_id, str) and correlation_id, body
    return response.status_code, body


class TestTheSessionCookiesAreDeletedAsTheyWereSet:
    """
    A browser applies the deletion of a cookie only if it would accept that cookie, and a
    SameSite=Lax cookie in the answer to a cross-site request is refused (Chromium, Firefox).
    Until 2026-12-10 POST /logout deleted the SameSite=None session cookies with Starlette's
    defaults (SameSite=Lax, no Secure), so Sign Out left the session in the browser, 7 days
    with the refresh cookie; and POST /refresh deleted them on a response that its 401 then
    replaced (FastAPI answers an HTTPException with a response of its own).
    The sign-out from the frontend: TestTheFrontendStillSignsIn.

    Every refresh token POST /refresh refuses deletes the session, not only a dead one (until
    2026-12-11 a token for a deleted or deactivated account, or one without a usable subject,
    left both cookies in the browser), and the refusal has the body of every other error of
    the API in production (test_error_contract.py).
    """

    @pytest.mark.parametrize("dead_token", ["expired", "an-access-token", "not-a-token"])
    async def test_a_dead_refresh_cookie_deletes_the_session(self, site, people, dead_token):
        token = {
            "expired": refresh_token_of(people.merchant, expires_delta=timedelta(minutes=-1)),
            "an-access-token": signed_in_as(people.merchant),
            "not-a-token": "not-a-token",
        }[dead_token]
        browser = site.browser(Origin=FRONTEND, **{"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors"})
        browser.cookies.set("ssp_access_token", signed_in_as(people.merchant), domain="api.actualprice.test")
        browser.cookies.set("ssp_refresh_token", token, domain="api.actualprice.test")

        response = await browser.post(REFRESH)  # what lib/api/client.ts sends after a 401

        assert api_error(response) == (
            401,
            {
                "detail": "Invalid or expired refresh token",
                "error": "Invalid or expired refresh token",
                "status_code": 401,
            },
        )
        assert deleted(response) == dict.fromkeys(SESSION_COOKIES, "0")
        assert {name: lasting(header) for name, header in set_cookies(response).items()} == dict.fromkeys(
            SESSION_COOKIES, CROSS_SITE_COOKIE
        )
        assert dict(browser.cookies) == {}

    @pytest.mark.parametrize(
        "refused, status_code, detail",
        [
            ("no-subject", 401, "Invalid refresh token payload"),
            ("a-subject-that-is-not-a-user-id", 401, "Invalid user ID in token"),
            ("an-account-that-is-gone", 401, "User not found"),
            ("a-deactivated-account", 403, "User account is deactivated"),
        ],
    )
    async def test_every_refused_refresh_token_deletes_the_session(
        self, site, people, db, tables, refused, status_code, detail
    ):
        """Signed by this server and unexpired, but no longer good for a session: the cookies go too."""
        security = importlib.import_module("core.security")
        token = {
            "no-subject": lambda: security.create_refresh_token({"role": "USER"}),
            "a-subject-that-is-not-a-user-id": lambda: security.create_refresh_token(
                {"sub": "not-a-user-id", "role": "USER"}
            ),
            "an-account-that-is-gone": lambda: security.create_refresh_token({"sub": str(uuid4()), "role": "USER"}),
            "a-deactivated-account": lambda: refresh_token_of(people.merchant),
        }[refused]()
        if refused == "a-deactivated-account":
            await make_active(db, tables, people.merchant, False)
        browser = site.browser(Origin=FRONTEND, **{"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors"})
        browser.cookies.set("ssp_access_token", signed_in_as(people.merchant), domain="api.actualprice.test")
        browser.cookies.set("ssp_refresh_token", token, domain="api.actualprice.test")

        response = await browser.post(REFRESH)

        assert api_error(response) == (status_code, {"detail": detail, "error": detail, "status_code": status_code})
        assert deleted(response) == dict.fromkeys(SESSION_COOKIES, "0")
        assert {name: lasting(header) for name, header in set_cookies(response).items()} == dict.fromkeys(
            SESSION_COOKIES, CROSS_SITE_COOKIE
        )
        assert dict(browser.cookies) == {}

    async def test_a_refused_token_from_the_body_deletes_the_session_too(self, site, people, db, tables):
        """An API client sends its refresh token in the body; the answer is the same."""
        await make_active(db, tables, people.merchant, False)

        response = await site.browser().post(REFRESH, json={"refresh_token": refresh_token_of(people.merchant)})

        assert api_error(response) == (
            403,
            {"detail": "User account is deactivated", "error": "User account is deactivated", "status_code": 403},
        )
        assert deleted(response) == dict.fromkeys(SESSION_COOKIES, "0")

    async def test_no_refresh_token_deletes_nothing(self, site):
        """Nothing was offered to refuse: the 401 of the route's other checks, no cookie touched."""
        browser = site.browser(Origin=FRONTEND)

        response = await browser.post(REFRESH)

        assert (response.status_code, response.json()) == (401, {"detail": "No refresh token provided"})
        assert response.headers.get_list("set-cookie") == []

    async def test_in_development_they_are_deleted_as_they_were_set(self, development_site, people):
        """ENVIRONMENT=development: SameSite=Lax without Secure (http://localhost), when set and when deleted."""
        browser = development_site.browser(Origin=LOCAL_FRONTEND)

        login = await browser.post(LOGIN, json=credentials(people.merchant))
        logout = await browser.post(LOGOUT)
        dead = await development_site.browser(Origin=LOCAL_FRONTEND).post(
            REFRESH, headers={"Cookie": "ssp_access_token=old; ssp_refresh_token=not-a-token"}
        )

        assert (login.status_code, logout.status_code, dead.status_code) == (200, 200, 401), login.text
        assert {name: lasting(header) for name, header in set_cookies(login).items()} == {
            **dict.fromkeys(SESSION_COOKIES, DEVELOPMENT_COOKIE),
            BROWSER_COOKIE: {**DEVELOPMENT_COOKIE, "path": LOGIN},
        }
        for response in (logout, dead):
            assert deleted(response) == dict.fromkeys(SESSION_COOKIES, "0")
            assert {name: lasting(header) for name, header in set_cookies(response).items()} == dict.fromkeys(
                SESSION_COOKIES, DEVELOPMENT_COOKIE
            )
        assert set(browser.cookies.keys()) == {BROWSER_COOKIE}


# ---------------------------------------------------------------------------
# users.py: the admin routes read the session cookie, and refuse other sites' writes
# ---------------------------------------------------------------------------


async def is_active(db, tables, person) -> bool:
    db.expire_all()
    return (await db.execute(select(tables.User.is_active).where(tables.User.id == person.id))).scalar_one()


async def make_active(db, tables, person, active: bool) -> None:
    user = (await db.execute(select(tables.User).where(tables.User.id == person.id))).scalar_one()
    user.is_active = active
    await db.commit()


class TestTheAdminRoutesOfUsers:
    """
    The admin routes of users.py (list, read, deactivate, activate) use auth.require_role,
    which reads the session cookie since 2026-12-10 (core.deps.get_current_user). Two of
    them change an account. With the cookie, a request of a page of another site that may
    change something is refused (core.deps.refuse_cross_site_origin), and so are these.
    """

    def admins_browser(self, site, people, **headers):
        """The administrator's browser, signed in on the frontend: it holds the session cookie."""
        browser = site.browser(**headers)
        browser.cookies.set("ssp_access_token", signed_in_as(people.admin), domain="api.actualprice.test")
        return browser

    async def test_an_admin_reads_the_accounts_with_the_session_cookie(self, site, people):
        browser = site.browser(Origin=FRONTEND, **{"Sec-Fetch-Site": "cross-site"})
        assert (await browser.post(LOGIN, json=credentials(people.admin))).status_code == 200

        listed = await browser.get(USERS)
        one = await browser.get(f"{USERS}{people.merchant.id}")

        assert listed.status_code == 200, listed.text
        accounts = {item["email"]: item for item in listed.json()["items"]}
        assert set(accounts) == {people.merchant.email, people.attacker.email, people.admin.email}
        assert accounts[people.admin.email]["role"] == "ADMIN"
        assert all("hashed_password" not in item for item in accounts.values())
        assert (one.status_code, one.json()["email"]) == (200, people.merchant.email)

    async def test_a_merchant_is_refused_them(self, site, db, tables, people):
        browser = site.browser(Origin=FRONTEND)
        assert (await browser.post(LOGIN, json=credentials(people.merchant))).status_code == 200

        listed = await browser.get(USERS)
        deactivated = await browser.patch(f"{USERS}{people.attacker.id}/deactivate")

        forbidden = (403, {"detail": "Forbidden: insufficient permissions"})
        assert (listed.status_code, listed.json()) == forbidden
        assert (deactivated.status_code, deactivated.json()) == forbidden
        assert await is_active(db, tables, people.attacker) is True

    @pytest.mark.parametrize("origin", OTHER_ORIGINS)
    @pytest.mark.parametrize(("action", "before"), [("deactivate", True), ("activate", False)])
    async def test_another_site_cannot_change_an_account_with_the_admins_cookie(
        self, site, db, tables, people, action, before, origin
    ):
        await make_active(db, tables, people.merchant, before)
        browser = self.admins_browser(site, people, Origin=FRONTEND)

        response = await browser.patch(f"{USERS}{people.merchant.id}/{action}", headers={"Origin": origin})

        assert (response.status_code, response.json()) == (403, {"detail": "Origin not allowed"})
        assert await is_active(db, tables, people.merchant) is before

    @pytest.mark.parametrize(
        ("sign_in", "origin"),
        [("cookie", FRONTEND), ("cookie", LOCAL_FRONTEND), ("bearer", None)],
        ids=["frontend", "local-frontend", "bearer-token-without-origin"],
    )
    async def test_the_frontend_and_api_clients_change_accounts(self, site, db, tables, people, sign_in, origin):
        """
        The frontend's requests carry its origin. A bearer token cannot be attached to a
        request of another site's page without a preflight that CORS refuses: a request
        without an Origin (curl, scripts) and its bearer token are accepted.
        """
        browser = (
            self.admins_browser(site, people, Origin=origin)
            if sign_in == "cookie"
            else site.browser(**bearer(people.admin))
        )

        deactivated = await browser.patch(f"{USERS}{people.merchant.id}/deactivate")
        after_deactivating = await is_active(db, tables, people.merchant)
        activated = await browser.patch(f"{USERS}{people.merchant.id}/activate")

        assert (deactivated.status_code, deactivated.json()) == (
            200,
            {"message": f"User {people.merchant.email} deactivated"},
        )
        assert after_deactivating is False
        assert (activated.status_code, activated.json()) == (
            200,
            {"message": f"User {people.merchant.email} activated"},
        )
        assert await is_active(db, tables, people.merchant) is True


# ---------------------------------------------------------------------------
# What a page on another site can send to the JSON login (FastAPI 0.128)
# ---------------------------------------------------------------------------


class TestWhatACrossSiteRequestCanSendToTheJsonLogin:
    """
    Sent here without an Origin header, so that the Origin check plays no part: these
    tests show what the content type alone does.
    """

    @pytest.mark.parametrize("encoding", ["form", "multipart", "text/plain"])
    async def test_an_html_form_cannot_sign_in(self, site, people, encoding):
        """The three encodings an HTML form can send: none of them is read as JSON."""
        browser = site.browser()
        creds = credentials(people.attacker)
        sent = {
            "form": {"data": creds},
            "multipart": {"files": {name: (None, value) for name, value in creds.items()}},
            "text/plain": {"content": json.dumps(creds).encode(), "headers": {"Content-Type": "text/plain"}},
        }[encoding]

        response = await browser.post(LOGIN, **sent)

        assert response.status_code == 422
        assert response.headers.get_list("set-cookie") == []

    async def test_a_body_without_a_content_type_is_read_as_json(self, site, people):
        """
        fetch() from any page, with a Blob or ArrayBuffer body and mode 'no-cors', sends
        no Content-Type and needs no preflight, and FastAPI reads such a body as JSON: the
        content type does not keep other sites out of POST /login. The Origin check does
        (TestOtherSitesCannotSetTheSession::test_login[untyped-...]).
        """
        browser = site.browser()

        response = await browser.post(LOGIN, content=untyped(credentials(people.attacker)))

        assert response.status_code == 200, response.text
        assert set(set_cookies(response)) == SESSION_COOKIES | {BROWSER_COOKIE}


# ---------------------------------------------------------------------------
# The integration routes that act as the user of the session refuse other sites
# ---------------------------------------------------------------------------

ATTACKERS_SHOP = "attacker-store.myshopify.com"
WOOCOMMERCE_CONNECT = "/api/v1/integrations/woocommerce/connect"


class TestOtherSitesCannotActWithTheSession:
    """
    The security verifier's probes B and G: one visit to a page of another site made a
    signed-in merchant's browser
      * claim an integration of the page owner's shop into the merchant's account, with a
        plain HTML form (the claim takes no body). Shopify's genuine, signed webhooks for
        that shop (its owner uninstalls the app or cancels the plan) then downgraded the
        merchant;
      * restart OAuth for the merchant's own shop through /oauth/init (fetch() with a body
        that has no content type, read as JSON, no preflight), which empties the token the
        merchant's integration holds.
    The browser attaches the session cookie to those requests (SameSite=None).
    """

    async def merchants_browser(self, site, people):
        """The merchant, signed in on the frontend: the browser holds the session cookies."""
        browser = site.browser(Origin=FRONTEND, **{"Sec-Fetch-Site": "cross-site"})
        assert (await browser.post(LOGIN, json=credentials(people.merchant))).status_code == 200
        return browser

    async def store(self, db, tables, **fields):
        row = tables.Integration(platform=tables.EcommercePlatform.SHOPIFY, **fields)
        db.add(row)
        await db.commit()
        return row.id

    @pytest.mark.parametrize("origin", OTHER_ORIGINS)
    async def test_a_claim(self, site, db, tables, people, origin):
        """The page owner installed the app on their own shop while signed out: the redirect told them its id."""
        unowned = await self.store(
            db,
            tables,
            store_url=ATTACKERS_SHOP,
            status=tables.IntegrationStatus.DISCONNECTED,
            access_token_encrypted=encrypt("shpat_the_attackers_own_shop"),
        )
        browser = await self.merchants_browser(site, people)

        response = await browser.post(
            f"/api/v1/integrations/{unowned}/claim",
            content=b"",
            headers={
                "Origin": origin,
                "Content-Type": "application/x-www-form-urlencoded",
                "Sec-Fetch-Mode": "navigate",
            },
        )

        assert (response.status_code, response.json()) == (403, {"detail": "Origin not allowed"})
        [row] = await integrations(db, tables)
        assert (row.id, row.user_id, row.status) == (unowned, None, tables.IntegrationStatus.DISCONNECTED)
        assert site.network.sent == []  # no webhook registered for anyone

    @pytest.mark.parametrize("origin", OTHER_ORIGINS)
    async def test_restarting_oauth_for_the_merchants_own_shop(self, site, db, tables, people, origin):
        """The merchant's integration is in ERROR (it still holds its token): /oauth/init would reconnect it."""
        own = await self.store(
            db,
            tables,
            user_id=people.merchant.id,
            store_url=SHOP,
            status=tables.IntegrationStatus.ERROR,
            error_message="Shopify did not accept the authorization. Please connect your store again.",
            access_token_encrypted=encrypt(OLD_TOKEN),
        )
        browser = await self.merchants_browser(site, people)

        response = await browser.post(
            INIT,
            content=untyped({"platform": "shopify", "store_url": SHOP}),
            headers={"Origin": origin, "Sec-Fetch-Mode": "no-cors"},
        )

        assert (response.status_code, response.json()) == (403, {"detail": "Origin not allowed"})
        [row] = await integrations(db, tables)
        assert (row.id, row.status, row.oauth_state) == (own, tables.IntegrationStatus.ERROR, None)
        assert decrypt(row.access_token_encrypted) == OLD_TOKEN

    @pytest.mark.parametrize("origin", OTHER_ORIGINS)
    async def test_connecting_a_woocommerce_store(self, site, db, tables, people, origin):
        browser = await self.merchants_browser(site, people)
        keys = {
            "store_url": "https://shop.example",
            "consumer_key": "ck_0123456789",
            "consumer_secret": "cs_0123456789",
        }

        response = await browser.post(WOOCOMMERCE_CONNECT, content=untyped(keys), headers={"Origin": origin})

        assert response.status_code == 403
        assert await integrations(db, tables) == []
        assert (site.network.sent, site.network.lookups) == ([], [])

    @pytest.mark.parametrize(
        ("sign_in", "origin"),
        [
            ("cookie", FRONTEND),
            ("cookie", LOCAL_FRONTEND),
            ("cookie", None),
            ("bearer", ATTACKER_SITE),
        ],
        ids=["frontend", "local-frontend", "cookie-without-origin", "bearer-token-only"],
    )
    async def test_the_frontend_and_other_clients_still_reconnect(self, site, db, tables, people, sign_in, origin):
        """
        The frontend's requests carry its origin. A request without an Origin is no page's
        (curl, servers). A bearer token cannot be attached to a request of another site's
        page without a preflight that CORS refuses: only the session cookie is checked.
        """
        own = await self.store(
            db,
            tables,
            user_id=people.merchant.id,
            store_url=SHOP,
            status=tables.IntegrationStatus.ERROR,
            access_token_encrypted=encrypt(OLD_TOKEN),
        )
        browser = (
            await self.merchants_browser(site, people)
            if sign_in == "cookie"
            else site.browser(**bearer(people.merchant))
        )
        headers = {"Origin": origin} if origin else {}
        if origin is None:
            del browser.headers["Origin"]

        response = await browser.post(INIT, json={"platform": "shopify", "store_url": SHOP}, headers=headers)

        assert response.status_code == 200, response.text
        [row] = await integrations(db, tables)
        assert (row.id, row.oauth_state) == (own, response.json()["state"])
        assert decrypt(row.access_token_encrypted) == OLD_TOKEN  # kept until the new one arrives (BUG-807 review)

    async def test_the_frontends_claim_page_still_claims(self, site, db, tables, people):
        """lib/api: POST /{id}/claim with an empty JSON body, the frontend's origin and the session cookie."""
        unowned = await self.store(
            db,
            tables,
            store_url=SHOP,
            status=tables.IntegrationStatus.DISCONNECTED,
            access_token_encrypted=encrypt(MERCHANTS_TOKEN),
        )
        browser = await self.merchants_browser(site, people)

        response = await browser.post(f"/api/v1/integrations/{unowned}/claim", json={})

        assert response.json() == {"ok": True, "integration_id": str(unowned), "status": "active"}
        [row] = await integrations(db, tables)
        assert (row.user_id, row.status) == (people.merchant.id, tables.IntegrationStatus.ACTIVE)
        assert site.network.sent == [("POST", GRAPHQL_URL)] * 5  # the shop's webhooks


# ---------------------------------------------------------------------------
# The verifier's probes: plant the attacker's session, then let the merchant connect
# ---------------------------------------------------------------------------


async def plant_the_attackers_session(browser, attacker) -> None:
    """
    What a page on the attacker's site makes the visiting browser send. Every way that
    put the attacker's session into the browser before, each sent from that site.
    """
    from_attacker = {"Origin": ATTACKER_SITE, "Sec-Fetch-Site": "cross-site"}
    form = {"username": attacker.email, "password": PASSWORD}
    # (1) an auto-submitted form to the form login (the verifier's D1-D3)
    await browser.post(FORM_LOGIN, data=form, headers={**from_attacker, "Sec-Fetch-Mode": "navigate"})
    # (2) fetch(..., {mode: "no-cors", body: <Blob>}) to the JSON login
    await browser.post(LOGIN, content=untyped(credentials(attacker)), headers=from_attacker)
    # (3) the same to /refresh with the attacker's refresh token, for a browser without a refresh cookie
    await browser.post(REFRESH, content=untyped({"refresh_token": refresh_token_of(attacker)}), headers=from_attacker)


def signed_callback(signed, **params) -> dict[str, str]:
    """Shopify's signed redirect to the callback, signed now (BUG-361: an old timestamp is refused)."""
    query = {"code": CODE, "shop": SHOP, "timestamp": str(int(time.time())), **params}
    return signed({name: value for name, value in query.items() if value is not None})


class TestSessionPlantedFromAnotherSite:
    """
    In each case the attacker's page has done its work in the merchant's browser before
    the merchant connects the shop. The attacker must end with no integration holding the
    merchant's token, and their billing calls must send nothing with it.
    """

    async def attacker_starts(self, site, attacker) -> str:
        """POST /oauth/init with the merchant's shop: what anyone signed in can do."""
        response = await site.browser(**bearer(attacker)).post(INIT, json={"platform": "shopify", "store_url": SHOP})
        assert response.status_code == 200, response.text
        return response.json()["state"]

    async def assert_the_attacker_got_nothing(self, site, db, tables, attacker) -> None:
        rows = await integrations(db, tables)
        assert [row for row in holding(rows, MERCHANTS_TOKEN) if row.user_id == attacker.id] == []
        assert [row.access_token_encrypted for row in rows if row.user_id == attacker.id] in ([], [b"pending"])

        site.network.requests.clear()
        cancel = await site.browser(**bearer(attacker)).post(CANCEL, json={"prorate": True})

        assert cancel.status_code == 400, cancel.text  # no active Shopify integration of their own
        assert [r for r in site.network.requests if r.headers.get("X-Shopify-Access-Token") == MERCHANTS_TOKEN] == []

    @pytest.mark.parametrize("merchant_signed_in", [False, True], ids=["merchant-signed-out", "merchant-signed-in"])
    async def test_d1_the_attackers_state(self, site, signed, db, tables, people, merchant_signed_in):
        """The attacker's page also sends the browser to Shopify's authorize URL carrying the attacker's state."""
        state = await self.attacker_starts(site, people.attacker)
        browser = site.browser()
        merchants_session = signed_in_as(people.merchant) if merchant_signed_in else None
        if merchants_session:
            browser.cookies.set("ssp_access_token", merchants_session, domain="api.actualprice.test")
        await plant_the_attackers_session(browser, people.attacker)
        assert browser.cookies.get("ssp_refresh_token") is None
        assert browser.cookies.get("ssp_access_token") == merchants_session

        response = await browser.get(CALLBACK, params=signed_callback(signed, state=state))

        assert response.status_code == 302, response.text
        assert location(response).path == "/integrations/claim"  # kept for a claim
        await self.assert_the_attacker_got_nothing(site, db, tables, people.attacker)

    async def test_d2_an_ordinary_install(self, site, signed, db, tables, people):
        """No link from the attacker: the merchant installs or opens the app (install route, then callback)."""
        await self.attacker_starts(site, people.attacker)
        browser = site.browser()
        await plant_the_attackers_session(browser, people.attacker)

        # Signed now: since BUG-487 the install route refuses an old timestamp.
        install = await browser.get(
            INSTALL, params=signed({"shop": SHOP, "host": HOST, "timestamp": str(int(time.time()))})
        )
        state = dict(parse_qsl(urlsplit(install.headers["location"]).query))["state"]
        response = await browser.get(CALLBACK, params=signed_callback(signed, state=state, host=HOST))

        assert response.status_code == 302, response.text
        # the install route's state: back into the app inside the admin (R10-A; conftest.CLIENT_ID)
        assert response.headers["location"] == "https://admin.shopify.com/store/victim-store/apps/test-client-id"
        await self.assert_the_attacker_got_nothing(site, db, tables, people.attacker)

    async def test_d3_the_claim_flow(self, site, signed, db, tables, people):
        """No row of the attacker's at all: an App Store install, then the claim page in the same browser."""
        browser = site.browser()
        await plant_the_attackers_session(browser, people.attacker)

        response = await browser.get(CALLBACK, params=signed_callback(signed))
        # No state: back into the admin (R10-A; conftest.CLIENT_ID), not to the claim page with
        # the id. The id is the one integration the install created.
        assert response.headers["location"] == "https://admin.shopify.com/store/victim-store/apps/test-client-id"
        [installed] = await integrations(db, tables)
        unclaimed = installed.id
        claim = await browser.post(f"/api/v1/integrations/{unclaimed}/claim")

        assert claim.status_code == 401  # the browser is signed in to nobody
        [row] = await integrations(db, tables)
        assert (row.id, row.user_id) == (unclaimed, None)
        assert decrypt(row.access_token_encrypted) == MERCHANTS_TOKEN
        await self.assert_the_attacker_got_nothing(site, db, tables, people.attacker)

    async def test_a_merchant_who_already_uses_the_app(self, site, signed, db, tables, people):
        """
        The verifier's v3_csrf_existing: the merchant's own integration is ACTIVE and holds a token.
        Until 2026-12-23 the code was exchanged, which retired that token, and the new one waited
        for a claim (BUG-814). Now the merchant's connection stays as it is.
        """
        own = tables.Integration(
            user_id=people.merchant.id,
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url=SHOP,
            status=tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=encrypt(OLD_TOKEN),
        )
        db.add(own)
        await db.commit()
        own_id = own.id
        state = await self.attacker_starts(site, people.attacker)
        browser = site.browser()
        await plant_the_attackers_session(browser, people.attacker)

        response = await browser.get(CALLBACK, params=signed_callback(signed, state=state))

        assert response.status_code == 302, response.text
        assert location(response).path == "/integrations"
        assert location(response).query == {
            "error": "oauth_failed",
            "message": "This store is already connected to ActualPrice. If you are not signed in, sign in and start "
            "again. If you are, disconnect the store first in the ActualPrice account that uses it: opening "
            "ActualPrice in your Shopify admin brings you to that account.",
            "reason": "connected_elsewhere",
            "platform": "shopify",
        }
        assert site.network.requests == []  # the code was not exchanged
        rows = await integrations(db, tables)
        assert {row.user_id for row in rows} == {people.merchant.id, people.attacker.id}
        assert len(rows) == 2  # and no token waits for a claim
        [mine] = [row for row in rows if row.id == own_id]
        assert (mine.status, decrypt(mine.access_token_encrypted)) == (tables.IntegrationStatus.ACTIVE, OLD_TOKEN)
        [attackers] = [row for row in rows if row.id != own_id]
        assert attackers.oauth_state is None  # used up
        await self.assert_the_attacker_got_nothing(site, db, tables, people.attacker)

    async def test_the_merchant_signed_in_from_the_frontend_keeps_their_own_session(
        self, site, signed, db, tables, people
    ):
        """The attacker's page cannot replace a session either: the merchant's connection is linked to the merchant."""
        browser = site.browser(Origin=FRONTEND)
        assert (await browser.post(LOGIN, json=credentials(people.merchant))).status_code == 200
        state = (await browser.post(INIT, json={"platform": "shopify", "store_url": SHOP})).json()["state"]
        await plant_the_attackers_session(browser, people.attacker)

        # Shopify's redirect is a top-level navigation: no Origin header.
        del browser.headers["Origin"]
        response = await browser.get(CALLBACK, params=signed_callback(signed, state=state))

        assert location(response).path == "/integrations"
        [row] = await integrations(db, tables)
        assert (row.user_id, row.status) == (people.merchant.id, tables.IntegrationStatus.ACTIVE)
        assert decrypt(row.access_token_encrypted) == MERCHANTS_TOKEN
        await self.assert_the_attacker_got_nothing(site, db, tables, people.attacker)
