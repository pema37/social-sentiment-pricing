"""
The store items a merchant unlinked (BUG-575, 2026-12-23), or whose product they deleted here (BUG-657).

Unlinking deletes the link's row, and nothing else said that the merchant had done it. The next
sync, or the next change of the item in the store, found the item's other variants linked and
linked this one again. The store's settings now keep the item, and the product it belonged to:

* A sync leaves such an item alone while nothing is linked to it (ProductSyncHandler._create_or_link).
  Linking it again needs no change here: a sync finds the item by its link.
* The merchant's relink of a store ("Fix Now") links these items too, as its text says.
* The product's page lists them (GET /products/{id}/sync-status), so that they can be linked again.

Deleting a product deletes its links too, and the next sync imported its items again, as a new product
without its rules, limits and history. Since 2026-12-29 they are noted like unlinked ones. No page shows
a deleted product, so the integrations page says how many items of a store are left out, and offers
the relink there (GET /diagnostic/integration-health, items_left_out). The relink takes the notes about
deleted products away when it starts, so one made later is about a product deleted while it runs.
"""

from collections.abc import Callable, Collection, Iterable
from typing import Any, NamedTuple
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.integration import Integration, ProductIntegrationLink
from models.product import Product

UNLINKED_ITEMS_SETTING = "unlinked_items"
# One entry per item a merchant unlinks by hand, and per item of a product they delete; past this many the
# oldest goes. They are part of the settings GET /integrations answers with.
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


def items_left_out(settings: Any, linked: Iterable[StoreItem]) -> int:
    """
    How many of the store's products a sync leaves out, in whole or in part: those with a note about an
    item nothing is linked to now. `linked` are the store's items that have a link (store_item).
    """
    linked = set(linked)
    linked_products = {external_product_id for external_product_id, _ in linked}

    def left_out(item: UnlinkedItem) -> bool:
        if item.external_variant_id is None:  # the whole item (see note_deleted_product)
            return item.external_product_id not in linked_products
        return item[:2] not in linked

    return len({item.external_product_id for item in read_unlinked_items(settings) if left_out(item)})


async def unlink(db: AsyncSession, link: ProductIntegrationLink) -> None:
    """
    Delete `link` on the merchant's word and note its item in the store's settings. Does not commit.

    A link that is off (sync_enabled) belongs to an item the store no longer has: deleting it only
    clears it away. Nothing is noted, and an older note about the item goes with it.
    """
    entry = UnlinkedItem(*store_item(link.external_product_id, link.external_variant_id), str(link.product_id))
    integration_id, still_in_store = link.integration_id, link.sync_enabled
    await db.delete(link)
    await db.flush()
    await _change_notes(db, integration_id, lambda item: item[:2] != entry[:2], [entry] if still_in_store else [])


async def linked_items(db: AsyncSession, product_id: UUID) -> dict[UUID, list[StoreItem]]:
    """
    The items a product is linked to, by store. Without those whose link is off: the store no longer
    has them. To be read before the product is deleted, for note_deleted_product.
    """
    stmt = select(
        ProductIntegrationLink.integration_id,
        ProductIntegrationLink.external_product_id,
        ProductIntegrationLink.external_variant_id,
    ).where(ProductIntegrationLink.product_id == product_id, ProductIntegrationLink.sync_enabled)
    items: dict[UUID, list[StoreItem]] = {}
    for integration_id, external_product_id, external_variant_id in (await db.execute(stmt)).all():
        items.setdefault(integration_id, []).append(store_item(external_product_id, external_variant_id))
    return items


async def note_deleted_product(db: AsyncSession, product_id: UUID, items: dict[UUID, list[StoreItem]]) -> None:
    """
    Note the store items (linked_items) of a product the merchant has deleted, so that no sync imports them
    again. After the links are deleted, in the same transaction. Does not commit.

    One entry for an item without any link left, however many variants it has: a sync leaves all of it
    alone. One for each variant when another product still has links of the item.
    """
    for integration_id in sorted(items):  # in one order, so that two deletions cannot wait for each other
        stmt = select(ProductIntegrationLink.external_product_id).where(
            ProductIntegrationLink.integration_id == integration_id,
            ProductIntegrationLink.external_product_id.in_({item_id for item_id, _ in items[integration_id]}),
        )
        still_linked = set((await db.execute(stmt)).scalars())
        entries = {
            UnlinkedItem(item_id, variant_id if item_id in still_linked else None, str(product_id)): None
            for item_id, variant_id in items[integration_id]
        }
        noted_now = {entry[:2] for entry in entries}
        await _change_notes(db, integration_id, lambda item, now=noted_now: item[:2] not in now, entries)


async def of_deleted_products(db: AsyncSession, items: Iterable[UnlinkedItem]) -> set[UnlinkedItem]:
    """Those of the noted `items` whose product does not exist any more."""
    items = set(items)
    ids = {item.product_id: _as_uuid(item.product_id) for item in items}
    asked = {product_id for product_id in ids.values() if product_id}
    stmt = select(Product.id).where(Product.id.in_(asked))
    existing = set((await db.execute(stmt)).scalars()) if asked else set()
    return {item for item in items if ids[item.product_id] not in existing}


async def product_unlinked_from(
    db: AsyncSession, integration: Integration, items: list[UnlinkedItem], item: StoreItem
) -> Product | None:
    """
    The product the merchant unlinked a store item from, as `items` note it, unless it is linked to another
    item of the store by now. Only one of the merchant's: PATCH /integrations/{id} stores any settings.

    A variant the store product got since has no note, and none has when its options were made again. The
    notes about its other variants count then (BUG-678, _only_product_of).
    """
    named = next((noted.product_id for noted in items if noted[:2] == item), None) or _only_product_of(items, item[0])
    product_id = _as_uuid(named) if named else None
    if product_id is None:
        return None
    linked = select(ProductIntegrationLink.id).where(
        ProductIntegrationLink.product_id == Product.id,
        ProductIntegrationLink.integration_id == integration.id,
        ProductIntegrationLink.sync_enabled,
    )
    stmt = select(Product).where(Product.id == product_id, Product.user_id == integration.user_id, ~linked.exists())
    return (await db.execute(stmt)).scalars().first()


async def made_again(
    db: AsyncSession, integration_id: UUID, item: StoreItem, product_id: UUID, variants: Collection[str]
) -> bool:
    """
    Whether the store product of an `item` that the merchant unlinked from this product has none of the sizes
    they unlinked any more, but other `variants`. To link the item again is to link those then (BUG-1173).

    Not while anything of it is linked: a sync gives the new ones to that product. And not when a size was
    unlinked from another product too: which of the two would get them?
    """
    noted = [noted for noted in await unlinked_store_items(db, integration_id) if noted.external_product_id == item[0]]
    if item not in {entry[:2] for entry in noted} or {_as_uuid(entry.product_id) for entry in noted} != {product_id}:
        return False
    if any(entry.external_variant_id in variants for entry in noted):
        return False
    linked = select(ProductIntegrationLink.id).where(
        ProductIntegrationLink.integration_id == integration_id,
        ProductIntegrationLink.external_product_id == item[0],
    )
    return (await db.execute(linked.limit(1))).scalars().first() is None


async def forget_deleted_products(db: AsyncSession, integration_id: UUID) -> None:
    """
    For the merchant's relink of a store, before it starts: take away the notes about products they
    deleted, so that every sync from now on imports those items, and nothing is said any more about one the
    store does not have either. A note made after this is about a product deleted since. Does not commit.
    """
    forgotten = await of_deleted_products(db, await unlinked_store_items(db, integration_id))
    if forgotten:
        await _change_notes(db, integration_id, lambda item: item not in forgotten)


async def forget_items(db: AsyncSession, integration_id: UUID, gone: Callable[[UnlinkedItem], bool]) -> None:
    """
    For the merchant's relink, or a link they make by hand: take away the notes about items the store
    turned out not to have (`gone`). Nothing can link such an item, and it would be counted as left out for
    good. After the links are flushed. Does not commit.
    """
    if any(map(gone, await unlinked_store_items(db, integration_id))):
        await _change_notes(db, integration_id, lambda item: not gone(item))


async def forget_store_product(db: AsyncSession, integration_id: UUID, external_product_id: str) -> bool:
    """
    Take away the notes about a product the store has deleted for good; whether there was any. After its
    links are turned off and flushed. Does not commit.
    """
    noted = await unlinked_store_items(db, integration_id)
    if not any(item.external_product_id == external_product_id for item in noted):
        return False
    await _change_notes(db, integration_id, lambda item: item.external_product_id != external_product_id)
    return True


def _only_product_of(items: list[UnlinkedItem], external_product_id: str) -> str | None:
    """
    The product that the notes about a store product name, when it is only one. None when another store product
    was unlinked from it too: which of the two would get it?
    """
    named = {item.product_id for item in items if item.external_product_id == external_product_id}
    unlinked_from_it = {item.external_product_id for item in items if item.product_id in named}
    return named.pop() if len(named) == len(unlinked_from_it) == 1 else None


def _as_uuid(text: str) -> UUID | None:
    try:
        return UUID(text)
    except ValueError:
        return None


async def _change_notes(
    db: AsyncSession, integration_id: UUID, keep: Callable[[UnlinkedItem], bool], note: Iterable[UnlinkedItem] = ()
) -> None:
    """
    Take the notes that are not to `keep` out of a store's settings and add `note`. To be called when the
    links are changed and flushed: the link's row before the store's. A sync writes them in this order too,
    so the two cannot wait for each other.
    """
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
    items = [*filter(keep, noted), *note][-MAX_UNLINKED_ITEMS:]
    if items != noted:
        # A new dict: the JSON column does not notice a change inside the one it holds.
        integration.settings = {
            **(integration.settings or {}),
            UNLINKED_ITEMS_SETTING: [list(item) for item in items],
        }
