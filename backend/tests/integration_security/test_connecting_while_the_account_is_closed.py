"""
A store that is being connected while its account is closed (BUG-812, review of 2026-12-24).

POST /integrations/woocommerce/connect and PATCH /integrations/{id} with new keys ask the store whether
the keys are right, which can take a minute. When the account was closed meanwhile, the closing found no
connected store, and the request then made one: ACTIVE, with keys that work, for an account nobody can
sign in to. Both read the account again now, before they write.
"""

import importlib
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlmodel import select

STORE = "https://shop.example"
KEYS = {"consumer_key": "ck_9876543210", "consumer_secret": "cs_9876543210"}


@pytest_asyncio.fixture
async def merchant(db, tables):
    user = tables.User(email="merchant@example.test", hashed_password="x", is_active=True)
    db.add(user)
    await db.commit()
    return user.id


@pytest.fixture
def close_account(real_application_modules, session_factory, tables, merchant):
    """What DELETE /users/me (forget_tokens) and PATCH /users/{id}/deactivate do."""
    closing = importlib.import_module("services.integration.account_closing")

    async def close(forget_tokens):
        async with session_factory() as session:
            (await session.get(tables.User, merchant)).is_active = False
            await closing.disconnect_stores(session, merchant)
            await session.commit()
            await closing.clean_up_stores(session, merchant, forget_tokens=forget_tokens)

    return close


@pytest.fixture
def ask_the_store(make_app, routes, network, session_factory, merchant, monkeypatch):
    """ask_the_store(method, path, body, meanwhile): the request; the store accepts the keys once `meanwhile` has run."""
    network.resolve("shop.example")
    routers = {"POST": routes.oauth, "PATCH": routes.crud}

    async def send(method, path, body, meanwhile):
        async def verify(self, *_args, **_kwargs):
            await meanwhile()
            return True

        async def may_write(self, *_args):
            return True

        async def register(self, _integration):
            return None

        monkeypatch.setattr(routers[method].WooCommerceService, "verify_credentials", verify)
        monkeypatch.setattr(routers[method].WooCommerceService, "may_write", may_write)
        monkeypatch.setattr(routers[method].WebhookRegistrationService, "register_if_active", register)
        client = make_app(routers[method], session=session_factory, user=SimpleNamespace(id=merchant))
        return await client.request(method, f"/api/v1/integrations/{path}", json=body)

    return send


@pytest.fixture
def stores(session_factory, tables):
    async def read():
        async with session_factory() as session:
            return (await session.execute(select(tables.Integration))).scalars().all()

    return read


NEW_STORE = {"store_url": STORE, "store_name": "My shop", **KEYS}
CLOSED_BY = pytest.mark.parametrize("forget_tokens", [True, False], ids=["the-owner", "an-administrator"])


@CLOSED_BY
async def test_a_new_store_is_not_connected(ask_the_store, close_account, stores, forget_tokens):
    response = await ask_the_store("POST", "woocommerce/connect", NEW_STORE, lambda: close_account(forget_tokens))

    assert (response.status_code, response.json()) == (403, {"detail": "Inactive user"})
    assert await stores() == []


@CLOSED_BY
async def test_a_disconnected_store_is_not_connected_again(
    ask_the_store, close_account, stores, db, tables, merchant, forget_tokens
):
    store = tables.Integration(
        user_id=merchant,
        platform=tables.EcommercePlatform.WOOCOMMERCE,
        store_url=STORE,
        status=tables.IntegrationStatus.DISCONNECTED,
        access_token_encrypted=b"revoked",
    )
    db.add(store)
    await db.commit()

    response = await ask_the_store("PATCH", str(store.id), KEYS, lambda: close_account(forget_tokens))

    assert (response.status_code, response.json()) == (403, {"detail": "Inactive user"})
    [after] = await stores()
    assert (after.status, after.access_token_encrypted) == (tables.IntegrationStatus.DISCONNECTED, b"revoked")


async def test_an_open_account_connects_its_store(ask_the_store, stores, tables):
    async def nothing_happens():
        return None

    response = await ask_the_store("POST", "woocommerce/connect", NEW_STORE, nothing_happens)

    assert response.status_code == 200, response.text
    assert [store.status for store in await stores()] == [tables.IntegrationStatus.ACTIVE]


async def test_the_account_is_locked_against_its_closing(real_application_modules, db, sqlite, merchant):
    """FOR SHARE conflicts with the UPDATE that closes the account. SQLite leaves it out: the statement itself."""
    from sqlalchemy import event
    from sqlalchemy.dialects import postgresql

    sent = []

    def statement_sent(_conn, statement, _multiparams, _params, _options):
        sent.append(" ".join(str(statement.compile(dialect=postgresql.dialect())).split()))

    event.listen(sqlite.engine.sync_engine, "before_execute", statement_sent)
    try:
        closing = importlib.import_module("services.integration.account_closing")
        assert await closing.account_is_open(db, merchant) is True
    finally:
        event.remove(sqlite.engine.sync_engine, "before_execute", statement_sent)

    assert [what.endswith("FOR SHARE") for what in sent if "FROM users" in what] == [True]
