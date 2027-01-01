# backend/services/notification/alert_scope.py
"""
Alert Scope - what becomes of the alert configurations of products that are deleted.

A deleted product leaves their lists (product_ids holds ids without a foreign key). A configuration that
loses its last product stays, switched off and with an empty list, which stands for no product: the
settings page says that its products were deleted. Null stands for every product.

Used for one product (services/products/cascade_delete.py) and for a shop's products
(services/integration/shop_erasure.py). The pricing rules: services/pricing/rule_scope.py.
"""

from collections.abc import Collection
from uuid import UUID

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.alert import AlertConfiguration
from services.pricing.rule_scope import existing_products


async def drop_products_from_alerts(
    session: AsyncSession, owners: Collection[UUID] | Select, product_ids: Collection[UUID], *, chunk_size: int = 500
) -> int:
    """
    Take the products out of their owners' alert configurations; how many were changed. The caller
    commits. To be called before their recommendations are locked and before anything is deleted: an alert
    that is made holds its configuration first, then refers to the product and the recommendation it names.

    owners: their ids, or a SELECT of them. chunk_size: the most ids in one IN (...) list.
    """
    gone = {str(product_id) for product_id in product_ids}
    rows = await session.execute(
        select(AlertConfiguration)
        .where(AlertConfiguration.user_id.in_(owners), AlertConfiguration.product_ids.is_not(None))
        .order_by(AlertConfiguration.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    configurations = [config for config in rows.scalars().all() if not gone.isdisjoint(config.product_ids or [])]
    others = {text for config in configurations for text in config.product_ids} - gone
    present = await existing_products(session, others, chunk_size) - gone
    for config in configurations:
        config.product_ids = [text for text in config.product_ids if text in present]
        if not config.product_ids:
            config.is_active = False
    return len(configurations)
