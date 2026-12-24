"""
PATCH /integrations/{id} leaves the app's own notes in `settings` alone (BUG-661, 2026-12-23).

It stored the settings it was sent in place of all the old ones. With them went the currency the store
sells in and the items the merchant had unlinked, which the next sync linked again. And a client could
write these notes itself, among them which charge of Shopify a plan is being paid with.
"""

import importlib
from types import SimpleNamespace
from uuid import uuid4

import pytest

MERCHANT = uuid4()
NOTES = {
    "unlinked_items": [["1", None, "a product"]],
    "replacing_products": True,
    "store_currency": "CAD",
    "pending_shopify_subscription_id": "gid://shopify/AppSubscription/1",
    "pending_tier": "growth",
}


@pytest.fixture
def merchant(make_app, routes, session_factory):
    return make_app(routes.crud, session=session_factory, user=SimpleNamespace(id=MERCHANT))


@pytest.fixture
def add_store(db, tables):
    async def add(settings):
        store = tables.Integration(
            user_id=MERCHANT,
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url="my-store.myshopify.com",
            store_name="My store",
            status=tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=importlib.import_module("core.encryption").encrypt_token("shpat_old"),
            settings=settings,
        )
        db.add(store)
        await db.commit()
        return store.id

    return add


async def _settings_after(merchant, store, sent):
    response = await merchant.patch(f"/api/v1/integrations/{store}", json={"settings": sent})
    assert response.status_code == 200, response.text
    stored = (await merchant.get(f"/api/v1/integrations/{store}")).json()["settings"]
    assert stored == response.json()["settings"]
    return stored


@pytest.mark.parametrize("sent", [{}, {"colour": "blue"}, {"colour": "blue", **dict.fromkeys(NOTES, "changed")}])
async def test_a_client_neither_drops_nor_writes_the_apps_notes(merchant, add_store, sent):
    store = await add_store({"colour": "red", **NOTES})

    own = {key: value for key, value in sent.items() if key not in NOTES}
    assert await _settings_after(merchant, store, sent) == {**own, **NOTES}


@pytest.mark.parametrize("before", [None, {}])
async def test_a_note_that_is_not_there_stays_away(merchant, add_store, before):
    store = await add_store(before)

    assert await _settings_after(merchant, store, {"colour": "blue", **NOTES}) == {"colour": "blue"}
