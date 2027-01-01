# backend/services/pricing/row_locks.py
"""
Row Locks - the order in which a transaction locks a product and what belongs to it (BUG-1059):

    1. the alert configurations that list it    4. its recommendations
    2. the pricing rules that name it           5. their outcomes
    3. the product

of each kind by id. PostgreSQL locks some rows by itself: whoever stores a row holds the rows it names (FOR KEY
SHARE) until the end, in the order in which the foreign keys were made. A recommendation names its product before
its rule, and so may an outcome. Whoever stores one takes the rule first, by a change of it or with keep(). Two
requests that keep to the order can meet, and then one waits for the other. Without it each could wait for the
other, and PostgreSQL ends one of them.

A deletion takes all five. It can still lose, against a row that names several of them in an order of its own (an
alert). tried_twice() knows that error, and gives the deletion a second try.
"""

import logging
from collections.abc import Awaitable, Callable, Collection, Iterable
from typing import TypeVar
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from models.pricing_rule import PricingRule
from models.product import Product
from services.pricing.rule_scope import hold_rules_of, in_chunks

logger = logging.getLogger(__name__)

T = TypeVar("T")

# PostgreSQL's codes: each waited for the other (40P01), a row stored meanwhile names the deleted one (23503).
_LOST = ("40P01", "23503")


async def hold_products_for_deletion(
    session: AsyncSession, product_ids: Collection[UUID], *, chunk_size: int = 500
) -> None:
    """The rules that name one of the products, then the products: nobody can store a row that names one now."""
    await hold_rules_of(session, product_ids, chunk_size=chunk_size)
    for chunk in in_chunks(sorted(product_ids), chunk_size):
        await session.execute(select(Product.id).where(Product.id.in_(chunk)).order_by(Product.id).with_for_update())


async def keep(session: AsyncSession, *, rules: Iterable[UUID | None], products: Iterable[UUID]) -> set[UUID]:
    """
    The rules and the products stay until this transaction ends; others can go on changing them. Gives the ids of
    those that are still there. For whoever stores a row that names both, before it names a recommendation too.
    """
    there: set[UUID] = set()
    for model, ids in ((PricingRule, rules), (Product, products)):
        wanted = sorted({one for one in ids if one is not None})
        if wanted:
            stmt = select(model.id).where(model.id.in_(wanted)).order_by(model.id)
            there.update((await session.execute(stmt.with_for_update(read=True, key_share=True))).scalars())
    return there


async def tried_twice(session: AsyncSession, transaction: Callable[[], Awaitable[T]]) -> T:
    """transaction(), and once more after a rollback when the database ended it because of another request."""
    try:
        return await transaction()
    except DBAPIError as e:
        await session.rollback()
        if getattr(e.orig, "sqlstate", None) not in _LOST:
            raise
        logger.warning("Lost against another request, tried once more: %s", type(e).__name__)
    return await transaction()
