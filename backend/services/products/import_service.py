# backend/services/products/import_service.py
"""
Product Import Service
======================

Handles bulk product imports from CSV/JSON data.
Supports WooCommerce and Shopify export formats.

Best Practices Applied:
- Single Responsibility: Only handles imports
- Batch Processing: Commits in batches for performance
- Error Isolation: Individual row errors don't fail entire import
- Validation: Input validation before database operations

FIX (2026-12-11, BUG-327): with update_existing, a changed price is committed with its
PriceHistory row (reason IMPORT), and a row whose SKU is that of a product an earlier row
of the same import added is counted as skipped, not as updated.

FIX (2026-12-21, BUG-624): a price "19,99" is 19.99. Every comma was dropped, which made it 1999.

FIX (2026-12-21, BUG-629): a row the database would refuse is counted failed on its own (row_problem):
a price above the NUMERIC(10,2) column, or a NUL character, failed the import's one commit, so every
row of the import was lost (a 500). A blank SKU is stored as none: stored as "", it made the next blank
SKU a duplicate, and a second "" broke the (user_id, sku) key. A row's error and the import's log name
the exception's type, never its text.

FIX (2026-12-29, BUG-520): a row can bring the product's cost, which the minimum margin counts on.
"""

import logging
import re
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from core.text_limits import Description, ImageUrl
from models.product import Product
from services.price_text import price_alone

logger = logging.getLogger(__name__)

# products.base_price and current_price are NUMERIC(10,2) (models/product.py). PostgreSQL rounds a price
# to cents, half away from zero, and refuses one above 99,999,999.99. The import window checks the same
# bounds (frontend/lib/domain/product-csv.ts).
MAX_PRICE = Decimal("99999999.99")
MIN_PRICE = Decimal("0.01")
_HALF_CENT = Decimal("0.005")


# ═══════════════════════════════════════════════════════════════════════════════
# IMPORT SCHEMAS
# Defined here since they're specific to import functionality
# ═══════════════════════════════════════════════════════════════════════════════


class ImportProductRow(BaseModel):
    """
    Single product row from CSV import.
    Compatible with WooCommerce and Shopify CSV exports.
    """

    name: str = Field(..., min_length=1, max_length=255)
    sku: str | None = Field(default=None, max_length=100)
    base_price: Decimal = Field(..., gt=0)
    description: Description | None = None
    category: str | None = Field(default=None, max_length=100)
    image_url: ImageUrl | None = None
    stock_quantity: int | None = Field(default=None, ge=0)
    cost: Decimal | None = Field(default=None, ge=0)

    @field_validator("base_price", "cost", mode="before")
    @classmethod
    def parse_price(cls, v):
        """Parse price from various formats: $19.99, 19,99, 1.299,00 € (services/price_text.py)"""
        if isinstance(v, bool):  # an int to Python, and Decimal("True") is no ValueError: a 500
            raise ValueError("Invalid price format")
        if isinstance(v, (int, float)):
            return Decimal(str(v))
        if isinstance(v, str):
            price = price_alone(v)
            if price is None:
                raise ValueError("Invalid price format")
            return price
        return v


def row_problem(row: "ImportProductRow") -> str | None:
    """
    Why the database would refuse `row`, or store it wrongly, as the text shown to the merchant; None
    when the row can be imported.

    Checked before a row is added or applied: a row the database refuses fails the import's commit,
    and every row with it. Compared without rounding, so a price of any size is checked as it is.
    """
    if row.base_price >= MAX_PRICE + _HALF_CENT:
        return "the price is larger than 99,999,999.99"
    if row.base_price < MIN_PRICE - _HALF_CENT:
        return "the price is less than 0.01"
    if row.cost is not None and row.cost >= MAX_PRICE + _HALF_CENT:
        return "the cost is larger than 99,999,999.99"
    if not row.name.strip():
        return "the name is empty"
    if any(text and "\x00" in text for text in (row.name, row.sku, row.description, row.category, row.image_url)):
        return "the row contains a NUL character"
    return None


def stored_sku(row: "ImportProductRow") -> str | None:
    """The SKU stored for `row`: stripped, and none when blank."""
    return (row.sku or "").strip() or None


class ImportResult(BaseModel):
    """Result of a bulk import operation."""

    created: int = 0
    updated: int = 0
    skipped: int = 0
    failed: int = 0
    errors: list[str] = Field(default_factory=list)

    @property
    def total_processed(self) -> int:
        return self.created + self.updated + self.skipped + self.failed


class ProductImportService:
    """
    Bulk product import service.

    Usage:
        service = ProductImportService(session)
        result = await service.import_products(
            user_id=user.id,
            products=rows,
            skip_duplicates=True,
        )
    """

    # Maximum products per import batch
    MAX_BATCH_SIZE = 1000

    # Maximum errors to return (prevents huge responses)
    MAX_ERRORS = 50

    def __init__(self, session: AsyncSession):
        self.session = session

    async def import_products(
        self,
        user_id: UUID,
        products: list[ImportProductRow],
        skip_duplicates: bool = True,
        update_existing: bool = False,
    ) -> ImportResult:
        """
        Import multiple products from parsed data.

        Args:
            user_id: Owner of the imported products
            products: List of validated product rows
            skip_duplicates: Skip products with existing SKU (default: True)
            update_existing: Update products with matching SKU (default: False)

        Returns:
            ImportResult with counts and any errors
        """
        if len(products) > self.MAX_BATCH_SIZE:
            raise ValueError(f"Maximum {self.MAX_BATCH_SIZE} products per import")

        result = ImportResult()

        # Get existing SKUs for duplicate detection
        existing_skus = set()
        existing_products_by_sku: dict[str, Product] = {}
        if skip_duplicates or update_existing:
            existing_skus = await self._get_existing_skus(user_id)
            if update_existing:
                existing_products_by_sku = await self._get_existing_products_by_sku(user_id)

        products_to_add = []
        has_updates = False

        for idx, row in enumerate(products):
            problem = row_problem(row)
            if problem is not None:
                result.failed += 1
                if len(result.errors) < self.MAX_ERRORS:
                    result.errors.append(f"Row {idx + 1} ({row.name}): {problem}")
                continue
            sku = stored_sku(row)
            try:
                # Check for duplicate SKU
                if sku and sku in existing_skus:
                    if update_existing:
                        existing = existing_products_by_sku.get(sku)
                        if existing is None:
                            # The SKU of a product an earlier row of this import added: a
                            # duplicate row, skipped (BUG-327: it was counted as updated).
                            result.skipped += 1
                            continue
                        self._update_product_from_row(existing, row)
                        self.session.add(existing)
                        has_updates = True
                        result.updated += 1
                        continue
                    elif skip_duplicates:
                        result.skipped += 1
                        continue

                # Create product instance
                product = self._create_product_from_row(user_id, row)
                products_to_add.append(product)

                # Track SKU to prevent duplicates within same import
                if sku:
                    existing_skus.add(sku)

            except Exception as e:
                result.failed += 1
                # The type only: the exception's text is neither for the merchant nor for the log.
                logger.warning("Import row %d failed: %s", idx + 1, type(e).__name__)
                if len(result.errors) < self.MAX_ERRORS:
                    result.errors.append(f"Row {idx + 1} ({row.name}): the row could not be imported")

        # Batch insert all valid products and persist updates to existing ones.
        # An update-only import has nothing to add but still needs the commit,
        # otherwise the changes are dropped when the request session closes.
        if products_to_add or has_updates:
            try:
                for product in products_to_add:
                    self.session.add(product)

                await self.session.commit()
                result.created = len(products_to_add)

                logger.info(
                    f"Imported {result.created} products for user {user_id} "
                    f"(updated: {result.updated}, skipped: {result.skipped}, failed: {result.failed})"
                )

            except Exception as e:
                await self.session.rollback()
                logger.error("Bulk import failed: %s", type(e).__name__)
                raise

        return result

    async def _get_existing_skus(self, user_id: UUID) -> set:
        """Get all existing SKUs for a user."""
        from sqlmodel import select

        stmt = select(Product.sku).where(
            Product.user_id == user_id,
            Product.sku.isnot(None),
        )
        result = await self.session.execute(stmt)
        return {sku for (sku,) in result.all() if sku}

    async def _get_existing_products_by_sku(self, user_id: UUID) -> dict[str, Product]:
        """Get existing products keyed by SKU for bulk updates."""
        from sqlmodel import select

        stmt = select(Product).where(
            Product.user_id == user_id,
            Product.sku.isnot(None),
        )
        result = await self.session.execute(stmt)
        return {p.sku.strip(): p for p in result.scalars().all() if p.sku}

    def _update_product_from_row(self, product: Product, row: ImportProductRow) -> None:
        """
        Update an existing product's fields from an import row. A changed current_price adds
        its PriceHistory row (reason IMPORT, BUG-327), which the import's commit writes with it.
        """
        # Deferred imports: importing this module stays free of services.pricing.
        from models.price_history import ChangeReason
        from services.pricing.price_audit import record_price_change

        old_price = product.current_price
        product.name = row.name.strip()
        product.base_price = row.base_price
        product.current_price = row.base_price
        record_price_change(
            self.session,
            product_id=product.id,
            user_id=product.user_id,
            old_price=old_price,
            new_price=product.current_price,
            reason=ChangeReason.IMPORT,
        )
        if row.description is not None:
            product.description = row.description.strip()
        if row.category is not None:
            product.category = row.category.strip()
        if row.image_url is not None:
            product.image_url = row.image_url.strip()
        if row.cost is not None:
            product.cost = row.cost

    def _create_product_from_row(
        self,
        user_id: UUID,
        row: ImportProductRow,
    ) -> Product:
        """Create a Product instance from an import row."""
        return Product(
            user_id=user_id,
            name=row.name.strip(),
            sku=stored_sku(row),
            description=row.description.strip() if row.description else None,
            category=row.category.strip() if row.category else None,
            image_url=row.image_url.strip() if row.image_url else None,
            base_price=row.base_price,
            current_price=row.base_price,
            cost=row.cost,
            is_active=True,
            auto_pricing_enabled=False,
            keywords=[],
        )

    @classmethod
    def parse_csv_row(cls, row: dict) -> ImportProductRow:
        """
        Parse a CSV row dict into ImportProductRow.
        Handles common field name variations from different platforms.
        """
        # Field name mappings for different platforms
        name = (
            row.get("name") or row.get("Name") or row.get("title") or row.get("Title") or row.get("product_name") or ""
        )

        price = (
            row.get("base_price")
            or row.get("price")
            or row.get("Price")
            or row.get("regular_price")
            or row.get("Variant Price")
            or "0"
        )

        sku = row.get("sku") or row.get("SKU") or row.get("Variant SKU") or None

        description = row.get("description") or row.get("Description") or row.get("Body (HTML)") or None

        category = row.get("category") or row.get("Category") or row.get("Type") or row.get("Product Type") or None

        # WooCommerce's "Images" has all pictures of a product, "first, second", with a comma in an address as "\,".
        images = row.get("images") or row.get("Images") or ""
        first_image = re.split(r"(?<!\\),", images, maxsplit=1)[0].replace("\\,", ",").strip()
        image_url = row.get("image_url") or row.get("Image Src") or first_image or None

        cost = row.get("cost") or row.get("Cost") or row.get("Cost per item") or None

        return ImportProductRow(
            name=name,
            base_price=price,
            sku=sku,
            description=description,
            category=category,
            image_url=image_url,
            cost=cost,
        )
