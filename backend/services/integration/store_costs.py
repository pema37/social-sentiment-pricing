"""
What a store's products cost the merchant, as the store has it noted (BUG-1171, 2026-12-31).

The minimum margin counts only for a product with a cost (margin_floor in
services/pricing/recommendation_helpers.py), and nobody types hundreds of them. Many stores have them:
"Cost per item" in Shopify, "Cost of goods" in WooCommerce. After a sync that ended well, a product
without a cost takes the one of its store (workers/tasks/sync_tasks.fill_costs_from_store). A cost
that is there stays, whoever wrote it, and so does a 0: it turns the margin off for the product.
"""

import random
import time
from collections.abc import Iterator
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from sqlalchemy import case, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.integration import Integration, ProductIntegrationLink
from models.product import Product
from schemas.product import MAX_PRICE

from .base import EcommerceService
from .schemas import ItemCost, StoreItem
from .store_currency import product_currencies, store_currency

# What one round asks the store for: one request to Shopify, or three to WooCommerce. It can be more, since the
# variants of a product stay together.
ITEMS_PER_ROUND = 250
# After this no round begins. The job has 270 seconds, and a store that does not answer is asked again for a while.
SECONDS_TO_BEGIN = 120

_CENT = Decimal("0.01")

_ItemsOf = dict[UUID, list[StoreItem]]


async def fill_missing_costs(
    db: AsyncSession, integration: Integration, access_token: str, service: EcommerceService
) -> int:
    """
    Note the store's costs for the merchant's products that have none. How many got one.

    Commits each round, and before the store is asked. Raises what a request to the store raises: the
    products of the rounds before keep their costs, and the next sync asks for the others again.
    """
    store_url, sells_in = integration.store_url, store_currency(integration.settings)
    items_of = await _items_without_a_cost(db, integration)
    began = time.monotonic()
    filled = 0
    for asked in _rounds(items_of):
        if time.monotonic() - began > SECONDS_TO_BEGIN:
            break
        currencies = await product_currencies(db, asked)
        await db.commit()
        noted = await service.fetch_costs(store_url, access_token, [item for items in asked.values() for item in items])
        if noted is None:
            break
        costs = {}
        for product_id, items in asked.items():
            of_items = [noted[item] for item in items if item in noted]
            if cost := _highest(of_items, currencies.get(product_id), sells_in):
                costs[product_id] = cost
        filled += await _store(db, costs)
    return filled


async def _items_without_a_cost(db: AsyncSession, integration: Integration) -> _ItemsOf:
    links = await db.execute(
        select(
            ProductIntegrationLink.product_id,
            ProductIntegrationLink.external_product_id,
            ProductIntegrationLink.external_variant_id,
        )
        .join(Product, Product.id == ProductIntegrationLink.product_id)
        .where(
            ProductIntegrationLink.integration_id == integration.id,
            ProductIntegrationLink.sync_enabled.is_(True),
            Product.user_id == integration.user_id,
            Product.cost.is_(None),
        )
    )
    items_of: _ItemsOf = {}
    for product_id, external_product_id, external_variant_id in links.tuples():
        items_of.setdefault(product_id, []).append((external_product_id, external_variant_id))
    return items_of


def _rounds(items_of: _ItemsOf) -> Iterator[_ItemsOf]:
    """
    Whole products, up to ITEMS_PER_ROUND items at a time. In another order each time: a product whose
    cost the store does not have either is asked for after each sync, and must not keep the same others
    from their turn in a store with more products than there is time for.
    """
    products = list(items_of.items())
    random.shuffle(products)
    asked: _ItemsOf = {}
    count = 0
    for product_id, items in products:
        if asked and count + len(items) > ITEMS_PER_ROUND:
            yield asked
            asked, count = {}, 0
        asked[product_id] = items
        count += len(items)
    if asked:
        yield asked


def _highest(costs: list[ItemCost], currency: str | None, sells_in: str | None) -> Decimal | None:
    """
    The cost of a product: the highest of its variants', which all sell at the product's price. Only
    amounts in the currency of that price, when it is known (a product can be in two stores).
    """
    in_cents = [
        cost.amount.quantize(_CENT, rounding=ROUND_HALF_UP)
        for cost in costs
        if currency and (cost.currency or sells_in) == currency and cost.amount <= MAX_PRICE
    ]
    return max(in_cents, default=None) or None


async def _store(db: AsyncSession, costs: dict[UUID, Decimal]) -> int:
    """Into the products that still have none. Waits for nobody: one that is being changed gets its cost next time."""
    free = (
        select(Product.id)
        .where(Product.id.in_(costs), Product.cost.is_(None))
        .order_by(Product.id)
        .with_for_update(key_share=True, skip_locked=True)
    )
    ids = (await db.execute(free)).scalars().all() if costs else []
    if ids:
        await db.execute(
            update(Product)
            .where(Product.id.in_(ids))
            .values(cost=case({product_id: costs[product_id] for product_id in ids}, value=Product.id))
            .execution_options(synchronize_session=False)
        )
    await db.commit()
    return len(ids)
