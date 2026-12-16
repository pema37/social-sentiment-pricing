"""
How ShopifyPricingMixin.update_price() reports a mutation Shopify refuses (BUG-323, 2026-12-11).

A token without the write_products scope is refused in two shapes. As a userError on the
mutation (code ACCESS_DENIED), which update_price() reported as UNAUTHORIZED since AP-003.
And as a top-level GraphQL error with HTTP 200, the shape Shopify uses for an access scope a
field requires ("Access denied for productVariantsBulkUpdate field. Required access:
`write_products` access scope."); ShopifyService._graphql() raises that as
ValueError("GraphQL error: ..."), and until 2026-12-11 update_price() reported it as a plain
FAILED push, so the merchant was never asked to reconnect.

The mixin runs on a stand-in client: _graphql() raises what the real one raises, the store
client (RetryableClient) is a no-op, and nothing leaves the process.
"""

import sys
from decimal import Decimal
from unittest.mock import patch

import pytest


def _forget_modules_loaded_since(preloaded: set[str]) -> None:
    """Drop the core.* / services.* modules this file loaded, so later files import their own."""
    for name in set(sys.modules) - preloaded:
        if name.partition(".")[0] in ("core", "services"):
            module = sys.modules.pop(name)
            parent, _, child = name.rpartition(".")
            if getattr(sys.modules.get(parent), child, None) is module:
                delattr(sys.modules[parent], child)


_preloaded = set(sys.modules)

import services.integration.shopify_pricing as shopify_pricing

_forget_modules_loaded_since(_preloaded)

# The objects the mixin itself uses
PriceUpdateRequest = shopify_pricing.PriceUpdateRequest
PriceUpdateResult = shopify_pricing.PriceUpdateResult

MISSING_SCOPE = (
    "GraphQL error: Access denied for productVariantsBulkUpdate field. Required access: `write_products` access scope."
)


class _NoStoreClient:
    """RetryableClient stand-in: the mutation goes to _graphql() below, never to a store."""

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _ShopifyClient(shopify_pricing.ShopifyPricingMixin):
    """The mixin with the ShopifyService parts it uses, _graphql() raising `error`."""

    retry_config = None
    PRICE_VERIFICATION_TOLERANCE = Decimal("0.02")

    def __init__(self, error: Exception):
        self.error = error

    def _get_shop_domain(self, store_url):
        return "test-store.myshopify.com"

    def _gid(self, kind, external_id):
        return f"gid://shopify/{kind}/{external_id}"

    async def fetch_single_product(self, store_url, access_token, external_product_id):
        return None

    async def _graphql(self, rc, shop_domain, access_token, query, variables):
        raise self.error


async def push(error: Exception):
    request = PriceUpdateRequest(external_product_id="1", external_variant_id="2", new_price=39.2)
    with patch.object(shopify_pricing, "RetryableClient", _NoStoreClient):
        return await _ShopifyClient(error).update_price("test-store.myshopify.com", "shpua_fake", request)


@pytest.mark.asyncio
async def test_a_mutation_refused_for_a_missing_scope_asks_for_reconnect():
    response = await push(ValueError(MISSING_SCOPE))

    assert response.result == PriceUpdateResult.UNAUTHORIZED
    assert response.error == f"Missing write_products scope — reconnect required: {MISSING_SCOPE}"


@pytest.mark.asyncio
async def test_another_graphql_error_is_still_a_failed_push():
    response = await push(ValueError("GraphQL error: Internal error. Looks like something went wrong on our end."))

    assert response.result == PriceUpdateResult.FAILED
    assert response.error == "GraphQL error: Internal error. Looks like something went wrong on our end."
