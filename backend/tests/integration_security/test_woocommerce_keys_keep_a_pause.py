"""
New WooCommerce keys never end a pause (BUG-821's rule, the WooCommerce half).

Only the merchant pauses a store connection: PATCH /api/v1/integrations/{id} with status
"paused". The same route takes new WooCommerce keys (consumer_key and consumer_secret): it
checked them with the store, stored them and set the integration ACTIVE whatever its status.
So new keys for a paused store started its syncs and price pushes again, and a request that
asked for the pause together with new keys ended ACTIVE. Now new keys end an error or a
disconnection, never a pause; a request that sends status "active" with them still resumes
the store.

POST /api/v1/integrations/woocommerce/connect did the same with a store the merchant had
already connected and paused: it took the keys and set the integration ACTIVE. It keeps the
pause now too.

The store takes its time to check the keys, and what changes meanwhile holds (BUG-822, 2026-12-23):
PATCH reads the integration again once the store has answered, under its row lock, and applies the
request to that. It wrote to the integration as it had read it before: a pause, a disconnection or
a deletion committed in between was written over, half written over, or a 500
(test_woocommerce_connect_changed_meanwhile.py has the same for the connect route).

The real route, the real WooCommerce service and HTTP client, a real database (SQLite), the
network replaced (conftest.py here).
"""

import importlib
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import delete, event, update
from sqlalchemy.dialects import postgresql
from sqlmodel import select

STORE = "https://shop.example"
PRODUCTS_URL = f"{STORE}/wp-json/wc/v3/products"
OLD_KEYS = "ck_0123456789:cs_0123456789"
NEW_KEY = "ck_9876543210"
NEW_SECRET = "cs_9876543210"
NEW_KEYS = {"consumer_key": NEW_KEY, "consumer_secret": NEW_SECRET}
# The request WooCommerceService.verify_credentials makes with the new keys.
KEY_CHECK = ("GET", f"{PRODUCTS_URL}?per_page=1")
# The one WooCommerceService.may_write makes after it: a change of no product (BUG-1120).
WRITE_CHECK = ("POST", f"{PRODUCTS_URL}/batch")
CONNECT = "/api/v1/integrations/woocommerce/connect"


@pytest.fixture
def store(network):
    """
    The store's network: shop.example is public; the key check is answered per test. A store
    that ends ACTIVE gets its webhooks registered (test_woocommerce_webhook_secret.py), a
    paused one none (each test that ends paused looks at what was sent).
    """
    network.resolve("shop.example")
    network.answer_webhook_registration(STORE)
    return network


@pytest.fixture
def encryption():
    return importlib.import_module("core.encryption")


@pytest.fixture
def add_integration(db, tables, user_id, encryption):
    """A WooCommerce integration of the signed-in merchant, with the keys they connected with."""

    async def add(status, **fields):
        integration = tables.Integration(
            user_id=user_id,
            platform=tables.EcommercePlatform.WOOCOMMERCE,
            store_url=STORE,
            status=status,
            access_token_encrypted=encryption.encrypt_token(OLD_KEYS),
            **fields,
        )
        db.add(integration)
        await db.commit()
        return integration

    return add


@pytest.fixture
def merchant(make_app, routes, session_factory, user_id):
    """The merchant's browser, talking to the integration routes."""
    return make_app(routes.crud, session=session_factory, user=SimpleNamespace(id=user_id))


@pytest.fixture
def connecting_merchant(make_app, routes, session_factory, user_id):
    """The merchant's browser, talking to the connect route."""
    return make_app(routes.oauth, session=session_factory, user=SimpleNamespace(id=user_id))


@pytest.fixture
def happened(sqlite):
    """
    What happened, in order: each statement as PostgreSQL would get it (SQLite leaves row locks
    out), and "the store's answer" (while_the_store_checks).
    """
    record = []

    def statement_sent(_conn, statement, _multiparams, _params, _options):
        record.append(" ".join(str(statement.compile(dialect=postgresql.dialect())).split()))

    event.listen(sqlite.engine.sync_engine, "before_execute", statement_sent)
    yield record
    event.remove(sqlite.engine.sync_engine, "before_execute", statement_sent)


@pytest.fixture
def while_the_store_checks(routes, session_factory, monkeypatch, happened):
    """
    while_the_store_checks(statement): another session commits it after the store has answered
    the key check and before the route goes on.
    """
    world = SimpleNamespace(statement=None)
    verify_credentials = routes.crud.WooCommerceService.verify_credentials

    async def verify(self, *args, **kwargs):
        accepted = await verify_credentials(self, *args, **kwargs)
        happened.append("the store's answer")
        if world.statement is not None:
            async with session_factory() as another_session:
                await another_session.execute(world.statement)
                await another_session.commit()
        return accepted

    monkeypatch.setattr(routes.crud.WooCommerceService, "verify_credentials", verify)

    def arrange(statement):
        world.statement = statement

    return arrange


def keys_of(integration, encryption) -> str:
    return encryption.decrypt_token(integration.access_token_encrypted)


class TestNewKeys:
    async def test_for_a_paused_store_are_stored_and_it_stays_paused(
        self, store, merchant, add_integration, db, tables, encryption
    ):
        paused = await add_integration(tables.IntegrationStatus.PAUSED, error_message="Could not reach the store.")
        store.answer(*KEY_CHECK, httpx.Response(200, json=[]))

        response = await merchant.patch(f"/api/v1/integrations/{paused.id}", json=NEW_KEYS)

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "paused"
        await db.refresh(paused)
        assert (paused.status, paused.error_message) == (tables.IntegrationStatus.PAUSED, None)
        assert keys_of(paused, encryption) == f"{NEW_KEY}:{NEW_SECRET}"
        assert store.sent == [KEY_CHECK, WRITE_CHECK]

    @pytest.mark.parametrize("before", ["ERROR", "DISCONNECTED", "ACTIVE"])
    async def test_end_an_error_or_a_disconnection(
        self, store, merchant, add_integration, db, tables, encryption, before
    ):
        """As before: the keys of a store in ERROR or DISCONNECTED make it ACTIVE (by design, see BUG-816)."""
        integration = await add_integration(tables.IntegrationStatus[before], error_message="Invalid API credentials.")
        store.answer(*KEY_CHECK, httpx.Response(200, json=[]))

        response = await merchant.patch(f"/api/v1/integrations/{integration.id}", json=NEW_KEYS)

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "active"
        await db.refresh(integration)
        assert (integration.status, integration.error_message) == (tables.IntegrationStatus.ACTIVE, None)
        assert keys_of(integration, encryption) == f"{NEW_KEY}:{NEW_SECRET}"

    async def test_sent_with_a_pause_leave_the_store_paused(
        self, store, merchant, add_integration, db, tables, encryption
    ):
        """It used to end ACTIVE: the keys overwrote the status the same request asked for."""
        active = await add_integration(tables.IntegrationStatus.ACTIVE)
        store.answer(*KEY_CHECK, httpx.Response(200, json=[]))

        response = await merchant.patch(f"/api/v1/integrations/{active.id}", json={"status": "paused", **NEW_KEYS})

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "paused"
        await db.refresh(active)
        assert active.status == tables.IntegrationStatus.PAUSED
        assert keys_of(active, encryption) == f"{NEW_KEY}:{NEW_SECRET}"
        assert store.sent == [KEY_CHECK, WRITE_CHECK]

    async def test_sent_with_status_active_resume_the_store(
        self, store, merchant, add_integration, db, tables, encryption
    ):
        """The merchant ends the pause: status "active" in the same request."""
        paused = await add_integration(tables.IntegrationStatus.PAUSED)
        store.answer(*KEY_CHECK, httpx.Response(200, json=[]))

        response = await merchant.patch(f"/api/v1/integrations/{paused.id}", json={"status": "active", **NEW_KEYS})

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "active"
        await db.refresh(paused)
        assert paused.status == tables.IntegrationStatus.ACTIVE
        assert keys_of(paused, encryption) == f"{NEW_KEY}:{NEW_SECRET}"

    async def test_the_store_refuses_change_nothing(self, store, merchant, add_integration, db, tables, encryption):
        paused = await add_integration(tables.IntegrationStatus.PAUSED, error_message="Could not reach the store.")
        store.answer(*KEY_CHECK, httpx.Response(401, json={"code": "woocommerce_rest_cannot_view"}))

        response = await merchant.patch(f"/api/v1/integrations/{paused.id}", json=NEW_KEYS)

        assert response.status_code == 400, response.text
        await db.refresh(paused)
        assert (paused.status, paused.error_message) == (
            tables.IntegrationStatus.PAUSED,
            "Could not reach the store.",
        )
        assert keys_of(paused, encryption) == OLD_KEYS


class TestChangedWhileTheStoreChecksTheKeys:
    """
    BUG-822. SQLAlchemy writes the columns that differ from what was read: a status that was
    ACTIVE before the wait and ACTIVE after it was not written at all, one that was ERROR was
    written over whatever had been stored since.
    """

    @pytest.mark.parametrize("before", ["ERROR", "ACTIVE", "DISCONNECTED"])
    async def test_a_pause_holds(
        self, store, merchant, add_integration, while_the_store_checks, db, tables, encryption, before
    ):
        """The store takes the keys and stays paused, as one paused before (BUG-821's rule)."""
        integration = await add_integration(tables.IntegrationStatus[before], error_message="Invalid API credentials.")
        store.answer(*KEY_CHECK, httpx.Response(200, json=[]))
        while_the_store_checks(update(tables.Integration).values(status=tables.IntegrationStatus.PAUSED))

        response = await merchant.patch(f"/api/v1/integrations/{integration.id}", json=NEW_KEYS)

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "paused"
        await db.refresh(integration)
        assert (integration.status, integration.error_message) == (tables.IntegrationStatus.PAUSED, None)
        assert keys_of(integration, encryption) == f"{NEW_KEY}:{NEW_SECRET}"
        assert store.sent == [KEY_CHECK, WRITE_CHECK]  # no webhooks for a paused store

    @pytest.mark.parametrize("before", ["ERROR", "ACTIVE", "PAUSED"])
    async def test_a_disconnection_holds(
        self, store, merchant, add_integration, while_the_store_checks, db, tables, encryption, before
    ):
        """New keys connect a store that was disconnected when they were sent, not one disconnected since."""
        integration = await add_integration(tables.IntegrationStatus[before], store_name="My shop")
        store.answer(*KEY_CHECK, httpx.Response(200, json=[]))
        while_the_store_checks(update(tables.Integration).values(status=tables.IntegrationStatus.DISCONNECTED))

        response = await merchant.patch(
            f"/api/v1/integrations/{integration.id}", json={"store_name": "Not changed either", **NEW_KEYS}
        )

        assert (response.status_code, response.json()) == (
            409,
            {"detail": "This store is disconnected. Connect it again to use it."},
        )
        await db.refresh(integration)
        assert (integration.status, integration.store_name) == (tables.IntegrationStatus.DISCONNECTED, "My shop")
        assert keys_of(integration, encryption) == OLD_KEYS
        assert store.sent == [KEY_CHECK, WRITE_CHECK]

    async def test_a_deleted_store_is_not_found(
        self, store, merchant, add_integration, while_the_store_checks, db, tables
    ):
        """It was a 500: the UPDATE found no row."""
        integration = await add_integration(tables.IntegrationStatus.ACTIVE)
        store.answer(*KEY_CHECK, httpx.Response(200, json=[]))
        while_the_store_checks(delete(tables.Integration))

        response = await merchant.patch(f"/api/v1/integrations/{integration.id}", json=NEW_KEYS)

        assert response.status_code == 404, response.text
        assert response.json() == {"detail": "Integration not found"}
        assert (await db.execute(select(tables.Integration.id))).scalars().all() == []

    async def test_an_error_set_meanwhile_ends(
        self, store, merchant, add_integration, while_the_store_checks, db, tables, encryption
    ):
        """
        The health check can set one, about the old keys. It stayed: the route had read ACTIVE and no
        message, so neither was a change to write.
        """
        integration = await add_integration(tables.IntegrationStatus.ACTIVE)
        store.answer(*KEY_CHECK, httpx.Response(200, json=[]))
        while_the_store_checks(
            update(tables.Integration).values(
                status=tables.IntegrationStatus.ERROR, error_message="CREDENTIALS_INVALID_RECONNECT_REQUIRED"
            )
        )

        response = await merchant.patch(f"/api/v1/integrations/{integration.id}", json=NEW_KEYS)

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "active"
        await db.refresh(integration)
        assert (integration.status, integration.error_message) == (tables.IntegrationStatus.ACTIVE, None)
        assert keys_of(integration, encryption) == f"{NEW_KEY}:{NEW_SECRET}"

    async def test_no_lock_is_held_while_the_store_answers(
        self, store, merchant, add_integration, while_the_store_checks, happened, tables
    ):
        """
        The second reading takes the row lock an UPDATE takes: FOR UPDATE would also wait for
        the links a running sync inserts for the store.
        """
        integration = await add_integration(tables.IntegrationStatus.ERROR)
        store.answer(*KEY_CHECK, httpx.Response(200, json=[]))
        happened.clear()

        response = await merchant.patch(f"/api/v1/integrations/{integration.id}", json=NEW_KEYS)

        assert response.status_code == 200, response.text
        answer = happened.index("the store's answer")
        readings = [i for i, what in enumerate(happened) if what.startswith("SELECT") and "FROM integrations" in what]
        written = next(i for i, what in enumerate(happened) if what.startswith("UPDATE integrations"))
        assert readings[0] < answer < readings[1] < written
        assert " FOR " not in happened[readings[0]].partition(" WHERE ")[2]
        assert happened[readings[1]].endswith(" FOR NO KEY UPDATE")


class TestConnectingAStoreAgain:
    """POST /woocommerce/connect with new keys for a store the merchant already has an integration for."""

    async def test_a_paused_store_takes_the_keys_and_stays_paused(
        self, store, connecting_merchant, add_integration, db, tables, encryption
    ):
        paused = await add_integration(tables.IntegrationStatus.PAUSED, error_message="Could not reach the store.")
        store.answer(*KEY_CHECK, httpx.Response(200, json=[]))

        response = await connecting_merchant.post(CONNECT, json={"store_url": STORE, **NEW_KEYS})

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "paused"
        await db.refresh(paused)
        assert (paused.status, paused.error_message) == (tables.IntegrationStatus.PAUSED, None)
        assert keys_of(paused, encryption) == f"{NEW_KEY}:{NEW_SECRET}"
        assert [row.id for row in (await db.execute(select(tables.Integration))).scalars().all()] == [paused.id]
        assert store.sent == [KEY_CHECK, WRITE_CHECK]

    @pytest.mark.parametrize("before", ["ERROR", "DISCONNECTED"])
    async def test_an_error_or_a_disconnection_ends(
        self, store, connecting_merchant, add_integration, db, tables, encryption, before
    ):
        """As before: the store is connected again."""
        integration = await add_integration(tables.IntegrationStatus[before], error_message="Invalid API credentials.")
        store.answer(*KEY_CHECK, httpx.Response(200, json=[]))

        response = await connecting_merchant.post(CONNECT, json={"store_url": STORE, **NEW_KEYS})

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "active"
        await db.refresh(integration)
        assert (integration.status, integration.error_message) == (tables.IntegrationStatus.ACTIVE, None)
        assert keys_of(integration, encryption) == f"{NEW_KEY}:{NEW_SECRET}"

    async def test_an_active_store_is_refused_as_before(
        self, store, connecting_merchant, add_integration, db, tables, encryption
    ):
        active = await add_integration(tables.IntegrationStatus.ACTIVE)

        response = await connecting_merchant.post(CONNECT, json={"store_url": STORE, **NEW_KEYS})

        assert (response.status_code, response.json()) == (400, {"detail": "This store is already connected"})
        assert store.requests == []
        await db.refresh(active)
        assert (active.status, keys_of(active, encryption)) == (tables.IntegrationStatus.ACTIVE, OLD_KEYS)
