# backend/services/pricing/price_audit.py
"""
PriceHistory rows for changes of a product's price that do not come from a recommendation
(2026-12-11, BUG-338, BUG-327).

The audit rule wants a record (user_id, product_id, old_price, new_price, reason, timestamp)
of every pricing mutation. ApprovalService writes the row of an applied recommendation
(RECOMMENDATION_APPLIED, with its recommendation_id). Every other writer of
Product.current_price calls record_price_change() in the transaction that changes the price,
before its commit, so that the row and the price are committed, or rolled back, together:

  ProductService.update (PATCH /products/{id})                MANUAL
  PricePushService.push_price_to_platform                     MANUAL
  PriceSyncService.sync_product_price (the store's price)     SYNC
  ProductRepository.update (the store sync's repository)      SYNC
  ProductImportService (update_existing)                      IMPORT

The readers of PriceHistory want every change of the price, whatever made it: the price
history endpoint (the audit trail), the retrospective audit (the merchant's price on each
day) and the confidence calculator's price volatility (how much the price moves). The reason
column tells the changes apart.
"""

from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from models.price_history import ChangeReason, PriceHistory
from services.pricing.price_events import price_change_percent

# price_history.change_percent is NUMERIC(5, 2) NOT NULL (alembic 388bc29ec2d1).
_CHANGE_PERCENT_LIMIT = Decimal("999.99")
_CENT = Decimal("0.01")


def _stored_price(value: Any) -> Decimal | None:
    """
    A price as NUMERIC(10, 2) stores it: rounded half away from zero to the cent (a float
    through its shortest text: 29.49 -> Decimal("29.49")). None for no number.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
        if not number.is_finite():
            return None
        return number.quantize(_CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return None


def history_change_percent(old_price: Any, new_price: Any) -> Decimal:
    """
    change_percent for a PriceHistory row: the change from old_price to new_price in percent,
    within what the column holds (+-999.99). 0 where there is no percentage (no old price, or
    an old price of zero): the column takes no NULL.
    """
    change = price_change_percent(old_price, new_price)
    if change is None:
        change = Decimal("0")
    change = max(-_CHANGE_PERCENT_LIMIT, min(_CHANGE_PERCENT_LIMIT, change))
    return change.quantize(_CENT, rounding=ROUND_HALF_UP)


def record_price_change(
    session: AsyncSession,
    *,
    product_id: UUID,
    user_id: UUID,
    old_price: Any,
    new_price: Any,
    reason: ChangeReason,
) -> PriceHistory | None:
    """
    Add to `session` the PriceHistory row of a change of a product's current_price from
    old_price to new_price; the caller's commit writes it with the price. Pass plain values,
    read before the commit, and the product owner's id as user_id.

    Nothing is added when the price did not change as the column stores it (to the cent), or
    the new price is not a number. A product without a price had 0 (the column's default).
    Returns the row, or None.
    """
    reason = ChangeReason(reason)
    if reason is ChangeReason.RECOMMENDATION_APPLIED:
        raise ValueError("ApprovalService records an applied recommendation, with its recommendation_id")

    new = _stored_price(new_price)
    if new is None:
        return None
    old = _stored_price(old_price)
    if old is None:
        old = Decimal("0.00")
    if old == new:
        return None

    row = PriceHistory(
        user_id=user_id,
        product_id=product_id,
        old_price=old,
        new_price=new,
        change_percent=history_change_percent(old, new),
        change_reason=reason.value,
        recommendation_id=None,
        created_at=datetime.now(UTC),
    )
    session.add(row)
    return row
