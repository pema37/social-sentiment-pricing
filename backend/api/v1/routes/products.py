# backend/api/v1/routes/products.py
"""
Products API Router
===================

Thin controller that handles HTTP routing and delegates to services.
All business logic lives in services/products/.

Best Practices Applied:
- Thin Controllers: Routes just validate, authenticate, and delegate
- Separation of Concerns: No business logic in route handlers
- Consistent Responses: All list endpoints return PaginatedResponse
- Proper HTTP Status Codes: 201 create, 204 delete, 404 not found

FIX (2026-02-21): Added platform link enrichment to list_products endpoint.
Products now include `platforms_linked` array showing which e-commerce
platforms each product is connected to. See BUG-005 in audit report.

FIX (2026-12-11, auth-rv-2): the 500s of delete, import and generate-description carried
the exception's text (SQL statements and parameters, the AI provider's message), which the
frontend shows. They log the exception and answer a fixed text now. generate-description
logs the types of the exception chain only: the AI provider's error is chained to the one it
catches, and its text can echo the prompt (BUG-475).

FIX (2026-12-11, audit-v-1): PATCH answers 409 to a change of current_price of a product whose
price comes from a connected store ("Apply Suggested Price" changed it locally only, and the
next sync put the store's price back).
"""

import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from core.rate_limit import ANALYSIS_RATE_LIMIT, BULK_RATE_LIMIT, WRITE_RATE_LIMIT, limiter
from db.session import get_session
from models.integration import Integration, ProductIntegrationLink
from models.price_history import PriceHistory
from models.product import Product
from models.user import User
from schemas.common import PaginatedResponse
from schemas.product import PlatformLink, PriceSuggestion, ProductCreate, ProductRead, ProductUpdate

# Import services
from services.products import ProductImportService, ProductService
from services.products.import_service import ImportProductRow
from services.products.product_service import STORE_MANAGED_PRICE_MESSAGE, StoreManagedPriceError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/products", tags=["products"])


# ═══════════════════════════════════════════════════════════════════════════════
# DEPENDENCY - Service Factory
# Creates service instance with injected session
# ═══════════════════════════════════════════════════════════════════════════════


def get_product_service(
    session: AsyncSession = Depends(get_session),
) -> ProductService:
    """Dependency that creates ProductService with session."""
    return ProductService(session)


def get_import_service(
    session: AsyncSession = Depends(get_session),
) -> ProductImportService:
    """Dependency that creates ProductImportService with session."""
    return ProductImportService(session)


# ═══════════════════════════════════════════════════════════════════════════════
# HELPER - Platform Link Enrichment
# ═══════════════════════════════════════════════════════════════════════════════


async def _enrich_with_platform_links(
    products: list,
    user_id: UUID,
    session: AsyncSession,
) -> dict[UUID, list[PlatformLink]]:
    """
    Batch-fetch platform links for a list of products.

    Single query for all products — avoids N+1.
    Returns: { product_id: [PlatformLink, ...] }
    """
    if not products:
        return {}

    product_ids = [p.id for p in products]

    # Get all integrations for this user
    int_stmt = select(Integration).where(Integration.user_id == user_id)
    int_result = await session.execute(int_stmt)
    integrations = {i.id: i for i in int_result.scalars().all()}

    if not integrations:
        return {}

    # Get all links for these products in one query
    link_stmt = (
        select(ProductIntegrationLink)
        .where(ProductIntegrationLink.product_id.in_(product_ids))
        .where(ProductIntegrationLink.integration_id.in_(integrations.keys()))
    )
    link_result = await session.execute(link_stmt)
    links = list(link_result.scalars().all())

    # Build mapping
    platform_map: dict[UUID, list[PlatformLink]] = {pid: [] for pid in product_ids}
    for link in links:
        integration = integrations.get(link.integration_id)
        if not integration:
            continue
        platform_name = (
            integration.platform.value if hasattr(integration.platform, "value") else str(integration.platform)
        )
        platform_map[link.product_id].append(
            PlatformLink(
                platform=platform_name,
                store_url=integration.store_url,
                external_price=float(link.external_price) if link.external_price else None,
                sync_enabled=link.sync_enabled,
            )
        )

    return platform_map


# ═══════════════════════════════════════════════════════════════════════════════
# CREATE
# ═══════════════════════════════════════════════════════════════════════════════


@router.post("", response_model=ProductRead, status_code=status.HTTP_201_CREATED)
@limiter.limit(WRITE_RATE_LIMIT)
async def create_product(
    request: Request,
    payload: ProductCreate,
    current_user: User = Depends(get_current_user),
    service: ProductService = Depends(get_product_service),
):
    """Create a new product."""
    product = await service.create(current_user.id, payload)
    return product


# ═══════════════════════════════════════════════════════════════════════════════
# READ
# ═══════════════════════════════════════════════════════════════════════════════


@router.get("", response_model=PaginatedResponse[ProductRead])
async def list_products(
    request: Request,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    is_active: bool | None = Query(default=None),
    category: str | None = Query(default=None),
    search: str | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    service: ProductService = Depends(get_product_service),
):
    """List all products for the current user with pagination."""
    products, total = await service.list(
        user_id=current_user.id,
        page=page,
        page_size=page_size,
        is_active=is_active,
        category=category,
        search=search,
    )

    total_pages = (total + page_size - 1) // page_size if total > 0 else 1

    # ─────────────────────────────────────────────────────────────────────
    # FIX BUG-005: Enrich products with platform links (single batch query)
    # ─────────────────────────────────────────────────────────────────────
    platform_map = await _enrich_with_platform_links(products, current_user.id, service.session)

    # Convert ORM objects to response dicts with platform data
    items = []
    for product in products:
        product_dict = ProductRead.model_validate(product).model_dump()
        product_dict["platforms_linked"] = [pl.model_dump() for pl in platform_map.get(product.id, [])]
        items.append(product_dict)

    return PaginatedResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


@router.get("/{product_id}", response_model=ProductRead)
async def get_product(
    request: Request,
    product_id: UUID,
    current_user: User = Depends(get_current_user),
    service: ProductService = Depends(get_product_service),
):
    """Get a specific product by ID."""
    product = await service.get_by_id(product_id, current_user.id)

    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found",
        )

    return product


# ═══════════════════════════════════════════════════════════════════════════════
# UPDATE
# ═══════════════════════════════════════════════════════════════════════════════


@router.patch("/{product_id}", response_model=ProductRead)
@limiter.limit(WRITE_RATE_LIMIT)
async def update_product(
    request: Request,
    product_id: UUID,
    payload: ProductUpdate,
    current_user: User = Depends(get_current_user),
    service: ProductService = Depends(get_product_service),
):
    """
    Update a product (partial update).

    409 when current_price would change on a product whose price comes from a connected
    store (audit-v-1): the store keeps its price, so the change belongs in the store.
    """
    try:
        product = await service.update(product_id, current_user.id, payload)
    except StoreManagedPriceError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=STORE_MANAGED_PRICE_MESSAGE) from e

    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found",
        )

    return product


# ═══════════════════════════════════════════════════════════════════════════════
# DELETE
# ═══════════════════════════════════════════════════════════════════════════════


@router.delete("/{product_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit(WRITE_RATE_LIMIT)
async def delete_product(
    request: Request,
    product_id: UUID,
    current_user: User = Depends(get_current_user),
    service: ProductService = Depends(get_product_service),
):
    """Delete a product and all related data."""
    try:
        deleted = await service.delete(product_id, current_user.id)

        if not deleted:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Product not found",
            )

        return None

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Failed to delete product %s", product_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete the product.",
        ) from e


# ═══════════════════════════════════════════════════════════════════════════════
# BULK IMPORT
# ═══════════════════════════════════════════════════════════════════════════════


class ImportProductsRequest(BaseModel):
    """Request body for bulk product import."""

    products: list[ImportProductRow] = Field(..., min_length=1, max_length=1000)


class ImportProductsResponse(BaseModel):
    """Response for bulk product import."""

    created: int
    updated: int = 0
    skipped: int = 0
    failed: int
    errors: list[str]


@router.post("/import", response_model=ImportProductsResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit(BULK_RATE_LIMIT)
async def import_products(
    request: Request,
    payload: ImportProductsRequest,
    current_user: User = Depends(get_current_user),
    service: ProductImportService = Depends(get_import_service),
):
    """
    Import multiple products from CSV data.

    Compatible with WooCommerce and Shopify CSV exports.
    """
    # Read before the import: when its commit fails, the service rolls the request's session
    # back, which expires current_user (loaded in that session by get_current_user). Reading
    # current_user.id in the except block then raised MissingGreenlet: a 503 from the database
    # handler instead of the answer below, and no log of the failure.
    user_id = current_user.id
    try:
        result = await service.import_products(
            user_id=user_id,
            products=payload.products,
            skip_duplicates=True,
        )

        return ImportProductsResponse(
            created=result.created,
            updated=result.updated,
            skipped=result.skipped,
            failed=result.failed,
            errors=result.errors[:10],  # Limit errors in response
        )

    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except Exception as e:
        logger.exception("Product import failed for user %s", user_id)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to import the products.",
        ) from e


# ═══════════════════════════════════════════════════════════════════════════════
# AI PRICE SUGGESTION
# ═══════════════════════════════════════════════════════════════════════════════


@router.get("/{product_id}/price-suggestion", response_model=PriceSuggestion)
@limiter.limit(ANALYSIS_RATE_LIMIT)
async def get_price_suggestion(
    request: Request,
    product_id: UUID,
    use_ai: bool = Query(False, description="Use AI for enhanced explanation"),
    current_user: User = Depends(get_current_user),
    service: ProductService = Depends(get_product_service),
):
    """Get AI-powered price suggestion based on sentiment analysis."""
    suggestion = await service.get_price_suggestion(product_id, current_user.id)

    if not suggestion:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found",
        )

    # Enhance with AI explanation if requested
    if use_ai:
        from services.ai_generator import ai_generator

        if ai_generator.is_available():
            try:
                product = await service.get_by_id(product_id, current_user.id)
                ai_explanation = await ai_generator.generate_pricing_explanation(
                    product_name=product.name,
                    current_price=float(suggestion["current_price"]),
                    suggested_price=float(suggestion["suggested_price"]),
                    sentiment_score=float(suggestion["factors"].get("sentiment_score", 0)),
                    factors=[
                        f"Sentiment: {suggestion['factors'].get('trend', 'stable')}",
                        f"Mentions: {suggestion['factors'].get('mention_volume', 0)}",
                    ],
                )
                suggestion["reasoning"] = ai_explanation["explanation"]
                suggestion["factors"]["ai_key_factors"] = ai_explanation["key_factors"]
                suggestion["factors"]["ai_powered"] = True
            except Exception:
                # Fall back to basic reasoning if AI fails
                suggestion["factors"]["ai_powered"] = False

    return suggestion


# ═══════════════════════════════════════════════════════════════════════════════
# AI DESCRIPTION GENERATOR
# ═══════════════════════════════════════════════════════════════════════════════


class GenerateDescriptionRequest(BaseModel):
    """Request for AI description generation."""

    tone: str = Field(default="professional", description="Tone: professional, casual, luxury, technical")
    length: str = Field(default="medium", description="Length: short, medium, long")


class GenerateDescriptionResponse(BaseModel):
    """Response from AI description generation."""

    description: str
    seo_title: str
    meta_description: str
    suggested_keywords: list[str]
    ai_generated: bool = True


@router.post("/{product_id}/generate-description", response_model=GenerateDescriptionResponse)
@limiter.limit(ANALYSIS_RATE_LIMIT)
async def generate_description(
    request: Request,
    product_id: UUID,
    payload: GenerateDescriptionRequest,
    current_user: User = Depends(get_current_user),
    service: ProductService = Depends(get_product_service),
):
    """
    Generate AI-powered SEO-optimized product description.

    Uses GPT-4o-mini to create compelling product copy based on:
    - Product name and category
    - Keywords configured for sentiment tracking
    - Existing description (if any) for improvement
    """
    from services.ai_generator import ai_generator, error_summary

    if not ai_generator.is_available():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="AI service is temporarily unavailable. Please try again later.",
        )

    # Get product
    product = await service.get_by_id(product_id, current_user.id)

    if not product:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Product not found",
        )

    try:
        result = await ai_generator.generate_product_description(
            name=product.name,
            category=product.category,
            keywords=product.keywords,
            current_description=product.description,
            tone=payload.tone,
            length=payload.length,
        )

        return GenerateDescriptionResponse(**result)

    except ValueError as e:
        # Not logger.exception: ai_generator chains the AI provider's error to this one
        # (`raise ... from e`), and a traceback prints it with its text, which can echo the
        # prompt (merchant data; BUG-475). The log gets the types of the chain.
        causes, cause = [], e
        while cause is not None and len(causes) < 5:
            causes.append(error_summary(cause))
            cause = cause.__cause__ or cause.__context__
        logger.error("Description generation failed for product %s: %s", product_id, " <- ".join(causes))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate the product description.",
        ) from e


# ═══════════════════════════════════════════════════════════════════════════════
# PRICE HISTORY
# ═══════════════════════════════════════════════════════════════════════════════


class PriceHistoryEntry(BaseModel):
    """Single row in a product's price-change audit trail."""

    id: UUID
    product_id: UUID
    old_price: Decimal
    new_price: Decimal
    change_percent: Decimal
    change_reason: str
    recommendation_id: UUID | None
    revenue_before: Decimal | None
    revenue_after: Decimal | None
    revenue_impact: Decimal | None
    created_at: datetime

    model_config = {"from_attributes": True}


@router.get("/{product_id}/price-history", response_model=list[PriceHistoryEntry])
async def get_price_history(
    request: Request,
    product_id: UUID,
    days: int | None = Query(default=None, ge=1, le=365, description="Limit to last N days"),
    limit: int | None = Query(default=None, ge=1, le=1000, description="Max rows to return"),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Return the price change audit trail for a product owned by the current user."""
    stmt = select(PriceHistory).where(
        PriceHistory.user_id == current_user.id,
        PriceHistory.product_id == product_id,
    )
    if days is not None:
        cutoff = datetime.now(UTC) - timedelta(days=days)
        stmt = stmt.where(PriceHistory.created_at >= cutoff)
    stmt = stmt.order_by(PriceHistory.created_at.desc())
    if limit is not None:
        stmt = stmt.limit(limit)
    result = await session.execute(stmt)
    return list(result.scalars().all())


# ═══════════════════════════════════════════════════════════════════════════════
# BULK AUTO-PRICING TOGGLE
# ═══════════════════════════════════════════════════════════════════════════════


class BulkAutoPricingRequest(BaseModel):
    """Body for the bulk auto-pricing toggle."""

    product_ids: list[UUID] = Field(..., min_length=1, max_length=1000)
    enabled: bool


class BulkAutoPricingResponse(BaseModel):
    """Result of the bulk auto-pricing toggle."""

    updated_count: int


@router.post("/bulk/auto-pricing", response_model=BulkAutoPricingResponse)
@limiter.limit(BULK_RATE_LIMIT)
async def bulk_set_auto_pricing(
    request: Request,
    payload: BulkAutoPricingRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Enable or disable auto-pricing for a batch of the current user's products."""
    # TODO: move into ProductService once a bulk-update method exists there;
    # inlined for now to keep this PR focused on closing the frontend ghost endpoint.
    stmt = (
        update(Product)
        .where(Product.user_id == current_user.id)
        .where(Product.id.in_(payload.product_ids))
        .values(auto_pricing_enabled=payload.enabled)
    )
    result = await session.execute(stmt)
    await session.commit()
    return BulkAutoPricingResponse(updated_count=result.rowcount or 0)
