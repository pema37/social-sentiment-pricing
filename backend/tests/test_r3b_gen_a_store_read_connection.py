"""
A generation gives its database connection back while the product's store is asked for its price
(BUG-726, round 3b, step gen-a; 2026-12-24).

PriceSyncService.get_live_price reads the product's link in the request's transaction, and then waits
for the store. The three routes that generate kept one of the API's 15 connections meanwhile, and
generate-all did so for each of its products, one after the other.

The real routes, services and get_live_price, on the database of tests/test_r3b_gen_a_pricing_routes.py.
Only the request to the store is a stand-in.
"""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from models.price_recommendation import PriceRecommendation
from tests.test_r3b_gen_a_pricing_routes import (  # noqa: F401  fixtures and helpers
    _mock_core_config,
    _mock_core_logging,
    a_merchant,
    a_product,
    a_rule,
    a_store_link,
    api,
    app,
    ask,
    session_factory,
    store,
    stored,
)

pytestmark = pytest.mark.timeout(300)

# What the merchant asks for -> the request, and how many products it is about.
REQUESTS = {
    "all products": ("POST", "/recommendations/generate-all", 3),
    "one product": ("POST", "/recommendations/generate/{product_id}", 1),
    "the diagnosis": ("GET", "/recommendations/diagnose/{product_id}", 1),
}


@pytest.mark.parametrize("asked_for", REQUESTS)
async def test_no_connection_is_kept_while_the_store_is_asked(
    app,  # noqa: F811
    api,  # noqa: F811
    session_factory,  # noqa: F811
    asked_for,
):
    method, path, count = REQUESTS[asked_for]
    api.user_id = await a_merchant(session_factory)
    products = [await a_product(session_factory, api.user_id, name) for name in ("Serum", "Cream", "Lamp")]
    for product_id in products:
        await a_store_link(session_factory, api.user_id, product_id)
    await a_rule(session_factory, api.user_id, applies_to_all_products=True)
    kept = []

    async def fetch_from_platform(self, link, integration):
        kept.append(self.db.in_transaction())
        return Decimal("44.00")

    with patch.object(app.price_sync.PriceSyncService, "_fetch_from_platform", fetch_from_platform):
        answer = await ask(api, method, path.format(product_id=products[0]))

    assert kept == [False] * count
    recommended = await stored(session_factory, PriceRecommendation)
    if asked_for == "the diagnosis":  # stores nothing (BUG-1039), and answers what it would recommend
        assert recommended == []
        recommended = [SimpleNamespace(**found) for found in answer["recommendations"]]
    # What was read before the wait still counts after it: 5 % more than the store's price.
    prices = [(Decimal(rec.current_price), Decimal(rec.recommended_price)) for rec in recommended]
    assert prices == [(Decimal("44.00"), Decimal("46.20"))] * count
