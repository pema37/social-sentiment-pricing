"""
R10-B: a Shopify connection typed in the app is the one every Shopify-started route
continues, and a shop keeps at most one token waiting for a claim.

What these tests pin, through the routes (BUG-807, fixed by the token session; nothing here
changes its code):

1. A connection the merchant started in the app (POST /oauth/init, store address typed
   "victim-store", "https://victim-store.myshopify.com/", any case) and completed is the one
   continued when the app is opened from Shopify: by the install route (GET /shopify/install
   at top level), by the embedded start (POST /shopify/install/session with the shop's ID
   token) and by the callback without a state. No integration nobody owns is created next to
   it, and its pair is renewed without the merchant's session. When the token has to wait for
   a claim, the claim fills that same connection.

2. Every completed code exchange deletes the shop's other integrations nobody owns that hold
   a token (shop_integrations.delete_superseded_unowned_integrations), under the shop's lock and in
   the same transaction. So the app opened twice before a claim leaves one token waiting,
   the newest; the claim link of the first opening answers 404, the second puts the newest
   pair into the claimer's integration, and Shopify (modelled below: it takes only the
   refresh token it issued last) accepts that pair afterwards. Integrations a user owns,
   another shop's, another platform's, and those without a token are never deleted.

3. Which integration receives the shop's token in the situations R10-B was asked about: a
   typed connection next to an unowned one stored as the shop host, two accounts, a stub
   without a token.

4. A token claimed into the merchant's own connection: the claim repairs one in ERROR, and
   leaves one the merchant paused PAUSED, as the callback does (BUG-821).

Real routes, real services, a real AsyncSession on SQLite, the network replaced (see
conftest.py). Application modules are imported inside fixtures and tests (conftest.py says
why). Rows another route or an older version would have left are stored directly; what is
under test runs through the routes.
"""

import base64
import hashlib
import hmac
import importlib
import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from sqlmodel import select

CALLBACK = "/api/v1/integrations/oauth/callback"
INSTALL = "/api/v1/integrations/shopify/install"
START = "/api/v1/integrations/shopify/install/session"
INIT = "/api/v1/integrations/oauth/init"

CLIENT_ID = "test-client-id"  # conftest.CLIENT_ID
CLIENT_SECRET = "test-client-secret-for-hmac"  # conftest.CLIENT_SECRET

SHOP = "victim-store.myshopify.com"
OTHER_SHOP = "victim-store-2.myshopify.com"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
CODE = "c0de4the5hop1ssued8y5hopify"
HOST = "YWRtaW4uc2hvcGlmeS5jb20vc3RvcmUvdmljdGltLXN0b3Jl"
APP_IN_THE_ADMIN = f"https://admin.shopify.com/store/victim-store/apps/{CLIENT_ID}"

# How a merchant may type the shop into POST /oauth/init (the schema lower-cases it and cuts
# trailing slashes).
TYPED = ["victim-store", f"https://{SHOP}/", "Victim-Store", f"http://{SHOP}"]

WAYS_IN = ["install-route", "embedded-start", "callback-without-state"]

NOT_FOUND = {"detail": "Integration not found or already claimed"}


# ---------------------------------------------------------------------------
# Shopify, as far as these tests need it
# ---------------------------------------------------------------------------


class Shopify:
    """
    The shop's token endpoint. Each code exchange issues pair n (shpat_pair_n, shprt_pair_n),
    an expiring token, and retires the refresh tokens issued before it (Shopify's offline
    access token docs, "How refresh token rotation works": the authorization code grant
    retires every other refresh token for the app on the store right away). A refresh is
    accepted only with the refresh token issued last; it then issues the next pair. Any other
    refresh token is refused as Shopify refuses a retired one (400 invalid_grant).
    Simplified: after a refresh Shopify keeps the presented refresh token usable until the
    new one is used, which these tests never rely on (they refresh once, after exchanges).
    """

    def __init__(self):
        self.issued = 0
        self.refreshed_with: list[str] = []

    def _pair(self) -> httpx.Response:
        self.issued += 1
        n = self.issued
        body = {
            "access_token": f"shpat_pair_{n}",
            "scope": "read_products",
            "expires_in": 3600,
            "refresh_token": f"shprt_pair_{n}",
            "refresh_token_expires_in": 7776000,
        }
        return httpx.Response(200, json=body)

    def live_refresh_token(self) -> str:
        return f"shprt_pair_{self.issued}"

    def answer(self, request: httpx.Request) -> httpx.Response:
        fields = dict(parse_qsl(request.content.decode()))
        if fields.get("grant_type") == "refresh_token":
            self.refreshed_with.append(fields.get("refresh_token", ""))
            if fields.get("refresh_token") != self.live_refresh_token():
                return httpx.Response(400, json={"error": "invalid_grant"})
        return self._pair()


def webhook_created(_request) -> httpx.Response:
    body = {
        "data": {"webhookSubscriptionCreate": {"webhookSubscription": {"id": "gid://shopify/W/1"}, "userErrors": []}}
    }
    return httpx.Response(200, json=body)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def now() -> str:
    return str(int(time.time()))


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def id_token(shop: str = SHOP) -> str:
    """A Shopify ID token for `shop`, issued now and good for a minute (as test_shopify_embedded_entry.py makes them)."""
    issued = int(time.time())
    claims = {
        "iss": f"https://{shop}/admin",
        "dest": f"https://{shop}",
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


def decrypt(ciphertext: bytes) -> str:
    return importlib.import_module("core.encryption").decrypt_token(ciphertext)


def encrypt(plaintext: str) -> bytes:
    return importlib.import_module("core.encryption").encrypt_token(plaintext)


def shop_of(store_url: str) -> str:
    return importlib.import_module("services.integration.shopify_auth").normalize_shop_domain(store_url)


async def integrations(db, tables) -> list:
    """
    The rows as they are now. ORM objects: read what is needed at once. After the next
    expire_all (this helper, claim_offered) an attribute read would be a lazy load, which an
    AsyncSession refuses (MissingGreenlet); helpers below return plain values.
    """
    db.expire_all()
    return list((await db.execute(select(tables.Integration))).scalars().all())


async def integration(db, tables, integration_id):
    [row] = [row for row in await integrations(db, tables) if row.id == integration_id]
    return row


async def ids(db, tables) -> set[UUID]:
    return {row.id for row in await integrations(db, tables)}


async def waiting_for_a_claim(db, tables) -> list[SimpleNamespace]:
    """The shop's integrations nobody owns that hold a token (shopify_auth.holds_token), as plain values."""
    holds_token = importlib.import_module("services.integration.shopify_auth").holds_token
    return [
        SimpleNamespace(
            id=row.id,
            store_url=row.store_url,
            token=decrypt(row.access_token_encrypted),
            refresh_token=decrypt(row.refresh_token_encrypted) if row.refresh_token_encrypted else None,
        )
        for row in await integrations(db, tables)
        if row.user_id is None
        and row.platform == tables.EcommercePlatform.SHOPIFY
        and shop_of(row.store_url) == SHOP
        and holds_token(row)
    ]


async def claim_offered(db) -> UUID | None:
    """The integration whose claim the app in the admin is offered (the exchange's claim_integration_id)."""
    db.expire_all()
    service = importlib.import_module("services.integration.shopify_session_service").ShopifySessionService(db)
    return (await service.link_for_shop(SHOP)).claim_integration_id


async def add_integration(db, tables, **fields) -> UUID:
    defaults = {
        "platform": tables.EcommercePlatform.SHOPIFY,
        "store_url": SHOP,
        "status": tables.IntegrationStatus.DISCONNECTED,
        "access_token_encrypted": b"pending",
    }
    row = tables.Integration(**{**defaults, **fields})
    db.add(row)
    await db.commit()
    return row.id


async def add_connection(db, tables, user, store_url, *, token, expires_in=timedelta(minutes=40), **fields) -> UUID:
    """
    A connection that completed OAuth once: an expiring pair named `token` (a non-expiring
    token without a refresh token when `expires_in` is None), ACTIVE unless `fields` say otherwise.
    """
    values = {
        "user_id": None if user is None else user.id,
        "store_url": store_url,
        "status": tables.IntegrationStatus.ACTIVE,
        "access_token_encrypted": encrypt(f"shpat_{token}"),
        "refresh_token_encrypted": None if expires_in is None else encrypt(f"shprt_{token}"),
        "token_expires_at": None if expires_in is None else datetime.now(UTC) + expires_in,
        "scopes": ["read_products"],
        **fields,
    }
    return await add_integration(db, tables, **values)


async def snapshot(db, tables, integration_id) -> SimpleNamespace:
    """What an integration holds now, its pair decrypted."""
    row = await integration(db, tables, integration_id)

    def plain(ciphertext):
        return decrypt(ciphertext) if ciphertext not in (None, b"", b"pending", b"revoked") else ciphertext

    return SimpleNamespace(
        user_id=row.user_id,
        platform=row.platform,
        store_url=row.store_url,
        status=row.status,
        token=plain(row.access_token_encrypted),
        refresh_token=plain(row.refresh_token_encrypted),
        oauth_state=row.oauth_state,
    )


@pytest.fixture(scope="module", autouse=True)
def exchange_routes(real_application_modules):
    """
    The module of require_shopify_identity, which the embedded start route imports when it
    runs. Imported before any test's `network` replaces httpx.AsyncClient: importing it runs
    api/v1/__init__.py, which imports every router of the application, and one of them
    subclasses httpx.AsyncClient at import (as test_shopify_embedded_entry.py does).
    """
    return importlib.import_module("api.v1.routes.auth_shopify")


@pytest_asyncio.fixture
async def people(db, tables):
    """The merchant who owns the shop, and another signed-in account (plain values, not rows)."""

    async def account(name):
        user = tables.User(email=f"{name}@example.test", hashed_password="not-used-here", is_active=True)
        db.add(user)
        await db.commit()
        return SimpleNamespace(id=user.id)

    return SimpleNamespace(merchant=await account("merchant"), other=await account("other"))


@pytest.fixture
def shopify(network):
    model = Shopify()
    network.answer("POST", TOKEN_URL, model.answer)
    network.answer("POST", GRAPHQL_URL, webhook_created)
    return model


@pytest.fixture
def app(make_app, routes, network, shopify, session_factory, signed):
    """The install and OAuth routes in one application, as main.py mounts them."""
    client = make_app(routes.shopify_install, routes.oauth, session=session_factory)

    async def init(user, store_url):
        """POST /oauth/init as `user`."""
        return await client.post(INIT, json={"platform": "shopify", "store_url": store_url}, headers=signed_in(user))

    async def complete(headers=None, **params):
        """Shopify's signed redirect to the callback; nobody signed in unless `headers` say so."""
        query = {"code": CODE, "shop": SHOP, "timestamp": now(), **params}
        return await client.get(CALLBACK, params=signed(query), headers=headers or {})

    async def connect(user, typed):
        """The merchant connects the store in the app: POST /oauth/init, then Shopify's callback in their browser."""
        started = await init(user, typed)
        assert started.status_code == 200, started.text
        response = await complete(state=started.json()["state"], headers=signed_in(user))
        assert response.status_code == 302, response.text
        assert urlsplit(response.headers["location"]).path == "/integrations"
        assert dict(parse_qsl(urlsplit(response.headers["location"]).query))["connected"] == "true"

    async def start(way_in) -> str | None:
        """How Shopify starts the flow; returns the state handed to Shopify (None: no state)."""
        if way_in == "install-route":
            response = await client.get(INSTALL, params=signed({"shop": SHOP, "host": HOST, "timestamp": now()}))
            assert response.status_code == 307, response.text
            return dict(parse_qsl(urlsplit(response.headers["location"]).query))["state"]
        if way_in == "embedded-start":
            # retry=1: the loop guard refuses a start right after another attempt ended.
            response = await client.post(
                START, params={"retry": "1"}, headers={"Authorization": f"Bearer {id_token()}"}
            )
            assert response.status_code == 200, response.text
            return dict(parse_qsl(urlsplit(response.json()["authorization_url"]).query))["state"]
        return None

    async def open_app(way_in="install-route", headers=None):
        """The app opened from the Shopify admin, completed at Shopify; nobody signed in unless `headers` say so."""
        state = await start(way_in)
        params = {"host": HOST} if state is None else {"state": state, "host": HOST}
        return await complete(headers=headers, **params)

    async def preview(integration_id, user):
        return await client.get(f"/api/v1/integrations/{integration_id}/claim", headers=signed_in(user))

    async def claim(integration_id, user):
        return await client.post(f"/api/v1/integrations/{integration_id}/claim", headers=signed_in(user))

    return SimpleNamespace(
        init=init,
        complete=complete,
        connect=connect,
        start=start,
        open_app=open_app,
        preview=preview,
        claim=claim,
        network=network,
    )


def access_tokens_sent(network) -> list[str]:
    """The access tokens of the Admin API calls made so far (the webhook registrations)."""
    return [
        request.headers["x-shopify-access-token"]
        for request in network.requests
        if str(request.url) == GRAPHQL_URL and "x-shopify-access-token" in request.headers
    ]


# ---------------------------------------------------------------------------
# 1. A connection typed in the app is the one Shopify's routes continue
# ---------------------------------------------------------------------------


class TestATypedConnectionIsFoundByEveryWayIn:
    @pytest.mark.parametrize("way_in", WAYS_IN)
    @pytest.mark.parametrize("typed", TYPED)
    async def test_opening_the_app_renews_the_typed_connection(self, app, db, tables, people, shopify, typed, way_in):
        """
        Before BUG-807's fix the install route and the callback without a state compared
        store_url with the shop host: they missed this connection, created an integration
        nobody owns, and its exchange retired the merchant's refresh token.
        """
        await app.connect(people.merchant, typed)
        [connected] = await integrations(db, tables)
        assert (connected.user_id, shop_of(connected.store_url)) == (people.merchant.id, SHOP)
        assert decrypt(connected.refresh_token_encrypted) == "shprt_pair_1"

        state = await app.start(way_in)
        [row] = await integrations(db, tables)
        assert (row.id, row.oauth_state) == (connected.id, None)  # a start stores nothing (BUG-813)
        params = {"host": HOST} if state is None else {"state": state, "host": HOST}
        response = await app.complete(**params)  # no session: the embedded admin sends no cookie

        assert response.status_code == 302, response.text
        assert response.headers["location"] == APP_IN_THE_ADMIN
        [row] = await integrations(db, tables)  # nothing nobody owns next to it
        after = await snapshot(db, tables, row.id)
        assert (row.id, after.user_id, after.status, after.oauth_state) == (
            connected.id,
            people.merchant.id,
            tables.IntegrationStatus.ACTIVE,
            None,
        )
        assert (after.token, after.refresh_token) == ("shpat_pair_2", "shprt_pair_2")
        assert app.network.sent.count(("POST", TOKEN_URL)) == 2  # both exchanges went to the shop host
        assert await claim_offered(db) is None

    @pytest.mark.parametrize("way_in", WAYS_IN)
    @pytest.mark.parametrize("typed", ["victim-store", f"https://{SHOP}/"])
    async def test_a_token_kept_for_a_claim_goes_into_the_typed_connection(
        self, app, db, tables, people, typed, way_in
    ):
        """
        The merchant disconnected the typed connection: opening the app does not undo that
        without the merchant's session, the token waits for a claim (stored as the shop
        host), and the claim fills the typed connection, under its own id.
        """
        await app.connect(people.merchant, typed)
        [connected] = await integrations(db, tables)
        connected.status = tables.IntegrationStatus.DISCONNECTED
        await db.commit()
        connected_id = connected.id

        response = await app.open_app(way_in)

        assert response.headers["location"] == APP_IN_THE_ADMIN
        [waiting] = await waiting_for_a_claim(db, tables)
        assert (waiting.store_url, waiting.token) == (SHOP, "shpat_pair_2")
        assert await claim_offered(db) == waiting.id
        preview = await app.preview(waiting.id, people.merchant)
        assert (preview.status_code, preview.json()["shop_domain"]) == (200, SHOP)

        claimed = await app.claim(waiting.id, people.merchant)

        assert claimed.status_code == 200, claimed.text
        assert claimed.json()["integration_id"] == str(connected_id)
        assert await ids(db, tables) == {connected_id}
        after = await snapshot(db, tables, connected_id)
        assert (after.status, after.token, after.refresh_token) == (
            tables.IntegrationStatus.ACTIVE,
            "shpat_pair_2",
            "shprt_pair_2",
        )

    @pytest.mark.parametrize("typed", TYPED)
    async def test_typed_again_in_any_spelling_the_store_is_already_connected(self, app, db, tables, people, typed):
        await app.connect(people.merchant, "victim-store")

        response = await app.init(people.merchant, typed)

        assert response.status_code == 400
        assert response.json()["detail"] == "This store is already connected"
        assert len(await integrations(db, tables)) == 1


# ---------------------------------------------------------------------------
# 2. One token waits for a claim, the newest
# ---------------------------------------------------------------------------


class TestTheAppOpenedTwiceBeforeAClaim:
    @pytest.mark.parametrize("way_in", WAYS_IN)
    async def test_one_token_waits_the_newest_and_the_first_claim_link_is_gone(self, app, db, tables, people, way_in):
        """
        Another account typed the shop's name (a start that never got a token), so the token
        of each opening waits for a claim. The second exchange deletes the first opening's
        integration: its claim link answers 404 (preview and claim), the second puts pair 2
        into the claimer's account.
        """
        assert (await app.init(people.other, "victim-store")).status_code == 200
        [others_start] = await ids(db, tables)

        await app.open_app(way_in)
        [first] = await waiting_for_a_claim(db, tables)
        await app.open_app(way_in)
        [second] = await waiting_for_a_claim(db, tables)

        assert second.id != first.id
        assert await ids(db, tables) == {others_start, second.id}
        assert (first.token, second.token, second.refresh_token) == ("shpat_pair_1", "shpat_pair_2", "shprt_pair_2")
        assert await claim_offered(db) == second.id
        assert (await app.preview(first.id, people.merchant)).json() == NOT_FOUND
        refused = await app.claim(first.id, people.merchant)
        assert (refused.status_code, refused.json()) == (404, NOT_FOUND)
        assert await ids(db, tables) == {others_start, second.id}

        claimed = await app.claim(second.id, people.merchant)

        assert claimed.status_code == 200, claimed.text
        assert claimed.json()["integration_id"] == str(second.id)  # the merchant had none of the shop
        after = await snapshot(db, tables, second.id)
        assert (after.user_id, after.status, after.token, after.refresh_token) == (
            people.merchant.id,
            tables.IntegrationStatus.ACTIVE,
            "shpat_pair_2",
            "shprt_pair_2",
        )
        others = await snapshot(db, tables, others_start)
        assert (others.user_id, others.token) == (people.other.id, b"pending")

    async def test_the_claim_fills_the_claimers_own_connection_with_the_newest_pair(
        self, app, db, tables, people, shopify
    ):
        """
        The merchant's disconnected connection (typed, holding the pair it had) keeps the
        token out without a session; two openings keep one token, and the claim of the second
        puts pair 2 into the merchant's connection. Shopify then takes its refresh token: it
        is the shop's current pair.
        """
        merchants = await add_connection(
            db,
            tables,
            people.merchant,
            "victim-store",
            token="merchants_old",
            status=tables.IntegrationStatus.DISCONNECTED,
        )

        await app.open_app("install-route")
        [first] = await waiting_for_a_claim(db, tables)
        await app.open_app("callback-without-state")
        [second] = await waiting_for_a_claim(db, tables)
        refused = await app.claim(first.id, people.merchant)
        claimed = await app.claim(second.id, people.merchant)

        assert refused.status_code == 404
        assert claimed.json() == {"ok": True, "integration_id": str(merchants), "status": "active"}
        assert await ids(db, tables) == {merchants}
        after = await snapshot(db, tables, merchants)
        assert (after.token, after.refresh_token) == ("shpat_pair_2", "shprt_pair_2")
        # The claim registered the shop's webhooks with that token.
        assert set(access_tokens_sent(app.network)) == {"shpat_pair_2"}

        # The pair works: the token manager refreshes it near its expiry with the refresh
        # token of pair 2, which Shopify takes (it issued it last), and stores pair 3.
        row = await integration(db, tables, merchants)
        row.token_expires_at = datetime.now(UTC) + timedelta(minutes=1)
        await db.commit()
        token_manager = importlib.import_module("services.integration.token_manager")
        token = await token_manager.get_access_token(db, await integration(db, tables, merchants))

        assert token == "shpat_pair_3"
        assert shopify.refreshed_with == ["shprt_pair_2"]
        after = await snapshot(db, tables, merchants)
        assert (after.status, after.token, after.refresh_token) == (
            tables.IntegrationStatus.ACTIVE,
            "shpat_pair_3",
            "shprt_pair_3",
        )

    async def test_what_the_cleanup_never_deletes(self, app, db, tables, people):
        """
        Each exchange deletes only the shop's Shopify integrations nobody owns that hold a
        token. Integrations an account owns (with or without a token, any status), another
        shop's, another platform's at the shop's address, an install in progress, and one
        whose token an uninstall revoked all stay as they were.
        """
        merchants = await add_connection(
            db, tables, people.merchant, "victim-store", token="merchants", status=tables.IntegrationStatus.DISCONNECTED
        )
        others = await add_connection(
            db,
            tables,
            people.other,
            f"https://{SHOP}",
            token="others_retired",
            expires_in=timedelta(minutes=-20),
            status=tables.IntegrationStatus.ERROR,
        )
        others_start = await add_integration(db, tables, user_id=people.other.id, store_url="Victim-Store")
        other_shops = await add_connection(
            db, tables, None, OTHER_SHOP, token="other_shops", status=tables.IntegrationStatus.DISCONNECTED
        )
        woocommerce = await add_connection(
            db,
            tables,
            None,
            f"https://{SHOP}",
            token="woo",
            platform=tables.EcommercePlatform.WOOCOMMERCE,
            status=tables.IntegrationStatus.DISCONNECTED,
        )
        in_progress = await add_integration(db, tables, oauth_state="s.an-install-in-progress")
        revoked = await add_integration(db, tables, access_token_encrypted=b"revoked", scopes=["read_products"])
        kept = [merchants, others, others_start, other_shops, woocommerce, in_progress, revoked]
        before = {integration_id: await snapshot(db, tables, integration_id) for integration_id in kept}

        await app.open_app("callback-without-state")
        [first] = await waiting_for_a_claim(db, tables)
        await app.open_app("callback-without-state")
        [second] = await waiting_for_a_claim(db, tables)

        assert first.id != second.id
        assert await ids(db, tables) == {*kept, second.id}
        for integration_id in kept:
            assert await snapshot(db, tables, integration_id) == before[integration_id], integration_id

        claimed = await app.claim(second.id, people.merchant)

        assert claimed.json()["integration_id"] == str(merchants)
        assert await ids(db, tables) == set(kept)
        assert (await snapshot(db, tables, merchants)).token == "shpat_pair_2"
        for integration_id in kept[1:]:
            assert await snapshot(db, tables, integration_id) == before[integration_id], integration_id


# ---------------------------------------------------------------------------
# 3. Which integration receives the shop's token
# ---------------------------------------------------------------------------


class TestWhoReceivesTheToken:
    async def test_a_typed_connection_and_an_unowned_one_stored_as_the_shop_host(self, app, db, tables, people):
        """
        The merchant's working connection, typed, and an integration nobody owns holding an
        older token, stored as the shop host (what BUG-807 left behind). The typed connection
        ranks first and gets the token without a session; the exchange retired the unowned
        one's pair, and it is deleted.
        """
        merchants = await add_connection(db, tables, people.merchant, "victim-store", token="merchants")
        left_behind = await add_connection(
            db,
            tables,
            None,
            SHOP,
            token="left_behind",
            expires_in=timedelta(minutes=-30),
            status=tables.IntegrationStatus.DISCONNECTED,
        )
        assert await claim_offered(db) == left_behind

        response = await app.open_app("install-route")

        assert response.headers["location"] == APP_IN_THE_ADMIN
        assert await ids(db, tables) == {merchants}
        after = await snapshot(db, tables, merchants)
        assert (after.status, after.token) == (tables.IntegrationStatus.ACTIVE, "shpat_pair_1")
        assert await claim_offered(db) is None

    async def test_an_unowned_token_holder_comes_before_a_disconnected_typed_connection(self, app, db, tables, people):
        """The token goes into a new integration nobody owns; the typed connection is filled only by its owner's claim."""
        merchants = await add_connection(
            db, tables, people.merchant, "victim-store", token="merchants", status=tables.IntegrationStatus.DISCONNECTED
        )
        left_behind = await add_connection(
            db, tables, None, SHOP, token="left_behind", status=tables.IntegrationStatus.DISCONNECTED
        )
        before = await snapshot(db, tables, merchants)

        await app.open_app("install-route")

        [waiting] = await waiting_for_a_claim(db, tables)
        assert waiting.id not in (merchants, left_behind)
        assert waiting.token == "shpat_pair_1"
        assert await ids(db, tables) == {merchants, waiting.id}
        assert await snapshot(db, tables, merchants) == before
        assert (await app.claim(left_behind, people.merchant)).status_code == 404
        assert (await app.claim(waiting.id, people.merchant)).json()["integration_id"] == str(merchants)

    @pytest.mark.parametrize("newest", ["merchant", "other"])
    async def test_two_accounts_the_newest_pair_gets_it(self, app, db, tables, people, newest):
        """
        Both accounts' connections link the shop. Shopify keeps one current pair, so the one
        holding the newer pair is the shop's current connection: it gets the token without a
        session, whichever account it is. The other keeps its retired pair and its status.
        """
        later, earlier = timedelta(minutes=40), timedelta(minutes=-20)
        merchants = await add_connection(
            db,
            tables,
            people.merchant,
            "victim-store",
            token="merchants",
            expires_in=later if newest == "merchant" else earlier,
        )
        others = await add_connection(
            db, tables, people.other, SHOP, token="others", expires_in=later if newest == "other" else earlier
        )
        current, stale = (merchants, others) if newest == "merchant" else (others, merchants)
        before = await snapshot(db, tables, stale)

        await app.open_app("callback-without-state")

        assert (await snapshot(db, tables, current)).token == "shpat_pair_1"
        assert await snapshot(db, tables, stale) == before
        assert await waiting_for_a_claim(db, tables) == []

    async def test_two_accounts_with_tokens_that_cannot_be_ordered_go_to_a_claim(self, app, db, tables, people):
        """Two non-expiring tokens: neither connection is known to be current, so the token waits for a claim."""
        merchants = await add_connection(
            db, tables, people.merchant, "victim-store", token="merchants", expires_in=None
        )
        others = await add_connection(db, tables, people.other, SHOP, token="others", expires_in=None)
        before = {merchants: await snapshot(db, tables, merchants), others: await snapshot(db, tables, others)}

        await app.open_app("install-route")

        [waiting] = await waiting_for_a_claim(db, tables)
        assert waiting.token == "shpat_pair_1"
        assert {merchants: await snapshot(db, tables, merchants), others: await snapshot(db, tables, others)} == before

    async def test_a_stub_without_a_token_completes_as_an_install_nobody_owns(self, app, db, tables, people):
        """
        A stub nobody owns (a first install whose exchange failed; until 2026-12-23 every install
        in progress) gets the token of the next install, and stays DISCONNECTED until a claim:
        nobody's account has it.
        """
        stub_id = await add_integration(db, tables, status=tables.IntegrationStatus.ERROR)

        await app.open_app("install-route")

        assert await ids(db, tables) == {stub_id}
        after = await snapshot(db, tables, stub_id)
        assert (after.user_id, after.status, after.token) == (
            None,
            tables.IntegrationStatus.DISCONNECTED,
            "shpat_pair_1",
        )
        assert await claim_offered(db) == stub_id

    @pytest.mark.parametrize("way_in", WAYS_IN)
    async def test_a_start_without_a_token_gets_it_only_in_its_owners_browser(self, app, db, tables, people, way_in):
        """
        Another account typed the shop's name (any spelling): without that account's session
        the token waits for a claim and the start stays without a token. (Signed in as its
        owner, the start is completed: the next test.)
        """
        assert (await app.init(people.other, f"https://{SHOP}/")).status_code == 200
        [started] = await ids(db, tables)

        await app.open_app(way_in)

        assert (await snapshot(db, tables, started)).token == b"pending"
        [waiting] = await waiting_for_a_claim(db, tables)
        assert waiting.id != started

    @pytest.mark.parametrize("way_in", WAYS_IN)
    async def test_signed_in_as_its_owner_a_start_is_completed(self, app, db, tables, people, way_in):
        assert (await app.init(people.other, f"https://{SHOP}/")).status_code == 200
        [started] = await ids(db, tables)

        await app.open_app(way_in, headers=signed_in(people.other))

        after = await snapshot(db, tables, started)
        assert (after.user_id, after.status, after.token) == (
            people.other.id,
            tables.IntegrationStatus.ACTIVE,
            "shpat_pair_1",
        )
        assert await waiting_for_a_claim(db, tables) == []

    async def test_once_a_token_waits_the_owner_of_a_start_claims_it(self, app, db, tables, people):
        """
        A token waiting for a claim ranks before a start without a token
        (choose_shop_integration), so opening the app again, even signed in as the start's
        owner, replaces the waiting token instead of completing the start. The owner claims
        it, and the claim fills the start.
        """
        assert (await app.init(people.other, "victim-store")).status_code == 200
        [started] = await ids(db, tables)
        await app.open_app("install-route")
        [first] = await waiting_for_a_claim(db, tables)

        await app.open_app("install-route", headers=signed_in(people.other))

        [second] = await waiting_for_a_claim(db, tables)
        assert second.id != first.id
        assert (await snapshot(db, tables, started)).token == b"pending"
        claimed = await app.claim(second.id, people.other)
        assert claimed.json()["integration_id"] == str(started)
        after = await snapshot(db, tables, started)
        assert (after.status, after.token) == (tables.IntegrationStatus.ACTIVE, "shpat_pair_2")
        assert await ids(db, tables) == {started}


# ---------------------------------------------------------------------------
# 4. A claim into the merchant's own connection keeps a pause (review of R10-B)
# ---------------------------------------------------------------------------


class TestAClaimIntoTheMerchantsConnection:
    """
    The merchant's connection links the shop, and yet the shop's token waits for a claim:
    another account's disconnected connection holds a newer pair, or both connections hold
    non-expiring tokens, which cannot be ordered. In the admin no cookie is sent, so the claim
    is the merchant's way in, and it puts the new pair into the merchant's connection. It
    repairs a connection in ERROR, as a reconnect does. A connection the merchant paused
    (PATCH /integrations/{id}: no syncs, no price pushes) should stay PAUSED, as the callback
    keeps it (test_shopify_shop_lookup.py, test_a_paused_connection_gets_the_new_pair_and_stays_paused).
    """

    @pytest.mark.parametrize("why", ["another-account-holds-a-newer-pair", "tokens-that-cannot-be-ordered"])
    @pytest.mark.parametrize(
        ("before", "after"),
        [
            ("ACTIVE", "ACTIVE"),
            ("ERROR", "ACTIVE"),
            ("PAUSED", "PAUSED"),
        ],
    )
    async def test_the_claim_fills_it_and_keeps_a_pause(self, app, db, tables, people, why, before, after):
        expiring = why == "another-account-holds-a-newer-pair"
        merchants = await add_connection(
            db,
            tables,
            people.merchant,
            "victim-store",
            token="merchants",
            expires_in=timedelta(minutes=40) if expiring else None,
            status=tables.IntegrationStatus[before],
        )
        others = await add_connection(
            db,
            tables,
            people.other,
            SHOP,
            token="others",
            expires_in=timedelta(minutes=50) if expiring else None,
            status=tables.IntegrationStatus.DISCONNECTED if expiring else tables.IntegrationStatus.ACTIVE,
        )
        others_before = await snapshot(db, tables, others)

        await app.open_app("install-route")

        [waiting] = await waiting_for_a_claim(db, tables)
        assert (await snapshot(db, tables, merchants)).token == "shpat_merchants"
        claimed = await app.claim(waiting.id, people.merchant)

        assert claimed.status_code == 200, claimed.text
        assert claimed.json()["integration_id"] == str(merchants)
        now_held = await snapshot(db, tables, merchants)
        assert (now_held.token, now_held.refresh_token) == ("shpat_pair_1", "shprt_pair_1")
        assert (now_held.status, claimed.json()["status"]) == (
            tables.IntegrationStatus[after],
            tables.IntegrationStatus[after].value,
        )
        assert await snapshot(db, tables, others) == others_before
        assert await ids(db, tables) == {merchants, others}
