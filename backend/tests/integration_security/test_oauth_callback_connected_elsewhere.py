"""
BUG-814: a connection that could only take the store away from the account using it is refused
before the code is exchanged.

Anyone signed in can start a connection for any shop name (POST /oauth/init) and pass its
authorize link on. When the shop's staff followed another account's link, the callback
exchanged the code first and decided afterwards. That account got nothing: the token waited for
a claim. But Shopify keeps one current pair per app and shop, so the exchange had retired the
pair of the merchant who was using the app, and their connection asked for a reconnect within
the hour.

Now the callback decides first. It refuses, without a request to Shopify, a connection started
in the app when its owner is not signed in in this browser and another account's (or the same
account's other) integration of the shop is the one that may have the shop's token without a
session. The state is used up, and the browser lands on the integrations page with a message.
In every other case the callback goes on as before.

Real routes, real services, a real AsyncSession on SQLite, the network replaced (see
conftest.py). Application modules are imported inside fixtures and tests (conftest.py says why).
"""

import importlib
import logging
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
INIT = "/api/v1/integrations/oauth/init"

FRONTEND_URL = "https://app.actualprice.test"  # conftest.FRONTEND_URL
APP_IN_THE_ADMIN = "https://admin.shopify.com/store/victim-store/apps/test-client-id"  # conftest.CLIENT_ID

SHOP = "victim-store.myshopify.com"
OTHER_SHOP = "victim-store-2.myshopify.com"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
CODE = "c0de4the5hop1ssued8y5hopify"
NEW_TOKEN = "shpat_the_pair_of_this_exchange"

# What the merchant reads (the integrations page shows `message` in a toast).
CONNECTED_ELSEWHERE = {
    "error": "oauth_failed",
    "message": (
        "This store is already connected to ActualPrice. If you are not signed in, sign in and start again. If you "
        "are, disconnect the store first in the ActualPrice account that uses it: opening ActualPrice in your "
        "Shopify admin brings you to that account."
    ),
    "reason": "connected_elsewhere",
    "platform": "shopify",
}


def signed_in(user) -> dict[str, str]:
    """The request headers of a browser signed in as `user`: the httpOnly cookie login sets."""
    token = importlib.import_module("core.security").create_access_token({"sub": str(user.id)})
    return {"Cookie": f"ssp_access_token={token}"}


def encrypt(plaintext: str) -> bytes:
    return importlib.import_module("core.encryption").encrypt_token(plaintext)


async def rows(db, tables) -> dict[UUID, SimpleNamespace]:
    """Every integration as it is now: all its columns, the tokens decrypted (plain values, not ORM objects)."""
    decrypt = importlib.import_module("core.encryption").decrypt_token

    def plain(value):
        return decrypt(value) if isinstance(value, bytes) and value not in (b"", b"pending", b"revoked") else value

    db.expire_all()
    found = (await db.execute(select(tables.Integration))).scalars().all()
    names = tables.Integration.__table__.c.keys()
    return {row.id: SimpleNamespace(**{name: plain(getattr(row, name)) for name in names}) for row in found}


def location(response) -> SimpleNamespace:
    assert response.status_code == 302, response.text
    parts = urlsplit(response.headers["location"])
    return SimpleNamespace(page=f"{parts.scheme}://{parts.netloc}{parts.path}", query=dict(parse_qsl(parts.query)))


@pytest_asyncio.fixture
async def people(db, tables):
    """The merchant whose store it is, and another signed-in account (plain values, not rows)."""

    async def account(name):
        user = tables.User(email=f"{name}@example.test", hashed_password="not-used-here", is_active=True)
        db.add(user)
        await db.commit()
        return SimpleNamespace(id=user.id)

    return SimpleNamespace(merchant=await account("merchant"), other=await account("other"))


@pytest.fixture
def connection(db, tables):
    """connection(user, status=.., **fields): a connection of the shop that completed OAuth, its pair 40 minutes from expiry."""

    async def add(user, *, status="ACTIVE", expires_in=timedelta(minutes=40), **fields) -> UUID:
        values = {
            "user_id": None if user is None else user.id,
            "platform": tables.EcommercePlatform.SHOPIFY,
            "store_url": SHOP,
            "status": tables.IntegrationStatus[status],
            "access_token_encrypted": encrypt("shpat_the_current_pair"),
            "refresh_token_encrypted": encrypt("shprt_the_current_pair"),
            "token_expires_at": None if expires_in is None else datetime.now(UTC) + expires_in,
            "scopes": ["read_products"],
            **fields,
        }
        row = tables.Integration(**values)
        db.add(row)
        await db.commit()
        return row.id

    return add


@pytest.fixture
def app(make_app, routes, network, session_factory, signed, db, tables):
    """The OAuth routes; Shopify would answer a code exchange with a new expiring pair."""
    pair = {"access_token": NEW_TOKEN, "scope": "read_products", "expires_in": 3600}
    pair.update(refresh_token="shprt_the_pair_of_this_exchange", refresh_token_expires_in=7776000)
    webhook = {"webhookSubscription": {"id": "gid://shopify/W/1"}, "userErrors": []}
    network.answer("POST", TOKEN_URL, httpx.Response(200, json=pair))
    network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"data": {"webhookSubscriptionCreate": webhook}}))
    client = make_app(routes.oauth, session=session_factory)

    async def start(user, store_url="victim-store") -> SimpleNamespace:
        """POST /oauth/init as `user`: the integration it starts (or reconnects) and the state of its link."""
        response = await client.post(
            INIT, json={"platform": "shopify", "store_url": store_url}, headers=signed_in(user)
        )
        assert response.status_code == 200, response.text
        state = response.json()["state"]
        [integration_id] = [row_id for row_id, row in (await rows(db, tables)).items() if row.oauth_state == state]
        return SimpleNamespace(state=state, id=integration_id)

    async def authorize(state, headers=None):
        """The shop's staff approve the app on Shopify's page, which sends their browser to the callback."""
        query = {"code": CODE, "shop": SHOP, "timestamp": str(int(time.time())), "state": state}
        return await client.get(CALLBACK, params=signed(query), headers=headers or {})

    return SimpleNamespace(client=client, start=start, authorize=authorize, network=network)


class TestAnotherAccountsLinkToAStoreInUse:
    """The merchant uses the app. Their staff follow the authorize link of a connection another account started."""

    @pytest.fixture(params=["nobody", "merchant"])
    def browser(self, request, people):
        """Who is signed in in the browser that follows the link: nobody, or the merchant."""
        return signed_in(people.merchant) if request.param == "merchant" else {}

    async def test_the_merchants_connection_stays_as_it_is(self, app, db, tables, people, connection, browser):
        merchants = await connection(people.merchant)
        started = await app.start(people.other)
        before = await rows(db, tables)

        response = await app.authorize(started.state, browser)

        where = location(response)
        assert (where.page, where.query) == (f"{FRONTEND_URL}/integrations", CONNECTED_ELSEWHERE)
        assert app.network.requests == []  # the code was not exchanged: the merchant's pair is still the current one
        after = await rows(db, tables)
        assert set(after) == {merchants, started.id}  # and no token waits for a claim
        assert after[merchants] == before[merchants]
        # The other account's integration lost its state, and nothing else but the time of that change.
        changed = {
            name for name in vars(after[started.id]) if vars(after[started.id])[name] != vars(before[started.id])[name]
        }
        assert changed <= {"oauth_state", "updated_at"}
        assert after[started.id].oauth_state is None

    async def test_the_link_works_once(self, app, db, tables, people, connection, browser):
        await connection(people.merchant)
        started = await app.start(people.other)
        await app.authorize(started.state, browser)

        again = await app.authorize(started.state, browser)

        assert (again.status_code, again.json()) == (400, {"detail": "Invalid OAuth state parameter"})
        assert app.network.requests == []

    @pytest.mark.parametrize("status", ["ACTIVE", "ERROR", "PAUSED"])
    @pytest.mark.parametrize("typed", [SHOP, "victim-store", f"https://{SHOP}"])
    async def test_whatever_its_status_and_spelling(self, app, people, connection, status, typed):
        await connection(people.merchant, status=status, store_url=typed)
        started = await app.start(people.other)

        response = await app.authorize(started.state)

        assert location(response).query["reason"] == "connected_elsewhere"
        assert app.network.requests == []

    async def test_a_disconnected_connection_of_the_other_account_too(self, app, db, tables, people, connection):
        """That account used the store once and disconnected it: its reconnect link is no different."""
        others = await connection(people.other, status="DISCONNECTED", expires_in=timedelta(minutes=-20))
        await connection(people.merchant)
        started = await app.start(people.other, SHOP)
        assert started.id == others

        response = await app.authorize(started.state)

        assert location(response).query["reason"] == "connected_elsewhere"
        assert app.network.requests == []
        assert (await rows(db, tables))[others].status == tables.IntegrationStatus.DISCONNECTED

    async def test_the_refusal_is_logged_without_the_state(self, app, people, connection, caplog, routes):
        caplog.set_level(logging.INFO, logger=routes.oauth.logger.name)
        await connection(people.merchant)
        started = await app.start(people.other)

        await app.authorize(started.state)

        lines = [record.getMessage() for record in caplog.records if record.name == routes.oauth.logger.name]
        [line] = [line for line in lines if "before the code exchange" in line]
        assert str(started.id) in line
        assert all(secret not in line for secret in (started.state, CODE))


class TestTheSameAccountsOtherConnection:
    """One account, the store connected twice in two spellings: the exchange would retire the working one's pair too."""

    async def test_without_the_session_the_working_one_stays(self, app, db, tables, people, connection):
        working = await connection(people.merchant)
        disconnected = await connection(
            people.merchant, store_url="victim-store", status="DISCONNECTED", expires_in=timedelta(minutes=-20)
        )
        started = await app.start(people.merchant, "victim-store")  # the card's Reconnect
        assert started.id == disconnected
        before = await rows(db, tables)

        response = await app.authorize(started.state)

        assert location(response).query["reason"] == "connected_elsewhere"
        assert app.network.requests == []
        assert (await rows(db, tables))[working] == before[working]

    async def test_signed_in_it_is_reconnected_as_before(self, app, db, tables, people, connection):
        await connection(people.merchant)
        disconnected = await connection(
            people.merchant, store_url="victim-store", status="DISCONNECTED", expires_in=timedelta(minutes=-20)
        )
        started = await app.start(people.merchant, "victim-store")

        response = await app.authorize(started.state, signed_in(people.merchant))

        assert location(response).query["connected"] == "true"
        row = (await rows(db, tables))[disconnected]
        assert (row.status, row.access_token_encrypted) == (tables.IntegrationStatus.ACTIVE, NEW_TOKEN)


class TestConnectionsThatGoOnAsBefore:
    """Every condition of the refusal, missing in turn."""

    async def assert_exchanged_and_kept_for_a_claim(self, app, db, tables, response, started) -> None:
        where = location(response)
        assert where.page == f"{FRONTEND_URL}/integrations/claim"
        assert app.network.sent.count(("POST", TOKEN_URL)) == 1
        after = await rows(db, tables)
        assert after[UUID(where.query["integration_id"])].access_token_encrypted == NEW_TOKEN
        assert after[started.id].access_token_encrypted != NEW_TOKEN

    async def test_signed_in_as_the_account_that_started_it(self, app, db, tables, people, connection):
        """The shop's staff connect it to that account, in that account's browser: the store changes hands."""
        await connection(people.merchant)
        started = await app.start(people.other)

        response = await app.authorize(started.state, signed_in(people.other))

        assert location(response).query["connected"] == "true"
        row = (await rows(db, tables))[started.id]
        assert (row.status, row.access_token_encrypted) == (tables.IntegrationStatus.ACTIVE, NEW_TOKEN)

    async def test_the_merchants_own_reconnect_without_the_session(self, app, db, tables, people, connection):
        """The integration may have the token without a session: it is the one in use."""
        merchants = await connection(people.merchant, status="ERROR")
        started = await app.start(people.merchant, SHOP)
        assert started.id == merchants

        response = await app.authorize(started.state)

        assert location(response).query["connected"] == "true"
        row = (await rows(db, tables))[merchants]
        assert (row.status, row.access_token_encrypted) == (tables.IntegrationStatus.ACTIVE, NEW_TOKEN)

    async def test_no_other_integration_of_the_shop(self, app, db, tables, people):
        started = await app.start(people.other)

        response = await app.authorize(started.state)

        await self.assert_exchanged_and_kept_for_a_claim(app, db, tables, response, started)

    @pytest.mark.parametrize(
        "fields",
        [
            pytest.param({"status": "DISCONNECTED"}, id="disconnected"),
            pytest.param({"access_token_encrypted": b"pending", "status": "DISCONNECTED"}, id="never-completed"),
            pytest.param({"access_token_encrypted": b"revoked", "status": "ERROR"}, id="uninstalled"),
            pytest.param({"store_url": OTHER_SHOP}, id="another-shops"),
        ],
    )
    async def test_the_merchants_integration_is_not_in_use(self, app, db, tables, people, connection, fields):
        await connection(people.merchant, **fields)
        started = await app.start(people.other)

        response = await app.authorize(started.state)

        await self.assert_exchanged_and_kept_for_a_claim(app, db, tables, response, started)

    async def test_the_other_integration_waits_for_a_claim(self, app, db, tables, people, connection):
        """Nobody uses it yet: its token is replaced, as when the app is opened again."""
        waiting = await connection(None, status="DISCONNECTED")
        started = await app.start(people.other)

        response = await app.authorize(started.state)

        await self.assert_exchanged_and_kept_for_a_claim(app, db, tables, response, started)
        assert waiting not in await rows(db, tables)

    async def test_two_other_connections_that_cannot_be_ordered(self, app, db, tables, people, connection):
        """Two accounts with non-expiring tokens: neither is known to be the store's current connection."""
        third = tables.User(email="third@example.test", hashed_password="not-used-here", is_active=True)
        db.add(third)
        await db.commit()
        await connection(people.merchant, expires_in=None)
        await connection(third, expires_in=None, store_url="victim-store")
        started = await app.start(people.other)

        response = await app.authorize(started.state)

        await self.assert_exchanged_and_kept_for_a_claim(app, db, tables, response, started)

    async def test_an_install_started_before_the_states_were_signed(self, app, db, tables, people, connection):
        """
        Shopify started it (an "s." state an install route stored in the other account's
        integration before 2026-12-23): the browser belongs in the admin, where the refusal's
        page does not exist.
        """
        await connection(people.merchant)
        started = await app.start(people.other)
        row = await db.get(tables.Integration, started.id)
        row.oauth_state = "s.an-install-in-progress"
        await db.commit()

        response = await app.authorize("s.an-install-in-progress")

        assert (response.status_code, response.headers["location"]) == (302, APP_IN_THE_ADMIN)
        assert app.network.sent.count(("POST", TOKEN_URL)) == 1

    async def test_an_install_started_before_the_states_had_a_prefix(self, app, db, tables, people, connection):
        """
        The install route's own integration, which nobody owns, with a state like /oauth/init's
        (before 2026-12-21). Nobody has to sign in for it: whoever is signed in, it completes.
        """
        await connection(people.merchant)
        installing = await connection(
            None,
            status="DISCONNECTED",
            access_token_encrypted=b"pending",
            refresh_token_encrypted=None,
            token_expires_at=None,
            oauth_state="the-state-of-an-older-install",
        )

        await app.authorize("the-state-of-an-older-install", signed_in(people.other))

        assert app.network.sent.count(("POST", TOKEN_URL)) == 1
        assert (await rows(db, tables))[installing].access_token_encrypted == NEW_TOKEN
