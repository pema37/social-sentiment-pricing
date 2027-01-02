# backend/api/v1/routes/sentiment/retrieval.py
"""Sentiment retrieval endpoints."""

from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import and_, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from core.rate_limit import WRITE_RATE_LIMIT, limiter
from db.session import get_session
from models import User
from models.product import Product
from models.sentiment import Sentiment, written_at
from models.social_mention import SocialMention, posted_at
from schemas.common import PaginatedResponse, PaginationParams
from schemas.sentiment import (
    SentimentResponse,
    SentimentSummary,
    SocialMentionResponse,
)

router = APIRouter()


def _compound_to_label(compound: Decimal) -> str:
    """Map a VADER compound score to a sentiment label using standard thresholds."""
    if compound >= Decimal("0.05"):
        return "positive"
    if compound <= Decimal("-0.05"):
        return "negative"
    return "neutral"


def _record_label(record: Sentiment) -> str:
    """
    The label the analysis gave (one of five). For a row from before it was stored, the one
    SentimentAnalyzer gives the same compound score (±0.5 and ±0.05).
    """
    if record.sentiment_label:
        return record.sentiment_label
    if record.compound_score >= Decimal("0.5"):
        return "very_positive"
    if record.compound_score <= Decimal("-0.5"):
        return "very_negative"
    return _compound_to_label(record.compound_score)


def _sentiment_response(record: Sentiment) -> SentimentResponse:
    """
    A stored Sentiment row as the API's SentimentResponse.

    The label, the confidence and the analyzer are those of the analysis (BUG-392). A row older
    than these columns has the four scores only: its label and confidence are derived here the way
    SentimentAnalyzer (VADER) derives them from the same scores, which is wrong for a row that
    HybridSentimentAnalyzer wrote, and the only sign of an AI is its source, where the analyze
    routes put the provider (ingested rows have their platform there). Topics and sarcasm are not
    stored.
    """
    compound = float(record.compound_score)
    positive = float(record.positive_score)
    negative = float(record.negative_score)
    if record.confidence is not None:
        confidence = float(record.confidence)
    else:
        # SentimentAnalyzer._calculate_confidence, same arithmetic: decisive scores, high confidence.
        confidence = round(min((abs(compound) + (positive + negative)) / 2 * 1.2, 1.0), 3)
    return SentimentResponse(
        sentiment_id=record.id,
        text=record.raw_text,
        sentiment_score=compound,
        sentiment_label=_record_label(record),
        confidence=confidence,
        emotions={"positive": positive, "negative": negative, "neutral": float(record.neutral_score)},
        ai_powered=(record.analyzer or record.source) in ("gemini", "openai"),
    )


async def _verify_product_ownership(product_id: UUID, user_id: UUID, session: AsyncSession) -> Product:
    """Verify the product belongs to the current user."""
    result = await session.execute(select(Product).where(Product.id == product_id, Product.user_id == user_id))
    product = result.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")
    return product


@router.get("/{sentiment_id}", response_model=SentimentResponse)
async def get_sentiment(
    request: Request,
    sentiment_id: UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Get a specific sentiment record by ID."""
    result = await session.execute(
        select(Sentiment)
        .join(Product, Sentiment.product_id == Product.id)
        .where(Sentiment.id == sentiment_id, Product.user_id == current_user.id)
    )
    record = result.scalar_one_or_none()

    if not record:
        raise HTTPException(status_code=404, detail="Sentiment record not found")

    return _sentiment_response(record)


@router.get("/product/{product_id}", response_model=PaginatedResponse[SentimentResponse])
async def get_product_sentiments(
    request: Request,
    product_id: UUID,
    pagination: PaginationParams = Depends(),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Get sentiment history for a product."""
    await _verify_product_ownership(product_id, current_user.id, session)

    query = select(Sentiment).where(Sentiment.product_id == product_id)

    count_query = select(func.count()).select_from(query.subquery())
    count_result = await session.execute(count_query)
    total = count_result.scalar_one()

    query = query.order_by(written_at.desc())
    query = query.offset(pagination.offset).limit(pagination.page_size)

    result = await session.execute(query)
    records = list(result.scalars().all())

    items = [_sentiment_response(r) for r in records]

    total_pages = (total + pagination.page_size - 1) // pagination.page_size

    return PaginatedResponse(
        items=items,
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
        total_pages=total_pages,
    )


@router.get("/product/{product_id}/summary", response_model=SentimentSummary)
async def get_product_sentiment_summary(
    request: Request,
    product_id: UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Get aggregated sentiment summary for a product."""
    await _verify_product_ownership(product_id, current_user.id, session)

    # The labels as _record_label gives them, "very" left out. The database counts: a product can have
    # tens of thousands of records, and reading them here held up every other request (BUG-838).
    label, score = Sentiment.sentiment_label, Sentiment.compound_score
    no_label = func.coalesce(label, "") == ""
    positive = or_(label.in_(("positive", "very_positive")), and_(no_label, score >= Decimal("0.05")))
    negative = or_(label.in_(("negative", "very_negative")), and_(no_label, score <= Decimal("-0.05")))
    result = await session.execute(
        select(func.count(), func.sum(score), func.count().filter(positive), func.count().filter(negative)).where(
            Sentiment.product_id == product_id
        )
    )
    total, score_sum, positive_count, negative_count = result.one()

    if not total:
        raise HTTPException(status_code=404, detail="No sentiment data found")

    avg_score = score_sum / total
    label_counts = {
        "positive": positive_count,
        "negative": negative_count,
        "neutral": total - positive_count - negative_count,
    }

    return SentimentSummary(
        product_id=product_id,
        total_mentions=total,  # one record for each mention
        total_records=total,
        average_compound=avg_score,
        average_score=avg_score,
        positive_count=label_counts["positive"],
        negative_count=label_counts["negative"],
        neutral_count=label_counts["neutral"],
        label_distribution=label_counts,
    )


@router.delete("/{sentiment_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit(WRITE_RATE_LIMIT)
async def delete_sentiment(
    request: Request,
    sentiment_id: UUID,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Delete a sentiment record."""
    result = await session.execute(
        select(Sentiment)
        .join(Product, Sentiment.product_id == Product.id)
        .where(Sentiment.id == sentiment_id, Product.user_id == current_user.id)
    )
    record = result.scalar_one_or_none()

    if not record:
        raise HTTPException(status_code=404, detail="Sentiment record not found")

    await session.delete(record)
    await session.commit()

    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/mentions/{product_id}", response_model=PaginatedResponse[SocialMentionResponse])
async def get_product_mentions(
    request: Request,
    product_id: UUID,
    processed: bool | None = Query(default=None),
    pagination: PaginationParams = Depends(),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Get social mentions for a product."""
    await _verify_product_ownership(product_id, current_user.id, session)

    query = select(SocialMention).where(
        SocialMention.product_id == product_id,
        SocialMention.user_id == current_user.id,
    )

    if processed is not None:
        query = query.where(SocialMention.processed == processed)

    count_query = select(func.count()).select_from(query.subquery())
    count_result = await session.execute(count_query)
    total = count_result.scalar_one()

    query = query.order_by(posted_at.desc())
    query = query.offset(pagination.offset).limit(pagination.page_size)

    result = await session.execute(query)
    items = list(result.scalars().all())

    total_pages = (total + pagination.page_size - 1) // pagination.page_size

    return PaginatedResponse(
        items=items,
        total=total,
        page=pagination.page,
        page_size=pagination.page_size,
        total_pages=total_pages,
    )
