# backend/api/v1/routes/competitors/products.py
"""Competitor Product CRUD endpoints."""

import uuid as uuid_lib
from datetime import UTC, datetime, timedelta  # Added timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status  # Added Query
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from core.rate_limit import LIST_RATE_LIMIT, WRITE_RATE_LIMIT, limiter
from db.session import get_session
from models.competitor import Competitor
from models.competitor_price_history import CompetitorPriceHistory
from models.competitor_product import CompetitorProduct
from models.product import Product
from models.user import User
from schemas.common import PaginatedResponse, PaginationParams
from schemas.competitor import (
    CompetitorProductCreate,
    CompetitorProductResponse,
    CompetitorProductUpdate,
    CompetitorProductWithDetails,
)
from services.integration.store_currency import can_be_compared, product_currencies

router = APIRouter()


@router.post("/products/", response_model=CompetitorProductResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit(WRITE_RATE_LIMIT)
async def create_competitor_product(
    request: Request,
    product_in: CompetitorProductCreate,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Link a competitor product to your product."""
    # Verify product belongs to user
    result = await db.execute(
        select(Product).where(Product.id == product_in.product_id).where(Product.user_id == current_user.id)
    )
    product = result.scalars().first()

    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    # Verify competitor belongs to user
    result = await db.execute(
        select(Competitor).where(Competitor.id == product_in.competitor_id).where(Competitor.user_id == current_user.id)
    )
    competitor = result.scalars().first()

    if not competitor:
        raise HTTPException(status_code=404, detail="Competitor not found")

    competitor_product = CompetitorProduct(
        product_id=product_in.product_id,
        competitor_id=product_in.competitor_id,
        competitor_product_name=product_in.competitor_product_name,
        competitor_product_url=product_in.competitor_product_url,
        competitor_sku=product_in.competitor_sku,
        current_price=product_in.current_price,
        currency=product_in.currency,
        match_confidence=product_in.match_confidence,
        notes=product_in.notes,
        is_active=product_in.is_active,
    )
    db.add(competitor_product)
    await db.commit()
    await db.refresh(competitor_product)
    return competitor_product


@router.get("/products/", response_model=PaginatedResponse[CompetitorProductResponse])
@limiter.limit(LIST_RATE_LIMIT)
async def list_competitor_products(
    request: Request,
    product_id: uuid_lib.UUID | None = None,
    competitor_id: uuid_lib.UUID | None = None,
    is_active: bool | None = None,
    pagination: PaginationParams = Depends(),
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """List competitor product mappings."""
    query = select(CompetitorProduct).join(Product).where(Product.user_id == current_user.id)

    if product_id:
        query = query.where(CompetitorProduct.product_id == product_id)
    if competitor_id:
        query = query.where(CompetitorProduct.competitor_id == competitor_id)
    if is_active is not None:
        query = query.where(CompetitorProduct.is_active == is_active)

    count_query = select(func.count()).select_from(query.subquery())
    count_result = await db.execute(count_query)
    total = count_result.scalar_one()

    # A fixed order, or a product can be on two pages and another on none.
    query = query.order_by(CompetitorProduct.created_at.desc(), CompetitorProduct.id)
    query = query.offset(pagination.offset).limit(pagination.page_size)
    rows = (await db.execute(query.add_columns(Product.name, Product.current_price))).all()
    own = await product_currencies(db, {cp.product_id for cp, _, _ in rows})
    items = [
        CompetitorProductResponse(
            **cp.model_dump(),
            price_too_old=cp.price_too_old,
            store_currency=own.get(cp.product_id),
            your_product_name=product_name,
            your_current_price=product_price,
        )
        for cp, product_name, product_price in rows
    ]

    total_pages = (total + pagination.page_size - 1) // pagination.page_size

    return PaginatedResponse(
        items=items,
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
        total_pages=total_pages,
    )


@router.get("/products/{competitor_product_id}", response_model=CompetitorProductWithDetails)
async def get_competitor_product(
    request: Request,
    competitor_product_id: uuid_lib.UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Get a competitor product with full details."""
    result = await db.execute(
        select(CompetitorProduct)
        .join(Product)
        .where(CompetitorProduct.id == competitor_product_id)
        .where(Product.user_id == current_user.id)
    )
    cp = result.scalars().first()

    if not cp:
        raise HTTPException(status_code=404, detail="Competitor product not found")

    prod_result = await db.execute(select(Product).where(Product.id == cp.product_id))
    product = prod_result.scalars().first()

    comp_result = await db.execute(select(Competitor).where(Competitor.id == cp.competitor_id))
    competitor = comp_result.scalars().first()

    store_currency = (await product_currencies(db, [product.id])).get(product.id)
    price_diff = None
    price_diff_percent = None
    if cp.current_price and product.current_price and can_be_compared(cp.currency, store_currency):
        price_diff = product.current_price - cp.current_price
        if cp.current_price > 0:
            price_diff_percent = (price_diff / cp.current_price * 100).quantize(Decimal("0.01"))

    return CompetitorProductWithDetails(
        **cp.model_dump(),
        price_too_old=cp.price_too_old,
        store_currency=store_currency,
        competitor_name=competitor.name,
        your_product_name=product.name,
        your_current_price=product.current_price,
        price_difference=price_diff,
        price_difference_percent=price_diff_percent,
    )


@router.patch("/products/{competitor_product_id}", response_model=CompetitorProductResponse)
@limiter.limit(WRITE_RATE_LIMIT)
async def update_competitor_product(
    request: Request,
    competitor_product_id: uuid_lib.UUID,
    product_in: CompetitorProductUpdate,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Update a competitor product mapping."""
    result = await db.execute(
        select(CompetitorProduct)
        .join(Product)
        .where(CompetitorProduct.id == competitor_product_id)
        .where(Product.user_id == current_user.id)
    )
    cp = result.scalars().first()

    if not cp:
        raise HTTPException(status_code=404, detail="Competitor product not found")

    update_data = product_in.model_dump(exclude_unset=True)
    address = update_data.get("competitor_product_url")
    old_address = cp.competitor_product_url
    if address and address != old_address and (old_address or cp.last_price_update):
        # The price and the stock are another page's, read there or found there by a search: they say nothing
        # about this one, and are no measure for its first price (BUG-1144). One sent with the address is kept.
        cp.current_price, cp.last_price_update, cp.price_available = None, None, True
    if update_data.get("competitor_product_url", old_address) != old_address:
        # Nor do the looks at the old page: the daily job reads the new one at its next run (BUG-1146).
        cp.last_checked_at, cp.check_failures, cp.last_check_error = None, 0, None
    if "current_price" in update_data:
        cp.last_price_update = None  # typed in: only a read of its page dates a price
    for field, value in update_data.items():
        setattr(cp, field, value)

    cp.updated_at = datetime.now(UTC)
    db.add(cp)
    await db.commit()
    await db.refresh(cp)
    return cp


@router.delete("/products/{competitor_product_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit(WRITE_RATE_LIMIT)
async def delete_competitor_product(
    request: Request,
    competitor_product_id: uuid_lib.UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Delete a competitor product mapping."""
    result = await db.execute(
        select(CompetitorProduct)
        .join(Product)
        .where(CompetitorProduct.id == competitor_product_id)
        .where(Product.user_id == current_user.id)
    )
    cp = result.scalars().first()

    if not cp:
        raise HTTPException(status_code=404, detail="Competitor product not found")

    hist_result = await db.execute(
        select(CompetitorPriceHistory).where(CompetitorPriceHistory.competitor_product_id == cp.id)
    )
    histories = hist_result.scalars().all()
    for h in histories:
        await db.delete(h)

    await db.delete(cp)
    await db.commit()


# ============== NEW ENDPOINT: Price History ==============


@router.get("/products/{competitor_product_id}/history")
async def get_competitor_product_price_history(
    request: Request,
    competitor_product_id: uuid_lib.UUID,
    days: int = Query(default=30, ge=1, le=365, description="Number of days of history"),
    limit: int = Query(default=100, ge=1, le=500, description="Maximum records to return"),
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Get price history for a competitor product.

    Returns historical price data points for charting and analysis.
    """
    # Verify competitor product exists and belongs to user
    result = await db.execute(
        select(CompetitorProduct)
        .join(Product)
        .where(CompetitorProduct.id == competitor_product_id)
        .where(Product.user_id == current_user.id)
    )
    cp = result.scalars().first()

    if not cp:
        raise HTTPException(status_code=404, detail="Competitor product not found")

    # Calculate date cutoff
    cutoff_date = datetime.now(UTC) - timedelta(days=days)

    # Get total count (before limit) for correct pagination
    count_result = await db.execute(
        select(func.count())
        .select_from(CompetitorPriceHistory)
        .where(CompetitorPriceHistory.competitor_product_id == competitor_product_id)
        .where(CompetitorPriceHistory.observed_at >= cutoff_date)
    )
    total_count = count_result.scalar() or 0

    # Fetch price history
    history_result = await db.execute(
        select(CompetitorPriceHistory)
        .where(CompetitorPriceHistory.competitor_product_id == competitor_product_id)
        .where(CompetitorPriceHistory.observed_at >= cutoff_date)
        .order_by(CompetitorPriceHistory.observed_at.desc())
        .limit(limit)
    )
    history = history_result.scalars().all()

    return {
        "items": [
            {
                "id": str(record.id),
                "competitor_product_id": str(record.competitor_product_id),
                "old_price": float(record.old_price) if record.old_price else None,
                "new_price": float(record.new_price),
                "currency": record.currency,
                "change_amount": float(record.change_amount) if record.change_amount else None,
                "change_percent": float(record.change_percent) if record.change_percent else None,
                "change_type": record.change_type,
                "detected_promotion": record.detected_promotion,
                "promotion_name": record.promotion_name,
                "was_available": record.was_available,
                "is_available": record.is_available,
                "observed_at": record.observed_at.isoformat() if record.observed_at else None,
            }
            for record in history
        ],
        "total": total_count,
        "competitor_product_id": str(competitor_product_id),
        "days": days,
    }
