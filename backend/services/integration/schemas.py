# backend/services/integration/models.py

"""
Data models and enums for e-commerce integrations.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum

# ==================== Enums ====================


class PriceUpdateResult(StrEnum):
    """Result of a price update operation"""

    SUCCESS = "success"
    FAILED = "failed"
    RATE_LIMITED = "rate_limited"
    PRODUCT_NOT_FOUND = "product_not_found"
    UNAUTHORIZED = "unauthorized"


class ConnectionStatus(StrEnum):
    """Health check status for platform connection"""

    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"
    RATE_LIMITED = "rate_limited"
    UNAUTHORIZED = "unauthorized"


# ==================== Data Classes ====================


@dataclass
class OAuthResult:
    """Result of OAuth token exchange"""

    success: bool
    access_token: str | None = None
    refresh_token: str | None = None
    expires_at: datetime | None = None
    scope: str | None = None
    error: str | None = None


@dataclass
class ExternalProductVariant:
    """A product variant from external platform"""

    id: str
    title: str
    price: float | None = None
    sku: str | None = None
    inventory_quantity: int | None = None
    compare_at_price: float | None = None


@dataclass
class ExternalProduct:
    """Normalized product data from any e-commerce platform"""

    id: str
    title: str
    price: float | None = None
    compare_at_price: float | None = None
    sku: str | None = None
    description: str | None = None
    inventory_quantity: int | None = None
    product_type: str | None = None
    vendor: str | None = None
    tags: list[str] | None = None
    images: list[str] | None = None
    variants: list[ExternalProductVariant] | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    currency: str | None = None  # of the prices, as the store gave it; None when it did not
    # The store said that `variants` are all the product has (Shopify, BUG-656); False when that is not known
    variants_complete: bool = False


# An item of a store, as a product's link names it: the product's id there, and the variant's (None: it has none)
StoreItem = tuple[str, str | None]


@dataclass(frozen=True)
class ItemCost:
    """What an item costs the merchant, as the store has it noted."""

    amount: Decimal
    currency: str | None = None  # None: the store did not say it, so it is the one it sells in

    @classmethod
    def noted(cls, amount: object, currency: str | None = None) -> "ItemCost | None":
        """The amount as a store's answer has it; None for one that is not a number above 0."""
        try:
            value = Decimal(str(amount))
        except InvalidOperation:
            return None
        return cls(value, currency) if value.is_finite() and value > 0 else None


@dataclass
class ProductSyncResult:
    """Result of fetching products from platform"""

    success: bool
    products: list[ExternalProduct] | None = None
    has_more: bool = False
    next_cursor: str | None = None
    error: str | None = None
    retries_used: int = 0
    total: int | None = None  # how many products the store says it has, on all pages (WooCommerce)


@dataclass
class PriceUpdateRequest:
    """Request to update a product's price"""

    external_product_id: str
    external_variant_id: str | None = None
    new_price: float = 0.0
    compare_at_price: float | None = None


@dataclass
class PriceUpdateResponse:
    """Response from price update operation"""

    result: PriceUpdateResult
    external_product_id: str
    old_price: float | None = None
    new_price: float | None = None
    error: str | None = None
    retries_used: int = 0
    logged_as: str = ""  # What the log says instead of `error`, when that holds the store's own text (BUG-711)


@dataclass
class WebhookRegistration:
    """Result of webhook registration"""

    success: bool
    webhook_id: str | None = None
    topic: str | None = None
    error: str | None = None
    logged_as: str = ""  # What the log says instead of `error`, when that holds the store's own text (BUG-711)
