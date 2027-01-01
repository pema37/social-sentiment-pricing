# backend/api/v1/routes/competitors/scraping.py
"""Price scraping and history endpoints."""

import uuid as uuid_lib
from datetime import UTC, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from core.rate_limit import BULK_RATE_LIMIT, limiter
from db.session import get_session
from models.competitor import Competitor
from models.competitor_price_history import CompetitorPriceHistory
from models.competitor_product import CompetitorProduct
from models.product import Product
from models.user import User
from schemas.competitor import (
    CompetitorPriceHistoryResponse,
)
from services.competitor_scraper import competitor_scraper

router = APIRouter()


async def _last_entry(db: AsyncSession, listing: CompetitorProduct) -> CompetitorPriceHistory | None:
    """The newest entry of the listing's price history: the price its page showed last."""
    stmt = (
        select(CompetitorPriceHistory)
        .where(CompetitorPriceHistory.competitor_product_id == listing.id)
        .order_by(CompetitorPriceHistory.observed_at.desc(), CompetitorPriceHistory.id.desc())
        .limit(1)
    )
    return (await db.execute(stmt)).scalars().first()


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

    last_entry = await _last_entry(db, cp)
    await db.commit()  # the connection goes back to the pool while the page is read (BUG-726)
    scrape_result = await competitor_scraper.scrape_price(cp, competitor, last_entry=last_entry)

    if not scrape_result.success:
        competitor.consecutive_failures += 1
        competitor.last_error = scrape_result.error
        db.add(competitor)
        await db.commit()
        raise HTTPException(status_code=502, detail=f"Scrape failed: {scrape_result.error}")

    competitor.consecutive_failures = 0
    competitor.last_error = None
    competitor.last_scraped_at = datetime.now(UTC)

    last_entry = await _last_entry(db, cp)  # another read of the page can have ended meanwhile
    history = competitor_scraper.create_price_history_record(cp, scrape_result, last_entry)
    was_available = cp.price_available

    # Also for an unchanged price: when it was read, and whether the product can be bought. Only a
    # changed price saved them, so a product sold out at the same price stayed "available".
    if history:
        db.add(history)
        cp.current_price = scrape_result.price
    elif last_entry:  # the page still has its price: one typed in, or found by a search, since then goes (BUG-836)
        cp.current_price = last_entry.new_price
    cp.currency = scrape_result.currency or cp.currency
    cp.last_price_update = scrape_result.scraped_at
    cp.price_available = scrape_result.is_available
    cp.updated_at = datetime.now(UTC)

    db.add(cp)
    db.add(competitor)
    await db.commit()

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
        is_available=scrape_result.is_available,
        observed_at=scrape_result.scraped_at,
    )
