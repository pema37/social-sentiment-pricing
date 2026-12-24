"""
Closing an account disconnects its stores (BUG-812, 2026-12-23).

DELETE /users/me and PATCH /users/{id}/deactivate set the account inactive and nothing else. The
account's stores stayed connected: the workers went on syncing them, renewing their webhooks and
tokens and, where the merchant had turned that on, changing their prices, for an account nobody could
sign in to any more to stop it.

services/integration/account_closing.py does the stores' part, in two steps around the commit that
closes the account:
  * disconnect_stores, in the same transaction: every store of the account is DISCONNECTED, and no
    connection that was started can be finished;
  * clean_up_stores, after it: the webhooks are deleted at the stores, best effort and within a time
    limit, and the credentials are forgotten when the owner closes the account (an administrator's
    deactivation can be undone: it keeps them).

The real services on a real AsyncSession (SQLite), the network replaced (conftest.py here). SQLite
ignores row locks: the last test looks at the statement itself.
"""

import asyncio
import base64
import importlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event, update
from sqlalchemy.dialects import postgresql

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
SHOPIFY_WEBHOOKS = ["11", "12"]
WOO = "https://shop.example"
WOO_KEYS = "ck_0123456789:cs_0123456789"
WOO_WEBHOOKS = ["71", "72"]
STATUSES = ["ACTIVE", "ERROR", "PAUSED", "DISCONNECTED"]


@pytest.fixture
def closing(real_application_modules):
    return importlib.import_module("services.integration.account_closing")


def encrypt(plaintext: str) -> bytes:
    return importlib.import_module("core.encryption").encrypt_token(plaintext)


def decrypt(ciphertext: bytes) -> str:
    return importlib.import_module("core.encryption").decrypt_token(ciphertext)


@pytest.fixture
def add_store(db, tables, user_id):
    """
    add_store(platform, status, ...): a store of the account that is closed (or of `owner`), with
    everything a connected one has. Returns its id.
    """

    async def add(platform="shopify", status="ACTIVE", owner=user_id, **fields):
        by_platform = {
            "shopify": {
                "store_url": SHOP,
                "access_token_encrypted": encrypt("shpat_the_token"),
                "refresh_token_encrypted": encrypt("shprt_the_refresh_token"),
                "token_expires_at": datetime.now(UTC) + timedelta(hours=1),
                "webhook_ids": SHOPIFY_WEBHOOKS,
            },
            "woocommerce": {
                "store_url": WOO,
                "access_token_encrypted": encrypt(WOO_KEYS),
                "webhook_secret_encrypted": encrypt("the-webhook-secret"),
                "webhook_ids": WOO_WEBHOOKS,
            },
        }[platform]
        store = tables.Integration(
            user_id=owner,
            platform=tables.EcommercePlatform(platform),
            status=tables.IntegrationStatus[status],
            **{**by_platform, **fields},
        )
        db.add(store)
        await db.commit()
        return store.id

    return add


@pytest.fixture
def stored(session_factory, tables):
    """stored(id): the store as it is in the database now, read by a session of its own."""

    async def read(store_id):
        async with session_factory() as session:
            return await session.get(tables.Integration, store_id)

    return read


@pytest.fixture
def stores_answer(network):
    """
    Both platforms delete every webhook they are asked to. `asked`: the token or keys each request
    came with, and the webhook it named.
    """
    asked = []

    def shopify(request):
        body = json.loads(request.content)
        assert "webhookSubscriptionDelete" in body["query"], body["query"]
        gid = body["variables"]["id"]
        asked.append(
            (request.headers["x-shopify-access-token"], gid.removeprefix("gid://shopify/WebhookSubscription/"))
        )
        answer = {"deletedWebhookSubscriptionId": gid, "userErrors": []}
        return httpx.Response(200, json={"data": {"webhookSubscriptionDelete": answer}})

    def woocommerce(request):
        webhook_id = request.url.path.rsplit("/", 1)[-1]
        keys = base64.b64decode(request.headers["authorization"].removeprefix("Basic ")).decode()
        asked.append((keys, webhook_id))
        return httpx.Response(200, json={"id": int(webhook_id)})

    network.answer("POST", GRAPHQL_URL, shopify)
    network.resolve("shop.example")
    for webhook_id in WOO_WEBHOOKS:
        network.answer("DELETE", f"{WOO}/wp-json/wc/v3/webhooks/{webhook_id}?force=true", woocommerce)
    return SimpleNamespace(asked=asked, network=network)


SHOPIFY_ASKED = [("shpat_the_token", webhook_id) for webhook_id in SHOPIFY_WEBHOOKS]
WOO_ASKED = [(WOO_KEYS, webhook_id) for webhook_id in WOO_WEBHOOKS]


@pytest.fixture
def close(closing, session_factory, user_id):
    """close(forget_tokens=...): both steps around the commit, as the two routes take them."""

    async def run(*, forget_tokens):
        async with session_factory() as session:
            await closing.disconnect_stores(session, user_id)
            await session.commit()
            await closing.clean_up_stores(session, user_id, forget_tokens=forget_tokens)

    return run


# ---------------------------------------------------------------------------
# In the transaction that closes the account
# ---------------------------------------------------------------------------


class TestDisconnectStores:
    @pytest.mark.parametrize("platform", ["shopify", "woocommerce"])
    @pytest.mark.parametrize("status", STATUSES)
    async def test_disconnects_a_store_whatever_its_status(
        self, closing, db, tables, user_id, add_store, stored, platform, status
    ):
        """Its error stays to be read, its credentials for the clean-up, and a started connection cannot finish."""
        store = await add_store(platform, status, error_message="Could not reach the store.", oauth_state="a-state")
        before = await stored(store)

        await closing.disconnect_stores(db, user_id)
        await db.commit()

        after = await stored(store)
        assert (after.status, after.oauth_state) == (tables.IntegrationStatus.DISCONNECTED, None)
        assert after.error_message == "Could not reach the store."
        assert after.access_token_encrypted == before.access_token_encrypted
        assert after.refresh_token_encrypted == before.refresh_token_encrypted
        assert after.webhook_ids == before.webhook_ids

    async def test_leaves_the_stores_of_others_alone(self, closing, db, tables, user_id, add_store, stored):
        """Another account may have connected the same shop, and an install nobody claimed yet belongs to no account."""
        await add_store()
        others = await add_store(owner=uuid4(), oauth_state="a-state")
        nobodys = await add_store(owner=None, status="DISCONNECTED", oauth_state="a-state")

        await closing.disconnect_stores(db, user_id)
        await db.commit()

        assert (await stored(others)).status == tables.IntegrationStatus.ACTIVE
        assert [(await stored(row)).oauth_state for row in (others, nobodys)] == ["a-state", "a-state"]

    async def test_leaves_the_commit_to_the_caller(self, closing, db, tables, user_id, add_store, stored):
        """The account is closed and its stores disconnected together, or neither."""
        store = await add_store(oauth_state="a-state")

        await closing.disconnect_stores(db, user_id)
        await db.rollback()

        after = await stored(store)
        assert (after.status, after.oauth_state) == (tables.IntegrationStatus.ACTIVE, "a-state")

    async def test_sees_what_another_session_has_committed(
        self, closing, db, tables, user_id, add_store, stored, session_factory
    ):
        """The session still has the store as DISCONNECTED: its merchant connected it again in another request."""
        store = await add_store(status="DISCONNECTED")
        known = await db.get(tables.Integration, store)  # kept in a name: a session forgets a row nobody holds
        assert known.status == tables.IntegrationStatus.DISCONNECTED
        async with session_factory() as another_session:
            await another_session.execute(
                update(tables.Integration).values(status=tables.IntegrationStatus.ACTIVE, oauth_state="a-state")
            )
            await another_session.commit()

        await closing.disconnect_stores(db, user_id)
        await db.commit()

        after = await stored(store)
        assert (after.status, after.oauth_state) == (tables.IntegrationStatus.DISCONNECTED, None)

    async def test_an_account_without_stores(self, closing, db, user_id):
        await closing.disconnect_stores(db, user_id)

    async def test_locks_the_stores_as_an_update_does(self, closing, db, sqlite, user_id, add_store):
        """
        FOR UPDATE would also wait for the links a running sync inserts. In the order in which POST
        /woocommerce/connect locks them, so that neither waits for a store the other one holds.
        """
        await add_store()
        sent = []

        def statement_sent(_conn, statement, _multiparams, _params, _options):
            sent.append(" ".join(str(statement.compile(dialect=postgresql.dialect())).split()))

        event.listen(sqlite.engine.sync_engine, "before_execute", statement_sent)
        try:
            await closing.disconnect_stores(db, user_id)
        finally:
            event.remove(sqlite.engine.sync_engine, "before_execute", statement_sent)

        [reading] = [what for what in sent if what.startswith("SELECT")]
        assert reading.endswith("ORDER BY integrations.id FOR NO KEY UPDATE")


# ---------------------------------------------------------------------------
# After the commit
# ---------------------------------------------------------------------------


class TestTheWebhooks:
    async def test_are_deleted_at_stores_that_are_disconnected_by_now(
        self, close, add_store, stored, stores_answer, tables
    ):
        shopify, woocommerce = await add_store("shopify"), await add_store("woocommerce")

        await close(forget_tokens=False)

        assert sorted(stores_answer.asked) == sorted(SHOPIFY_ASKED + WOO_ASKED)
        for store in (await stored(shopify), await stored(woocommerce)):
            assert (store.status, store.webhook_ids) == (tables.IntegrationStatus.DISCONNECTED, [])

    async def test_of_other_accounts_stay(self, close, add_store, stored, stores_answer):
        others = await add_store("shopify", owner=uuid4())

        await close(forget_tokens=True)

        assert stores_answer.asked == []
        assert (await stored(others)).webhook_ids == SHOPIFY_WEBHOOKS

    async def test_an_expired_shopify_token_is_renewed_to_delete_them(
        self, close, add_store, stored, stores_answer, tables
    ):
        """An access token lasts an hour, and nobody renews those of a disconnected store."""
        store = await add_store(token_expires_at=datetime.now(UTC) - timedelta(hours=1))
        renewed = {
            "access_token": "shpat_renewed",
            "scope": "read_products",
            "expires_in": 3600,
            "refresh_token": "shprt_renewed",
            "refresh_token_expires_in": 7776000,
        }
        stores_answer.network.answer("POST", TOKEN_URL, httpx.Response(200, json=renewed))

        await close(forget_tokens=False)

        assert stores_answer.asked == [("shpat_renewed", webhook_id) for webhook_id in SHOPIFY_WEBHOOKS]
        after = await stored(store)
        assert (after.status, after.webhook_ids) == (tables.IntegrationStatus.DISCONNECTED, [])
        assert decrypt(after.access_token_encrypted) == "shpat_renewed"

    async def test_a_refresh_token_shopify_refuses_leaves_them_and_the_status(
        self, close, add_store, stored, stores_answer, tables
    ):
        """For a store in use it would mean ERROR and "reconnect": this one stays DISCONNECTED."""
        store = await add_store(token_expires_at=datetime.now(UTC) - timedelta(hours=1))
        stores_answer.network.answer("POST", TOKEN_URL, httpx.Response(400, json={"error": "invalid_grant"}))

        await close(forget_tokens=False)

        assert stores_answer.asked == []
        after = await stored(store)
        assert (after.status, after.error_message) == (tables.IntegrationStatus.DISCONNECTED, None)
        assert after.webhook_ids == SHOPIFY_WEBHOOKS


class TestAStoreThatFails:
    """The account is closed whatever a store does, and its owner's credentials are forgotten."""

    @pytest.fixture
    def woocommerce_removal(self, closing, monkeypatch):
        """woocommerce_removal(async function): what deleting the webhooks at a WooCommerce store does instead."""
        service = importlib.import_module("services.integration.woocommerce_service").WooCommerceService

        def replace(removal):
            async def unregister_webhooks(self, **_kwargs):
                return await removal()

            monkeypatch.setattr(service, "unregister_webhooks", unregister_webhooks)

        return replace

    async def test_does_not_keep_the_next_one_from_being_cleaned_up(
        self, close, add_store, stored, stores_answer, woocommerce_removal, tables, caplog
    ):
        async def breaks():
            raise RuntimeError("words of the exception: ck_0123456789")

        woocommerce_removal(breaks)
        broken = await add_store("woocommerce")
        next_one = await add_store("shopify")

        with caplog.at_level("DEBUG"):
            await close(forget_tokens=True)

        assert stores_answer.asked == SHOPIFY_ASKED
        assert (await stored(next_one)).webhook_ids == []
        after = await stored(broken)
        assert (after.status, after.access_token_encrypted) == (tables.IntegrationStatus.DISCONNECTED, b"revoked")
        messages = [record.getMessage() for record in caplog.records]
        assert f"The webhooks of integration {broken} were not deleted: RuntimeError" in messages
        assert not any("words of the exception" in record for record in [*messages, caplog.text])

    async def test_in_the_database_leaves_the_callers_session_usable(
        self, closing, db, user_id, add_store, stored, tables, monkeypatch
    ):
        """The caller's session still has to forget the credentials, and the route reads its account after it."""

        async def breaks_its_session(self, integration_id):
            self.db.add(tables.Integration(id=integration_id, platform="shopify", store_url=SHOP))
            await self.db.flush()  # the id is taken

        monkeypatch.setattr(closing.WebhookRegistrationService, "unregister_webhooks", breaks_its_session)
        store = await add_store()
        await closing.disconnect_stores(db, user_id)
        await db.commit()

        await closing.clean_up_stores(db, user_id, forget_tokens=True)

        assert (await stored(store)).access_token_encrypted == b"revoked"

    @pytest.mark.parametrize("forget_tokens", [True, False], ids=["the-owner", "an-administrator"])
    async def test_to_answer_is_not_waited_for_longer_than_the_limit(
        self,
        closing,
        close,
        add_store,
        stored,
        stores_answer,
        woocommerce_removal,
        tables,
        monkeypatch,
        caplog,
        forget_tokens,
    ):
        async def never_answers():
            await asyncio.Event().wait()

        assert closing.WEBHOOK_REMOVAL_SECONDS <= 20  # the request that closes the account waits for it
        woocommerce_removal(never_answers)
        monkeypatch.setattr(closing, "WEBHOOK_REMOVAL_SECONDS", 0.2)
        store = await add_store("woocommerce")

        await asyncio.wait_for(close(forget_tokens=forget_tokens), 60)

        after = await stored(store)
        assert (after.status, after.webhook_ids) == (tables.IntegrationStatus.DISCONNECTED, WOO_WEBHOOKS)
        assert (after.access_token_encrypted == b"revoked") is forget_tokens
        messages = [record.getMessage() for record in caplog.records]
        assert "The webhooks of a closed account's stores were not all deleted: TimeoutError" in messages


class TestTheCredentials:
    async def test_an_owner_closes_the_account_for_good(self, close, add_store, stored, stores_answer, tables):
        """Nothing that opens the store is kept: b"revoked" is what an uninstall leaves too."""
        stores = [await add_store(platform, status) for platform in ("shopify", "woocommerce") for status in STATUSES]

        await close(forget_tokens=True)

        for store in stores:
            after = await stored(store)
            assert after.status == tables.IntegrationStatus.DISCONNECTED
            assert after.access_token_encrypted == b"revoked"
            assert after.refresh_token_encrypted is None
            assert after.token_expires_at is None
            assert after.webhook_secret_encrypted is None

    async def test_an_administrators_deactivation_keeps_them(self, close, add_store, stored, stores_answer, tables):
        shopify, woocommerce = await add_store("shopify"), await add_store("woocommerce")

        await close(forget_tokens=False)

        after = await stored(shopify)
        assert decrypt(after.access_token_encrypted) == "shpat_the_token"
        assert decrypt(after.refresh_token_encrypted) == "shprt_the_refresh_token"
        assert after.token_expires_at is not None
        after = await stored(woocommerce)
        assert decrypt(after.access_token_encrypted) == WOO_KEYS
        assert decrypt(after.webhook_secret_encrypted) == "the-webhook-secret"

    async def test_of_other_accounts_stay(self, close, add_store, stored, stores_answer, tables):
        await add_store("shopify")
        others = [await add_store("shopify", owner=uuid4()), await add_store("shopify", owner=None)]

        await close(forget_tokens=True)

        for row in others:
            after = await stored(row)
            assert (after.status, decrypt(after.access_token_encrypted)) == (
                tables.IntegrationStatus.ACTIVE,
                "shpat_the_token",
            )

    async def test_a_store_that_never_had_a_token_is_not_given_a_revoked_one(self, close, add_store, stored):
        """
        b"revoked" means that there was a token: an app/uninstalled reads it as a shop that can have paid
        for a plan (_held_a_token). Typing a shop's name leaves only b"pending".
        """
        typed = await add_store(
            status="DISCONNECTED",
            access_token_encrypted=b"pending",
            refresh_token_encrypted=None,
            token_expires_at=None,
            webhook_ids=[],
            oauth_state="a-state",
        )

        await close(forget_tokens=True)

        after = await stored(typed)
        assert (after.access_token_encrypted, after.oauth_state) == (b"pending", None)

    async def test_are_forgotten_after_the_refreshes_that_are_under_way(
        self, closing, db, sqlite, user_id, add_store, stores_answer
    ):
        """
        A refresh waits for Shopify under its shop's lock and then writes the new tokens. It did so over
        the forgotten ones (review of 2026-12-24). The shops' locks first, then the rows, as everywhere.
        """
        for shop in (SHOP, "second.myshopify.com", "third.myshopify.com"):
            await add_store(store_url=shop, webhook_ids=[])
        await add_store("woocommerce", webhook_ids=[])
        key_of = importlib.import_module("services.integration.token_manager").shop_lock_key
        shops = sorted(key_of(shop) for shop in (SHOP, "second.myshopify.com", "third.myshopify.com"))
        sent = []

        def statement_sent(_conn, _cursor, statement, parameters, _context, _executemany):
            if "pg_advisory_xact_lock" in statement:
                sent.extend(value for value in parameters if isinstance(value, int))
            elif statement.startswith("SELECT") and "ORDER BY integrations.id" in statement:
                sent.append("the rows")

        event.listen(sqlite.engine.sync_engine, "before_cursor_execute", statement_sent)
        try:
            await closing.clean_up_stores(db, user_id, forget_tokens=True)
        finally:
            event.remove(sqlite.engine.sync_engine, "before_cursor_execute", statement_sent)

        assert sent == [*shops, "the rows"]

    async def test_a_store_connected_during_the_clean_up_is_ended_too(
        self, closing, db, user_id, add_store, stored, stores_answer, tables
    ):
        """
        A connection that was on its way when the account was closed. b"revoked" on an ACTIVE store
        would mean that another account has taken the shop over (_taken_out_of_use, BUG-811).
        """
        await closing.disconnect_stores(db, user_id)
        await db.commit()
        late = await add_store("woocommerce")

        await closing.clean_up_stores(db, user_id, forget_tokens=True)

        after = await stored(late)
        assert (after.status, after.access_token_encrypted) == (tables.IntegrationStatus.DISCONNECTED, b"revoked")


@pytest.mark.parametrize("forget_tokens", [True, False], ids=["the-owner", "an-administrator"])
async def test_the_shop_no_longer_opens_the_closed_account(
    close, db, tables, session_factory, user_id, add_store, stores_answer, forget_tokens
):
    """
    While the closed account held the shop, the app in the Shopify admin was refused (403), and a new account
    of the merchant was not offered the shop. Now it is connected as a shop that belongs to nobody.
    """
    db.add(tables.User(id=user_id, email="merchant@example.test", hashed_password="-", is_active=False))
    await add_store("shopify")
    sessions = importlib.import_module("services.integration.shopify_session_service")

    async def link():
        async with session_factory() as session:
            return (await sessions.ShopifySessionService(session).link_for_shop(SHOP)).state

    assert await link() == sessions.ShopLinkState.LINKED

    await close(forget_tokens=forget_tokens)

    assert await link() == sessions.ShopLinkState.NOT_LINKED
