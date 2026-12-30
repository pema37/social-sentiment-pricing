# backend/services/pricing/price_events.py
"""
price_update events for committed changes of a product's price (2026-12-10).

One helper for every path that commits a new Product.current_price, so that they all send
the same event: ApprovalService (an applied recommendation), PricePushService
.push_price_to_platform, ProductService.update (PATCH /products/{id}) and
PriceSyncService.sync_product_price (the price read from the store). Until 2026-12-10 only
ApprovalService sent one, and an open dashboard kept showing the old price after the others.
Call it after the commit: an event for a change that is then rolled back would announce a
price that does not exist.

The event's change_percent is computed from the two prices it reports. The apply paths
used to send the recommendation's change_percent, which was computed against the price of
the day the recommendation was generated: when the price had changed since, the event
contradicted itself (and could even have the wrong sign).

Not sent from here (yet): the store's bulk product sync (product_repo) and the product
import, which write many prices at once.
"""

import asyncio
import logging
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from uuid import UUID

logger = logging.getLogger(__name__)

# The longest a committed price change waits on its event. A publish to Redis takes
# milliseconds; this bound keeps a hung Redis from holding up the request or task, and
# core.websocket stops publishing for a while after a publish that stalled, so a batch
# waits it out once.
_BROADCAST_TIMEOUT_SECONDS = 1.0


def _as_decimal(value: Any) -> Decimal | None:
    """A price as a Decimal (a float through its shortest text: 29.49 -> Decimal("29.49")); None for no number."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() else None


def price_change_percent(old_price: Any, new_price: Any) -> Decimal | None:
    """
    The change from old_price to new_price in percent, rounded to two decimals half up (as
    the recommendations' own change_percent is). None when there is no percentage: the old
    price is None or zero, or either price is not a number.
    """
    old, new = _as_decimal(old_price), _as_decimal(new_price)
    if old is None or new is None or old == 0:
        return None
    try:
        return ((new - old) / old * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None


async def emit_price_changed(
    product_id: UUID | str,
    user_id: UUID | str,
    old_price: Any,
    new_price: Any,
    recommendation_id: UUID | str | None = None,
) -> None:
    """
    Send price_update to the owner's open dashboards for a committed change of a product's
    price; nothing when the price did not change (or the new one is not a number).

    data: current_price (the new price), previous_price (the old one, or None), change_percent
    (computed from the two, see price_change_percent) and recommendation_id (the applied
    recommendation, None for other changes). Pass plain values, read before the commit.

    Best effort: never raises, and gives up after _BROADCAST_TIMEOUT_SECONDS.
    """
    try:
        old, new = _as_decimal(old_price), _as_decimal(new_price)
        if new is None or old == new:
            return
        change = price_change_percent(old, new)
        data = {
            "current_price": float(new),
            "previous_price": None if old is None else float(old),
            "change_percent": None if change is None else float(change),
            "recommendation_id": None if recommendation_id is None else str(recommendation_id),
        }
        # Deferred: the module as it is now, which is the one tests patch.
        from core.websocket import broadcast_price_update

        async with asyncio.timeout(_BROADCAST_TIMEOUT_SECONDS):
            await broadcast_price_update(str(product_id), data, str(user_id))
    except Exception as e:
        logger.warning(f"price_update event not sent for product {product_id}: {type(e).__name__}")
