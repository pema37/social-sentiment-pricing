# backend/services/pricing/price_sync_service.py
"""
Price Sync Service - Fetches live prices from connected e-commerce stores.

FIX (2026-01-28) Priority 1: Ensures recommendations show actual store price,
not stale DB data.
FIX (2026-02-19) Priority 1: Fixed broken import - models.product_link does not
exist. ProductIntegrationLink lives in models.integration.
FIX (2026-12-10): sync_product_price sends a price_update event once the price
read from the store is committed (services/pricing/price_events.py).
FIX (2026-12-11, BUG-338): the price read from the store is committed with its
PriceHistory row, reason SYNC (services/pricing/price_audit.py); it left no audit
record.
FIX (2026-12-11, audit-r2-2): _get_active_link took the first row of a query without
ORDER BY. For a product with several active links at different store prices (variants,
or stores) the row order could change between syncs, so current_price flipped between
the prices and each flip wrote a SYNC row. The link is the oldest now (created_at, then
id): the one whose price the store sync gave the product when it created it.
FIX (2026-12-23, BUG-012): a store whose saved credentials cannot be read is set to ERROR, as
one to reconnect; recommendations silently kept starting from the last known price.
FIX (2026-12-23, BUG-824): when the store of a product's link is in ERROR, there is no live price.
It was read from the product's next store, and stored as the product's price.
FIX (2026-12-24, BUG-726): get_live_price ends the transaction before it asks the store. The request
kept one of the API's database connections until the store had answered, generate-all for each of its
products.
FIX (2026-12-30, BUG-1065): a price that was changed here while the store answered is no longer taken for
the store's own change. A store has the price of an apply before the apply is committed: whoever read
the store just then wrote a second history row for it, reason SYNC.
"""

import logging
from decimal import Decimal
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.price_history import ChangeReason
from models.product import Product
from services.pricing.price_audit import record_price_change
from services.pricing.price_events import emit_price_changed

logger = logging.getLogger(__name__)


class PriceSyncService:
    """Fetches and syncs live prices from e-commerce platforms."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_live_price(self, product: Product, user_id: UUID) -> Decimal | None:
        """
        Fetch current live price from the connected e-commerce store.

        Commits the caller's transaction before the store is asked, so that no database connection is
        kept while it answers: not for a caller that holds a lock or has changes it may still undo.

        Returns:
            Live price as Decimal, or None if unable to fetch. When the store's saved
            credentials cannot be read, the store is set to ERROR (committed), as one to
            reconnect.
        """
        from services.integration.exceptions import CredentialsInvalidError
        from services.integration.stored_credentials import record_reconnect_required

        try:
            link, integration = await self._get_active_link(product.id, user_id)
            if not link:
                return None

            await self.db.commit()  # the connection goes back to the pool while the store answers (BUG-726)
            try:
                live_price = await self._fetch_from_platform(link, integration)
            except CredentialsInvalidError:
                logger.error("Live price: the saved credentials of integration %s cannot be used", integration.id)
                await record_reconnect_required(self.db, integration)
                await self.db.commit()
                return None
            if live_price:
                logger.debug(f"Fetched live price for product {product.id}: ${live_price}")
            return live_price

        except Exception as e:
            logger.warning(f"Failed to fetch live price for product {product.id} ({type(e).__name__})")
            return None

    async def as_in_the_store(self, product: Product, user_id: UUID) -> Product:
        """
        The product with the price its store shows now, for a request that stores nothing: itself, or a
        copy that belongs to no session. A generation writes that price first (sync_product_price).
        """
        live_price = await self.get_live_price(product, user_id)
        if live_price is None or live_price == product.current_price:
            return product
        return Product(**product.model_dump(exclude={"current_price"}), current_price=live_price)

    async def sync_product_price(self, product: Product, user_id: UUID) -> bool:
        """
        Sync product price from store to DB if different, with the PriceHistory row of
        the change (reason SYNC) in the same commit.

        Nothing is changed when the price was changed here while the store answered (by an apply,
        or the merchant): the answer may be older than that change, or be its price. The next run
        asks the store again.

        Returns:
            True if price was updated, False otherwise
        """
        live_price = await self.get_live_price(product, user_id)

        if live_price is None:
            return False

        if live_price != product.current_price:
            product_id, owner_id, old_price = product.id, product.user_id, product.current_price
            # The price as it is now, with the row locked as an apply locks it (ApprovalService._hold_price):
            # one that is at this product is waited for, as the change below would wait for it.
            now = await self.db.get(Product, product_id, populate_existing=True, with_for_update={"key_share": True})
            if now is None or now.current_price != old_price:
                await self.db.commit()  # gives the row free
                return False
            logger.info(
                f"Product {product_id} ({product.name}) price mismatch: DB=${old_price}, Store=${live_price}. Updating."
            )
            product.current_price = live_price
            self.db.add(product)
            # Nothing is recorded when the prices differ beyond the cent only.
            record_price_change(
                self.db,
                product_id=product_id,
                user_id=owner_id,
                old_price=old_price,
                new_price=live_price,
                reason=ChangeReason.SYNC,
            )
            await self.db.commit()
            await self.db.refresh(product)
            await emit_price_changed(product_id, user_id, old_price, live_price)
            return True

        return False

    async def _get_active_link(self, product_id: UUID, user_id: UUID) -> tuple:
        """
        Get the product's active link and its integration.

        audit-r2-2: always the same link when there are several: the oldest (created_at, then
        id). The store sync (ProductSyncHandler._create_or_link) gives a new product the price
        of the variant whose link it creates first, so this is the variant the price came from.
        BUG-824: a store in ERROR counts for the choice, and then there is no link: the next one
        is of another store, whose price is not this one's.
        """
        from models.integration import Integration, IntegrationStatus, ProductIntegrationLink

        stmt = (
            select(ProductIntegrationLink, Integration)
            .join(Integration, ProductIntegrationLink.integration_id == Integration.id)
            .where(ProductIntegrationLink.product_id == product_id)
            .where(Integration.user_id == user_id)
            .where(Integration.status.in_((IntegrationStatus.ACTIVE, IntegrationStatus.ERROR)))
            .where(ProductIntegrationLink.sync_enabled)
            .order_by(ProductIntegrationLink.created_at.asc(), ProductIntegrationLink.id.asc())
        )
        result = await self.db.execute(stmt)
        row = result.first()

        if not row:
            logger.debug(f"No active integration link for product {product_id}")
            return None, None
        if row[1].status == IntegrationStatus.ERROR:
            logger.debug(f"No live price for product {product_id}: the connection of its store is in error")
            return None, None

        return row

    async def _fetch_from_platform(self, link, integration) -> Decimal | None:
        """Fetch price from specific platform."""
        if integration.platform == "shopify":
            return await self._fetch_shopify_price(link, integration)
        elif integration.platform == "woocommerce":
            return await self._fetch_woocommerce_price(link, integration)
        else:
            logger.warning(f"Unknown platform: {integration.platform}")
            return None

    async def _fetch_shopify_price(self, link, integration) -> Decimal | None:
        """Fetch price from Shopify."""
        from core.encryption import decrypt_token
        from services.integration.shopify_service import ShopifyService
        from services.integration.stored_credentials import credential_reader
        from services.integration.token_manager import get_access_token

        service = ShopifyService()
        access_token = await get_access_token(
            self.db, integration, decrypt=credential_reader(integration, decrypt_token)
        )
        product = await service.fetch_single_product(
            store_url=integration.store_url,
            access_token=access_token,
            external_product_id=link.external_product_id,
        )

        if not product:
            return None

        # Match the specific variant if we have a variant ID
        if link.external_variant_id and product.variants:
            for variant in product.variants:
                if variant.id == link.external_variant_id:
                    return Decimal(str(variant.price)) if variant.price is not None else None

        # Fall back to product-level price
        if product.price is not None:
            return Decimal(str(product.price))
        return None

    async def _fetch_woocommerce_price(self, link, integration) -> Decimal | None:
        """Fetch price from WooCommerce."""
        from core.encryption import decrypt_token
        from services.integration.stored_credentials import credential_reader
        from services.integration.woocommerce_service import WooCommerceService

        service = WooCommerceService()
        access_token = credential_reader(integration, decrypt_token)(integration.access_token_encrypted)
        product = await service.fetch_single_product(
            store_url=integration.store_url,
            access_token=access_token,
            external_product_id=link.external_product_id,
        )

        if not product:
            return None

        if product.price is not None:
            return Decimal(str(product.price))
        return None
