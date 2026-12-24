"""
A request that carries a bearer token is authenticated by that token alone (review F1).

core.deps.get_current_user used to read the session cookie first and the Authorization
header only when there was no cookie. Inside the Shopify admin the app runs in an iframe
and signs in with a bearer token (the ActualPrice token it gets for Shopify's ID token,
test_r3b_embedded_session_route.py). The browser may still hold a session cookie of the
standalone site, of whichever account was signed in there last, and where third-party
cookies are allowed it sends that cookie along: the cookie won, and the merchant in the
admin of one shop was shown the account of the cookie.

Now: a request with `Authorization: Bearer <token>` is that token's, and the cookie is not
looked at, whether the token is good or not. A request without one uses the cookie as
before, with the check on the Origin of requests that may change something.

The real get_current_user on a real AsyncSession (in-memory SQLite), behind two routes
made here: GET /whoami and POST /change.
"""

import base64
import hashlib
import hmac
import importlib
import json
import time
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from jose import jwt

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL
FRONTEND = "https://app.actualprice.test"  # conftest.FRONTEND_URL
ATTACKER_SITE = "https://evil.example"

CLIENT_ID = "test-client-id"  # conftest.CLIENT_ID
CLIENT_SECRET = "test-client-secret-for-hmac"  # conftest.CLIENT_SECRET

UNAUTHENTICATED = {"detail": "Could not validate credentials"}


@pytest_asyncio.fixture
async def site(real_application_modules, session_factory, settings, monkeypatch):
    monkeypatch.setattr(settings, "CORS_ORIGINS", FRONTEND)
    deps = importlib.import_module("core.deps")
    app = FastAPI()

    @app.get("/whoami")
    async def whoami(user=Depends(deps.get_current_user)):
        return {"email": user.email}

    @app.post("/change")
    async def change(user=Depends(deps.get_current_user)):
        return {"email": user.email}

    async def _get_session():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[deps.get_session] = _get_session
    async with _REAL_ASYNC_CLIENT(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=BACKEND
    ) as client:
        yield client


@pytest_asyncio.fixture
async def people(db, tables):
    """The merchant of the shop, the account the browser's cookie belongs to, and a deactivated one."""

    async def account(name, active=True):
        user = tables.User(email=f"{name}@example.com", hashed_password="not-used-here", is_active=active)
        db.add(user)
        await db.commit()
        return SimpleNamespace(id=user.id, email=user.email)

    return SimpleNamespace(
        merchant=await account("merchant"),
        other=await account("other.account"),
        inactive=await account("deactivated", active=False),
    )


def access_token(person_or_id, **options) -> str:
    """An ActualPrice access token for the account, as the sign-in routes make it."""
    user_id = getattr(person_or_id, "id", person_or_id)
    return importlib.import_module("core.security").create_access_token({"sub": str(user_id)}, **options)


def cookie(token: str) -> dict[str, str]:
    return {"Cookie": f"ssp_access_token={token}"}


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def shopify_id_token() -> str:
    """What the embedded frontend sent as its bearer until now: Shopify's ID token itself."""
    now = int(time.time())
    shop = "cool-store.myshopify.com"
    claims = {
        "iss": f"https://{shop}/admin",
        "dest": f"https://{shop}",
        "aud": CLIENT_ID,
        "sub": "7341029",
        "exp": now + 60,
        "nbf": now - 1,
        "iat": now - 1,
    }

    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    signing_input = f"{b64(json.dumps({'alg': 'HS256', 'typ': 'JWT'}).encode())}.{b64(json.dumps(claims).encode())}"
    signature = hmac.new(CLIENT_SECRET.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{b64(signature)}"


# ---------------------------------------------------------------------------
# A bearer token and a cookie on one request
# ---------------------------------------------------------------------------


class TestABearerTokenAndACookie:
    @pytest.mark.parametrize("method", ["GET", "POST"])
    async def test_the_bearers_account_answers(self, site, people, method):
        """The bug: the cookie's account answered, in the admin of the merchant's shop."""
        headers = {**bearer(access_token(people.merchant)), **cookie(access_token(people.other))}

        response = await site.request(method, "/whoami" if method == "GET" else "/change", headers=headers)

        assert (response.status_code, response.json()) == (200, {"email": people.merchant.email})

    @pytest.mark.parametrize("scheme", ["bearer", "BEARER", "Bearer"])
    async def test_the_scheme_in_any_case(self, site, people, scheme):
        headers = {
            "Authorization": f"{scheme} {access_token(people.merchant)}",
            **cookie(access_token(people.other)),
        }

        response = await site.get("/whoami", headers=headers)

        assert (response.status_code, response.json()) == (200, {"email": people.merchant.email})

    @pytest.mark.parametrize(
        "bad",
        [
            lambda people: "not-a-token",
            lambda people: access_token(people.merchant, expires_delta=timedelta(seconds=-60)),
            lambda people: access_token(people.merchant)[:-4] + "AAAA",
            lambda people: jwt.encode(
                {"sub": str(people.merchant.id), "exp": int(time.time()) + 600, "type": "access"},
                "another-secret",
                algorithm="HS256",
            ),
            lambda people: importlib.import_module("core.security").create_refresh_token(
                {"sub": str(people.merchant.id)}
            ),
            lambda people: access_token(uuid4()),
            lambda people: shopify_id_token(),
        ],
        ids=[
            "garbage",
            "expired",
            "tampered",
            "another-secret",
            "refresh-token",
            "no-such-account",
            "shopify-id-token",
        ],
    )
    @pytest.mark.parametrize("method", ["GET", "POST"])
    async def test_a_bad_bearer_is_not_rescued_by_a_good_cookie(self, site, people, method, bad):
        """
        Or the account that answers would depend on whether the bearer was still good. The
        last case is the frontend as it was: it sends Shopify's ID token itself (to be
        deployed together with the frontend that exchanges it, see BUGS.md).
        """
        headers = {**bearer(bad(people)), **cookie(access_token(people.other)), "Origin": FRONTEND}

        response = await site.request(method, "/whoami" if method == "GET" else "/change", headers=headers)

        assert (response.status_code, response.json()) == (401, UNAUTHENTICATED)
        assert response.headers["www-authenticate"] == "Bearer"

    @pytest.mark.parametrize("value", ["Bearer", "Bearer ", "bearer  "], ids=["scheme-only", "empty", "spaces"])
    async def test_an_empty_bearer_is_a_bad_bearer(self, site, people, sqlite, value):
        """The header says "by bearer token" and gives none: no falling back to the cookie."""
        sqlite.statements.clear()

        response = await site.get("/whoami", headers={"Authorization": value, **cookie(access_token(people.other))})

        assert (response.status_code, response.json()) == (401, UNAUTHENTICATED)
        assert sqlite.statements == []

    async def test_the_cookies_account_is_not_even_looked_up(self, site, people, sqlite):
        sqlite.statements.clear()

        response = await site.get("/whoami", headers={**bearer("not-a-token"), **cookie(access_token(people.other))})

        assert response.status_code == 401
        assert sqlite.statements == []

    async def test_a_deactivated_account_behind_the_bearer(self, site, people):
        headers = {**bearer(access_token(people.inactive)), **cookie(access_token(people.other))}

        response = await site.get("/whoami", headers=headers)

        assert (response.status_code, response.json()) == (403, {"detail": "Inactive user"})

    async def test_a_deactivated_account_behind_the_cookie_does_not_matter(self, site, people):
        headers = {**bearer(access_token(people.merchant)), **cookie(access_token(people.inactive))}

        response = await site.get("/whoami", headers=headers)

        assert (response.status_code, response.json()) == (200, {"email": people.merchant.email})

    @pytest.mark.parametrize("origin", [ATTACKER_SITE, "null", FRONTEND])
    async def test_the_origin_check_is_the_cookies_not_the_bearers(self, site, people, origin):
        """
        The cookie is not what authenticates, so its rule does not apply: a page of another
        site cannot attach an Authorization header (CORS refuses the preflight it needs).
        """
        headers = {
            **bearer(access_token(people.merchant)),
            **cookie(access_token(people.other)),
            "Origin": origin,
        }

        response = await site.post("/change", headers=headers)

        assert (response.status_code, response.json()) == (200, {"email": people.merchant.email})


# ---------------------------------------------------------------------------
# One of them alone: as before
# ---------------------------------------------------------------------------


class TestACookieAlone:
    async def test_authenticates(self, site, people):
        response = await site.get("/whoami", headers=cookie(access_token(people.merchant)))

        assert (response.status_code, response.json()) == (200, {"email": people.merchant.email})

    @pytest.mark.parametrize("origin", [FRONTEND, None], ids=["frontend", "no-origin"])
    async def test_changes_things_from_the_frontend(self, site, people, origin):
        headers = cookie(access_token(people.merchant))
        if origin is not None:
            headers["Origin"] = origin

        response = await site.post("/change", headers=headers)

        assert (response.status_code, response.json()) == (200, {"email": people.merchant.email})

    @pytest.mark.parametrize(
        "origin", [ATTACKER_SITE, "null", "", f"{FRONTEND}.evil.example", "http://app.actualprice.test"]
    )
    async def test_changes_nothing_from_a_page_of_another_site(self, site, people, origin):
        headers = {**cookie(access_token(people.merchant)), "Origin": origin}

        response = await site.post("/change", headers=headers)

        assert (response.status_code, response.json()) == (403, {"detail": "Origin not allowed"})

    async def test_reading_is_not_checked(self, site, people):
        headers = {**cookie(access_token(people.merchant)), "Origin": ATTACKER_SITE}

        response = await site.get("/whoami", headers=headers)

        assert (response.status_code, response.json()) == (200, {"email": people.merchant.email})

    @pytest.mark.parametrize(
        "authorization",
        ["Basic bWVyY2hhbnQ6cGFzc3dvcmQ=", "Token abc", "Digest username=x", ""],
        ids=["basic", "token", "digest", "empty-header"],
    )
    async def test_an_authorization_header_of_another_scheme_is_no_bearer(self, site, people, authorization):
        """The request carries no bearer token: the cookie, with its Origin rule."""
        headers = {"Authorization": authorization, **cookie(access_token(people.merchant))}

        read = await site.get("/whoami", headers=headers)
        cross_site = await site.post("/change", headers={**headers, "Origin": ATTACKER_SITE})

        assert (read.status_code, read.json()) == (200, {"email": people.merchant.email})
        assert (cross_site.status_code, cross_site.json()) == (403, {"detail": "Origin not allowed"})

    async def test_a_bad_cookie(self, site, people):
        response = await site.get("/whoami", headers=cookie("not-a-token"))

        assert (response.status_code, response.json()) == (401, UNAUTHENTICATED)


class TestABearerTokenAlone:
    @pytest.mark.parametrize("origin", [ATTACKER_SITE, "null", FRONTEND, None])
    async def test_authenticates_whatever_the_origin(self, site, people, origin):
        """As before: the Origin rule is for the cookie, which a browser attaches by itself."""
        headers = bearer(access_token(people.merchant))
        if origin is not None:
            headers["Origin"] = origin

        response = await site.post("/change", headers=headers)

        assert (response.status_code, response.json()) == (200, {"email": people.merchant.email})

    async def test_a_bad_one(self, site, people):
        response = await site.get("/whoami", headers=bearer("not-a-token"))

        assert (response.status_code, response.json()) == (401, UNAUTHENTICATED)


class TestNeither:
    @pytest.mark.parametrize("method", ["GET", "POST"])
    async def test_401(self, site, people, sqlite, method):
        sqlite.statements.clear()

        response = await site.request(method, "/whoami" if method == "GET" else "/change")

        assert (response.status_code, response.json()) == (401, UNAUTHENTICATED)
        assert sqlite.statements == []

    async def test_the_refresh_cookie_is_no_access_credential(self, site, people):
        refresh = importlib.import_module("core.security").create_refresh_token({"sub": str(people.merchant.id)})

        response = await site.get("/whoami", headers={"Cookie": f"ssp_refresh_token={refresh}"})

        assert (response.status_code, response.json()) == (401, UNAUTHENTICATED)
