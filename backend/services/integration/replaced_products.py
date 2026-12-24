"""
A store whose products were replaced, as the merchant confirmed (BUG-574), until a sync has linked the
new items (2026-12-24).

A confirmed sync turns off the links of the products that are gone, and links the store's new items with
their SKUs in their place. When it ended between the two (a page that used up its retries, the time
limit), the next sync missed nothing any more. So it was a routine one, which links nothing by SKU: it
reported success, and the merchant's prices no longer reached the store.

The store's settings now keep that a replacement is not finished, from the unlinking until a full sync has
stored every page of the store. A full sync that finds the note links the new items, as the confirmed one did.
"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.integration import Integration

REPLACING_PRODUCTS_SETTING = "replacing_products"


async def is_replacing_products(db: AsyncSession, integration_id: UUID) -> bool:
    """What the database says now, not what a loaded row does."""
    settings = (await db.execute(select(Integration.settings).where(Integration.id == integration_id))).scalar()
    return isinstance(settings, dict) and settings.get(REPLACING_PRODUCTS_SETTING) is True


async def note_replacing_products(db: AsyncSession, integration_id: UUID, replacing: bool) -> None:
    """
    Note that a replacement has begun, or that it is finished. Does not commit.

    Locks the store's row, so it comes after the links the same transaction writes (see unlinked_items.unlink).
    """
    if await is_replacing_products(db, integration_id) == replacing:
        return
    stmt = (
        select(Integration)
        .where(Integration.id == integration_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    integration = (await db.execute(stmt)).scalars().one_or_none()
    if integration is None:
        return
    # A new dict: the JSON column does not notice a change inside the one it holds.
    others = {key: value for key, value in (integration.settings or {}).items() if key != REPLACING_PRODUCTS_SETTING}
    integration.settings = {**others, REPLACING_PRODUCTS_SETTING: True} if replacing else others
