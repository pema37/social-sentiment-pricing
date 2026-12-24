"""
BUG-822, the OAuth callback: what the merchant changes while the callback waits for Shopify holds.

The callback reads the integration, sends the code to Shopify, and decides with the answer. It
decided by the status it had read before the wait. PATCH and DELETE /integrations/{id} do not
wait for the shop's lock, so a pause set in those seconds was written over (ACTIVE, or ERROR
after a failed exchange), a disconnect did not keep the new token out, and an integration
deleted in the meantime made the callback answer 500. And a health check that found the old
token refused in those seconds left the integration in ERROR beside its new token.

Now the status and the error message are read again, under the row's lock, before anything is
decided or written.

Real routes, real services, a real AsyncSession on SQLite, the network replaced (see
conftest.py). The change is committed by another session after Shopify has answered and before
the callback goes on. SQLite ignores row locks: the last test looks at the statement itself.
Application modules are imported inside fixtures and tests (conftest.py says why).
"""

import importlib
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, event, update
from sqlalchemy.dialects import postgresql
from sqlmodel import select

CALLBACK = "/api/v1/integrations/oauth/callback"
INIT = "/api/v1/integrations/oauth/init"

FRONTEND_URL = "https://app.actualprice.test"  # conftest.FRONTEND_URL
APP_IN_THE_ADMIN = "https://admin.shopify.com/store/victim-store/apps/test-client-id"  # conftest.CLIENT_ID

SHOP = "victim-store.myshopify.com"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
CODE = "c0de4the5hop1ssued8y5hopify"
OLD_TOKEN = "shpat_the_token_the_merchant_had"
NEW_TOKEN = "shpat_the_pair_of_this_exchange"

NOT_CONNECTED = {
    "error": "oauth_failed",
    "message": "Could not finish connecting the store. Please try again.",
    "reason": "connection_failed",
    "platform": "shopify",
}

EXCHANGES = ["accepted", "refused"]


def signed_in(user) -> dict[str, str]:
    """The request headers of a browser signed in as `user`: the httpOnly cookie login sets."""
    token = importlib.import_module("core.security").create_access_token({"sub": str(user.id)})
    return {"Cookie": f"ssp_access_token={token}"}


def encrypt(plaintext: str) -> bytes:
    return importlib.import_module("core.encryption").encrypt_token(plaintext)


async def rows(db, tables) -> dict[UUID, SimpleNamespace]:
    """Every integration as it is now: the columns these tests look at, the token decrypted (plain values)."""
    decrypt = importlib.import_module("core.encryption").decrypt_token

    def plain(value):
        return decrypt(value) if value not in (b"", b"pending", b"revoked") else value

    db.expire_all()
    found = (await db.execute(select(tables.Integration))).scalars().all()
    return {
        row.id: SimpleNamespace(
            user_id=row.user_id,
            status=row.status,
            token=plain(row.access_token_encrypted),
            error_message=row.error_message,
        )
        for row in found
    }


@pytest_asyncio.fixture
async def merchant(db, tables):
    user = tables.User(email="merchant@example.test", hashed_password="not-used-here", is_active=True)
    db.add(user)
    await db.commit()
    return SimpleNamespace(id=user.id)


@pytest.fixture
def connection(db, tables, merchant):
    """connection(status, **fields): the merchant's connection of the shop, holding an expiring pair."""

    async def add(status, **fields) -> UUID:
        values = {
            "user_id": merchant.id,
            "platform": tables.EcommercePlatform.SHOPIFY,
            "store_url": SHOP,
            "status": tables.IntegrationStatus[status],
            "access_token_encrypted": encrypt(OLD_TOKEN),
            "refresh_token_encrypted": encrypt("shprt_the_token_the_merchant_had"),
            "token_expires_at": datetime.now(UTC) + timedelta(minutes=40),
            "scopes": ["read_products"],
            **fields,
        }
        row = tables.Integration(**values)
        db.add(row)
        await db.commit()
        return row.id

    return add


@pytest.fixture
def happened():
    """What happened, in order: the statements of `statements_for_postgresql`, and the exchange."""
    return []


@pytest.fixture
def app(make_app, routes, network, session_factory, signed, merchant, tables, monkeypatch, happened):
    """
    The OAuth routes, the two ways a callback starts, and what happens in the meantime
    (meanwhile: an async function taking another session, which commits after it).
    """
    pair = {"access_token": NEW_TOKEN, "scope": "read_products", "expires_in": 3600}
    pair.update(refresh_token="shprt_the_pair_of_this_exchange", refresh_token_expires_in=7776000)
    webhook = {"webhookSubscription": {"id": "gid://shopify/W/1"}, "userErrors": []}
    network.answer("POST", TOKEN_URL, httpx.Response(200, json=pair))
    network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"data": {"webhookSubscriptionCreate": webhook}}))
    client = make_app(routes.oauth, session=session_factory)
    world = SimpleNamespace(client=client, network=network, meanwhile=None)

    exchange_oauth_code = routes.oauth.ShopifyService.exchange_oauth_code

    async def exchange(self, *args, **kwargs):
        result = await exchange_oauth_code(self, *args, **kwargs)
        happened.append("the exchange")
        if world.meanwhile is not None:
            async with session_factory() as another_session:
                await world.meanwhile(another_session)
                await another_session.commit()
        return result

    monkeypatch.setattr(routes.oauth.ShopifyService, "exchange_oauth_code", exchange)

    def shopify_answers(how):
        if how == "refused":
            network.answer("POST", TOKEN_URL, httpx.Response(400, json={"error": "invalid_request"}))

    async def complete(headers=None, **params):
        query = {"code": CODE, "shop": SHOP, "timestamp": str(int(time.time())), **params}
        return await client.get(CALLBACK, params=signed(query), headers=headers or {})

    async def reconnect_in_the_app():
        """POST /oauth/init, then Shopify's callback, in the merchant's signed-in browser."""
        started = await client.post(INIT, json={"platform": "shopify", "store_url": SHOP}, headers=signed_in(merchant))
        assert started.status_code == 200, started.text
        return await complete(state=started.json()["state"], headers=signed_in(merchant))

    def sets_the_status(status, **more):
        async def change(another_session):
            values = {"status": tables.IntegrationStatus[status], **more}
            await another_session.execute(update(tables.Integration).values(**values))

        return change

    async def deletes_it(another_session):
        await another_session.execute(delete(tables.Integration))

    world.shopify_answers = shopify_answers
    world.reconnect_in_the_app = reconnect_in_the_app
    world.open_from_shopify = complete  # no state, nobody signed in: the app opened in the admin
    world.sets_the_status = sets_the_status
    world.deletes_it = deletes_it
    return world


def location(response) -> SimpleNamespace:
    assert response.status_code == 302, response.text
    parts = urlsplit(response.headers["location"])
    return SimpleNamespace(page=f"{parts.scheme}://{parts.netloc}{parts.path}", query=dict(parse_qsl(parts.query)))


class TestPausedMeanwhile:
    """The merchant pauses the store: no syncs, no price pushes. Only the merchant ends that (BUG-821)."""

    @pytest.mark.parametrize("way_in", ["reconnect_in_the_app", "open_from_shopify"])
    async def test_a_store_that_was_in_error_gets_the_new_token_and_is_paused(
        self, app, db, tables, connection, way_in
    ):
        merchants = await connection("ERROR", error_message="Could not reach Shopify.")
        app.meanwhile = app.sets_the_status("PAUSED")

        response = await getattr(app, way_in)()

        assert response.status_code == 302, response.text
        row = (await rows(db, tables))[merchants]
        assert (row.status, row.token, row.error_message) == (tables.IntegrationStatus.PAUSED, NEW_TOKEN, None)
        # A paused store gets no webhooks: only the code was sent.
        assert app.network.sent == [("POST", TOKEN_URL)]

    async def test_a_failed_connection_leaves_it_paused_with_the_message(self, app, db, tables, connection):
        """A store without a token (the app was uninstalled): the failure used to set it to ERROR."""
        merchants = await connection(
            "ERROR", access_token_encrypted=b"revoked", refresh_token_encrypted=None, token_expires_at=None
        )
        app.shopify_answers("refused")
        app.meanwhile = app.sets_the_status("PAUSED")

        response = await app.reconnect_in_the_app()

        where = location(response)
        assert where.query["error"] == "oauth_failed"
        row = (await rows(db, tables))[merchants]
        assert (row.status, row.token, row.error_message) == (
            tables.IntegrationStatus.PAUSED,
            b"pending",  # /oauth/init's placeholder: still no token
            where.query["message"],
        )


class TestDisconnectedMeanwhile:
    async def test_opening_the_app_does_not_undo_it(self, app, db, tables, connection):
        """
        The rule for a connection disconnected before the app was opened: the token waits for a
        claim. It used to go into the disconnected integration, and the shop's webhooks were
        registered for it.
        """
        merchants = await connection("ACTIVE")
        app.meanwhile = app.sets_the_status("DISCONNECTED")

        response = await app.open_from_shopify()

        assert (response.status_code, response.headers["location"]) == (302, APP_IN_THE_ADMIN)
        after = await rows(db, tables)
        assert (after[merchants].status, after[merchants].token) == (tables.IntegrationStatus.DISCONNECTED, OLD_TOKEN)
        [waiting] = [row for row_id, row in after.items() if row_id != merchants]
        assert (waiting.user_id, waiting.token) == (None, NEW_TOKEN)
        assert app.network.sent == [("POST", TOKEN_URL)]

    async def test_a_reconnect_in_the_merchants_own_browser_connects_it(self, app, db, tables, connection):
        """As for one disconnected before: signed in, the merchant connects it again."""
        merchants = await connection("ERROR")
        app.meanwhile = app.sets_the_status("DISCONNECTED")

        response = await app.reconnect_in_the_app()

        assert location(response).query["connected"] == "true"
        row = (await rows(db, tables))[merchants]
        assert (row.status, row.token) == (tables.IntegrationStatus.ACTIVE, NEW_TOKEN)


class TestTheOldTokenRefusedMeanwhile:
    async def test_the_store_ends_connected_and_without_the_message(self, app, db, tables, connection):
        """
        A health check or a sync still used the token of before: ERROR, and a text that asks for a
        reconnect. The callback had read ACTIVE and no text. To write both again was no change for
        its session, so nothing was sent, and the merchant was asked to reconnect a store that works.
        """
        merchants = await connection("ACTIVE")
        app.meanwhile = app.sets_the_status("ERROR", error_message="Stored credentials are invalid. Please reconnect.")

        response = await app.open_from_shopify()

        assert (response.status_code, response.headers["location"]) == (302, APP_IN_THE_ADMIN)
        row = (await rows(db, tables))[merchants]
        assert (row.status, row.token, row.error_message) == (tables.IntegrationStatus.ACTIVE, NEW_TOKEN, None)


@pytest.mark.parametrize("shopify", EXCHANGES)
class TestDeletedMeanwhile:
    """Nothing is left to connect: the browser ends where a failed connection ends, and nothing is stored."""

    async def test_a_reconnect_in_the_app_ends_on_the_integrations_page(self, app, db, tables, connection, shopify):
        await connection("ERROR")
        app.shopify_answers(shopify)
        app.meanwhile = app.deletes_it

        response = await app.reconnect_in_the_app()

        where = location(response)
        assert (where.page, where.query) == (f"{FRONTEND_URL}/integrations", NOT_CONNECTED)
        assert await rows(db, tables) == {}
        assert app.network.sent == [("POST", TOKEN_URL)]

    async def test_the_app_opened_in_the_admin_ends_there(self, app, db, tables, connection, shopify):
        await connection("ACTIVE")
        app.shopify_answers(shopify)
        app.meanwhile = app.deletes_it

        response = await app.open_from_shopify()

        assert (response.status_code, response.headers["location"]) == (302, APP_IN_THE_ADMIN)
        assert await rows(db, tables) == {}
        assert app.network.sent == [("POST", TOKEN_URL)]


@pytest.fixture
def statements_for_postgresql(sqlite, happened):
    """Every statement as PostgreSQL would get it goes into `happened` (SQLite leaves row locks out)."""

    def record(_conn, statement, _multiparams, _params, _options):
        happened.append(" ".join(str(statement.compile(dialect=postgresql.dialect())).split()))

    event.listen(sqlite.engine.sync_engine, "before_execute", record)
    yield happened
    event.remove(sqlite.engine.sync_engine, "before_execute", record)


class TestTheSecondReading:
    @pytest.mark.parametrize("shopify", EXCHANGES)
    async def test_locks_the_row_between_the_answer_and_the_first_write(
        self, app, connection, statements_for_postgresql, shopify
    ):
        """
        A change that is being committed is waited for, and none slips in between this reading
        and the write. The lock is the one an UPDATE takes: product links that a running sync
        is inserting for the store are not waited for. The shop's advisory lock comes first, as
        everywhere, and the exchange itself holds no row.
        """
        await connection("ERROR")
        app.shopify_answers(shopify)
        statements_for_postgresql.clear()

        await app.open_from_shopify()

        happened = statements_for_postgresql
        [locks] = [i for i, what in enumerate(happened) if "FOR NO KEY UPDATE" in what]
        assert happened[locks].startswith(
            "SELECT integrations.status, integrations.error_message FROM integrations WHERE integrations.id ="
        )
        assert [what for what in happened if "FOR UPDATE" in what or "FOR SHARE" in what] == []
        advisory = next(i for i, what in enumerate(happened) if "pg_advisory_xact_lock" in what)
        written = next(i for i, what in enumerate(happened) if what.startswith("UPDATE integrations"))
        assert advisory < happened.index("the exchange") < locks < written
