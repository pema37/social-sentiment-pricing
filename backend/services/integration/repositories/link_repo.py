# backend/services/integration/repositories/link_repo.py

"""
Product Integration Link Repository

Handles all database operations for ProductIntegrationLink model.
Single Responsibility: Only link CRUD operations.

PATCHED (2026-02-21):
- find_by_external_id: Added external_variant_id param for variant-level lookup
- find_any_by_external_product: NEW — sibling variant check (ignores variant_id)
- count_active: Uses COUNT() query instead of loading all rows
- disable_missing: Accepts (product_id, variant_id) tuples
- create/update_prices: No longer commit — caller batches commits

PATCHED (2026-03-26): 303.02 — create() takes sync_enabled (default True).

RESTORED (2026-11-30): merge ec8e55c (2026-03-26) resolved a conflict with a
pre-2026-02-21 copy of this file and silently dropped the 2026-02-21 patch. It
is re-applied here on top of the sync_enabled argument that merge brought in.

PATCHED (2026-12-11): find_active_for_product (BUG-324, adopting a product by SKU).

PATCHED (2026-12-23): find_active_of_products, keys_touched_since and turn_off (BUG-655).
"""

import logging
from collections.abc import Collection, Iterable
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.integration import ProductIntegrationLink

logger = logging.getLogger(__name__)


def utc_now() -> datetime:
    """Return current UTC time as naive datetime."""
    return datetime.now(UTC)


class LinkRepository:
    """
    Repository for ProductIntegrationLink database operations.

    Lookup key: (integration_id, external_product_id, external_variant_id)

    Note on commits: create() and update_prices() do NOT commit.
    The caller (ProductSyncHandler) batches commits per page for performance.
    Methods that are called standalone (disable_sync, disable_missing)
    DO commit since they have no batching caller.
    """

    def __init__(self, db: AsyncSession):
        self.db = db

    # ─── Lookups ─────────────────────────────────────────────────

    async def find_by_external_id(
        self,
        integration_id: UUID,
        external_product_id: str,
        external_variant_id: str | None = None,
    ) -> ProductIntegrationLink | None:
        """Find a link by integration + external product ID + variant ID.

        FIX: Added external_variant_id param. Without it, a multi-variant
        product's lookup would return an arbitrary variant's link.
        """
        stmt = select(ProductIntegrationLink).where(
            ProductIntegrationLink.integration_id == integration_id,
            ProductIntegrationLink.external_product_id == external_product_id,
        )
        if external_variant_id is not None:
            stmt = stmt.where(ProductIntegrationLink.external_variant_id == external_variant_id)
        else:
            stmt = stmt.where(ProductIntegrationLink.external_variant_id.is_(None))

        result = await self.db.execute(stmt)
        return result.scalars().first()

    async def find_by_external_product(
        self, integration_id: UUID, external_product_id: str
    ) -> dict[str | None, ProductIntegrationLink]:
        """
        Every link of a store product, by its variant's id (None: of a product without variants).

        Added 2026-12-24 (BUG-656): one query for a product, not one for each of its variants, which
        can be 2,048.
        """
        stmt = select(ProductIntegrationLink).where(
            ProductIntegrationLink.integration_id == integration_id,
            ProductIntegrationLink.external_product_id == external_product_id,
        )
        result = await self.db.execute(stmt)
        return {link.external_variant_id: link for link in result.scalars().all()}

    async def find_any_by_external_product(
        self,
        integration_id: UUID,
        external_product_id: str,
    ) -> ProductIntegrationLink | None:
        """Find ANY link for this external product (ignoring variant).

        Used to check if a sibling variant already created a Product record.
        For example, if variant "Red" already created a Product, variant "Blue"
        should link to the same Product instead of creating a new one.
        """
        stmt = (
            select(ProductIntegrationLink)
            .where(
                ProductIntegrationLink.integration_id == integration_id,
                ProductIntegrationLink.external_product_id == external_product_id,
            )
            .limit(1)
        )
        result = await self.db.execute(stmt)
        return result.scalars().first()

    async def find_active_for_product(
        self,
        product_id: UUID,
        integration_id: UUID,
    ) -> ProductIntegrationLink | None:
        """An active (sync_enabled) link of this integration to the product, if there is one.

        Added 2026-12-11 (BUG-324): a store sync adopts a product of the merchant with the
        store variant's SKU only while no active link of the same store holds it.
        """
        stmt = (
            select(ProductIntegrationLink)
            .where(
                ProductIntegrationLink.product_id == product_id,
                ProductIntegrationLink.integration_id == integration_id,
                ProductIntegrationLink.sync_enabled,
            )
            .limit(1)
        )
        result = await self.db.execute(stmt)
        return result.scalars().first()

    async def find_active_by_integration(
        self,
        integration_id: UUID,
    ) -> list[ProductIntegrationLink]:
        """Find all active (sync_enabled=True) links for an integration."""
        stmt = select(ProductIntegrationLink).where(
            ProductIntegrationLink.integration_id == integration_id,
            ProductIntegrationLink.sync_enabled,
        )
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def find_active_of_products(
        self,
        integration_id: UUID,
        external_product_ids: Collection[str],
    ) -> list[ProductIntegrationLink]:
        """The active links of these store products (a page of them, not a store's)."""
        stmt = select(ProductIntegrationLink).where(
            ProductIntegrationLink.integration_id == integration_id,
            ProductIntegrationLink.external_product_id.in_(external_product_ids),
            ProductIntegrationLink.sync_enabled,
        )
        return list((await self.db.execute(stmt)).scalars().all())

    async def keys_touched_since(self, integration_id: UUID, since: datetime) -> set[tuple[str, str | None]]:
        """
        (external_product_id, external_variant_id) of the active links written since then. While a sync
        runs, a webhook links a product made after the sync listed the store: it is not missing.
        """
        stmt = select(ProductIntegrationLink.external_product_id, ProductIntegrationLink.external_variant_id).where(
            ProductIntegrationLink.integration_id == integration_id,
            ProductIntegrationLink.sync_enabled,
            ProductIntegrationLink.updated_at >= since,
        )
        return {tuple(key) for key in (await self.db.execute(stmt)).all()}

    async def count_active(self, integration_id: UUID) -> int:
        """Count active links for an integration.

        FIX: Uses COUNT() query instead of loading all rows into memory.
        """
        stmt = select(func.count(ProductIntegrationLink.id)).where(
            ProductIntegrationLink.integration_id == integration_id,
            ProductIntegrationLink.sync_enabled,
        )
        result = await self.db.execute(stmt)
        return result.scalar() or 0

    # ─── Create / Update ─────────────────────────────────────────

    async def create(
        self,
        product_id: UUID,
        integration_id: UUID,
        external_product_id: str,
        external_variant_id: str | None,
        external_price: float | None,
        external_compare_at_price: float | None,
        sync_enabled: bool = True,
    ) -> ProductIntegrationLink:
        """Create a new integration link.

        Does NOT commit — caller batches commits per page.
        """
        link = ProductIntegrationLink(
            product_id=product_id,
            integration_id=integration_id,
            external_product_id=external_product_id,
            external_variant_id=external_variant_id,
            external_price=external_price,
            external_compare_at_price=external_compare_at_price,
            sync_enabled=sync_enabled,
            last_price_pull_at=utc_now(),
        )
        self.db.add(link)
        # FIX: Removed commit + refresh. Caller batches commits per page.
        # If caller needs the ID immediately, they should flush().
        return link

    async def update_prices(
        self,
        link: ProductIntegrationLink,
        external_price: float | None,
        external_compare_at_price: float | None,
    ) -> ProductIntegrationLink:
        """Update link with price data from external product.

        Does NOT commit — caller batches commits per page.
        """
        now = utc_now()

        link.external_price = external_price
        link.external_compare_at_price = external_compare_at_price
        link.last_price_pull_at = now
        link.updated_at = now

        self.db.add(link)
        # FIX: Removed commit + refresh. Caller batches commits per page.
        return link

    # ─── Disable / Soft Delete ───────────────────────────────────

    async def disable_sync(self, link: ProductIntegrationLink) -> ProductIntegrationLink:
        """Disable sync for a link (soft delete).

        This IS called standalone (not part of a batch), so it commits.
        """
        link.sync_enabled = False
        link.updated_at = utc_now()
        self.db.add(link)
        await self.db.commit()
        return link

    def turn_off(self, links: Iterable[ProductIntegrationLink]) -> int:
        """Turn off the links of items the store no longer has, and return their number. Does NOT commit."""
        number = 0
        for link in links:
            link.sync_enabled = False
            link.updated_at = utc_now()
            self.db.add(link)
            number += 1
        return number

    async def disable_missing(
        self,
        integration_id: UUID,
        seen_link_keys: set,
    ) -> int:
        """Disable sync for links whose external products/variants are gone.

        FIX: Accepts (external_product_id, external_variant_id) tuples
        instead of a flat set of product IDs. This correctly handles
        individual variant deletions — if variant "Red" is removed from
        Shopify but "Blue" still exists, only the Red link is disabled.

        Args:
            integration_id: The integration to check
            seen_link_keys: Set of (external_product_id, external_variant_id) tuples
                seen during the current sync

        Returns:
            Number of links disabled. An empty ``seen_link_keys`` disables nothing: it
            says the fetch saw no products, which is no evidence that every product is
            gone (callers decide what an empty fetch means, see
            ProductSyncHandler.sync_all_products).
        """
        if not seen_link_keys:
            logger.warning("disable_missing called with no seen products; nothing disabled")
            return 0

        # FIX: Check (product_id, variant_id) tuple, not just product_id
        disabled_count = self.turn_off(
            link
            for link in await self.find_active_by_integration(integration_id)
            if (link.external_product_id, link.external_variant_id) not in seen_link_keys
        )

        if disabled_count > 0:
            await self.db.commit()
            logger.info(f"Disabled sync for {disabled_count} deleted products/variants")

        return disabled_count
