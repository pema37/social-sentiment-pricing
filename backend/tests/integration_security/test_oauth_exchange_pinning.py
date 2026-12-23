"""
ShopifyService.exchange_oauth_code() sends the client secret only to an address it checked.

The exchange posts the app's Shopify client secret to
https://<name>.myshopify.com/admin/oauth/access_token. The host was already restricted to a
shop host, but the request went out on a plain httpx client, which looked the host up
itself when it connected: whatever address that lookup answered got the secret. It now
goes out on http_client.store_api_client, the client of every Admin API call
(core.safe_fetch.PinnedTransport): one lookup, refused unless every address it answers is
public, and the post sent to one of those addresses with the shop's name in the Host
header and in TLS SNI.

The network is the `network` fixture (conftest.py): lookups are answered from a table and
every request reaches a mock as it would leave, for an address, recorded in
network.connections. network.unpinned_clients_resolve makes a client that is not pinned
look the host up again when it connects, so these tests would show where such a client
sent the secret.
"""

import importlib
import logging
import socket
from urllib.parse import parse_qsl

import httpx
import pytest

from .conftest import CLIENT_SECRET, PUBLIC_IP, Connection

SHOP = "my-store.myshopify.com"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
CODE = "0907a61c0c8d55e99db179b68161bc00"
CALLBACK = "https://api.actualprice.test/callback"
ACCESS_TOKEN = "shpat_token_issued_by_the_shop"
# A Location httpx is not allowed to read (a host longer than any host name).
UNREADABLE_LOCATION = "https://" + "a" * 300 + ".example/admin/oauth/access_token"

PINNED = Connection(PUBLIC_IP, SHOP, SHOP, pinned=True)


def token_response() -> httpx.Response:
    return httpx.Response(200, json={"access_token": ACCESS_TOKEN, "scope": "read_products"})


@pytest.fixture
def service(network, caplog):
    caplog.set_level(logging.DEBUG)
    network.unpinned_clients_resolve = True  # a client that is not pinned would show where it connected
    network.answer("POST", TOKEN_URL, token_response())  # what the shop would answer, wherever it is reached
    return importlib.import_module("services.integration.shopify_service").ShopifyService()


async def exchange(service):
    return await service.exchange_oauth_code(SHOP, CODE, CALLBACK)


class TestTheExchangeIsPinned:
    async def test_the_secret_goes_to_the_address_the_exchanges_own_lookup_checked(self, service, network):
        result = await exchange(service)

        assert (result.success, result.access_token, result.error) == (True, ACCESS_TOKEN, None)
        assert network.lookups == [SHOP]  # one lookup, the transport's
        assert network.connections == [PINNED]
        [request] = network.requests
        assert dict(parse_qsl(request.content.decode()))["client_secret"] == CLIENT_SECRET

    async def test_a_resolver_that_answers_differently_the_second_time_is_not_asked_again(self, service, network):
        network.resolve_in_turn(SHOP, [PUBLIC_IP], ["127.0.0.1"])

        result = await exchange(service)

        assert result.success is True
        assert network.lookups == [SHOP]
        assert network.connections == [PINNED]


class TestRefusedAddresses:
    @pytest.mark.parametrize(
        "addresses",
        [
            ["127.0.0.1"],
            ["10.0.0.5"],
            ["169.254.169.254"],
            ["::1"],
            ["::ffff:127.0.0.1"],
            [PUBLIC_IP, "10.0.0.5"],  # one internal address among public ones
        ],
        ids=["loopback", "private", "metadata", "ipv6-loopback", "mapped-loopback", "one-of-several"],
    )
    async def test_a_shop_host_with_an_address_that_is_not_public_is_sent_nothing(
        self, service, network, caplog, addresses
    ):
        network.resolve_in_turn(SHOP, addresses)

        result = await exchange(service)

        assert (result.success, result.error, result.access_token) == (False, "token_exchange_unreachable", None)
        assert network.requests == []
        assert network.connections == []
        assert network.lookups == [SHOP]  # refused, not retried
        assert "OAuth exchange refused" in caplog.text
        for secret in (CLIENT_SECRET, CODE, CODE[:8]):
            assert secret not in caplog.text

    async def test_a_shop_host_without_an_address_is_unreachable_and_tried_once_more(self, service, network):
        network.resolve_in_turn(SHOP, socket.gaierror(socket.EAI_AGAIN, "temporary failure"))

        result = await exchange(service)

        assert (result.success, result.error, result.access_token) == (False, "token_exchange_unreachable", None)
        assert network.requests == []
        # Sent once more, and only because no connection was made: a code is good for one
        # exchange, so the exchange is never retried after a request may have reached Shopify
        # (shopify_service.exchange_oauth_code, FIXED 2026-12-15; until then 1 + 3 retries).
        assert network.lookups == [SHOP] * 2


class TestRedirects:
    @pytest.mark.parametrize(
        "location", ["http://169.254.169.254/latest/meta-data/", "http://127.0.0.1:8080/admin/oauth/access_token"]
    )
    async def test_a_redirect_is_not_followed(self, service, network, location):
        network.answer("POST", TOKEN_URL, httpx.Response(302, headers={"Location": location}))

        result = await exchange(service)

        assert (result.success, result.error) == (False, "token_exchange_rejected")
        assert network.connections == [PINNED]  # the shop's own address, once

    async def test_a_redirect_whose_location_is_not_read_is_unreachable_and_not_retried(self, service, network):
        network.answer(
            "POST", TOKEN_URL, httpx.Response(302, headers=[(b"Location", UNREADABLE_LOCATION.encode("ascii"))])
        )

        result = await exchange(service)

        assert (result.success, result.error) == (False, "token_exchange_unreachable")
        assert network.connections == [PINNED]
