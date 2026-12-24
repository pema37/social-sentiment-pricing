"""
The OAuth callback no longer logs the state it refuses (BUG-500 follow-up).

A callback signed by Shopify whose `state` matches no connection in progress is refused
(400 "Invalid OAuth state parameter"). Its warning repeated that state: a value the request
carried, which may be the state of a connection in progress (it names one in the database)
or text written to forge a log line, and a signed state is never logged (BUG-500). The
warning now names the shop Shopify signed for, which the callback has checked by then, and
not the state.

Nor does it log the state of an install (2026-12-23): the line on a shop without any
integration, for which the callback makes one, repeated it as well.

The real route on a real SQLite session; the network is the mock of conftest.py here.
"""

import importlib
import logging
import time

import httpx
import pytest

CALLBACK = "/api/v1/integrations/oauth/callback"
SHOP = "my-store.myshopify.com"
# A state no integration holds; the marker must not turn up in any log line.
UNKNOWN_STATE = "unknown-state-Zq81-not-in-the-database"
MARKER = "Zq81"


@pytest.fixture
async def connection_in_progress(db, tables):
    """A connection of the shop in progress, with its own state."""
    row = tables.Integration(
        platform=tables.EcommercePlatform.SHOPIFY,
        store_url=SHOP,
        status=tables.IntegrationStatus.DISCONNECTED,
        access_token_encrypted=b"pending",
        oauth_state="the-real-state",
    )
    db.add(row)
    await db.commit()
    return row


async def test_a_state_that_matches_nothing_is_refused_and_not_logged(
    make_app, routes, network, session_factory, signed, connection_in_progress, db, caplog
):
    # INFO, as the application logs: at DEBUG the test database's driver (aiosqlite) logs every
    # statement with its parameters, the state included.
    caplog.set_level(logging.INFO)
    client = make_app(routes.oauth, session=session_factory)
    params = {"code": "a-code", "shop": SHOP, "state": UNKNOWN_STATE, "timestamp": str(int(time.time()))}

    response = await client.get(CALLBACK, params=signed(params))

    assert (response.status_code, response.json()) == (400, {"detail": "Invalid OAuth state parameter"})
    assert network.requests == []  # nothing was exchanged
    await db.refresh(connection_in_progress)
    assert connection_in_progress.oauth_state == "the-real-state"  # the connection in progress is left alone
    oauth_log = [record.getMessage() for record in caplog.records if record.name == routes.oauth.logger.name]
    assert (
        f"oauth_callback: refused, the state matches no connection in progress for shop={SHOP} (possible CSRF attempt)"
    ) in oauth_log
    # Not httpx's: it logs the test client's own request line, query string and all.
    for record in (record for record in caplog.records if record.name != "httpx"):
        assert MARKER not in record.getMessage(), f"{record.name} logged the state: {record.getMessage()}"
        assert record.exc_info is None


async def test_the_state_of_a_first_install_is_not_logged(make_app, routes, network, session_factory, signed, caplog):
    """The install routes sign their states since BUG-813, and a signed state is never logged (BUG-500)."""
    caplog.set_level(logging.INFO)
    state = importlib.import_module("services.integration.install_state").make_install_state(SHOP)
    network.answer(
        "POST",
        f"https://{SHOP}/admin/oauth/access_token",
        httpx.Response(200, json={"access_token": "shpat_of_the_install", "scope": "read_products"}),
    )
    client = make_app(routes.oauth, session=session_factory)
    params = {"code": "a-code", "shop": SHOP, "state": state, "timestamp": str(int(time.time()))}

    response = await client.get(CALLBACK, params=signed(params))

    assert response.status_code == 302, response.text
    oauth_log = [record.getMessage() for record in caplog.records if record.name == routes.oauth.logger.name]
    [line] = [line for line in oauth_log if "no existing integration found" in line]
    assert SHOP in line
    _prefix, _expiry, nonce, signature = state.split(".")
    for record in (record for record in caplog.records if record.name != "httpx"):
        assert nonce not in record.getMessage() and signature not in record.getMessage(), record.name
