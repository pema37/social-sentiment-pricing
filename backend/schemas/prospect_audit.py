"""
Prospect Audit Schemas (Public / Unauthenticated)

The "Free Pricing Audit" lead magnet. No login required.
Prospect provides a Shopify store URL or pastes a CSV of products+prices.
We scrape public competitor data and show a teaser.
Full PDF requires email capture.
"""

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, EmailStr, Field

# ═══════════════════════════════════════════════════════════════
# REQUEST
# ═══════════════════════════════════════════════════════════════


# Upper bound on rows accepted from an anonymous caller. The Shopify path yields
# at most 250 products; analysis and PDF rendering are linear in the row count,
# so an unbounded list is a cheap way to tie up the API.
MAX_PROSPECT_PRODUCTS = 1000


class ProspectProductRow(BaseModel):
    """A single product from CSV paste."""

    name: str = Field(max_length=500)
    price: Decimal = Field(ge=0, le=Decimal("100000000"))
    sku: str | None = Field(default=None, max_length=100)


class ProspectAuditRequest(BaseModel):
    """
    Request for a public prospect audit.
    Provide EITHER store_url OR products — not both.
    """

    # Option A: Shopify store URL (we fetch /products.json)
    store_url: str | None = Field(
        default=None, max_length=500, description="Shopify store URL, e.g. https://mystore.myshopify.com"
    )
    # Option B: CSV-pasted products
    products: list[ProspectProductRow] | None = Field(
        default=None, max_length=MAX_PROSPECT_PRODUCTS, description="List of products with name + price"
    )


class ProspectPDFRequest(BaseModel):
    """Request for the full PDF — requires email."""

    email: EmailStr
    company_name: str | None = Field(default=None, max_length=255)
    # Include the original audit request so we can regenerate
    store_url: str | None = Field(default=None, max_length=500)
    products: list[ProspectProductRow] | None = Field(default=None, max_length=MAX_PROSPECT_PRODUCTS)


# ═══════════════════════════════════════════════════════════════
# PER-PRODUCT TEASER RESULT
# ═══════════════════════════════════════════════════════════════


class ProspectProductResult(BaseModel):
    """Lightweight audit result for one product."""

    name: str
    sku: str | None = None
    your_price: Decimal
    market_avg_price: Decimal | None = None
    gap_percent: Decimal | None = None
    gap_type: Literal["overpriced", "underpriced", "aligned", "no_data"] | None = "no_data"
    competitor_count: int = 0


# ═══════════════════════════════════════════════════════════════
# TEASER RESPONSE (shown free, no email required)
# ═══════════════════════════════════════════════════════════════


class ProspectAuditTeaser(BaseModel):
    """
    Public teaser results. Shows headline numbers + top 5 products.
    Full breakdown + PDF requires email.
    """

    # Source info
    store_name: str | None = None
    total_products_found: int
    products_with_market_data: int

    # Headline numbers (the hook)
    currency: str | None = Field(
        default=None, description="Of every amount here, ISO 4217; null when the store does not say, and for a list"
    )
    estimated_monthly_impact: Decimal = Field(description="Projected monthly loss from pricing gaps")
    assumed_daily_units: int = Field(description="Sales a day of every product that the estimate assumes")
    products_overpriced: int
    products_underpriced: int
    avg_gap_percent: Decimal | None = None

    # Top 5 worst offenders (teaser)
    top_products: list[ProspectProductResult] = Field(
        max_length=5, description="Top 5 products by estimated impact — the teaser"
    )

    # Total count withheld (drives email capture)
    remaining_products_count: int = Field(description="Number of additional products in the full report")

    # CTA
    cta_message: str = Field(
        default="Enter your email to get the full report with all products and a downloadable PDF."
    )
