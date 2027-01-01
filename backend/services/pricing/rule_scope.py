# backend/services/pricing/rule_scope.py
"""
Rule Scope - what becomes of the pricing rules of products that are deleted.

A deleted product leaves the rules' product_id (a foreign key to products) and their list
(applies_to_products). A rule that covers nothing else goes with it, switched off or not. One that
also covers all products, products that still exist or a category stays
(PricingRule.applies_to_product).

Used for one product (services/products/cascade_delete.py) and for a shop's products
(services/integration/shop_erasure.py).
"""

from collections.abc import Callable, Collection, Iterable, Iterator
from contextlib import suppress
from typing import Any
from uuid import UUID

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.price_recommendation import PriceRecommendation
from models.pricing_rule import PricingRule
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome


def in_chunks(ids: Iterable[UUID], size: int) -> Iterator[list[UUID]]:
    values = list(ids)
    for start in range(0, len(values), size):
        yield values[start : start + size]


def _ids(texts: Iterable[str]) -> Iterator[UUID]:
    for text in texts:
        with suppress(ValueError):
            yield UUID(text)


async def existing_products(session: AsyncSession, listed: Iterable[str], chunk_size: int) -> set[str]:
    """Those of the ids in a list of products that are products. Until 2026-12 a deleted one stayed in the lists."""
    found: set[str] = set()
    for chunk in in_chunks(_ids(listed), chunk_size):
        rows = await session.execute(select(Product.id).where(Product.id.in_(chunk)))
        found.update(str(product_id) for product_id in rows.scalars().all())
    return found


def _names_one_of(product_ids: set[UUID]) -> Callable[[Any], bool]:
    as_text = {str(product_id) for product_id in product_ids}  # applies_to_products holds ids as text
    return lambda rule: (
        rule.product_id in product_ids or not as_text.isdisjoint(map(str, rule.applies_to_products or []))
    )


async def _rules_that_name(session: AsyncSession, product_ids: set[UUID], chunk_size: int) -> list[UUID]:
    """The rules that name one of the products, by id."""
    names_one = _names_one_of(product_ids)
    found: set[UUID] = set()
    for chunk in in_chunks(product_ids, chunk_size):
        # The foreign key asks for the rules of any account, a list can only name its owner's products.
        owners = select(Product.user_id).where(Product.id.in_(chunk))
        rows = await session.execute(
            select(PricingRule.id, PricingRule.product_id, PricingRule.applies_to_products).where(
                or_(PricingRule.product_id.in_(chunk), PricingRule.user_id.in_(owners))
            )
        )
        found.update(rule.id for rule in rows.all() if names_one(rule))
    return sorted(found)


async def hold_rules_of(session: AsyncSession, product_ids: Collection[UUID], *, chunk_size: int = 500) -> None:
    """Lock the rules that name one of the products, by id. Before the products: services/pricing/row_locks.py."""
    for chunk in in_chunks(await _rules_that_name(session, set(product_ids), chunk_size), chunk_size):
        stmt = select(PricingRule.id).where(PricingRule.id.in_(chunk)).order_by(PricingRule.id)
        await session.execute(stmt.with_for_update())


async def drop_products_from_rules(
    session: AsyncSession, product_ids: Collection[UUID], *, chunk_size: int = 500, dry_run: bool = False
) -> tuple[int, int]:
    """
    (rules deleted, rules kept without the products). A dry run gives the same numbers and changes
    nothing. A kept rule's updated_at stays: what an old rule does depends on it
    (rule_evaluator.in_force).

    A rule that a recommendation or an outcome of another product names is kept too, for nothing:
    those foreign keys have no ON DELETE. The products' own recommendations and outcomes do not
    count: the caller deletes them before it calls this.

    chunk_size: the most ids in one IN (...) list.
    """
    gone = set(product_ids)
    gone_text = {str(product_id) for product_id in gone}
    names_one = _names_one_of(gone)

    rules: list[Any] = []
    for chunk in in_chunks(await _rules_that_name(session, gone, chunk_size), chunk_size):
        stmt = (
            select(
                PricingRule.id,
                PricingRule.product_id,
                PricingRule.applies_to_all_products,
                PricingRule.applies_to_products,
                PricingRule.applies_to_categories,
            )
            .where(PricingRule.id.in_(chunk))
            .order_by(PricingRule.id)
        )
        # Read again under the lock an edit and a deletion of the rule take: two products deleted at
        # once would each write the list with the other one still in it.
        rows = await session.execute(stmt if dry_run else stmt.with_for_update())
        rules.extend(rule for rule in rows.all() if names_one(rule))

    others = {str(item) for rule in rules for item in rule.applies_to_products or []} - gone_text
    present = await existing_products(session, others, chunk_size) - gone_text  # none of them in another spelling

    alone: list[UUID] = []
    without_them: dict[UUID, dict[str, Any]] = {}
    for rule in rules:
        listed = [item for item in rule.applies_to_products or [] if str(item) in present]
        own_id = None if rule.product_id in gone else rule.product_id
        without_them[rule.id] = {"product_id": own_id}
        if rule.applies_to_products:
            without_them[rule.id]["applies_to_products"] = listed
        if not (rule.applies_to_all_products or own_id or listed or rule.applies_to_categories):
            alone.append(rule.id)

    named: set[UUID] = set()
    for chunk in in_chunks(alone, chunk_size):
        # price_recommendations.triggered_rule_id has no index: this reads the whole table. It is not
        # narrowed to the merchant on purpose: a row of any account would make the rule's DELETE fail.
        for rule_column, product_column in (
            (PriceRecommendation.triggered_rule_id, PriceRecommendation.product_id),
            (RecommendationOutcome.rule_id, RecommendationOutcome.product_id),
        ):
            rows = await session.execute(select(rule_column, product_column).where(rule_column.in_(chunk)))
            named.update(rule_id for rule_id, product_id in rows.all() if product_id not in gone)
    to_delete = [rule_id for rule_id in alone if rule_id not in named]
    kept = without_them.keys() - set(to_delete)

    if not dry_run:
        for chunk in in_chunks(to_delete, chunk_size):
            await session.execute(delete(PricingRule).where(PricingRule.id.in_(chunk)))
        for rule_id in kept:
            await session.execute(update(PricingRule).where(PricingRule.id == rule_id).values(without_them[rule_id]))
    return len(to_delete), len(kept)
