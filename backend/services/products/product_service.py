# backend/services/products/product_service.py
"""
Product Service
===============

Business logic for product CRUD operations.
Controllers call this service - they don't contain business logic themselves.

PATCHED (2025-01-07): Fixed price suggestion to include competitor prices.
PATCHED (2025-01-08): Fixed 3 critical bugs causing price suggestion failures:
  - Bug 1: Missing await on async method calculate_aggregate
  - Bug 2: Wrong key name (average_compound vs average_score)
  - Bug 3: Wrong data format passed to calculate_aggregate (dict vs SentimentResult)
  - FIX: Now calculates aggregate directly from Sentiment records
FIX (2026-12-11, audit-v-1): update() refuses a change of current_price of a product whose
price comes from a connected store (StoreManagedPriceError, answered 409). The change stayed
local: the store kept its price, and the next store sync put it back. A store in ERROR or
PAUSED counts as connected: its links stay, and the sync puts the store's price back once
the store is active again.

Best Practices Applied:
- Thin Controllers: Route handlers just validate and delegate
- Dependency Injection: Session passed in, not created
- Single Responsibility: Only handles product CRUD
- Reusability: Can be called from routes, background tasks, CLI, etc.
"""

import builtins
import logging
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import func, select

from models.competitor import Competitor
from models.competitor_product import CompetitorProduct
from models.product import Product
from models.sentiment import Sentiment
from schemas.product import ProductCreate, ProductUpdate
from services.pricing_engine import CompetitorPriceData, pricing_engine

from .cascade_delete import cascade_delete_product

logger = logging.getLogger(__name__)

# What the merchant is told when update() refuses a price the store owns (audit-v-1).
STORE_MANAGED_PRICE_MESSAGE = (
    "This product's price comes from your store. Change the price in your store; "
    "ActualPrice picks it up at the next sync."
)


class StoreManagedPriceError(Exception):
    """
    update() was asked to change current_price of a product whose price comes from a store:
    it has a link with sync enabled to an integration of the product's owner that is not
    disconnected (ACTIVE, ERROR or PAUSED). Nothing of the update was applied.
    """

    def __init__(self, product_id: UUID):
        self.product_id = product_id
        super().__init__(STORE_MANAGED_PRICE_MESSAGE)


def _to_the_cent(value: Any) -> Decimal | None:
    """A price as the NUMERIC(10, 2) column keeps it; None for no number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
        return number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) if number.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


class ProductService:
    """
    Product business logic service.

    Usage:
        service = ProductService(session)
        product = await service.create(user_id, data)
        products, total = await service.list(user_id, page=1, page_size=20)
        await service.delete(product_id, user_id)
    """

    def __init__(self, session: AsyncSession):
        self.session = session

    # ═══════════════════════════════════════════════════════════════════════
    # CREATE
    # ═══════════════════════════════════════════════════════════════════════

    async def create(
        self,
        user_id: UUID,
        data: ProductCreate,
    ) -> Product:
        """
        Create a new product.

        - Sets current_price = base_price initially
        - Associates with user
        - Returns created product with ID
        """
        product = Product(
            user_id=user_id,
            name=data.name,
            sku=data.sku,
            description=data.description,
            category=data.category,
            image_url=data.image_url,
            is_active=data.is_active,
            base_price=data.base_price,
            current_price=data.base_price,  # Start at base price
            cost=data.cost,
            min_price=data.min_price,
            max_price=data.max_price,
            sentiment_multiplier=data.sentiment_multiplier,
            auto_pricing_enabled=data.auto_pricing_enabled,
            keywords=data.keywords,
        )

        self.session.add(product)
        await self.session.commit()
        await self.session.refresh(product)

        logger.info(f"Created product {product.id} for user {user_id}")
        return product

    # ═══════════════════════════════════════════════════════════════════════
    # READ
    # ═══════════════════════════════════════════════════════════════════════

    async def get_by_id(
        self,
        product_id: UUID,
        user_id: UUID | None = None,
    ) -> Product | None:
        """
        Get a product by ID.

        Args:
            product_id: The product UUID
            user_id: If provided, verifies ownership

        Returns:
            Product or None if not found / not authorized
        """
        product = await self.session.get(Product, product_id)

        if not product:
            return None

        # If user_id provided, verify ownership
        if user_id and product.user_id != user_id:
            return None

        return product

    async def list(
        self,
        user_id: UUID,
        page: int = 1,
        page_size: int = 20,
        is_active: bool | None = None,
        category: str | None = None,
        search: str | None = None,
    ) -> tuple[list[Product], int]:
        """
        List products for a user with pagination.

        Returns:
            Tuple of (products, total_count)
        """
        # Build base query
        base_query = select(Product).where(Product.user_id == user_id)

        # Apply filters
        if is_active is not None:
            base_query = base_query.where(Product.is_active == is_active)
        if category:
            base_query = base_query.where(Product.category == category)
        if search:
            pattern = f"%{search}%"
            base_query = base_query.where(Product.name.ilike(pattern) | Product.sku.ilike(pattern))

        # Get total count
        count_stmt = select(func.count()).select_from(base_query.subquery())
        count_result = await self.session.execute(count_stmt)
        total = count_result.scalar() or 0

        # Get paginated items
        offset = (page - 1) * page_size
        items_stmt = base_query.order_by(Product.created_at.desc()).offset(offset).limit(page_size)
        result = await self.session.execute(items_stmt)
        products = list(result.scalars().all())

        return products, total

    # ═══════════════════════════════════════════════════════════════════════
    # UPDATE
    # ═══════════════════════════════════════════════════════════════════════

    async def update(
        self,
        product_id: UUID,
        user_id: UUID,
        data: ProductUpdate,
    ) -> Product | None:
        """
        Update a product (partial update).

        A change of current_price sends a price_update event once committed (2026-12-10),
        and is committed with its PriceHistory row, reason MANUAL (2026-12-11).

        audit-v-1 (2026-12-11): a product whose price comes from a store (see
        _price_comes_from_a_store) keeps it. Such a change stayed local, and the next sync put
        the store's price back. A change of current_price (to the cent) of such a product
        raises StoreManagedPriceError before anything is applied; the price it already has,
        and updates without a price, go through.

        Returns:
            Updated product or None if not found / not authorized

        Raises:
            StoreManagedPriceError: current_price would change, and the store owns the price.
        """
        product = await self.get_by_id(product_id, user_id)

        if not product:
            return None

        old_price = product.current_price

        # Only update provided fields
        update_data = data.model_dump(exclude_unset=True)
        if (
            "current_price" in update_data
            and _to_the_cent(update_data["current_price"]) != _to_the_cent(old_price)
            and await self._price_comes_from_a_store(product)
        ):
            raise StoreManagedPriceError(product.id)

        for key, value in update_data.items():
            setattr(product, key, value)

        product.updated_at = datetime.now(UTC)

        self.session.add(product)
        if "current_price" in update_data:
            # Deferred imports: importing this module stays free of services.pricing.
            from models.price_history import ChangeReason
            from services.pricing.price_audit import record_price_change

            # Nothing is recorded when the price is the one it was.
            record_price_change(
                self.session,
                product_id=product.id,
                user_id=product.user_id,
                old_price=old_price,
                new_price=product.current_price,
                reason=ChangeReason.MANUAL,
            )
        await self.session.commit()
        await self.session.refresh(product)

        logger.info(f"Updated product {product_id}")

        if "current_price" in update_data:
            # Deferred import: importing this module stays free of services.pricing.
            from services.pricing.price_events import emit_price_changed

            # Nothing is sent when the price is the one it was.
            await emit_price_changed(product_id, user_id, old_price, product.current_price)
        return product

    async def _price_comes_from_a_store(self, product: Product) -> bool:
        """
        Whether the store sync owns the product's price: the product has a link with sync
        enabled to an integration of its owner that is not disconnected.

        With an ACTIVE integration these are the links PriceSyncService._get_active_link reads,
        whose store price the sync writes back. An integration in ERROR (the store refused the
        stored token) or PAUSED keeps its links, and becomes ACTIVE again (OAuth reconnects the
        same integration, SyncService resets ERROR when a sync starts, the merchant unpauses
        it): the sync then writes the store's price back over a price changed here meanwhile.
        A DISCONNECTED integration (the merchant disconnected the store) does not count.
        """
        # Deferred import: tests import this module on stand-in models (test_product_service.py).
        from models.integration import Integration, IntegrationStatus, ProductIntegrationLink

        stmt = (
            select(ProductIntegrationLink.id)
            .join(Integration, ProductIntegrationLink.integration_id == Integration.id)
            .where(ProductIntegrationLink.product_id == product.id)
            .where(Integration.user_id == product.user_id)
            .where(
                Integration.status.in_((IntegrationStatus.ACTIVE, IntegrationStatus.ERROR, IntegrationStatus.PAUSED))
            )
            .where(ProductIntegrationLink.sync_enabled)
            .limit(1)
        )
        result = await self.session.execute(stmt)
        return result.first() is not None

    # ═══════════════════════════════════════════════════════════════════════
    # DELETE
    # ═══════════════════════════════════════════════════════════════════════

    async def delete(
        self,
        product_id: UUID,
        user_id: UUID,
    ) -> bool:
        """
        Delete a product and all related data.

        Returns:
            True if deleted, False if not found / not authorized
        """
        product = await self.get_by_id(product_id, user_id)

        if not product:
            return False

        try:
            # Delete all related records first (FK constraints)
            deleted_counts = await cascade_delete_product(self.session, product_id)

            # Now delete the product itself
            await self.session.delete(product)
            await self.session.commit()

            logger.info(f"Deleted product {product_id} and {sum(deleted_counts.values())} related records")
            return True

        except Exception as e:
            await self.session.rollback()
            logger.error(f"Failed to delete product {product_id}: {e}")
            raise

    # ═══════════════════════════════════════════════════════════════════════
    # AI PRICE SUGGESTION
    # ═══════════════════════════════════════════════════════════════════════

    async def _fetch_competitor_prices(
        self,
        product_id: UUID,
    ) -> builtins.list[CompetitorPriceData]:
        """
        Fetch competitor prices linked to this product.

        Returns:
            List of CompetitorPriceData objects for the pricing engine
        """
        # Query competitor products linked to this product
        stmt = (
            select(CompetitorProduct, Competitor)
            .join(Competitor, CompetitorProduct.competitor_id == Competitor.id)
            .where(CompetitorProduct.product_id == product_id)
            .where(CompetitorProduct.is_active)
        )
        result = await self.session.execute(stmt)
        rows = result.all()

        competitor_prices = []
        for cp, competitor in rows:
            # Skip if no price set or price is invalid
            if not cp.current_price or cp.current_price <= 0:
                logger.debug(f"Skipping competitor {competitor.name}: no valid price")
                continue

            # Skip obviously bad prices (scraping errors)
            if cp.current_price > Decimal("10000"):
                logger.debug(f"Skipping competitor {competitor.name}: price too high ({cp.current_price})")
                continue

            competitor_prices.append(
                CompetitorPriceData(
                    competitor_name=competitor.name,
                    competitor_price=cp.current_price,
                    price_difference=Decimal("0"),  # Will be calculated by pricing engine
                    price_difference_percent=Decimal("0"),
                    last_updated=cp.last_checked_at or datetime.now(UTC),
                    is_promotion=getattr(cp, "is_promotion", False),
                )
            )

        return competitor_prices

    async def get_price_suggestion(
        self,
        product_id: UUID,
        user_id: UUID,
    ) -> dict | None:
        """
        Get AI-powered price suggestion based on sentiment AND competitor data.

        PATCHED (2025-01-08): Fixed 3 bugs:
        - Bug 1: Was missing await on async method
        - Bug 2: Was using wrong key name (average_compound vs average_score)
        - Bug 3: Was passing wrong data format to calculate_aggregate
        - FIX: Now calculates aggregate directly from Sentiment records

        Returns:
            Price suggestion dict or None if product not found
        """
        product = await self.get_by_id(product_id, user_id)

        if not product:
            return None

        # ════════════════════════════════════════════════════════════════════
        # STEP 1: Fetch sentiment data
        # ════════════════════════════════════════════════════════════════════
        stmt = select(Sentiment).where(Sentiment.product_id == product_id)
        result = await self.session.execute(stmt)
        sentiments = result.scalars().all()

        # ════════════════════════════════════════════════════════════════════
        # FIXED: Calculate aggregate directly from Sentiment records
        # Don't use sentiment_analyzer.calculate_aggregate - it expects
        # SentimentResult objects, not dicts or Sentiment models
        # ════════════════════════════════════════════════════════════════════
        if sentiments:
            total = len(sentiments)
            # Sum all compound scores and calculate average
            score_sum = sum(float(s.compound_score) for s in sentiments)
            avg_score = score_sum / total if total > 0 else 0.0
            sentiment_score = Decimal(str(round(avg_score, 3)))
            mention_volume = total

            logger.debug(f"Product {product_id}: calculated sentiment from {total} records, avg_score={avg_score:.3f}")
        else:
            sentiment_score = Decimal("0")
            mention_volume = 0
            logger.debug(f"Product {product_id}: no sentiment records found")

        # ════════════════════════════════════════════════════════════════════
        # STEP 2: Fetch competitor prices
        # ════════════════════════════════════════════════════════════════════
        competitor_prices = await self._fetch_competitor_prices(product_id)

        logger.info(
            f"Price suggestion for {product_id}: sentiment_score={sentiment_score}, "
            f"mentions={mention_volume}, competitors={len(competitor_prices)}"
        )

        # ════════════════════════════════════════════════════════════════════
        # STEP 3: Generate suggestion with ALL available data
        # ════════════════════════════════════════════════════════════════════
        suggestion = pricing_engine.calculate_suggestion(
            product=product,
            sentiment_score=sentiment_score,
            mention_volume=mention_volume,
            competitor_prices=competitor_prices if competitor_prices else None,
        )

        # ════════════════════════════════════════════════════════════════════
        # STEP 4: Add data source flag for frontend
        # ════════════════════════════════════════════════════════════════════
        has_sentiment = mention_volume > 0
        has_competitors = len(competitor_prices) > 0

        if has_sentiment and has_competitors:
            suggestion["factors"]["data_source"] = "sentiment_and_competitor"
        elif has_competitors:
            suggestion["factors"]["data_source"] = "competitor_only"
        elif has_sentiment:
            suggestion["factors"]["data_source"] = "sentiment_only"
        else:
            suggestion["factors"]["data_source"] = "none"
            suggestion["factors"]["warning"] = (
                "No sentiment or competitor data available. "
                "Add keywords for sentiment tracking or link competitor products."
            )

        return suggestion
