"""
The store items a merchant unlinked (BUG-575, 2026-12-23).

Unlinking deletes the link's row, and nothing else said that the merchant had done it. The next
sync, or the next change of the item in the store, found the item's other variants linked and
linked this one again. The store's settings now keep the item, and the product it belonged to:

* A sync leaves such an item alone while nothing is linked to it (ProductSyncHandler._create_or_link).
  Linking it again needs no change here: a sync finds the item by its link.
* The merchant's relink of a store ("Fix Now") links these items too, as its text says.
* The product's page lists them (GET /products/{id}/sync-status), so that they can be linked again.
"""

from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.integration import Integration, ProductIntegrationLink

UNLINKED_ITEMS_SETTING = "unlinked_items"
# One entry per item a merchant unlinks by hand; past this many the oldest goes. They are part of the
# settings GET /integrations answers with.
MAX_UNLINKED_ITEMS = 1_000

StoreItem = tuple[str, str | None]


class UnlinkedItem(NamedTuple):
    external_product_id: str
    external_variant_id: str | None
    product_id: str


def store_item(external_product_id: str, external_variant_id: str | None) -> StoreItem:
    """
    The item's ids as a sync gives them. A product without variants is (X, None), also when its
    link still has the form of migration cbc9741ade41, (X, X).
    """
    return external_product_id, None if external_variant_id == external_product_id else external_variant_id


def read_unlinked_items(settings: Any) -> list[UnlinkedItem]:
    """The entries in an integration's settings, oldest first; what is not an entry is left out."""
    stored = settings.get(UNLINKED_ITEMS_SETTING) if isinstance(settings, dict) else None
    if not isinstance(stored, list):
        return []
    return [
        UnlinkedItem(*entry)
        for entry in stored
        if isinstance(entry, list)
        and len(entry) == 3
        and isinstance(entry[0], str)
        and (entry[1] is None or isinstance(entry[1], str))
        and isinstance(entry[2], str)
    ]


async def unlinked_store_items(db: AsyncSession, integration_id: UUID) -> list[UnlinkedItem]:
    """The store's items the merchant unlinked, as the database has them now (not as a loaded row does)."""
    settings = (await db.execute(select(Integration.settings).where(Integration.id == integration_id))).scalar()
    return read_unlinked_items(settings)


async def unlink(db: AsyncSession, link: ProductIntegrationLink) -> None:
    """
    Delete `link` on the merchant's word and note its item in the store's settings. Does not commit.

    A link that is off (sync_enabled) belongs to an item the store no longer has: deleting it only
    clears it away. Nothing is noted, and an older note about the item goes with it.
    """
    entry = UnlinkedItem(*store_item(link.external_product_id, link.external_variant_id), str(link.product_id))
    integration_id, still_in_store = link.integration_id, link.sync_enabled
    await db.delete(link)
    # The link's row before the store's: a sync writes them in this order too, so the two cannot
    # wait for each other.
    await db.flush()
    stmt = (
        select(Integration)
        .where(Integration.id == integration_id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    integration = (await db.execute(stmt)).scalars().one_or_none()
    if integration is None:
        return  # the store was deleted meanwhile, with its links
    noted = read_unlinked_items(integration.settings)
    items = [item for item in noted if item[:2] != entry[:2]]
    if still_in_store:
        items = [*items, entry][-MAX_UNLINKED_ITEMS:]
    if items != noted:
        # A new dict: the JSON column does not notice a change inside the one it holds.
        integration.settings = {
            **(integration.settings or {}),
            UNLINKED_ITEMS_SETTING: [list(item) for item in items],
        }
