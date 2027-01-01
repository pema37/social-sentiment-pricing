# backend/api/v1/routes/competitors/scraping.py
"""Price scraping and history endpoints."""

import uuid as uuid_lib
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from core.rate_limit import BULK_RATE_LIMIT, limiter
from db.session import get_session
from models.competitor import Competitor
from models.competitor_product import CompetitorProduct
from models.product import Product
from models.user import User
from schemas.competitor import (
    CompetitorPriceHistoryResponse,
)
from services import competitor_prices

router = APIRouter()


@router.post("/products/{competitor_product_id}/scrape", response_model=CompetitorPriceHistoryResponse)
@limiter.limit(BULK_RATE_LIMIT)
async def scrape_competitor_price(
    request: Request,
    competitor_product_id: uuid_lib.UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Manually trigger a price scrape for a competitor product."""
    result = await db.execute(
        select(CompetitorProduct)
        .join(Product)
        .where(CompetitorProduct.id == competitor_product_id)
        .where(Product.user_id == current_user.id)
    )
    cp = result.scalars().first()

    if not cp:
        raise HTTPException(status_code=404, detail="Competitor product not found")
    if not cp.competitor_product_url:
        raise HTTPException(status_code=400, detail="This competitor product has no URL to read its price from.")

    comp_result = await db.execute(select(Competitor).where(Competitor.id == cp.competitor_id))
    competitor = comp_result.scalars().first()

    address, was_available = cp.competitor_product_url, cp.price_available
    page = await competitor_prices.read_page(db, cp, competitor)
    if not page.success:
        await competitor_prices.note_failure(db, competitor, page.error)
        raise HTTPException(status_code=502, detail=f"Scrape failed: {page.error}")
    try:
        history = await competitor_prices.store_reading(db, cp, competitor, address, page)
    except competitor_prices.ListingChangedError:
        raise HTTPException(
            status_code=409, detail="This link was changed or removed while its page was read. Please try again."
        ) from None

    if history:
        await db.refresh(history)
        return history

    return CompetitorPriceHistoryResponse(
        id=uuid_lib.uuid4(),
        competitor_product_id=cp.id,
        old_price=cp.current_price,
        new_price=cp.current_price or Decimal("0"),
        currency=cp.currency,
        change_amount=Decimal("0"),
        change_percent=Decimal("0"),
        change_type="no_change",
        detected_promotion=False,
        was_available=was_available,
        is_available=page.is_available,
        observed_at=page.scraped_at,
    )
