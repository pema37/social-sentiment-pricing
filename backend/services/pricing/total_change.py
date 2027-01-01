# backend/services/pricing/total_change.py
"""
How far a price may move over time without the merchant (BUG-923, 2026-12-29).

The other limits on automatic changes hold for one change each, so small changes added up: daily
cuts of 3 % took a price down 70 % in 39 days.
"""

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import and_, func, not_, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.price_history import ChangeReason, PriceHistory
from models.price_recommendation import PriceRecommendation
from models.product import Product
from services.pricing.price_events import price_change_percent

logger = logging.getLogger(__name__)

# At most this many percent up or down, counted over this many days. A default the owner can change
# (the Intelligence Environment, which is off, has the same one: GuardrailConfig in
# services/scoring/fusion_types.py). The pricing settings page names both numbers.
MAX_TOTAL_CHANGE_PERCENT = Decimal("20")
TOTAL_CHANGE_DAYS = 30

# The prices that are no automatic change: the merchant's own and the store's. The change is counted
# from the newest of them, as from a price the merchant approved.
_NEW_START_REASONS = tuple(
    reason.value for reason in (ChangeReason.MANUAL, ChangeReason.SYNC, ChangeReason.IMPORT, ChangeReason.INITIAL)
)

# Our own price as the store sent it back: a store in yen keeps whole units only. Taken for the
# store's price, it would start the count anew after every change.
_ROUNDED_BY_THE_STORE = and_(
    PriceHistory.change_reason == ChangeReason.SYNC.value,
    or_(
        func.abs(PriceHistory.new_price - PriceHistory.old_price) * 100 < PriceHistory.old_price,
        and_(
            PriceHistory.new_price == func.round(PriceHistory.new_price),
            func.abs(PriceHistory.new_price - PriceHistory.old_price) < 1,
        ),
    ),
)


async def reference_price(db: AsyncSession, product: Product) -> Decimal:
    """
    The price a total change is counted from: the newest one of the last TOTAL_CHANGE_DAYS that the
    merchant set or approved, or that the store sent; else the price the product had before its first
    change in that time; else the price it has now. Read from the history under the product's owner,
    as the cooldown and the volatility check read it.

    An applied recommendation counts as approved only when its reviewer is known: until 2026-12-23
    the merchant's own applies stored none.
    """
    recent = (
        PriceHistory.product_id == product.id,
        PriceHistory.user_id == product.user_id,
        PriceHistory.created_at > datetime.now(UTC) - timedelta(days=TOTAL_CHANGE_DAYS),
    )
    new_start = (
        select(PriceHistory.new_price)
        .outerjoin(PriceRecommendation, PriceRecommendation.id == PriceHistory.recommendation_id)
        .where(
            *recent,
            or_(
                and_(PriceHistory.change_reason.in_(_NEW_START_REASONS), not_(_ROUNDED_BY_THE_STORE)),
                and_(
                    PriceHistory.change_reason == ChangeReason.RECOMMENDATION_APPLIED.value,
                    PriceRecommendation.reviewed_by.is_not(None),
                ),
            ),
        )
        .order_by(PriceHistory.created_at.desc())
        .limit(1)
    )
    before_the_first = select(PriceHistory.old_price).where(*recent).order_by(PriceHistory.created_at).limit(1)
    for statement in (new_start, before_the_first):
        price = (await db.execute(statement)).scalars().first()
        if price:
            return price
    return product.current_price


async def total_change_review(db: AsyncSession, product: Product, price: Decimal) -> dict | None:
    """
    The reason for factors["manual_review_required"] when `price` is more than
    MAX_TOTAL_CHANGE_PERCENT away from the reference_price(), else None. The percentage is rounded to
    two decimals, as where the merchant's own limits are compared. A price that only comes back
    towards the reference from further away passes.
    """
    reference = await reference_price(db, product)
    total = price_change_percent(reference, price)
    if total is None or abs(total) <= MAX_TOTAL_CHANGE_PERCENT:
        return None
    if price < product.current_price if total > 0 else price > product.current_price:
        return None
    return {
        "source": "total_change_exceeded",
        "change_percent": float(total),
        "max_change_percent": float(MAX_TOTAL_CHANGE_PERCENT),
        "reference_price": float(reference),
        "days": TOTAL_CHANGE_DAYS,
    }


async def total_change_flag(db: AsyncSession, product: Product, price: Decimal) -> dict | None:
    """
    total_change_review() for a recommendation that is being made. Read in a SAVEPOINT: a failed read
    costs the flag only, as those of the confidence do, and the automatic apply checks again.
    """
    product_id = product.id
    try:
        async with db.begin_nested():
            return await total_change_review(db, product, price)
    except Exception as exc:
        logger.warning("Total change of product %s not read (%s): not flagged", product_id, type(exc).__name__)
        return None
