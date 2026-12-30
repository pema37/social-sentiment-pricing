# backend/api/v1/routes/pricing/_list_endpoints.py
"""
List, get, and stats endpoints for recommendations.
Read-only operations.
"""

import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from db.session import get_session
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.user import User
from schemas.common import PaginatedResponse, PaginationParams
from schemas.pricing import PriceRecommendationResponse

router = APIRouter()
logger = logging.getLogger(__name__)


@router.get("/recommendations/stats")
async def get_recommendation_stats(
    request: Request,
    days: int = Query(default=30, ge=1, le=365),
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Get recommendation statistics."""
    since = datetime.now(UTC) - timedelta(days=days)

    # Count by status — single query with GROUP BY
    stmt = (
        select(PriceRecommendation.status, func.count(PriceRecommendation.id))
        .where(PriceRecommendation.user_id == current_user.id)
        .where(PriceRecommendation.created_at >= since)
        .group_by(PriceRecommendation.status)
    )
    result = await db.execute(stmt)
    stats = {s.value: 0 for s in RecommendationStatus}
    for status, count in result.all():
        stats[status.value] = count

    # Calculate totals
    total_generated = sum(stats.values())
    total_applied = stats.get("applied", 0)
    total_rejected = stats.get("rejected", 0)
    total_expired = stats.get("expired", 0)
    total_pending = stats.get("pending", 0)

    # Approval rate
    decided = total_applied + total_rejected
    approval_rate = (total_applied / decided * 100) if decided > 0 else 0

    # Average confidence
    stmt_conf = (
        select(func.avg(PriceRecommendation.confidence_score))
        .where(PriceRecommendation.user_id == current_user.id)
        .where(PriceRecommendation.created_at >= since)
    )
    result = await db.execute(stmt_conf)
    avg_confidence = result.scalar()

    # Average price change percent
    stmt_change = (
        select(
            func.avg(
                (PriceRecommendation.recommended_price - PriceRecommendation.current_price)
                / PriceRecommendation.current_price
                * 100
            )
        )
        .where(PriceRecommendation.user_id == current_user.id)
        .where(PriceRecommendation.current_price > 0)
        .where(PriceRecommendation.created_at >= since)
    )
    result = await db.execute(stmt_change)
    avg_price_change = result.scalar()

    return {
        "total_generated": total_generated,
        "total_applied": total_applied,
        "total_rejected": total_rejected,
        "total_expired": total_expired,
        "total_pending": total_pending,
        "approval_rate": round(approval_rate, 1),
        "avg_confidence": None if avg_confidence is None else round(float(avg_confidence), 2),
        "avg_price_change_percent": None if avg_price_change is None else round(float(avg_price_change), 2),
    }


@router.get("/recommendations", response_model=PaginatedResponse[PriceRecommendationResponse])
async def list_recommendations(
    request: Request,
    status: RecommendationStatus | None = Query(default=None),
    product_id: UUID | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """List price recommendations."""
    query = select(PriceRecommendation).where(PriceRecommendation.user_id == current_user.id)

    if status:
        query = query.where(PriceRecommendation.status == status)
    if product_id:
        query = query.where(PriceRecommendation.product_id == product_id)

    # Count total
    count_query = select(func.count()).select_from(query.subquery())
    count_result = await db.execute(count_query)
    total = count_result.scalar_one()

    # Paginate
    query = query.order_by(PriceRecommendation.created_at.desc())
    query = query.offset(pagination.offset).limit(pagination.page_size)

    result = await db.execute(query)
    items = list(result.scalars().all())
    total_pages = (total + pagination.page_size - 1) // pagination.page_size

    return PaginatedResponse(
        items=items,
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
        total_pages=total_pages,
    )


@router.get("/recommendations/pending", response_model=PaginatedResponse[PriceRecommendationResponse])
async def list_pending_recommendations(
    request: Request,
    product_id: UUID | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """List pending recommendations (approval queue)."""
    query = select(PriceRecommendation).where(
        PriceRecommendation.user_id == current_user.id,
        PriceRecommendation.status == RecommendationStatus.PENDING,
    )

    if product_id:
        query = query.where(PriceRecommendation.product_id == product_id)

    count_query = select(func.count()).select_from(query.subquery())
    count_result = await db.execute(count_query)
    total = count_result.scalar_one()

    query = query.order_by(PriceRecommendation.created_at.desc())
    query = query.offset(pagination.offset).limit(pagination.page_size)

    result = await db.execute(query)
    items = list(result.scalars().all())
    total_pages = (total + pagination.page_size - 1) // pagination.page_size

    return PaginatedResponse(
        items=items,
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
        total_pages=total_pages,
    )


@router.get("/recommendations/{recommendation_id}", response_model=PriceRecommendationResponse)
async def get_recommendation(
    request: Request,
    recommendation_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """Get a specific recommendation."""
    recommendation = await db.get(PriceRecommendation, recommendation_id)
    if not recommendation or recommendation.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Recommendation not found")
    return recommendation
