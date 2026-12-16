"""
A 429 from Shopify ends in RateLimitedError, whatever its Retry-After says.

ShopifyService.validate_token_or_raise (run before every sync) read the header with
int(): Shopify's own "Retry-After: 2.0", a date or any other text raised ValueError
instead, out of the except clause that was meant to turn the 429 into RateLimitedError.
Now the header is read with http_client.retry_after_seconds, the reader RetryableClient
uses; a value that is not a usable number of seconds counts as missing (60 s).

The real service and RetryableClient; Shopify behind an httpx.MockTransport (conftest.py).
"""

import importlib

import httpx
import pytest

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"


@pytest.fixture
def service(network, monkeypatch):
    """The service; the rate-limit tracker's pause between the two attempts is skipped."""
    tracker = importlib.import_module("services.integration.rate_limit").rate_limit_tracker

    async def no_pause(_store_url):
        return 0.0

    monkeypatch.setattr(tracker, "wait_if_needed", no_pause)
    return importlib.import_module("services.integration.shopify_service").ShopifyService()


@pytest.mark.parametrize(
    ("header", "retry_after"),
    [
        pytest.param("2.0", 2, id="shopify-2.0"),
        pytest.param("2", 2, id="integer"),
        pytest.param("0.5", 1, id="fraction-rounded-up"),
        pytest.param("Wed, 21 Oct 2026 07:28:00 GMT", 60, id="http-date"),
        pytest.param("soon", 60, id="garbage"),
        pytest.param("100000", 60, id="longer-than-a-day"),
        pytest.param("1e400", 60, id="huge"),
        pytest.param("-5", 60, id="negative"),
        pytest.param(None, 60, id="missing"),
    ],
)
async def test_a_429_is_a_rate_limited_error(service, network, header, retry_after):
    exceptions = importlib.import_module("services.integration.exceptions")
    network.answer("POST", GRAPHQL_URL, httpx.Response(429, headers={} if header is None else {"Retry-After": header}))

    with pytest.raises(exceptions.RateLimitedError) as limited:
        await service.validate_token_or_raise(SHOP, "shpat_the_merchants_token", integration_id="integration-1")

    assert limited.value.retry_after == retry_after
    assert isinstance(limited.value.retry_after, int)
    assert {url for _method, url in network.sent} == {GRAPHQL_URL}
