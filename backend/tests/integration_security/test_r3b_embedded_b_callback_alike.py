"""
Which account a Shopify shop belongs to: the embedded sign-in and the OAuth callback decide
alike (BUG-902; the callback's half is BUG-807).

Both meet the question without a session of ours, when the app is opened in the Shopify
admin. POST /auth/shopify/session signs the shop's account in, and GET
/integrations/oauth/callback gives the shop's new token to that account's integration or
keeps it for a claim. If they disagreed, an account would be signed in whose integration
gets no new tokens, or a merchant would be asked to claim a shop they are signed in for.

1. Every arrangement of two accounts' integrations (status of each, order of their pairs),
   and some with three accounts or an integration nobody owns: the sign-in is asked, then the
   callback runs, and the account signed in is the one whose integration got the new token.
2. The case this was fixed for, through the routes: an employee's connection from before the
   merchant's own. Until 2026-12-23 it kept the merchant out of the embedded app (409
   SHOP_LINK_AMBIGUOUS), whatever its pair.
3. What settles an ambiguous shop: two connections whose tokens do not expire.

Real routes and services, a real AsyncSession on in-memory SQLite, the network replaced (see
conftest.py). Shopify is modelled as far as needed: each code exchange issues the next
expiring pair. Application modules are imported inside fixtures and tests (conftest.py says
why).
"""

import base64
import hashlib
import hmac
import importlib
import itertools
import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qsl
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from jose import jwt
from slowapi.errors import RateLimitExceeded
from sqlalchemy import delete
from sqlmodel import select

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL
CLIENT_ID = "test-client-id"  # conftest.CLIENT_ID
CLIENT_SECRET = "test-client-secret-for-hmac"  # conftest.CLIENT_SECRET

SESSION = "/api/v1/auth/shopify/session"
INTEGRATIONS = "/api/v1/integrations"
SHOP = "cool-store.myshopify.com"

STATUSES = ["ACTIVE", "ERROR", "PAUSED", "DISCONNECTED"]


def id_token() -> str:
    """Shopify's ID token for the shop, issued now and good for a minute."""

    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

    issued = int(time.time())
    claims = {
        "iss": f"https://{SHOP}/admin",
        "dest": f"https://{SHOP}",
        "aud": CLIENT_ID,
        "sub": "73410295550001",
        "exp": issued + 60,
        "nbf": issued - 1,
        "iat": issued - 1,
        "jti": "4f1c2b9e-8d7a-4e6f-9a3b-2c1d0e9f8a7b",
        "sid": "b2c4d6e8f0a1b3c5d7e9f1a3b5c7d9e1f3a5b7c9d1e3f5a7b9c1d3e5f7a9b1c3",
    }
    signing_input = f"{b64(json.dumps({'alg': 'HS256', 'typ': 'JWT'}).encode())}.{b64(json.dumps(claims).encode())}"
    signature = hmac.new(CLIENT_SECRET.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{b64(signature)}"


def signed_in(user) -> dict[str, str]:
    """The request headers of a browser signed in as `user`: the httpOnly cookie login sets."""
    token = importlib.import_module("core.security").create_access_token({"sub": str(user.id)})
    return {"Cookie": f"ssp_access_token={token}"}


class Shopify:
    """The shop's token endpoint: code exchange n issues pair n. A refresh token it issued before is refused."""

    def __init__(self):
        self.issued = 0

    def newest_token(self) -> str:
        return f"shpat_pair_{self.issued}"

    def answer(self, request: httpx.Request) -> httpx.Response:
        fields = dict(parse_qsl(request.content.decode()))
        if fields.get("grant_type") == "refresh_token" and fields.get("refresh_token") != f"shprt_pair_{self.issued}":
            return httpx.Response(400, json={"error": "invalid_grant"})
        self.issued += 1
        body = {
            "access_token": self.newest_token(),
            "scope": "read_products",
            "expires_in": 3600,
            "refresh_token": f"shprt_pair_{self.issued}",
            "refresh_token_expires_in": 7776000,
        }
        return httpx.Response(200, json=body)


def webhook_created(_request) -> httpx.Response:
    created = {"webhookSubscription": {"id": "gid://shopify/W/1"}, "userErrors": []}
    return httpx.Response(200, json={"data": {"webhookSubscriptionCreate": created}})


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def auth_routes(real_application_modules):
    """
    api/v1/routes/auth.py, whose router carries the exchange. Imported before any test's
    `network` replaces httpx.AsyncClient, which a module of the application subclasses.
    """
    return importlib.import_module("api.v1.routes.auth")


@pytest_asyncio.fixture
async def people(db, tables):
    async def account(name):
        user = tables.User(email=f"{name}@example.test", hashed_password="not-used-here", is_active=True)
        db.add(user)
        await db.commit()
        return SimpleNamespace(id=user.id)

    return SimpleNamespace(
        merchant=await account("merchant"), employee=await account("employee"), third=await account("third")
    )


@pytest.fixture
def store(db, tables):
    """store(owner, status, minutes) keeps an integration of the shop; `minutes`: when its pair expires."""
    encrypt = importlib.import_module("core.encryption").encrypt_token
    now = datetime.now(UTC)  # one moment for a test, so that equal minutes are equal pairs

    async def add(owner, status="ACTIVE", minutes=None, *, token=None, store_url=SHOP) -> UUID:
        row = tables.Integration(
            user_id=None if owner is None else owner.id,
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url=store_url,
            status=tables.IntegrationStatus[status],
            access_token_encrypted=encrypt("shpat_stored") if token is None else token,
            refresh_token_encrypted=None if minutes is None else encrypt("shprt_stored"),
            token_expires_at=None if minutes is None else now + timedelta(minutes=minutes),
        )
        db.add(row)
        await db.commit()
        return row.id

    return add


@pytest_asyncio.fixture
async def app(auth_routes, routes, network, signed, session_factory, tables, settings):
    """The exchange, the OAuth routes and the integration routes in one application, as main.py mounts them."""
    rate_limit = importlib.import_module("core.rate_limit")
    handlers = importlib.import_module("core.exception_handlers")
    decrypt = importlib.import_module("core.encryption").decrypt_token
    holds_token = importlib.import_module("services.integration.shopify_auth").holds_token
    shopify = Shopify()
    network.answer("POST", f"https://{SHOP}/admin/oauth/access_token", shopify.answer)
    network.answer("POST", f"https://{SHOP}/admin/api/2025-10/graphql.json", webhook_created)

    application = FastAPI()
    application.state.limiter = rate_limit.limiter
    application.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    application.add_exception_handler(HTTPException, handlers.http_exception_handler)
    application.include_router(auth_routes.router, prefix="/api/v1")

    async def _get_session():
        async with session_factory() as session:
            yield session

    application.dependency_overrides[auth_routes.get_session] = _get_session
    for module in (routes.oauth, routes.crud):
        application.include_router(module.router, prefix=INTEGRATIONS)
        application.dependency_overrides[module.get_session] = _get_session

    transport = httpx.ASGITransport(app=application, raise_app_exceptions=False)
    client = _REAL_ASYNC_CLIENT(transport=transport, base_url=BACKEND)

    async def integrations() -> list:
        async with session_factory() as session:
            return list((await session.execute(select(tables.Integration))).scalars().all())

    async def pairs() -> dict[UUID, tuple]:
        """What each integration holds: access token, refresh token and expiry, as stored."""
        return {
            row.id: (bytes(row.access_token_encrypted), row.refresh_token_encrypted, row.token_expires_at)
            for row in await integrations()
        }

    async def forget_the_shop() -> None:
        async with session_factory() as session:
            await session.execute(delete(tables.Integration))
            await session.commit()

    async def sign_in() -> httpx.Response:
        """The embedded app's request for a session: Shopify's ID token and nothing else."""
        rate_limit.limiter.reset()
        return await client.post(SESSION, headers={"Authorization": f"Bearer {id_token()}"})

    async def account_signed_in() -> UUID | None:
        """The account of the session the embedded app gets, None without a session."""
        response = await sign_in()
        if response.status_code == 409:
            return None
        assert response.status_code == 200, response.text
        token = response.json()["access_token"]
        return UUID(jwt.decode(token, settings.JWT_SECRET_KEY, algorithms=[settings.ALGORITHM])["sub"])

    async def complete(headers=None, **params) -> httpx.Response:
        """Shopify's signed redirect to the callback; nobody signed in unless `headers` say so."""
        query = {"code": "c0de4the5hop", "shop": SHOP, "timestamp": str(int(time.time())), **params}
        response = await client.get(f"{INTEGRATIONS}/oauth/callback", params=signed(query), headers=headers or {})
        assert response.status_code == 302, response.text
        return response

    async def account_given_the_token() -> UUID | None:
        """
        The app opened from Shopify: a callback with no state and no session. The owner of the
        integration that holds the new token afterwards; None when that is nobody's (kept for a claim).
        """
        await complete()
        [holder] = [
            row
            for row in await integrations()
            if holds_token(row) and decrypt(row.access_token_encrypted) == shopify.newest_token()
        ]
        return holder.user_id

    async def connect(user, typed) -> UUID:
        """The store connected in the app: POST /oauth/init, then Shopify's callback in the same browser."""
        started = await client.post(
            f"{INTEGRATIONS}/oauth/init",
            json={"platform": "shopify", "store_url": typed},
            headers=signed_in(user),
        )
        assert started.status_code == 200, started.text
        finished = await complete(state=started.json()["state"], headers=signed_in(user))
        query = dict(parse_qsl(httpx.URL(finished.headers["location"]).query.decode()))
        assert query["connected"] == "true", finished.headers["location"]
        return UUID(query["integration_id"])

    async def disconnect(integration_id, user) -> None:
        response = await client.delete(f"{INTEGRATIONS}/{integration_id}", headers=signed_in(user))
        assert response.status_code == 204, response.text

    async def edit(integration_id, user, changes) -> httpx.Response:
        return await client.patch(f"{INTEGRATIONS}/{integration_id}", json=changes, headers=signed_in(user))

    async def migrate(integration_id) -> str:
        """What the hourly token migration does with one integration: its outcome."""
        token_manager = importlib.import_module("services.integration.token_manager")
        async with session_factory() as session:
            return (await token_manager.migrate_integration_token(session, integration_id)).outcome

    async def claim(integration_id, user) -> UUID:
        response = await client.post(f"{INTEGRATIONS}/{integration_id}/claim", headers=signed_in(user))
        assert response.status_code == 200, response.text
        return UUID(response.json()["integration_id"])

    yield SimpleNamespace(
        pairs=pairs,
        forget_the_shop=forget_the_shop,
        sign_in=sign_in,
        account_signed_in=account_signed_in,
        account_given_the_token=account_given_the_token,
        connect=connect,
        disconnect=disconnect,
        edit=edit,
        migrate=migrate,
        claim=claim,
    )
    await client.aclose()
    rate_limit.limiter.reset()


# ---------------------------------------------------------------------------
# 1. The account signed in is the one that gets the shop's new token
# ---------------------------------------------------------------------------

# When the pairs of two accounts expire, in minutes from now (None: a token that does not
# expire), and whether the first account connected the shop last.
TWO_PAIRS = {
    "the-first-is-newer": (40, 10, True),
    "both-have-expired": (-10, -40, True),
    "only-the-first-expires": (40, None, True),
    "equally-new": (40, 40, False),
    "neither-expires": (None, None, False),
}


class TestTheSignInAndTheCallbackDecideAlike:
    @pytest.mark.parametrize(("first", "second", "first_is_later"), TWO_PAIRS.values(), ids=TWO_PAIRS)
    async def test_two_accounts_in_every_status(self, app, people, store, first, second, first_is_later):
        """
        The account that connected last, while it keeps its link, whatever became of the other
        one. Nobody when that cannot be told, and nobody when it disconnected.
        """
        names = {people.merchant.id: "merchant", people.employee.id: "employee", None: None}
        found = {}
        expected = {}
        for of_first, of_second in itertools.product(STATUSES, repeat=2):
            await app.forget_the_shop()
            await store(people.merchant, of_first, first)
            await store(people.employee, of_second, second, store_url="cool-store")

            account = await app.account_signed_in()
            receiver = await app.account_given_the_token()

            found[of_first, of_second] = (names[account], names[receiver])
            theirs = "merchant" if first_is_later and of_first != "DISCONNECTED" else None
            expected[of_first, of_second] = (theirs, theirs)

        assert found == expected

    async def test_an_integration_nobody_owns_does_not_count(self, app, people, store):
        """An install that waits for a claim, with the newest pair of all."""
        await store(people.merchant, "ACTIVE", 20)
        await store(people.employee, "ACTIVE", 10)
        await store(None, "DISCONNECTED", 40)

        assert await app.account_signed_in() == people.merchant.id
        assert await app.account_given_the_token() == people.merchant.id

    @pytest.mark.parametrize("placeholder", [b"pending", b"revoked"])
    async def test_an_integration_without_a_token_does_not_count(self, app, people, store, placeholder):
        """Typed and never connected, or uninstalled: whatever its status and its expiry say."""
        await store(people.employee, "ACTIVE", 40, token=placeholder)
        await store(people.merchant, "ACTIVE", None)

        assert await app.account_signed_in() == people.merchant.id
        assert await app.account_given_the_token() == people.merchant.id

    async def test_the_newest_of_three_accounts(self, app, people, store):
        await store(people.employee, "ACTIVE", 20)
        await store(people.merchant, "PAUSED", 40)
        await store(people.third, "DISCONNECTED", 30)

        assert await app.account_signed_in() == people.merchant.id
        assert await app.account_given_the_token() == people.merchant.id

    async def test_two_accounts_older_than_one_that_disconnected(self, app, people, store):
        await store(people.employee, "ACTIVE", 10)
        await store(people.merchant, "ACTIVE", 20)
        await store(people.third, "DISCONNECTED", 30)

        assert await app.account_signed_in() is None
        assert await app.account_given_the_token() is None

    @pytest.mark.parametrize("second", [40, 5], ids=["the-same-pair-twice", "an-older-one-too"])
    async def test_an_account_that_has_the_shop_twice(self, app, people, store, second):
        """Its own integrations do not compete: the token manager shares one pair among them."""
        await store(people.merchant, "ACTIVE", 40)
        await store(people.employee, "ACTIVE", 10)
        await store(people.merchant, "ACTIVE", second, store_url="cool-store")

        assert await app.account_signed_in() == people.merchant.id
        assert await app.account_given_the_token() == people.merchant.id


# ---------------------------------------------------------------------------
# 2. An employee's connection from before the merchant's
# ---------------------------------------------------------------------------


class TestAnEmployeesConnectionFromBeforeTheMerchants:
    @pytest_asyncio.fixture
    async def shop(self, app, people):
        """Connected in the app by an employee to an account of their own, then by the merchant."""
        employees = await app.connect(people.employee, "cool-store")
        merchants = await app.connect(people.merchant, f"https://{SHOP}/")
        return SimpleNamespace(employees=employees, merchants=merchants)

    async def test_does_not_keep_the_merchant_out(self, app, people, shop):
        response = await app.sign_in()

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["integration_id"], body["needs_reconnect"]) == (str(shop.merchants), False)
        assert await app.account_signed_in() == people.merchant.id

    async def test_no_edit_of_it_changes_that(self, app, people, shop):
        """
        The order rests on token_expires_at. An owner can edit their integration (PATCH
        /integrations/{id}), its status included, and no field of it reaches a pair.
        """
        before = await app.pairs()
        edits = [
            {"status": "paused"},
            {"status": "active"},
            {"store_name": "Mine", "settings": {"sync_frequency": "hourly"}},
            {
                "status": "active",
                "token_expires_at": "2099-01-01T00:00:00Z",
                "access_token_encrypted": "shpat_chosen",
                "refresh_token_encrypted": "shprt_chosen",
                "user_id": str(people.merchant.id),
            },
        ]

        for changes in edits:
            response = await app.edit(shop.employees, people.employee, changes)

            assert response.status_code in (200, 422), response.text  # an unknown field is ignored, or refused
            assert await app.pairs() == before
            assert await app.account_signed_in() == people.merchant.id

    async def test_the_account_that_connects_the_shop_last_has_it(self, app, people, shop):
        """
        Whoever approves the app at Shopify last, as for the callback. That takes access to
        the shop's admin at that moment, which a former employee no longer has.
        """
        await app.disconnect(shop.employees, people.employee)
        await app.connect(people.employee, "cool-store")
        assert await app.account_signed_in() == people.employee.id

        await app.disconnect(shop.merchants, people.merchant)
        await app.connect(people.merchant, SHOP)
        assert await app.account_signed_in() == people.merchant.id

    async def test_a_merchant_who_disconnected_comes_back_through_the_app(self, app, people, shop):
        """
        The merchant's integration is no link any more and the employee's is stale: the shop
        is not linked. The app then connects by itself, and offers the claim of what that gives.
        """
        await app.disconnect(shop.merchants, people.merchant)

        refused = await app.sign_in()
        assert refused.status_code == 409, refused.text
        answer = refused.json()["detail"]
        assert (answer["error_code"], answer["claim_integration_id"]) == ("SHOP_NOT_LINKED", None)

        assert await app.account_given_the_token() is None
        offered = await app.sign_in()
        assert offered.status_code == 409, offered.text
        waiting = offered.json()["detail"]["claim_integration_id"]
        assert waiting is not None

        assert await app.claim(waiting, people.merchant) == shop.merchants
        assert await app.account_signed_in() == people.merchant.id


# ---------------------------------------------------------------------------
# 3. Two connections whose tokens do not expire
# ---------------------------------------------------------------------------


class TestTwoConnectionsWhoseTokensDoNotExpire:
    """
    Both were made before the app got expiring tokens (BUG-496). Nothing tells which is the later
    one: no account is signed in, and the token migration leaves both as they are.
    """

    @pytest_asyncio.fixture
    async def shop(self, app, people, store):
        merchants = await store(people.merchant)
        employees = await store(people.employee, store_url="cool-store")
        assert await app.account_signed_in() is None
        assert await app.migrate(merchants) == "contested"
        return SimpleNamespace(merchants=merchants, employees=employees)

    async def test_connecting_the_shop_again_settles_it_at_once(self, app, people, shop):
        """In the account that is to have the shop: its new pair is newer than any token without an expiry."""
        await app.disconnect(shop.merchants, people.merchant)
        assert await app.connect(people.merchant, SHOP) == shop.merchants

        assert await app.account_signed_in() == people.merchant.id

    async def test_disconnecting_the_other_one_settles_it_with_the_next_token_migration(self, app, people, shop):
        """
        Not before: the disconnected one keeps its token, which may still be the later of the two
        (the callback gives the shop's token to neither account either).
        """
        await app.disconnect(shop.employees, people.employee)
        assert await app.account_signed_in() is None

        assert await app.migrate(shop.merchants) == "migrated"
        assert await app.account_signed_in() == people.merchant.id
