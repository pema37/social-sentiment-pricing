"""
PATCH /integrations/{id} cannot take a store out of DISCONNECTED through `status` (BUG-816, 2026-12-23).

It wrote the status it was sent. A disconnected store then counted as linked to its shop again, and was
given the shop's next token, although nobody had connected it. New WooCommerce keys, which are checked
with the store, still connect it again: test_woocommerce_keys_keep_a_pause.py.

The status that counts is the one the store has when the change is written (BUG-822): the route reads
the integration again under a row lock, and a disconnection committed since its first reading holds.
"""

import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import delete, update

SHOP = "my-store.myshopify.com"
MERCHANT = uuid4()
REFUSED = (409, {"detail": "This store is disconnected. Connect it again to use it."})


@pytest.fixture
def merchant(make_app, routes, session_factory):
    return make_app(routes.crud, session=session_factory, user=SimpleNamespace(id=MERCHANT))


@pytest.fixture
def overtaken_merchant(make_app, routes, session_factory):
    """
    overtaken_merchant(statement): the merchant's browser, whose request another one overtakes. A
    session of its own commits `statement` once the route has read the integration for the first time.
    """

    def arrange(statement):
        def session():
            request_session = session_factory()
            execute = request_session.execute

            async def read_and_be_overtaken(*args, **kwargs):
                request_session.execute = execute  # the first reading only
                result = await execute(*args, **kwargs)
                async with session_factory() as another_session:
                    await another_session.execute(statement)
                    await another_session.commit()
                return result

            request_session.execute = read_and_be_overtaken
            return request_session

        return make_app(routes.crud, session=session, user=SimpleNamespace(id=MERCHANT))

    return arrange


@pytest.fixture
def add_store(db, tables):
    async def add(status: str, platform: str = "shopify"):
        store = tables.Integration(
            user_id=MERCHANT,
            platform=tables.EcommercePlatform(platform),
            store_url=SHOP if platform == "shopify" else "https://shop.example",
            store_name="My store",
            status=tables.IntegrationStatus(status),
            access_token_encrypted=importlib.import_module("core.encryption").encrypt_token("shpat_old"),
        )
        db.add(store)
        await db.commit()
        return store.id

    return add


@pytest.fixture
def stored(session_factory, tables):
    """stored(id): the store's status and name as they are in the database now; None when it is gone."""

    async def read(store_id):
        async with session_factory() as session:
            store = await session.get(tables.Integration, store_id)
            return store and (store.status.value, store.store_name)

    return read


@pytest.fixture
def webhooks(routes, monkeypatch):
    """The registration of webhooks: test_woocommerce_webhook_secret.py has what it does at the store."""
    register_if_active = AsyncMock()
    service = MagicMock()
    service.return_value.register_if_active = register_if_active
    monkeypatch.setattr(routes.crud, "WebhookRegistrationService", service)
    return register_if_active


@pytest.mark.parametrize("platform", ["shopify", "woocommerce"])
@pytest.mark.parametrize("asked", ["active", "error", "paused"])
async def test_a_disconnected_store_stays_disconnected(merchant, network, add_store, stored, asked, platform):
    store = await add_store("disconnected", platform)

    response = await merchant.patch(
        f"/api/v1/integrations/{store}", json={"status": asked, "store_name": "Not changed either"}
    )

    assert (response.status_code, response.json()) == REFUSED
    assert await stored(store) == ("disconnected", "My store")
    assert network.requests == []  # no webhooks were registered with the token it still holds


@pytest.mark.parametrize("key", [{"consumer_key": "ck_9876543210"}, {"consumer_secret": "cs_9876543210"}])
async def test_one_half_of_new_keys_does_not_connect_it(merchant, network, add_store, stored, key):
    """The route takes new keys only as a pair, and one half alone is checked with no store."""
    store = await add_store("disconnected", "woocommerce")

    response = await merchant.patch(f"/api/v1/integrations/{store}", json={"status": "active", **key})

    assert (response.status_code, response.json()) == REFUSED
    assert await stored(store) == ("disconnected", "My store")
    assert network.requests == []


@pytest.mark.parametrize("sent", [{"store_name": "Old store"}, {"store_name": "Old store", "status": "disconnected"}])
async def test_its_other_fields_can_be_changed(merchant, add_store, sent):
    store = await add_store("disconnected")

    response = await merchant.patch(f"/api/v1/integrations/{store}", json=sent)

    assert response.status_code == 200, response.text
    assert (response.json()["store_name"], response.json()["status"]) == ("Old store", "disconnected")


async def test_a_paused_store_can_be_resumed(merchant, add_store, stored, webhooks):
    store = await add_store("paused")

    response = await merchant.patch(f"/api/v1/integrations/{store}", json={"status": "active"})

    assert response.status_code == 200, response.text
    assert await stored(store) == ("active", "My store")
    webhooks.assert_awaited_once()


class TestOvertakenByAnotherRequest:
    """The other request commits after the route's first reading, so that only the second one sees it."""

    @pytest.mark.parametrize(
        ("before", "asked"), [("paused", "active"), ("active", "paused"), ("error", "active"), ("paused", "error")]
    )
    async def test_a_disconnection_holds(
        self, overtaken_merchant, network, add_store, stored, tables, webhooks, before, asked
    ):
        store = await add_store(before)
        merchant = overtaken_merchant(update(tables.Integration).values(status=tables.IntegrationStatus.DISCONNECTED))

        response = await merchant.patch(
            f"/api/v1/integrations/{store}", json={"status": asked, "store_name": "Not changed either"}
        )

        assert (response.status_code, response.json()) == REFUSED
        assert await stored(store) == ("disconnected", "My store")
        webhooks.assert_not_awaited()

    async def test_a_deleted_store_is_not_found(self, overtaken_merchant, add_store, stored, tables, webhooks):
        """It was a 500: the UPDATE found no row."""
        store = await add_store("paused")
        merchant = overtaken_merchant(delete(tables.Integration))

        response = await merchant.patch(f"/api/v1/integrations/{store}", json={"status": "active"})

        assert response.status_code == 404, response.text
        assert response.json() == {"detail": "Integration not found"}
        assert await stored(store) is None
        webhooks.assert_not_awaited()

    async def test_a_store_paused_meanwhile_is_resumed_with_its_webhooks(
        self, overtaken_merchant, add_store, stored, tables, webhooks
    ):
        """The route had read ACTIVE: it wrote no status, and registered nothing for a store it left paused."""
        store = await add_store("active")
        merchant = overtaken_merchant(update(tables.Integration).values(status=tables.IntegrationStatus.PAUSED))

        response = await merchant.patch(f"/api/v1/integrations/{store}", json={"status": "active"})

        assert (response.status_code, response.json()["status"]) == (200, "active"), response.text
        assert await stored(store) == ("active", "My store")
        webhooks.assert_awaited_once()
