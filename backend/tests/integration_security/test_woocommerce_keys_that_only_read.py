"""
WooCommerce keys that may only read are refused when they are entered (BUG-1120, 2026-12-29).

WooCommerce gives a new key the permission "Read" unless the merchant chooses another one. Before it
took the merchant's keys, the app asked the store one thing, to read a product, and so it connected a
store with such a key: the syncs worked, no webhook was registered, and the first price push was
refused as if the keys were wrong. The merchant was told to reconnect a store that the app went on
showing as connected, and that it does not connect twice.

The real routes, WooCommerce service and HTTP client, a real database (SQLite), the network replaced
(conftest.py here).
"""

# ruff: noqa: F811

import base64
import json

import httpx
import pytest
from sqlmodel import select

from tests.integration_security.test_woocommerce_keys_keep_a_pause import (  # noqa: F401  fixtures and helpers
    CONNECT,
    KEY_CHECK,
    NEW_KEY,
    NEW_KEYS,
    NEW_SECRET,
    OLD_KEYS,
    STORE,
    WRITE_CHECK,
    add_integration,
    connecting_merchant,
    encryption,
    keys_of,
    merchant,
    store,
)

# WooCommerce's answer to a key that may only read.
REFUSED = httpx.Response(
    401,
    json={
        "code": "woocommerce_rest_authentication_error",
        "message": "The API key provided does not have write permissions.",
        "data": {"status": 401},
    },
)
TEXT = (
    "These API keys can only read your store, so ActualPrice could not change a price. In WooCommerce, go to "
    "Settings → Advanced → REST API, add a key with the permission Read/Write, and enter that one here."
)


async def test_a_store_is_not_connected_with_them(store, connecting_merchant, db, tables):
    store.answer(*KEY_CHECK, httpx.Response(200, json=[]))
    store.answer(*WRITE_CHECK, REFUSED)

    response = await connecting_merchant.post(CONNECT, json={"store_url": STORE, **NEW_KEYS})

    assert (response.status_code, response.json()) == (400, {"detail": TEXT})
    assert (await db.execute(select(tables.Integration))).scalars().all() == []
    assert store.sent == [KEY_CHECK, WRITE_CHECK]
    asked = store.requests[-1]
    assert json.loads(asked.content) == {}
    assert asked.headers["authorization"] == "Basic " + base64.b64encode(f"{NEW_KEY}:{NEW_SECRET}".encode()).decode()


async def test_a_connected_store_keeps_its_keys(store, merchant, add_integration, db, tables, encryption):
    integration = await add_integration(tables.IntegrationStatus.ERROR, error_message="Invalid API credentials.")
    store.answer(*KEY_CHECK, httpx.Response(200, json=[]))
    store.answer(*WRITE_CHECK, REFUSED)

    response = await merchant.patch(f"/api/v1/integrations/{integration.id}", json=NEW_KEYS)

    assert (response.status_code, response.json()) == (400, {"detail": TEXT})
    await db.refresh(integration)
    assert (integration.status, integration.error_message) == (
        tables.IntegrationStatus.ERROR,
        "Invalid API credentials.",
    )
    assert keys_of(integration, encryption) == OLD_KEYS


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json=[]),
        httpx.Response(403, json={"code": "blocked_by_a_plugin"}),
        httpx.Response(404, json={"code": "rest_no_route"}),
        httpx.Response(500),
        httpx.ReadTimeout("no answer"),
    ],
    ids=["200", "403", "404", "500", "no answer"],
)
async def test_any_other_answer_says_nothing_of_the_keys(store, connecting_merchant, answer):
    store.answer(*KEY_CHECK, httpx.Response(200, json=[]))
    store.answer(*WRITE_CHECK, answer)

    response = await connecting_merchant.post(CONNECT, json={"store_url": STORE, **NEW_KEYS})

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "active"


async def test_keys_the_store_does_not_know_are_not_asked_about_twice(store, connecting_merchant):
    store.answer(*KEY_CHECK, httpx.Response(401, json={"code": "woocommerce_rest_cannot_view"}))

    response = await connecting_merchant.post(CONNECT, json={"store_url": STORE, **NEW_KEYS})

    assert (response.status_code, response.json()) == (
        400,
        {"detail": "Invalid API credentials. Please verify your consumer key and secret."},
    )
    assert store.sent == [KEY_CHECK]
