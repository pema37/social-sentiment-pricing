# backend/schemas/product.py
"""
Product schemas for API request/response validation.

FIX (2026-02-21): Added PlatformLink and platforms_linked to ProductRead
to support multi-platform badges in the product list UI. See BUG-005.

FIX (2026-12-21, round 3b small-b): the price fields of the request schemas had no upper bound.
The columns are NUMERIC(10,2) (models/product.py): on PostgreSQL a larger price failed at the
commit (numeric field overflow), and main.py's database handler answered 503 without naming the
field and logged a CRITICAL database error. They take at most MAX_PRICE now: pydantic answers 422
and names the field. "19.990" is accepted as before.

FIX (2026-12-30): "1e-20000" failed at the commit in the same way: a number has at most as many
decimal places as a column holds (StoredNumbers).
"""

from datetime import datetime
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from core.text_limits import Description, ImageUrl, at_most_bytes, no_longer_than
from schemas.common import StoredNumbers

# The largest value products.base_price, current_price, min_price, max_price and cost hold
# (NUMERIC(10,2)). The CSV import checks the same bound per row (services/products/import_service.py).
MAX_PRICE = Decimal("99999999.99")

# A page of the product list has a hundred products with all of their texts: with descriptions of 1 MB, a request of a
# few bytes was answered with 100 MB (BUG-673). With these limits and those of core/text_limits.py it is 16 MB.
Keyword = Annotated[
    str,
    StringConstraints(max_length=255),
    no_longer_than(255, "A keyword can have at most 255 characters. Separate keywords with commas."),
]
Keywords = Annotated[
    list[Keyword],
    Field(max_length=1_000, fail_fast=True),
    at_most_bytes(50_000, "All keywords together"),
    no_longer_than(1_000, "A product can have at most 1,000 keywords."),
]

# Kept without the blanks around it, as the CSV import keeps it: blanks alone are no name.
ProductName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]

# ============== Request Schemas ==============


class ProductCreate(StoredNumbers):
    name: ProductName
    sku: str | None = Field(default=None, max_length=100)
    description: Description | None = None
    base_price: Decimal = Field(..., gt=0, le=MAX_PRICE)
    category: str | None = Field(default=None, max_length=100)
    image_url: ImageUrl | None = None
    is_active: bool = True
    cost: Decimal | None = Field(default=None, ge=0, le=MAX_PRICE, description="Cost to acquire/produce")
    min_price: Decimal | None = Field(default=None, gt=0, le=MAX_PRICE)
    max_price: Decimal | None = Field(default=None, gt=0, le=MAX_PRICE)
    sentiment_multiplier: Decimal = Field(default=Decimal("0.2"), ge=0, le=1)
    auto_pricing_enabled: bool = False
    keywords: Keywords = []


class ProductUpdate(StoredNumbers):
    name: ProductName | None = None
    category: str | None = Field(default=None, max_length=100)
    image_url: ImageUrl | None = None
    is_active: bool | None = None
    sku: str | None = Field(default=None, max_length=100)
    description: Description | None = None
    base_price: Decimal | None = Field(default=None, gt=0, le=MAX_PRICE)
    current_price: Decimal | None = Field(default=None, gt=0, le=MAX_PRICE)
    cost: Decimal | None = Field(default=None, ge=0, le=MAX_PRICE)
    min_price: Decimal | None = Field(default=None, gt=0, le=MAX_PRICE)
    max_price: Decimal | None = Field(default=None, gt=0, le=MAX_PRICE)
    sentiment_multiplier: Decimal | None = Field(default=None, ge=0, le=1)
    auto_pricing_enabled: bool | None = None
    keywords: Keywords | None = None

    @field_validator(
        "name",
        "is_active",
        "base_price",
        "current_price",
        "sentiment_multiplier",
        "auto_pricing_enabled",
        "keywords",
    )
    @classmethod
    def _every_product_has_one(cls, value):
        """
        Runs for a value that was sent, not for the default: None is a null in the request (BUG-1122).
        The keywords' column takes one, but ProductRead does not: the products list would answer 500.
        """
        if value is None:
            raise ValueError("This value cannot be null")
        return value


# ============== Response Schemas ==============


class PlatformLink(BaseModel):
    """Platform connection info for a product."""

    platform: str  # "shopify" or "woocommerce"
    store_url: str | None = None
    external_price: float | None = None
    sync_enabled: bool = False
    # The store's state, a value of models.integration.IntegrationStatus: "active", "error", "paused"
    # or "disconnected" (a store the merchant disconnected keeps its links, sync_enabled included).
    # PATCH /products/{id} refuses a new price when a sync_enabled link's store is in one of the first
    # three (ProductService._price_comes_from_a_store); the screens offer no Apply then (BUG-527).
    integration_status: str | None = None


class ProductRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    user_id: UUID
    name: str
    sku: str | None
    description: str | None
    category: str | None
    image_url: str | None
    is_active: bool
    base_price: Decimal
    current_price: Decimal
    cost: Decimal | None
    min_price: Decimal | None
    max_price: Decimal | None
    sentiment_multiplier: Decimal
    auto_pricing_enabled: bool
    keywords: list[str]
    created_at: datetime
    updated_at: datetime
    # FIX BUG-005: Platform connection info
    platforms_linked: list[PlatformLink] = []
    # Of all these prices, ISO 4217: the store's. None while no store has said it, and in the answer to a creation.
    currency: str | None = None


# ============== Price Suggestion Schema ==============


class PriceSuggestion(BaseModel):
    product_id: UUID
    current_price: Decimal
    suggested_price: Decimal
    change_percent: Decimal
    reasoning: str
    confidence: Decimal = Field(ge=0, le=1)
    factors: dict
