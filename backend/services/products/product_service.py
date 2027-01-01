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
local: the store kept its price, and PriceSyncService, which reads it before a recommendation is
made, put it back. A store in ERROR or PAUSED counts as connected: its links stay, and its price
is put back once the store is active again.
FIX (2026-12-23, BUG-921): _fetch_competitor_prices read CompetitorProduct.last_checked_at, which
the model did not have, so the price suggestion of every product with a priced, active competitor
failed. It reads last_price_update.
FIX (2026-12-23, BUG-966): list() narrows the products to a store platform and orders them. The
products page did both in the browser, with the 20 products of the page it was showing.

Best Practices Applied:
- Thin Controllers: Route handlers just validate and delegate
- Dependency Injection: Session passed in, not created
- Single Responsibility: Only handles product CRUD
- Reusability: Can be called from routes, background tasks, CLI, etc.
"""

import builtins
import logging
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import case
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import func, select

from models.competitor import Competitor
from models.competitor_price_history import CompetitorPriceHistory
from models.competitor_product import CompetitorProduct
from models.product import Product
from models.sentiment import Sentiment
from schemas.product import ProductCreate, ProductUpdate
from services.integration.store_currency import comparable_prices
from services.pricing_engine import CompetitorPriceData, pricing_engine

from .cascade_delete import cascade_delete_product

logger = logging.getLogger(__name__)

# What list() can narrow the products to: those with a link to a store of the platform, whatever
# the store's state, or ("unlinked") those without a link to a connected store. A store the
# merchant disconnected keeps its links, so its products are of its platform and unlinked too.
ProductPlatform = Literal["shopify", "woocommerce", "unlinked"]

# What list() can order the products by; "status" has the active ones first.
ProductOrder = Literal["name", "category", "base_price", "current_price", "status"]

# A competitor's price counts as a promotion once its page shows less than this part of the old price ...
# (PricingEngine._generate_reasoning tells the merchant both numbers.)
PROMOTION_BELOW = Decimal("0.9")
# ... and for how long at most. A price that stays low gets no new entry in the history, so nothing says
# when it has become the normal one.
PROMOTION_LASTS = timedelta(days=30)

# What the merchant is told when update() refuses a price the store owns (audit-v-1).
STORE_MANAGED_PRICE_MESSAGE = "This product's price comes from your store. Change the price in your store."


class StoreManagedPriceError(Exception):
    """
    update() was asked to change current_price of a product whose price comes from a store:
    it has a link with sync enabled to an integration of the product's owner that is not
    disconnected (ACTIVE, ERROR or PAUSED). Nothing of the update was applied.
    """

    def __init__(self, product_id: UUID):
        self.product_id = product_id
        super().__init__(STORE_MANAGED_PRICE_MESSAGE)


class PriceLimitsError(Exception):
    """update() would leave the product with a min price that is not below its max price. Nothing was applied."""


def _check_price_limits(product: Product, changes: dict[str, Any]) -> None:
    """
    The form compares the two limits it shows, and sends only the one that was changed: the other can be a newer
    one by now (BUG-675). Limits that were stored that way stay, whatever else the update changes.
    """
    limits = [_to_the_cent(changes.get(name, getattr(product, name))) for name in ("min_price", "max_price")]
    if None in limits or limits == [product.min_price, product.max_price]:
        return
    lowest, highest = limits
    if lowest >= highest:
        raise PriceLimitsError(
            f"Min price must be less than max price. With this change they would be {lowest} and {highest}."
        )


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
        platform: ProductPlatform | None = None,
        sort_by: ProductOrder | None = None,
        descending: bool = False,
    ) -> tuple[list[Product], int]:
        """
        List products for a user with pagination, the newest first unless `sort_by` says otherwise.

        Returns:
            Tuple of (products, total_count): the products of the page, and how many the filters leave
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
        if platform:
            base_query = base_query.where(self._is_of_platform(user_id, platform))

        # Get total count
        count_stmt = select(func.count()).select_from(base_query.subquery())
        count_result = await self.session.execute(count_stmt)
        total = count_result.scalar() or 0

        # Get paginated items
        offset = (page - 1) * page_size
        items_stmt = base_query.order_by(*self._ordered(sort_by, descending)).offset(offset).limit(page_size)
        result = await self.session.execute(items_stmt)
        products = list(result.scalars().all())

        return products, total

    @staticmethod
    def _is_of_platform(user_id: UUID, platform: ProductPlatform) -> Any:
        """The condition for the user's products of `platform` (see ProductPlatform)."""
        # Deferred import: tests import this module on stand-in models (test_product_service.py).
        from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink

        links = (
            select(ProductIntegrationLink.id)
            .join(Integration, ProductIntegrationLink.integration_id == Integration.id)
            .where(ProductIntegrationLink.product_id == Product.id)
            .where(Integration.user_id == user_id)
        )
        if platform == "unlinked":
            return ~links.where(Integration.status != IntegrationStatus.DISCONNECTED).exists()
        return links.where(Integration.platform == EcommercePlatform(platform)).exists()

    @staticmethod
    def _ordered(sort_by: ProductOrder | None, descending: bool) -> builtins.list[Any]:
        """
        What list() orders by. The id comes last: products alike in the rest (one category, one
        price) keep their places from page to page, so none is shown twice and none is left out.
        """
        if sort_by is None:
            return [Product.created_at.desc(), Product.id]
        if sort_by == "name":
            column = func.lower(Product.name)
        elif sort_by == "category":
            column = func.lower(func.coalesce(Product.category, ""))
        elif sort_by == "status":
            column = case((Product.is_active, 0), else_=1)
        else:
            column = Product.base_price if sort_by == "base_price" else Product.current_price
        return [column.desc() if descending else column.asc(), Product.id]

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
        _price_comes_from_a_store) keeps it. Such a change stayed local, and PriceSyncService put
        the store's price back when the next recommendation was made. A change of current_price (to
        the cent) of such a product raises StoreManagedPriceError before anything is applied; the
        price it already has, and updates without a price, go through.

        Returns:
            Updated product or None if not found / not authorized

        Raises:
            StoreManagedPriceError: current_price would change, and the store owns the price.
            PriceLimitsError: min_price or max_price would change, and the two would cross.
        """
        product = await self.get_by_id(product_id, user_id)

        if not product:
            return None

        # Only update provided fields
        update_data = data.model_dump(exclude_unset=True)
        if "min_price" in update_data or "max_price" in update_data:
            # Of two edits at once the second waits here, and sees the limit the first one set. The lock is the one
            # the update takes itself: a new SKU is a key of the row.
            locked = {"populate_existing": True, "with_for_update": {"key_share": "sku" not in update_data}}
            if not await self.session.get(Product, product_id, **locked):
                return None  # deleted meanwhile
            _check_price_limits(product, update_data)

        old_price = product.current_price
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
        Whether a store owns the product's price: the product has a link with sync
        enabled to an integration of its owner that is not disconnected.

        With an ACTIVE integration these are the links PriceSyncService._get_active_link reads,
        whose store price it writes back. An integration in ERROR (the store refused the
        stored token) or PAUSED keeps its links, and becomes ACTIVE again (OAuth reconnects the
        same integration, SyncService resets ERROR when a sync starts, the merchant unpauses
        it): PriceSyncService then writes the store's price over a price changed here meanwhile.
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
        Delete a product and all related data. It stays in the merchant's stores, and their syncs leave
        it alone from now on, until the merchant relinks the store ("Import again", "Fix Now").

        Returns:
            True if deleted, False if not found / not authorized
        """
        # Deferred import: tests import this module on stand-in models (test_product_service.py).
        from services.pricing.row_locks import tried_twice

        try:
            return await tried_twice(self.session, lambda: self._delete(product_id, user_id))
        except Exception as e:
            await self.session.rollback()
            logger.error(f"Failed to delete product {product_id}: {type(e).__name__}")
            raise

    async def _delete(self, product_id: UUID, user_id: UUID) -> bool:
        """delete() in one transaction, committed."""
        product = await self.get_by_id(product_id, user_id)

        if not product:
            return False

        # Deferred import: as in delete().
        from services.integration.unlinked_items import linked_items, note_deleted_product

        # Locked as a push and an apply lock it, and before its related records. They write some of
        # those at their end, so the other way round each could wait for the other.
        locked = {"populate_existing": True, "with_for_update": {"key_share": True}}
        if not await self.session.get(Product, product_id, **locked):
            return False  # deleted meanwhile

        store_items = await linked_items(self.session, product_id)

        # Delete all related records first (FK constraints)
        deleted_counts = await cascade_delete_product(self.session, product_id)

        # Now delete the product itself
        await self.session.delete(product)
        await self.session.flush()
        # The next sync would import it again, without its rules, limits and history (BUG-657)
        await note_deleted_product(self.session, product_id, store_items)
        await self.session.commit()

        logger.info(f"Deleted product {product_id} and {sum(deleted_counts.values())} related records")
        return True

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
        # Without those in another currency than the merchant's store (BUG-625).
        comparable = {cp.id for cp in await comparable_prices(self.session, [cp for cp, _ in rows])}
        on_promotion = await self._on_promotion([cp for cp, _ in rows if cp.id in comparable])

        competitor_prices = []
        for cp, competitor in rows:
            if cp.id not in comparable:
                continue

            # Skip if no price set or price is invalid
            if not cp.current_price or cp.current_price <= 0:
                logger.debug(f"Skipping competitor {competitor.name}: no valid price")
                continue

            if cp.price_too_old:
                logger.debug(f"Skipping competitor {competitor.name}: its price was not read again for a week")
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
                    # None until the scraper has stored a price itself.
                    last_updated=cp.last_price_update or datetime.now(UTC),
                    is_promotion=cp.id in on_promotion,
                )
            )

        return competitor_prices

    async def _on_promotion(self, competitor_products: Collection[CompetitorProduct]) -> set[UUID]:
        """
        The ids of those whose price is a promotion (BUG-1040): their page showed a drop of more than ten
        percent at most PROMOTION_LASTS ago, and no price near the old one since.
        """
        prices = {cp.id: cp.current_price for cp in competitor_products}
        if not prices:
            return set()
        entry = CompetitorPriceHistory
        recent = entry.observed_at >= datetime.now(UTC) - PROMOTION_LASTS
        stmt = (
            select(entry.competitor_product_id, entry.scraped_url, entry.old_price, entry.new_price, recent)
            .where(entry.competitor_product_id.in_(prices))
            # The newest last. The id decides between two of the same time.
            .order_by(entry.observed_at, entry.id)
        )
        shown: dict[UUID, tuple[str | None, Decimal]] = {}  # the page that was read last, and its price
        drops: dict[UUID, list[tuple[Decimal, bool]]] = {}  # the price before each drop, and whether it is recent
        for cp_id, page, old_price, price, is_recent in await self.session.execute(stmt):
            last_page, before = shown.get(cp_id, (None, None))
            shown[cp_id] = page, price
            # Not a drop from old_price: that can be a price that was entered or found by a search. Without
            # one the history starts afresh (another currency), as it does with another page.
            if before is None or old_price is None or page != last_page:
                drops[cp_id] = []
                continue
            # A price near the one before a drop ends it. The one before an earlier drop can still be far.
            drops[cp_id] = [drop for drop in drops[cp_id] if price < drop[0] * PROMOTION_BELOW]
            if price < before * PROMOTION_BELOW:
                drops[cp_id].append((before, is_recent))
        # A price that was entered, or found by a search, since then has no entry.
        return {
            cp_id
            for cp_id, open_drops in drops.items()
            if any(is_recent for _, is_recent in open_drops) and shown[cp_id][1] == prices[cp_id]
        }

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
        - FIX: Now calculates aggregate directly from Sentiment records (in the database, BUG-838)

        Returns:
            Price suggestion dict or None if product not found
        """
        product = await self.get_by_id(product_id, user_id)

        if not product:
            return None

        # ════════════════════════════════════════════════════════════════════
        # STEP 1: The average of the product's sentiment records
        # ════════════════════════════════════════════════════════════════════
        # The database adds them up: a product can have tens of thousands, and reading them
        # here held up every other request (BUG-838).
        stmt = select(func.count(), func.sum(Sentiment.compound_score)).where(Sentiment.product_id == product_id)
        mention_volume, score_sum = (await self.session.execute(stmt)).one()
        average = float(score_sum) / mention_volume if mention_volume else 0.0
        sentiment_score = Decimal(str(round(average, 3)))

        # ════════════════════════════════════════════════════════════════════
        # STEP 2: Fetch competitor prices
        # ════════════════════════════════════════════════════════════════════
        competitor_prices = await self._fetch_competitor_prices(product_id)

        logger.info(
            f"Price suggestion for {product_id}: sentiment_score={sentiment_score}, "
            f"mentions={mention_volume}, competitors={len(competitor_prices)}"
        )

        # The minimum margin counts for a product with a cost (BUG-520)
        min_margin_percent = None
        if product.cost:
            # Deferred import: importing this module stays free of services.pricing.
            from services.pricing.settings_service import SettingsService

            min_margin_percent = await SettingsService(self.session).min_margin_percent(user_id)

        # ════════════════════════════════════════════════════════════════════
        # STEP 3: Generate suggestion with ALL available data
        # ════════════════════════════════════════════════════════════════════
        suggestion = pricing_engine.calculate_suggestion(
            product=product,
            sentiment_score=sentiment_score,
            mention_volume=mention_volume,
            competitor_prices=competitor_prices if competitor_prices else None,
            min_margin_percent=min_margin_percent,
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

        # The average the suggestion was worked out with, for the product page (BUG-1010)
        competitor_analysis = suggestion.get("competitor_analysis")
        if competitor_analysis:
            suggestion["factors"]["competitor_avg_price"] = competitor_analysis["average_price"]

        return suggestion
