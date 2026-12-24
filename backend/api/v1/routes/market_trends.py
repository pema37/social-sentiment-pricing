# backend/api/v1/routes/market_trends.py
"""
Market Trends API routes.

FIX (2026-12-11, auth-rv-2): a failure answered 500 with the exception's text (the AI
provider's or the data source's message), which the frontend shows. It is logged, and the
answer is a fixed text.

FIX (2026-12-15): both analysis routes ask the model once per request and had no limit, and
GET /trends took any `limit` (the prompt asks for that many products, and Gemini's answer has
no length cap) and filters of any length (they are written into the prompt). Each request
takes one call from the signed-in user's AI budget (core.rate_limit.charge_ai_call), and the
GET parameters have the bounds of the POST body.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query

from core.deps import get_user_and_release_connection
from core.rate_limit import charge_ai_call
from models.user import User
from schemas.market_trends import (
    FILTER_MAX_LENGTH,
    TRENDS_MAX,
    MarketTrendsRequest,
    MarketTrendsResponse,
    TrendCategoriesResponse,
    TrendSourcesResponse,
)
from services.market_trends_service import market_trends_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/market-trends", tags=["Market Trends"])


@router.post("/analyze", response_model=MarketTrendsResponse)
async def analyze_market_trends(
    request: MarketTrendsRequest, current_user: User = Depends(get_user_and_release_connection)
) -> MarketTrendsResponse:
    """
    Get AI-analyzed trending products.

    Analyzes current market trends and returns trending products
    with AI-generated insights and recommendations.
    """
    # Outside the try: a refused request answers 429, not the 500 of a failed analysis.
    charge_ai_call(current_user.id)
    try:
        result = await market_trends_service.get_trends(
            category=request.category, source=request.source, limit=request.limit
        )

        return MarketTrendsResponse(
            trends=result["trends"],
            ai_summary=result["ai_summary"],
            generated_at=result["generated_at"],
            category=result.get("category"),
            source=result.get("source"),
        )
    except Exception as e:
        logger.exception("Market trends analysis failed for user %s", current_user.id)
        raise HTTPException(status_code=500, detail="Failed to analyze market trends.") from e


@router.get("/trends", response_model=MarketTrendsResponse)
async def get_trends(
    category: str | None = Query(None, max_length=FILTER_MAX_LENGTH),
    source: str | None = Query(None, max_length=FILTER_MAX_LENGTH),
    limit: int = Query(10, ge=1, le=TRENDS_MAX),
    current_user: User = Depends(get_user_and_release_connection),
) -> MarketTrendsResponse:
    """
    Get trending products (GET version for easy testing).
    """
    charge_ai_call(current_user.id)
    try:
        result = await market_trends_service.get_trends(category=category, source=source, limit=limit)

        return MarketTrendsResponse(
            trends=result["trends"],
            ai_summary=result["ai_summary"],
            generated_at=result["generated_at"],
            category=result.get("category"),
            source=result.get("source"),
        )
    except Exception as e:
        logger.exception("Loading market trends failed for user %s", current_user.id)
        raise HTTPException(status_code=500, detail="Failed to load market trends.") from e


@router.get("/categories", response_model=TrendCategoriesResponse)
async def get_categories() -> TrendCategoriesResponse:
    """Get available product categories for filtering."""
    categories = market_trends_service.get_categories()
    return TrendCategoriesResponse(categories=categories)


@router.get("/sources", response_model=TrendSourcesResponse)
async def get_sources() -> TrendSourcesResponse:
    """Get available data sources for filtering."""
    sources = market_trends_service.get_sources()
    return TrendSourcesResponse(sources=sources)


@router.get("/health")
async def market_trends_health():
    """Check if market trends service is operational."""
    return market_trends_service.get_health()
