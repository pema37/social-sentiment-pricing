"""
BUG-807: a Shopify connection is found by its shop, however its address was typed.

POST /oauth/init keeps a Shopify store address as the merchant typed it, lower-cased:
"victim-store", "victim-store.myshopify.com", "https://victim-store.myshopify.com". Two
routes looked the shop up with store_url == "victim-store.myshopify.com":
  * the install route, the app's application_url, which Shopify calls on every install and
    every time the app is opened in its admin;
  * the OAuth callback without a state.
Neither found a connection typed any other way. The install route created an integration
nobody owns, and the callback exchanged the code into it. With expiring offline tokens
Shopify keeps one current pair per app and shop, so the merchant's own integration lost
its refresh token to that new integration and asked for a reconnect within the hour.

POST /oauth/init failed the same way in reverse. When the merchant typed their store
differently this time, it did not find their own connection: it started a second one next
to it, under another advisory lock.

Now all three find a shop's integrations by shop host (services/integration/
shop_integrations.py), and choose among them (shopify_auth.choose_shop_integration; since
2026-12-23 the install route leaves the choice to its callback: BUG-813). An
integration that a user started and that never held a token still gets the token only in
that user's signed-in browser.

The wider lookup also finds other accounts' connections of the shop. Two reviews of the
fix found that the most recently changed integration holding a token got the shop's new
token without a session, whatever its account and status: a disconnected connection of
another account, or one in ERROR that its owner had just edited, or one whose pair a later
connection had retired, took it from the merchant who opened the app. That was already so
for rows stored as the shop host. Now an integration a user owns gets it without a session
only when it links the shop (it holds a token and is not DISCONNECTED, the rule of the
embedded session) and no other account's integration of the shop holds a pair as new as its
own: Shopify keeps one current pair per shop, so an older one was retired by a later
connection. The merchant's connection ranks first; an unowned one holding a token comes
before a disconnected one, so that opening the app again renews a token kept for a claim
instead of keeping another. Opening the app leaves a PAUSED integration PAUSED, and a claim
no longer puts an older pair over a newer one. POST /oauth/init reconnects the integration
stored exactly as typed first, as before: that is what the Reconnect button sends.

A third review (2026-12-21) found what the rule still missed. /oauth/init emptied the token
of the integration it reconnected, so a reconnect left unfinished hid the merchant's newer
pair, and the next opening of the app gave the token to another account's older connection:
the integration now keeps its token until a new one replaces it. A token kept for a claim
stayed when the app was opened again (a new one was added per opening, or the waiting one was
renewed under the id its old claim link names, and the browser was told the store was
connected): now each exchange deletes the shop's unowned integrations that hold a token, and
the new token waits under an id of its own, on the claim page. The claim takes the shop's
lock, and puts the token into the claimer's integration that links the shop, or did, before
one that never got a token. /oauth/init no longer reconnects a start left unfinished merely
because it was typed the same way.

Real routes, real services, a real AsyncSession on SQLite, the network replaced (see
conftest.py). Application modules are imported inside fixtures and tests (conftest.py says
why).
"""

import importlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID
from zlib import crc32

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, text
from sqlmodel import select

CALLBACK = "/api/v1/integrations/oauth/callback"
INSTALL = "/api/v1/integrations/shopify/install"
INIT = "/api/v1/integrations/oauth/init"

SHOP = "victim-store.myshopify.com"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
CODE = "c0de4the5hop1ssued8y5hopify"
HOST = "YWRtaW4uc2hvcGlmeS5jb20vc3RvcmUvdmljdGltLXN0b3Jl"

CURRENT_TOKEN = "shpat_the_merchants_current_token"
CURRENT_REFRESH = "shprt_the_merchants_current_refresh_token"
NEW_TOKEN = "shpat_the_pair_of_this_exchange"
NEW_REFRESH = "shprt_the_pair_of_this_exchange"
OTHER_TOKEN = "shpat_the_pair_another_account_once_got"
OTHER_REFRESH = "shprt_the_pair_another_account_once_got"

# How the merchant's connection of SHOP may be stored. POST /oauth/init stores the first
# five as they are (it lower-cases and cuts trailing slashes); the last two are older rows.
TYPED = [
    "victim-store",
    SHOP,
    f"https://{SHOP}",
    f"http://{SHOP}",
    "https://victim-store",
    f"https://{SHOP}/",
    "  Victim-Store.MyShopify.com ",
]

# Addresses that are not SHOP, among them some that start like it.
NOT_THIS_SHOP = [
    "victim-store-2",
    "https://victim-store-2.myshopify.com",
    "victim-storefront.myshopify.com",
    "my-victim-store",
    "victim-store.example.com",  # a custom domain: not a shop host
    "https://victim-store.myshopify.com.evil.example",
    f"https://{SHOP}/admin",  # a path: not a store address
]

# For a store name: the stored addresses the lookup reads (those that start with the name,
# after a scheme or nothing, in any case, after spaces), and others it must not read.
ROWS_READ = {
    "victim-store": (
        [
            "victim-store",
            "Victim-Store.MyShopify.com",
            "https://victim-store.myshopify.com",
            "HTTP://victim-store",
            "  victim-store-2",
            "victim-store.example.com",
        ],
        ["another-store", "https://another-store.myshopify.com", "my-victim-store", "http://my-victim-store"],
    ),
    "http": (
        ["http", "HTTP.myshopify.com", "https://http.myshopify.com", "http://http", "https.myshopify.com"],
        [f"https://{SHOP}", "http://victim-store", "HTTPS://another-store.myshopify.com", "ahttp"],
    ),
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def signed_in(user) -> dict[str, str]:
    """The request headers of a browser signed in as `user`: the httpOnly cookie login sets."""
    token = importlib.import_module("core.security").create_access_token({"sub": str(user.id)})
    return {"Cookie": f"ssp_access_token={token}"}


def decrypt(ciphertext: bytes) -> str:
    return importlib.import_module("core.encryption").decrypt_token(ciphertext)


def encrypt(plaintext: str) -> bytes:
    return importlib.import_module("core.encryption").encrypt_token(plaintext)


def location(response) -> SimpleNamespace:
    parts = urlsplit(response.headers["location"])
    return SimpleNamespace(path=parts.path, query=dict(parse_qsl(parts.query)))


# Where the app opened from the Shopify admin ends since R10-A (an install route's state, or
# none): back in the app inside the merchant's admin (conftest.CLIENT_ID), not on the frontend.
# test_shopify_embedded_entry.py has the rule.
APP_IN_THE_ADMIN = "https://admin.shopify.com/store/victim-store/apps/test-client-id"


async def claim_offered(db) -> UUID | None:
    """
    The integration whose claim the app in the admin is offered: the exchange names it
    (ShopifySessionService.link_for_shop, claim_integration_id). Since R10-A the browser is
    no longer sent to the claim page with its id.
    """
    db.expire_all()
    service = importlib.import_module("services.integration.shopify_session_service").ShopifySessionService(db)
    return (await service.link_for_shop(SHOP)).claim_integration_id


def exchange_answer(_request) -> httpx.Response:
    """Shopify's answer to the code exchange: an expiring offline token (expiring=1)."""
    return httpx.Response(
        200,
        json={
            "access_token": NEW_TOKEN,
            "scope": "read_products",
            "expires_in": 3600,
            "refresh_token": NEW_REFRESH,
            "refresh_token_expires_in": 7776000,
        },
    )


def webhook_created(_request) -> httpx.Response:
    body = {
        "data": {"webhookSubscriptionCreate": {"webhookSubscription": {"id": "gid://shopify/W/1"}, "userErrors": []}}
    }
    return httpx.Response(200, json=body)


async def integrations(db, tables) -> list:
    db.expire_all()
    return list((await db.execute(select(tables.Integration))).scalars().all())


async def integration(db, tables, integration_id):
    [row] = [row for row in await integrations(db, tables) if row.id == integration_id]
    return row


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


async def add_connection(db, tables, user, store_url, **fields) -> UUID:
    """The merchant's working connection: an expiring pair, ACTIVE."""
    values = {
        "user_id": user.id,
        "store_url": store_url,
        "status": tables.IntegrationStatus.ACTIVE,
        "access_token_encrypted": encrypt(CURRENT_TOKEN),
        "refresh_token_encrypted": encrypt(CURRENT_REFRESH),
        "token_expires_at": datetime.now(UTC) + timedelta(minutes=40),
        **fields,
    }
    return await add_integration(db, tables, **values)


async def add_others_connection(db, tables, user, store_url, status, expires_in=timedelta(minutes=-20)) -> UUID:
    """
    Another account's connection of the shop, holding the pair it got when it connected. By
    default an older pair than the merchant's (add_connection): the merchant connected
    later, and that exchange retired this one.
    """
    return await add_connection(
        db,
        tables,
        user,
        store_url,
        status=status,
        access_token_encrypted=encrypt(OTHER_TOKEN),
        refresh_token_encrypted=encrypt(OTHER_REFRESH),
        token_expires_at=None if expires_in is None else datetime.now(UTC) + expires_in,
    )


async def touch(db, tables, integration_id) -> None:
    """Make an integration the most recently changed one: what any PATCH /integrations/{id} does, an empty one too."""
    row = await integration(db, tables, integration_id)
    row.updated_at = datetime.now(UTC) + timedelta(minutes=5)
    await db.commit()


async def state_of(db, tables, integration_id) -> SimpleNamespace:
    """What an integration holds now, its pair decrypted."""
    row = await integration(db, tables, integration_id)

    def plain(ciphertext):
        return decrypt(ciphertext) if ciphertext not in (None, b"", b"pending", b"revoked") else ciphertext

    return SimpleNamespace(
        user_id=row.user_id,
        store_url=row.store_url,
        status=row.status,
        token=plain(row.access_token_encrypted),
        refresh_token=plain(row.refresh_token_encrypted),
        oauth_state=row.oauth_state,
    )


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
def app(make_app, routes, network, session_factory, signed):
    """The install and OAuth routes; the shop answers the code exchange with a new expiring pair."""
    network.answer("POST", TOKEN_URL, exchange_answer)
    network.answer("POST", GRAPHQL_URL, webhook_created)
    client = make_app(routes.shopify_install, routes.oauth, session=session_factory)

    def now() -> str:
        return str(int(datetime.now(UTC).timestamp()))

    async def init(user, store_url):
        """POST /oauth/init as `user`."""
        return await client.post(INIT, json={"platform": "shopify", "store_url": store_url}, headers=signed_in(user))

    async def install():
        """Shopify's signed request to the app's application_url; returns the state handed to Shopify."""
        response = await client.get(INSTALL, params=signed({"shop": SHOP, "host": HOST, "timestamp": now()}))
        assert response.status_code == 307, response.text
        return dict(parse_qsl(urlsplit(response.headers["location"]).query))["state"]

    async def complete(headers=None, **params):
        """Shopify's signed redirect to the callback; nobody signed in unless `headers` say so."""
        query = {"code": CODE, "shop": SHOP, "timestamp": now(), **params}
        return await client.get(CALLBACK, params=signed(query), headers=headers or {})

    async def open_app(way_in, headers=None):
        """
        The app opened from the Shopify admin: the install route, then the callback with the
        state it handed to Shopify. Or a callback without a state, as after an install from
        the App Store.
        """
        if way_in == "install-route":
            return await complete(state=await install(), host=HOST, headers=headers)
        return await complete(host=HOST, headers=headers)

    async def claim(integration_id, user):
        return await client.post(f"/api/v1/integrations/{integration_id}/claim", headers=signed_in(user))

    def number_the_pairs():
        """From now on each code exchange answers with a pair of its own: shpat_pair_1, shpat_pair_2, ..."""
        exchanges = []

        def answer(_request):
            exchanges.append(None)
            n = len(exchanges)
            body = {"access_token": f"shpat_pair_{n}", "scope": "read_products", "expires_in": 3600}
            body.update(refresh_token=f"shprt_pair_{n}", refresh_token_expires_in=7776000)
            return httpx.Response(200, json=body)

        network.answer("POST", TOKEN_URL, answer)

    return SimpleNamespace(
        init=init,
        install=install,
        complete=complete,
        open_app=open_app,
        claim=claim,
        number_the_pairs=number_the_pairs,
        network=network,
    )


@pytest_asyncio.fixture
async def case_sensitive_like(db):
    """
    LIKE compares letter case, as on PostgreSQL. SQLite's LIKE ignores the case of ASCII
    letters by default, so a query that relied on LIKE to fold case would pass here and
    miss rows in production. One connection holds the database (StaticPool): the setting
    applies to the routes' sessions as well. (As in test_billing_webhooks.py.)
    """
    await db.execute(text("PRAGMA case_sensitive_like = ON"))
    assert (await db.execute(text("SELECT 'A' LIKE 'a'"))).scalar() == 0
    await db.commit()


@pytest.fixture
def lock_keys(sqlite):
    """The keys of the advisory locks taken, in order (SQLite answers them with a no-op)."""
    keys: list[int] = []

    def record(_conn, _cursor, statement, parameters, _context, _executemany):
        if "pg_advisory_xact_lock" in statement:
            keys.extend(value for value in parameters if isinstance(value, int))

    event.listen(sqlite.engine.sync_engine, "before_cursor_execute", record)
    yield keys
    event.remove(sqlite.engine.sync_engine, "before_cursor_execute", record)


# ---------------------------------------------------------------------------
# The merchant opens the app from Shopify
# ---------------------------------------------------------------------------


class TestTheMerchantsConnectionWhateverItsSpelling:
    @pytest.mark.parametrize("typed", TYPED)
    async def test_opening_the_app_gives_the_new_pair_to_the_merchants_connection(self, app, db, tables, people, typed):
        """
        Embedded, no session reaches the callback (third-party cookies). The row holds a token,
        is ACTIVE, and no other account holds a newer pair: it is continued.
        """
        merchants = await add_connection(db, tables, people.merchant, typed)

        state = await app.install()
        response = await app.complete(state=state, host=HOST)

        assert response.status_code == 302, response.text
        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        [row] = await integrations(db, tables)  # no integration nobody owns next to it
        assert (row.id, row.user_id, row.status, row.store_url, row.oauth_state) == (
            merchants,
            people.merchant.id,
            tables.IntegrationStatus.ACTIVE,
            typed,
            None,
        )
        assert (decrypt(row.access_token_encrypted), decrypt(row.refresh_token_encrypted)) == (NEW_TOKEN, NEW_REFRESH)
        assert app.network.sent[0] == ("POST", TOKEN_URL)  # the exchange went to the shop host

    @pytest.mark.parametrize("typed", TYPED)
    async def test_a_callback_without_state_does_the_same(self, app, db, tables, people, typed):
        merchants = await add_connection(db, tables, people.merchant, typed)

        response = await app.complete(host=HOST)

        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        [row] = await integrations(db, tables)
        assert row.id == merchants
        assert decrypt(row.refresh_token_encrypted) == NEW_REFRESH

    @pytest.mark.parametrize("typed", ["victim-store", f"https://{SHOP}"])
    async def test_an_abandoned_install_does_not_take_the_new_pair_from_the_merchant(
        self, app, db, tables, people, typed
    ):
        """
        An install stopped at Shopify's consent screen left (until 2026-12-23) an integration
        nobody owns, without a token, and newer. A row holding a token comes first, as it always did for
        a row stored as the shop host. Before the fix the abandoned one was the only row
        found, and it got the pair.
        """
        merchants = await add_connection(db, tables, people.merchant, typed)
        abandoned = await add_integration(db, tables, updated_at=datetime.now(UTC) + timedelta(minutes=5))

        response = await app.complete(state=await app.install(), host=HOST)

        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        assert decrypt((await integration(db, tables, merchants)).refresh_token_encrypted) == NEW_REFRESH
        assert (await integration(db, tables, abandoned)).access_token_encrypted == b"pending"


# ---------------------------------------------------------------------------
# Rows that are not the merchant's to take
# ---------------------------------------------------------------------------


class TestWhatTheWiderLookupDoesNotGive:
    @pytest.mark.parametrize("typed", ["victim-store", f"https://{SHOP}", f"http://{SHOP}"])
    @pytest.mark.parametrize("way_in", ["install-route", "callback-without-state"])
    async def test_a_shop_name_typed_by_someone_else_still_gets_no_token(
        self, app, db, tables, people, settings, typed, way_in
    ):
        """
        Anyone signed in can type a shop's name into POST /oauth/init, in any spelling. That
        row is now found too, and it is treated like one typed as the shop host
        (test_shopify_account_linking.py): without its owner's session the token goes into
        a new integration nobody owns, and the browser goes to the claim page.
        """
        response = await app.init(people.other, typed)
        assert response.status_code == 200, response.text
        [started] = await integrations(db, tables)

        if way_in == "install-route":
            response = await app.complete(state=await app.install(), host=HOST)
        else:
            response = await app.complete(host=HOST)

        assert response.status_code == 302, response.text
        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        unclaimed = await integration(db, tables, await claim_offered(db))  # the claim the app is offered
        assert (unclaimed.user_id, unclaimed.store_url) == (None, SHOP)
        assert decrypt(unclaimed.access_token_encrypted) == NEW_TOKEN
        others = await integration(db, tables, started.id)
        assert (others.user_id, others.store_url, others.access_token_encrypted, others.oauth_state) == (
            people.other.id,
            typed,
            b"pending",
            None,
        )

    async def test_other_shops_and_other_platforms_are_left_alone(self, app, db, tables, people):
        """Addresses that start like the shop's, and a WooCommerce row with a myshopify address."""
        others = [await add_connection(db, tables, people.merchant, address) for address in NOT_THIS_SHOP]
        others.append(
            await add_integration(
                db,
                tables,
                user_id=people.merchant.id,
                platform=tables.EcommercePlatform.WOOCOMMERCE,
                store_url=f"https://{SHOP}",
                status=tables.IntegrationStatus.ACTIVE,
                access_token_encrypted=encrypt("ck_x:cs_y"),
            )
        )

        before = {row.id: (row.status, row.access_token_encrypted) for row in await integrations(db, tables)}

        await app.open_app("install-route", headers=signed_in(people.merchant))

        after = {row.id: (row.status, row.access_token_encrypted) for row in await integrations(db, tables)}
        [new] = set(after) - set(others)
        assert {row_id: values for row_id, values in after.items() if row_id != new} == before
        opened = await state_of(db, tables, new)
        assert (opened.user_id, opened.store_url, opened.token) == (None, SHOP, NEW_TOKEN)


# ---------------------------------------------------------------------------
# Other accounts' connections of the shop (found by the review of the fix)
# ---------------------------------------------------------------------------


class TestAnotherAccountsConnectionOfTheShop:
    """
    Another account connected the shop in the app once: an agency, a former employee, the
    merchant's second account. Its connection keeps the pair it got (Disconnect leaves the
    token in place). Every spelling is found now, so it is among the rows the callback
    chooses from. The pair tells which connection is current: Shopify keeps one per shop, and
    each connection retires the one before.
    """

    @pytest.mark.parametrize("typed", ["victim-store", f"https://{SHOP}"])
    @pytest.mark.parametrize("way_in", ["install-route", "callback-without-state"])
    async def test_a_disconnected_one_changed_last_does_not_take_the_merchants_token(
        self, app, db, tables, people, typed, way_in
    ):
        """
        The most recently changed row holding a token was chosen, and the callback set it
        ACTIVE with the shop's new pair: the other account could use the store again, and
        the merchant's connection lost its refresh token.
        """
        merchants = await add_connection(db, tables, people.merchant, SHOP)
        others = await add_others_connection(db, tables, people.other, typed, tables.IntegrationStatus.DISCONNECTED)
        await touch(db, tables, others)
        before = await state_of(db, tables, others)

        response = await app.open_app(way_in)

        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        after = await state_of(db, tables, merchants)
        assert (after.status, after.token, after.refresh_token) == (
            tables.IntegrationStatus.ACTIVE,
            NEW_TOKEN,
            NEW_REFRESH,
        )
        assert await state_of(db, tables, others) == before
        assert len(await integrations(db, tables)) == 2

    @pytest.mark.parametrize("typed", ["victim-store", SHOP])
    @pytest.mark.parametrize("way_in", ["install-route", "callback-without-state"])
    async def test_a_disconnected_one_gets_no_token_without_its_owners_session(
        self, app, db, tables, people, typed, way_in
    ):
        """
        The merchant installs the app; the shop's only integration is another account's
        disconnected connection. Stored as the shop host, it got the token and was set
        ACTIVE before this fix as well. It no longer links the shop, so the token is kept
        for a claim, as for a name someone typed.
        """
        others = await add_others_connection(db, tables, people.other, typed, tables.IntegrationStatus.DISCONNECTED)
        before = await state_of(db, tables, others)

        response = await app.open_app(way_in)

        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        kept = await state_of(db, tables, await claim_offered(db))  # the claim the app is offered
        assert (kept.user_id, kept.store_url, kept.token, kept.refresh_token) == (None, SHOP, NEW_TOKEN, NEW_REFRESH)
        assert await state_of(db, tables, others) == before

    @pytest.mark.parametrize("way_in", ["install-route", "callback-without-state"])
    async def test_one_whose_pair_was_retired_does_not_take_the_merchants_token(self, app, db, tables, people, way_in):
        """
        The other account's connection is in ERROR: the merchant's connection retired its
        pair. Both link the shop, and its owner edited it last (PATCH /integrations/{id}
        changes updated_at, an empty body too). The merchant's connection holds the newer
        pair: it is the shop's current one, and it gets the new token.
        """
        merchants = await add_connection(db, tables, people.merchant, SHOP)
        others = await add_others_connection(db, tables, people.other, "victim-store", tables.IntegrationStatus.ERROR)
        await touch(db, tables, others)
        before = await state_of(db, tables, others)

        response = await app.open_app(way_in)

        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        after = await state_of(db, tables, merchants)
        assert (after.status, after.token, after.refresh_token) == (
            tables.IntegrationStatus.ACTIVE,
            NEW_TOKEN,
            NEW_REFRESH,
        )
        assert await state_of(db, tables, others) == before
        assert len(await integrations(db, tables)) == 2

    async def test_the_connection_made_last_is_the_current_one_whoever_made_it(self, app, db, tables, people):
        """
        The rule is the pair, not the account: when the other account connected after the
        merchant (completing OAuth itself), its connection holds the current pair and is the
        one renewed. The merchant's connection is left as it is; connecting again (Reconnect)
        makes it the current one.
        """
        merchants = await add_connection(
            db, tables, people.merchant, SHOP, token_expires_at=datetime.now(UTC) + timedelta(minutes=10)
        )
        others = await add_others_connection(
            db, tables, people.other, "victim-store", tables.IntegrationStatus.ACTIVE, timedelta(minutes=50)
        )
        await touch(db, tables, merchants)  # the pair decides, not the last change
        before = await state_of(db, tables, merchants)

        response = await app.open_app("install-route")

        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        assert (await state_of(db, tables, others)).token == NEW_TOKEN
        assert await state_of(db, tables, merchants) == before

    @pytest.mark.parametrize("way_in", ["install-route", "callback-without-state"])
    async def test_a_newer_pair_in_the_merchants_disconnected_connection_keeps_the_older_link_out(
        self, app, db, tables, people, way_in
    ):
        """
        The merchant disconnected their connection (the embedded session told them to keep
        one of the accounts linked to the shop). The other account's connection, whose pair
        the merchant's retired, is then the only one linking the shop, but it does not hold
        the current pair: the token is kept for a claim, which the merchant completes.
        """
        merchants = await add_connection(
            db, tables, people.merchant, f"https://{SHOP}", status=tables.IntegrationStatus.DISCONNECTED
        )
        others = await add_others_connection(db, tables, people.other, "victim-store", tables.IntegrationStatus.ERROR)
        before = {merchants: await state_of(db, tables, merchants), others: await state_of(db, tables, others)}

        response = await app.open_app(way_in)

        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        assert {key: await state_of(db, tables, key) for key in before} == before

        claimed = await app.claim(await claim_offered(db), people.merchant)  # the claim the app is offered

        assert claimed.json()["integration_id"] == str(merchants)
        after = await state_of(db, tables, merchants)
        assert (after.status, after.token, after.refresh_token) == (
            tables.IntegrationStatus.ACTIVE,
            NEW_TOKEN,
            NEW_REFRESH,
        )
        assert await state_of(db, tables, others) == before[others]

    async def test_two_tokens_that_cannot_be_ordered_go_to_a_claim(self, app, db, tables, people):
        """
        Non-expiring offline tokens (before BUG-496) have no expiry to order them by. When two
        accounts hold such tokens for the shop, neither gets the new token without a
        session.
        """
        merchants = await add_connection(db, tables, people.merchant, SHOP, token_expires_at=None)
        others = await add_others_connection(
            db, tables, people.other, "victim-store", tables.IntegrationStatus.ACTIVE, None
        )
        before = {merchants: await state_of(db, tables, merchants), others: await state_of(db, tables, others)}

        response = await app.open_app("install-route")

        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        [kept] = [row for row in await integrations(db, tables) if row.user_id is None]  # kept for a claim
        assert decrypt(kept.access_token_encrypted) == NEW_TOKEN
        assert {key: await state_of(db, tables, key) for key in before} == before

    async def test_the_merchants_own_second_connection_does_not_stop_the_first(self, app, db, tables, people):
        """
        Two connections of one account (typed two ways before this fix) hold the same pair:
        the token manager shares it between them (token_manager.py, BUG-803). The most
        recently changed one is continued.
        """
        expires = datetime.now(UTC) + timedelta(minutes=40)
        # Stored first: the order the database returns would put this one first.
        second = await add_connection(db, tables, people.merchant, f"https://{SHOP}", token_expires_at=expires)
        first = await add_connection(
            db,
            tables,
            people.merchant,
            "victim-store",
            status=tables.IntegrationStatus.ERROR,
            token_expires_at=expires,
        )
        await touch(db, tables, first)

        response = await app.open_app("install-route")

        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        assert (await state_of(db, tables, first)).token == NEW_TOKEN
        assert (await state_of(db, tables, second)).token == CURRENT_TOKEN

    async def test_an_unowned_row_from_before_march_does_not_come_first(self, app, db, tables, people):
        """
        Until 2026-03-22 the callback stored an integration nobody owns as ACTIVE, and the
        health poll keeps such a row's updated_at as recent as the merchant's. It ranks
        after the merchant's connection, and the exchange that renews the merchant's
        connection deletes it: that token is not the shop's current one any more.
        """
        merchants = await add_connection(db, tables, people.merchant, "victim-store")
        legacy = await add_integration(
            db, tables, status=tables.IntegrationStatus.ACTIVE, access_token_encrypted=encrypt("shpat_legacy")
        )
        await touch(db, tables, legacy)

        response = await app.open_app("install-route")

        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        assert (await state_of(db, tables, merchants)).token == NEW_TOKEN  # the redirect named it until R10-A
        assert {row.id for row in await integrations(db, tables)} == {merchants}

    @pytest.mark.parametrize("way_in", ["install-route", "callback-without-state"])
    async def test_a_newer_pair_waiting_for_a_claim_does_not_keep_the_merchant_out(
        self, app, db, tables, people, way_in
    ):
        """
        Only other accounts' integrations count against the merchant's: an integration
        nobody owns waits for a claim by the browser that completed its OAuth. BUG-807 left
        such integrations next to merchants' connections, holding a newer pair than theirs.
        Opening the app renews the merchant's connection, and deletes that one.
        """
        soon = datetime.now(UTC) + timedelta(minutes=10)
        merchants = await add_connection(
            db, tables, people.merchant, "victim-store", status=tables.IntegrationStatus.ERROR, token_expires_at=soon
        )
        await add_integration(
            db,
            tables,
            access_token_encrypted=encrypt("shpat_waiting"),
            refresh_token_encrypted=encrypt("shprt_waiting"),
            token_expires_at=datetime.now(UTC) + timedelta(minutes=50),
        )

        response = await app.open_app(way_in)

        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        after = await state_of(db, tables, merchants)
        assert (after.status, after.token, after.refresh_token) == (
            tables.IntegrationStatus.ACTIVE,
            NEW_TOKEN,
            NEW_REFRESH,
        )
        assert {row.id for row in await integrations(db, tables)} == {merchants}

    async def test_opening_it_twice_keeps_one_token_for_the_claim(self, app, db, tables, people):
        """
        The state of the test above it, with the app opened twice before the merchant
        claims. Each opening was refused for the older link and kept one more token, and the
        claim page of the first opening put pair 1, which the second exchange had retired,
        into the merchant's connection. Now the second exchange deletes the first token's
        integration, whose claim link then finds nothing.
        """
        app.number_the_pairs()
        merchants = await add_connection(
            db, tables, people.merchant, f"https://{SHOP}", status=tables.IntegrationStatus.DISCONNECTED
        )
        others = await add_others_connection(db, tables, people.other, "victim-store", tables.IntegrationStatus.ERROR)
        before = await state_of(db, tables, others)

        # Into the admin each time (R10-A), where the app is offered the claim of the token kept.
        first = await app.open_app("install-route")
        first_kept = await claim_offered(db)
        second = await app.open_app("install-route")
        kept = await claim_offered(db)

        assert (first.headers["location"], second.headers["location"]) == (APP_IN_THE_ADMIN, APP_IN_THE_ADMIN)
        assert None not in (first_kept, kept) and kept != first_kept
        assert {row.id for row in await integrations(db, tables)} == {merchants, others, kept}
        assert (await app.claim(first_kept, people.merchant)).status_code == 404

        claimed = await app.claim(kept, people.merchant)

        assert claimed.json()["integration_id"] == str(merchants)
        after = await state_of(db, tables, merchants)
        assert (after.status, after.token, after.refresh_token) == (
            tables.IntegrationStatus.ACTIVE,
            "shpat_pair_2",
            "shprt_pair_2",
        )
        assert await state_of(db, tables, others) == before


class TestTheMerchantsDisconnectedOrPausedConnection:
    @pytest.mark.parametrize("typed", ["victim-store", SHOP])
    async def test_opening_the_app_does_not_undo_a_disconnect(self, app, db, tables, people, typed):
        """
        The merchant disconnected the store to stop syncs and price pushes. Opening the app
        set it ACTIVE again and registered its webhooks, without asking. Now the merchant
        confirms through the claim page, which puts the token into this connection.
        """
        merchants = await add_connection(
            db, tables, people.merchant, typed, status=tables.IntegrationStatus.DISCONNECTED
        )
        before = await state_of(db, tables, merchants)

        response = await app.open_app("install-route")

        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        assert await state_of(db, tables, merchants) == before

        claimed = await app.claim(await claim_offered(db), people.merchant)  # the claim the app is offered

        assert claimed.json()["integration_id"] == str(merchants)
        after = await state_of(db, tables, merchants)
        assert (after.status, after.token) == (tables.IntegrationStatus.ACTIVE, NEW_TOKEN)

    @pytest.mark.parametrize("way_in", ["install-route", "callback-without-state"])
    async def test_opening_it_again_replaces_the_token_kept_for_the_claim(self, app, db, tables, people, way_in):
        """
        The first opening kept the token for a claim; the merchant did not finish it and
        opened the app again. That exchange retired the token kept for the claim. The new
        one waits instead, under an id of its own, and the browser goes to the claim page
        again: until 2026-12-21 the token kept was renewed under its old id, so that a claim
        link handed out before reached the new token, and the browser was told the store was
        connected. One token waits, whatever the number of openings.
        """
        app.number_the_pairs()
        merchants = await add_connection(
            db, tables, people.merchant, "victim-store", status=tables.IntegrationStatus.DISCONNECTED
        )

        # Into the admin each time (R10-A), where the app is offered the claim of the token kept.
        first = await app.open_app(way_in)
        first_kept = await claim_offered(db)
        second = await app.open_app(way_in)
        kept = await claim_offered(db)

        assert (first.headers["location"], second.headers["location"]) == (APP_IN_THE_ADMIN, APP_IN_THE_ADMIN)
        assert None not in (first_kept, kept)
        assert kept != first_kept
        assert {row.id for row in await integrations(db, tables)} == {merchants, kept}
        assert (await state_of(db, tables, kept)).token == "shpat_pair_2"
        assert (await app.claim(first_kept, people.merchant)).status_code == 404

        claimed = await app.claim(kept, people.merchant)

        assert claimed.json()["integration_id"] == str(merchants)
        after = await state_of(db, tables, merchants)
        assert (after.status, after.token, after.refresh_token) == (
            tables.IntegrationStatus.ACTIVE,
            "shpat_pair_2",
            "shprt_pair_2",
        )

    async def test_signed_in_as_its_owner_it_is_reconnected(self, app, db, tables, people):
        merchants = await add_connection(
            db, tables, people.merchant, "victim-store", status=tables.IntegrationStatus.DISCONNECTED
        )

        response = await app.open_app("install-route", headers=signed_in(people.merchant))

        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        after = await state_of(db, tables, merchants)
        assert (after.status, after.token, after.refresh_token) == (
            tables.IntegrationStatus.ACTIVE,
            NEW_TOKEN,
            NEW_REFRESH,
        )

    @pytest.mark.parametrize("typed", ["victim-store", SHOP])
    async def test_a_paused_connection_gets_the_new_pair_and_stays_paused(self, app, db, tables, people, typed):
        """
        PATCH /integrations/{id} can pause a connection, which stops syncs and price pushes.
        Opening the app set it ACTIVE again; now it keeps the new pair and stays PAUSED.
        """
        merchants = await add_connection(db, tables, people.merchant, typed, status=tables.IntegrationStatus.PAUSED)

        response = await app.open_app("install-route")

        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        after = await state_of(db, tables, merchants)
        assert (after.status, after.token, after.refresh_token) == (
            tables.IntegrationStatus.PAUSED,
            NEW_TOKEN,
            NEW_REFRESH,
        )


async def add_paused_connection_without_a_token(db, tables, user) -> UUID:
    """
    A connection its merchant paused, whose token the token migration took out of use: another
    account's later connection holds the shop's newer pair (BUG-811). The migration leaves a
    PAUSED one PAUSED, with b"revoked" in place of its pair.
    """
    return await add_connection(
        db,
        tables,
        user,
        "victim-store",
        status=tables.IntegrationStatus.PAUSED,
        access_token_encrypted=b"revoked",
        refresh_token_encrypted=None,
        token_expires_at=None,
    )


class TestAConnectionNeverEndsAPause:
    """
    BUG-821: a claim into a connection its merchant had paused set it ACTIVE, and so did a
    reconnect when it held no token. Since BUG-811 a PAUSED one holds none once the token
    migration takes its token out of use. Its syncs and price pushes then started again
    without the merchant asking. A failed code exchange set it to ERROR, which lost the
    pause too. Only the merchant ends a pause (PATCH /integrations/{id}).
    """

    async def test_reconnected_in_its_owners_browser_it_gets_the_pair_and_stays_paused(self, app, db, tables, people):
        merchants = await add_paused_connection_without_a_token(db, tables, people.merchant)

        await app.open_app("callback-without-state", headers=signed_in(people.merchant))

        after = await state_of(db, tables, merchants)
        assert (after.status, after.token, after.refresh_token) == (
            tables.IntegrationStatus.PAUSED,
            NEW_TOKEN,
            NEW_REFRESH,
        )

    async def test_a_claim_into_it_fills_it_and_keeps_the_pause(self, app, db, tables, people):
        merchants = await add_paused_connection_without_a_token(db, tables, people.merchant)

        await app.open_app("install-route")  # nobody signed in: the token waits for a claim
        [waiting] = [row.id for row in await integrations(db, tables) if row.user_id is None]
        claimed = await app.claim(waiting, people.merchant)

        assert claimed.json() == {"ok": True, "integration_id": str(merchants), "status": "paused"}
        assert {row.id for row in await integrations(db, tables)} == {merchants}
        after = await state_of(db, tables, merchants)
        assert (after.status, after.token, after.refresh_token) == (
            tables.IntegrationStatus.PAUSED,
            NEW_TOKEN,
            NEW_REFRESH,
        )

    async def test_a_failed_exchange_keeps_the_pause_and_records_the_failure(self, app, db, tables, people, routes):
        merchants = await add_paused_connection_without_a_token(db, tables, people.merchant)
        app.network.answer("POST", TOKEN_URL, httpx.Response(400, json={"error": "invalid_request"}))

        await app.open_app("callback-without-state", headers=signed_in(people.merchant))

        row = await integration(db, tables, merchants)
        assert (row.status, row.access_token_encrypted) == (tables.IntegrationStatus.PAUSED, b"revoked")
        failures = [*routes.oauth._OAUTH_FAILURES.values(), routes.oauth._OAUTH_FAILURE_DEFAULT]
        assert row.error_message in {message for _reason, message in failures}


class TestAClaimKeepsTheNewerPair:
    async def test_a_token_kept_before_the_merchants_connection_was_renewed(self, app, db, tables, people):
        """
        An integration nobody owns that BUG-807 left behind holds an older pair: since this
        fix opening the app renews the merchant's own connection, and that retired it.
        Confirming its old claim page now links it without putting the retired pair over
        the current one.
        """
        merchants = await add_connection(db, tables, people.merchant, "victim-store")
        left_behind = await add_integration(
            db,
            tables,
            access_token_encrypted=encrypt("shpat_retired"),
            refresh_token_encrypted=encrypt("shprt_retired"),
            token_expires_at=datetime.now(UTC) - timedelta(hours=2),
        )

        claimed = await app.claim(left_behind, people.merchant)

        assert claimed.json() == {"ok": True, "integration_id": str(merchants), "status": "active"}
        assert {row.id for row in await integrations(db, tables)} == {merchants}
        after = await state_of(db, tables, merchants)
        assert (after.status, after.token, after.refresh_token) == (
            tables.IntegrationStatus.ACTIVE,
            CURRENT_TOKEN,
            CURRENT_REFRESH,
        )


class TestTheAppOpenedAgainBeforeTheClaim:
    @pytest.mark.parametrize("embedded", [True, False], ids=["embedded", "direct"])
    async def test_a_first_install_opened_again_ends_on_the_claim_page(self, app, db, tables, people, embedded):
        """
        A first install nobody has claimed yet: opening the app again replaced its token and
        then said the store was connected (embedded), while nothing was connected. It ends
        on the claim now, with the id of the integration holding the new token. Since R10-A
        both end back in the admin, where the exchange offers that claim (it named the
        claim page until then); the first install's id answers 404.
        """
        app.number_the_pairs()
        host = {"host": HOST} if embedded else {}
        first = await app.complete(state=await app.install(), **host)
        first_kept = await claim_offered(db)
        second = await app.complete(state=await app.install(), **host)

        assert (first.headers["location"], second.headers["location"]) == (APP_IN_THE_ADMIN, APP_IN_THE_ADMIN)
        offered = await claim_offered(db)
        [row] = await integrations(db, tables)
        assert offered == row.id
        assert first_kept is not None and first_kept != row.id
        assert (await app.claim(first_kept, people.merchant)).status_code == 404
        state = await state_of(db, tables, row.id)
        assert (state.user_id, state.status, state.token) == (
            None,
            tables.IntegrationStatus.DISCONNECTED,
            "shpat_pair_2",
        )

    async def test_an_install_in_progress_is_left_to_complete(self, app, db, tables, people):
        """
        The cleanup takes only integrations holding a token: an integration nobody owns that
        waits for its own callback (the install route stored its state there until 2026-12-23) is
        not touched by another exchange of the shop, and completes afterwards.
        """
        app.number_the_pairs()
        state = "s.stored-by-the-install-route-before-2026-12-23"
        stub = await add_integration(db, tables, oauth_state=state)
        merchants = await add_connection(db, tables, people.merchant, "victim-store")

        await app.open_app("callback-without-state")  # renews the merchant's connection
        response = await app.complete(state=state, host=HOST)

        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        assert {row.id for row in await integrations(db, tables)} == {stub, merchants}
        assert (await state_of(db, tables, stub)).token == "shpat_pair_2"

    async def test_the_install_route_waits_for_no_callback(self, app, lock_keys):
        """It took the shop's lock while it wrote to an integration that a running callback may replace (BUG-813)."""
        await app.install()

        assert lock_keys == []


class TestAReconnectLeftUnfinished:
    """
    /oauth/init emptied the token of the integration it reconnected. When the merchant then
    did not finish (cancelled at Shopify, or the exchange failed), nothing recorded any more
    that the merchant's connection held the shop's newest pair, and opening the app gave the
    token to another account's older connection. The integration keeps its token until a
    new one replaces it.
    """

    @pytest.mark.parametrize("way_in", ["install-route", "callback-without-state"])
    async def test_opening_the_app_afterwards_renews_the_merchants_connection(self, app, db, tables, people, way_in):
        merchants = await add_connection(db, tables, people.merchant, SHOP, status=tables.IntegrationStatus.ERROR)
        others = await add_others_connection(db, tables, people.other, "victim-store", tables.IntegrationStatus.ERROR)
        before = await state_of(db, tables, others)

        reconnect = await app.init(people.merchant, SHOP)  # Reconnect, then cancelled at Shopify
        response = await app.open_app(way_in)

        assert reconnect.status_code == 200, reconnect.text
        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        after = await state_of(db, tables, merchants)
        assert (after.status, after.token, after.refresh_token) == (
            tables.IntegrationStatus.ACTIVE,
            NEW_TOKEN,
            NEW_REFRESH,
        )
        assert await state_of(db, tables, others) == before

    async def test_a_disconnected_connection_still_keeps_the_older_link_out(self, app, db, tables, people):
        """Connect pressed on a store the merchant had disconnected, and not finished."""
        merchants = await add_connection(
            db, tables, people.merchant, f"https://{SHOP}", status=tables.IntegrationStatus.DISCONNECTED
        )
        others = await add_others_connection(db, tables, people.other, "victim-store", tables.IntegrationStatus.ERROR)
        before = await state_of(db, tables, others)

        assert (await app.init(people.merchant, f"https://{SHOP}")).status_code == 200
        response = await app.open_app("install-route")

        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        assert (await state_of(db, tables, await claim_offered(db))).token == NEW_TOKEN  # kept for a claim
        assert await state_of(db, tables, others) == before
        assert (await state_of(db, tables, merchants)).token == CURRENT_TOKEN

    async def test_a_failed_reconnect_leaves_the_integration_as_it_was(self, app, db, tables, people):
        """Its status, token and message stay, so its card still offers Reconnect; only the state is used up."""
        message = "Stored credentials are invalid. Please reconnect."
        merchants = await add_connection(
            db, tables, people.merchant, "victim-store", status=tables.IntegrationStatus.ERROR, error_message=message
        )
        state = (await app.init(people.merchant, "victim-store")).json()["state"]
        app.network.answer("POST", TOKEN_URL, httpx.Response(400, json={"error": "invalid_request"}))

        response = await app.complete(state=state, headers=signed_in(people.merchant))

        assert location(response).query["error"] == "oauth_failed"
        row = await integration(db, tables, merchants)
        assert (row.status, row.error_message, row.oauth_state) == (tables.IntegrationStatus.ERROR, message, None)
        assert decrypt(row.access_token_encrypted) == CURRENT_TOKEN


class TestTheClaimChoosesTheMerchantsConnection:
    async def test_the_one_the_product_links_hang_on_before_a_start_left_unfinished(self, app, db, tables, people):
        """
        A connection the merchant disconnected, holding a token and the product links, and
        another one typed differently before BUG-807's fix and never completed, changed
        since. Opening the app keeps the token for a claim. The claim filled the start left
        unfinished, ACTIVE without product links, while the links stayed with the
        disconnected one, which no sync and no price push reads.
        """
        linked = await add_connection(
            db, tables, people.merchant, "victim-store", status=tables.IntegrationStatus.DISCONNECTED
        )
        unfinished = await add_integration(db, tables, user_id=people.merchant.id, store_url=SHOP)
        await touch(db, tables, unfinished)

        opened = await app.open_app("install-route")
        claimed = await app.claim(await claim_offered(db), people.merchant)  # the claim the app is offered

        assert opened.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        assert claimed.json()["integration_id"] == str(linked)
        after = await state_of(db, tables, linked)
        assert (after.status, after.token) == (tables.IntegrationStatus.ACTIVE, NEW_TOKEN)
        assert (await state_of(db, tables, unfinished)).token == b"pending"

    async def test_a_claim_takes_the_lock_of_the_shop(self, app, db, tables, people, lock_keys):
        waiting = await add_integration(db, tables, access_token_encrypted=encrypt(NEW_TOKEN))

        assert (await app.claim(waiting, people.merchant)).status_code == 200
        assert lock_keys == [crc32(f"shopify:{SHOP}".encode()) & 0x7FFFFFFF]

    async def test_a_callback_that_replaced_the_token_meanwhile_is_waited_for(
        self, app, db, tables, people, routes, session_factory, monkeypatch
    ):
        """
        The merchant confirms the claim page while the app is being opened in another window,
        whose callback holds the shop's lock and replaces the integration waiting for the
        claim. The claim waits for the lock, then reads the integration again: it is gone, so
        the claim answers 404 and changes nothing. It used to copy the pair it had read before,
        which that exchange retired, into the merchant's connection, and then failed to delete
        an integration that was no longer there.
        """
        merchants = await add_connection(
            db, tables, people.merchant, "victim-store", status=tables.IntegrationStatus.DISCONNECTED
        )
        waiting = await add_integration(
            db,
            tables,
            access_token_encrypted=encrypt("shpat_retired_meanwhile"),
            token_expires_at=datetime.now(UTC) + timedelta(minutes=55),
        )
        before = await state_of(db, tables, merchants)
        take_the_lock = routes.oauth._take_the_lock_of_its_shop

        async def granted_once_the_callback_committed(session, integration):
            await take_the_lock(session, integration)
            async with session_factory() as callback:
                row = (
                    await callback.execute(select(tables.Integration).where(tables.Integration.id == waiting))
                ).scalar_one()
                await callback.delete(row)
                await callback.commit()

        monkeypatch.setattr(routes.oauth, "_take_the_lock_of_its_shop", granted_once_the_callback_committed)

        response = await app.claim(waiting, people.merchant)

        assert response.status_code == 404
        assert await state_of(db, tables, merchants) == before


# ---------------------------------------------------------------------------
# POST /oauth/init finds the user's own connection however it was typed
# ---------------------------------------------------------------------------


class TestOAuthInitFindsTheUsersOwnConnection:
    @pytest.mark.parametrize(
        ("stored", "typed"),
        [("victim-store", SHOP), (SHOP, "victim-store"), (f"https://{SHOP}", "Victim-Store")],
    )
    async def test_a_reconnect_in_another_spelling_reuses_the_integration(self, app, db, tables, people, stored, typed):
        existing = await add_connection(db, tables, people.merchant, stored, status=tables.IntegrationStatus.ERROR)
        product = tables.Product(user_id=people.merchant.id, name="Widget", sku="W-1")
        db.add(product)
        await db.commit()
        db.add(tables.ProductIntegrationLink(product_id=product.id, integration_id=existing, external_product_id="1"))
        await db.commit()

        response = await app.init(people.merchant, typed)

        assert response.status_code == 200, response.text
        [row] = await integrations(db, tables)  # no second integration of the shop
        assert (row.id, row.status, row.oauth_state, row.store_url) == (
            existing,
            tables.IntegrationStatus.ERROR,  # until the new token arrives (third review)
            response.json()["state"],
            typed.lower(),
        )
        assert decrypt(row.access_token_encrypted) == CURRENT_TOKEN
        db.expire_all()
        [link] = (await db.execute(select(tables.ProductIntegrationLink))).scalars().all()
        assert link.integration_id == existing

    async def test_a_store_connected_in_another_spelling_is_already_connected(self, app, db, tables, people):
        existing = await add_connection(db, tables, people.merchant, "victim-store")

        response = await app.init(people.merchant, f"https://{SHOP}")

        assert response.status_code == 400
        assert response.json()["detail"] == "This store is already connected"
        [row] = await integrations(db, tables)
        assert (row.id, row.status, row.oauth_state) == (existing, tables.IntegrationStatus.ACTIVE, None)
        assert decrypt(row.access_token_encrypted) == CURRENT_TOKEN

    async def test_the_reconnect_button_reconnects_its_own_integration(self, app, db, tables, people):
        """
        IntegrationCard's Reconnect sends its integration's own store_url. Here the account
        has a second connection of the shop, typed another way before this fix, that holds
        a token. choose_shop_integration ranks that one first: it was reconnected instead
        (its token emptied), and the one the merchant clicked stayed in ERROR for good.
        """
        clicked = await add_integration(
            db,
            tables,
            user_id=people.merchant.id,
            store_url="victim-store",
            status=tables.IntegrationStatus.ERROR,
            error_message="The connection failed",
        )
        sibling = await add_connection(
            db, tables, people.merchant, f"https://{SHOP}", status=tables.IntegrationStatus.DISCONNECTED
        )
        await touch(db, tables, sibling)
        before = await state_of(db, tables, sibling)

        response = await app.init(people.merchant, "victim-store")

        assert response.status_code == 200, response.text
        row = await state_of(db, tables, clicked)
        assert (row.status, row.oauth_state, row.token) == (
            tables.IntegrationStatus.DISCONNECTED,
            response.json()["state"],
            b"pending",
        )
        assert await state_of(db, tables, sibling) == before

    @pytest.mark.parametrize("working", ["active", "paused"])
    async def test_it_does_so_while_another_of_the_users_connections_works(self, app, db, tables, people, working):
        """Not "This store is already connected": that answer is for a spelling with no integration of its own."""
        clicked = await add_integration(
            db, tables, user_id=people.merchant.id, store_url="victim-store", status=tables.IntegrationStatus.ERROR
        )
        sibling = await add_connection(db, tables, people.merchant, SHOP, status=tables.IntegrationStatus(working))
        before = await state_of(db, tables, sibling)

        response = await app.init(people.merchant, "victim-store")

        assert response.status_code == 200, response.text
        assert (await state_of(db, tables, clicked)).oauth_state == response.json()["state"]
        assert await state_of(db, tables, sibling) == before

    async def test_a_start_left_unfinished_does_not_come_first_for_being_typed_alike(self, app, db, tables, people):
        """
        Typed the same way, but never completed: the merchant's connection in another
        spelling, which holds the token and the product links, is the one restarted.
        """
        unfinished = await add_integration(db, tables, user_id=people.merchant.id, store_url="victim-store")
        linked = await add_connection(
            db, tables, people.merchant, f"https://{SHOP}", status=tables.IntegrationStatus.DISCONNECTED
        )
        before = await state_of(db, tables, unfinished)

        response = await app.init(people.merchant, "victim-store")

        assert response.status_code == 200, response.text
        assert (await state_of(db, tables, linked)).oauth_state == response.json()["state"]
        assert await state_of(db, tables, unfinished) == before

    async def test_a_connection_whose_token_an_uninstall_revoked_still_comes_first(self, app, db, tables, people):
        """Completed once (the scopes stay when the uninstall writes b"revoked"): not a start left unfinished."""
        revoked = await add_integration(
            db,
            tables,
            user_id=people.merchant.id,
            store_url="victim-store",
            access_token_encrypted=b"revoked",
            scopes=["read_products", "write_products"],
        )
        unfinished = await add_integration(db, tables, user_id=people.merchant.id, store_url=f"https://{SHOP}")
        await touch(db, tables, unfinished)

        response = await app.init(people.merchant, "victim-store")

        assert response.status_code == 200, response.text
        assert (await state_of(db, tables, revoked)).oauth_state == response.json()["state"]
        assert (await state_of(db, tables, unfinished)).oauth_state is None

    async def test_next_to_a_working_connection_such_a_start_is_already_connected(self, app, db, tables, people):
        await add_integration(db, tables, user_id=people.merchant.id, store_url="victim-store")
        await add_connection(db, tables, people.merchant, f"https://{SHOP}")

        response = await app.init(people.merchant, "victim-store")

        assert response.status_code == 400
        assert response.json()["detail"] == "This store is already connected"

    async def test_typed_a_third_way_a_working_connection_is_already_connected(self, app, db, tables, people):
        """The one in ERROR is stored first: taking the first of the user's integrations would reconnect it."""
        await add_connection(db, tables, people.merchant, "victim-store", status=tables.IntegrationStatus.ERROR)
        await add_connection(db, tables, people.merchant, f"https://{SHOP}")

        response = await app.init(people.merchant, SHOP)

        assert response.status_code == 400
        assert response.json()["detail"] == "This store is already connected"

    async def test_typed_a_third_way_the_one_holding_a_token_is_restarted(self, app, db, tables, people):
        """Stored last: taking the first of the user's integrations would restart the start left unfinished."""
        unfinished = await add_integration(db, tables, user_id=people.merchant.id, store_url="victim-store")
        holding = await add_connection(
            db, tables, people.merchant, f"https://{SHOP}", status=tables.IntegrationStatus.DISCONNECTED
        )

        response = await app.init(people.merchant, SHOP)

        assert response.status_code == 200, response.text
        assert (await state_of(db, tables, holding)).oauth_state == response.json()["state"]
        assert (await state_of(db, tables, unfinished)).oauth_state is None

    async def test_another_accounts_connection_of_the_shop_is_left_alone(self, app, db, tables, people):
        others = await add_connection(db, tables, people.other, "victim-store")

        response = await app.init(people.merchant, SHOP)

        assert response.status_code == 200, response.text
        rows = await integrations(db, tables)
        [started] = [row for row in rows if row.id != others]
        assert (started.user_id, started.store_url, started.oauth_state) == (
            people.merchant.id,
            SHOP,
            response.json()["state"],
        )
        untouched = await integration(db, tables, others)
        assert (untouched.status, untouched.oauth_state) == (tables.IntegrationStatus.ACTIVE, None)
        assert decrypt(untouched.access_token_encrypted) == CURRENT_TOKEN

    async def test_every_spelling_takes_the_lock_of_the_shop(self, app, db, tables, people, lock_keys):
        """The key of the callback and of the token manager, so these serialise with them too."""
        for user, typed in [(people.merchant, "victim-store"), (people.other, f"https://{SHOP}")]:
            assert (await app.init(user, typed)).status_code == 200
        await app.complete(host=HOST)

        shop_key = crc32(f"shopify:{SHOP}".encode()) & 0x7FFFFFFF
        assert lock_keys == [shop_key] * 3
        assert importlib.import_module("services.integration.token_manager").shop_lock_key("victim-store") == shop_key


# ---------------------------------------------------------------------------
# The lookup itself
# ---------------------------------------------------------------------------


class TestTheLookup:
    @pytest.fixture
    def lookup(self):
        return importlib.import_module("services.integration.shop_integrations")

    async def test_every_spelling_of_the_shop_and_nothing_else(self, lookup, db, tables, case_sensitive_like):
        found = {await add_integration(db, tables, store_url=address) for address in TYPED}
        for address in NOT_THIS_SHOP:
            await add_integration(db, tables, store_url=address)
        await add_integration(db, tables, platform=tables.EcommercePlatform.WOOCOMMERCE, store_url=SHOP)

        rows = await lookup.shopify_integrations_of_shop(db, SHOP)

        assert {row.id for row in rows} == found

    async def test_one_accounts_integrations(self, lookup, db, tables, people):
        merchants = await add_integration(db, tables, user_id=people.merchant.id, store_url="victim-store")
        await add_integration(db, tables, user_id=people.other.id, store_url=SHOP)
        await add_integration(db, tables, store_url=f"https://{SHOP}")

        rows = await lookup.shopify_integrations_of_shop(db, SHOP, user_id=people.merchant.id)

        assert [row.id for row in rows] == [merchants]

    @pytest.mark.parametrize(
        "name",
        [
            # Every one of these addresses starts with the name, after a scheme or nothing.
            "victim-store",
            # "http" begins "http://": a bare pattern alone would read every address stored
            # with a scheme. The bare pattern leaves those to the scheme ones.
            "http",
        ],
    )
    async def test_only_addresses_that_start_with_the_name_are_read(
        self, lookup, db, tables, monkeypatch, case_sensitive_like, name
    ):
        """
        The query narrows what is read and is_store_url_of_shop decides, so the set found
        cannot show what was read. Read: addresses that start with the name, after
        http:// or https:// or nothing, in any letter case and after spaces (lower(),
        trim()).
        """
        starting_with_the_name, others = ROWS_READ[name]
        for address in starting_with_the_name + others:
            await add_integration(db, tables, store_url=address)
        read = []

        def is_store_url_of_shop(store_url, shop, real=lookup.is_store_url_of_shop):
            read.append(store_url)
            return real(store_url, shop)

        monkeypatch.setattr(lookup, "is_store_url_of_shop", is_store_url_of_shop)

        await lookup.shopify_integrations_of_shop(db, f"{name}.myshopify.com")

        assert sorted(read) == sorted(starting_with_the_name)

    @pytest.mark.parametrize("name", ["h", "ht", "http", "https"])
    async def test_a_store_name_that_starts_like_a_scheme(self, lookup, db, tables, case_sensitive_like, name):
        """
        Only this shop's addresses are found, although the name begins like a scheme. What
        the narrowing reads for such a name is checked by
        test_only_addresses_that_start_with_the_name_are_read[http].
        """
        shop = f"{name}.myshopify.com"
        found = {
            await add_integration(db, tables, store_url=address)
            for address in [name, shop, f"https://{shop}", f"http://{name}"]
        }
        for address in [f"https://{SHOP}", f"http://{SHOP}", "https://victim-store", f"{name}x", f"https://{name}x"]:
            await add_integration(db, tables, store_url=address)

        rows = await lookup.shopify_integrations_of_shop(db, shop)

        assert {row.id for row in rows} == found

    @pytest.mark.parametrize("value", ["victim-store", f"https://{SHOP}", "%", "_ictim-store.myshopify.com", ""])
    async def test_anything_but_a_shop_host_reads_nothing(self, lookup, db, tables, sqlite, value):
        await add_integration(db, tables, store_url=SHOP)
        sqlite.statements.clear()

        assert await lookup.shopify_integrations_of_shop(db, value) == []
        assert sqlite.statements == []

    @pytest.mark.parametrize(
        ("stored", "expected"),
        [*((address, True) for address in TYPED), *((address, False) for address in NOT_THIS_SHOP), (None, False)],
    )
    def test_is_store_url_of_shop(self, lookup, stored, expected):
        assert lookup.is_store_url_of_shop(stored, SHOP) is expected
