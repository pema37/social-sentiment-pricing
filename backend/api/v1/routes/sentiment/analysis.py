# backend/api/v1/routes/sentiment/analysis.py
"""Sentiment analysis endpoints."""

import asyncio
import logging
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from core.rate_limit import ANALYSIS_RATE_LIMIT, BULK_RATE_LIMIT, limiter
from core.websocket import broadcast_sentiment_update
from db.session import get_session
from models import Product, Sentiment, User
from schemas.sentiment import (
    SentimentAnalyzeRequest,
    SentimentBulkRequest,
    SentimentResponse,
)

# Changed: Use hybrid analyzer (Gemini primary, OpenAI fallback) instead of OpenAI-only
from services.ai_generator import GEMINI_MODEL
from services.hybrid_sentiment_analyzer import hybrid_sentiment_analyzer
from services.sentiment_analyzer import SentimentAnalyzer

logger = logging.getLogger(__name__)

router = APIRouter()

# The longest a saved analysis waits on its realtime event. A publish to Redis takes
# milliseconds; this bound keeps a hung or unreachable Redis from holding up the response
# (core.websocket's helpers swallow Redis errors but set no timeout of their own).
_BROADCAST_TIMEOUT_SECONDS = 1.0


async def _broadcast_sentiment_saved(
    product_id: UUID,
    user_id: UUID,
    sentiment_id: UUID,
    analysis: dict[str, Any],
    analyzed_by: str,
    count: int = 1,
) -> None:
    """Send sentiment_update to the owner's open product pages once the rows are committed.

    One event per request: `sentiment_id` and `analysis` describe the newest row saved,
    `count` how many rows the request saved. Best effort: never raises and gives up after
    _BROADCAST_TIMEOUT_SECONDS.
    """
    try:
        data = {
            "sentiment_id": str(sentiment_id),
            "sentiment_score": float(analysis["score"]),
            "sentiment_label": analysis["label"],
            "confidence": float(analysis["confidence"]),
            "emotions": {name: float(value) for name, value in analysis["emotions"].items()},
            "topics": list(analysis.get("topics") or []),
            "analyzed_by": analyzed_by,
            "count": count,
        }
        async with asyncio.timeout(_BROADCAST_TIMEOUT_SECONDS):
            await broadcast_sentiment_update(str(product_id), data, str(user_id))
    except Exception as e:
        logger.warning(f"sentiment_update event not sent for product {product_id}: {e!r}")


def _analyzer_name(analysis: dict[str, Any]) -> str:
    """
    The analyzer that produced an analysis, for the events' analyzed_by: "gemini" or "openai"
    when an AI model did, "vader" otherwise.

    FIX (2026-12-10): the single-text route sent the text's source in analyzed_by ("reddit",
    whatever the caller passed) whenever VADER analyzed it; the bulk route already sent the
    analyzer. Both use this now.
    """
    sources = analysis.get("sources_used") or []
    if "gemini" in sources:
        return "gemini"
    if "openai" in sources:
        return "openai"
    return "vader"


async def get_sentiment_result(text: str, use_ai: bool = False):
    """Get sentiment using VADER, Gemini, or OpenAI (hybrid approach)."""
    if use_ai:
        # Use hybrid analyzer: Gemini (primary) → OpenAI (fallback) → VADER (baseline)
        result = await hybrid_sentiment_analyzer.analyze(text, use_ai=True)
        return {
            "score": float(result.compound),
            "label": result.label,
            "confidence": float(result.confidence),
            "emotions": {
                "positive": float(result.positive),
                "negative": float(result.negative),
                "neutral": float(result.neutral),
            },
            "topics": result.topics,
            "is_sarcastic": result.is_sarcastic,
            "ai_powered": "gemini" in result.sources_used or "openai" in result.sources_used,
            "sources_used": result.sources_used,
        }
    else:
        # VADER-only for speed (no AI)
        analyzer = SentimentAnalyzer()
        result = await analyzer.analyze(text)
        return {
            "score": result.score,
            "label": result.label,
            "confidence": result.confidence,
            "emotions": result.emotions,
            "topics": [],
            "is_sarcastic": False,
            "ai_powered": False,
            "sources_used": ["vader"],
        }


@router.post("/analyze", response_model=SentimentResponse)
@limiter.limit(ANALYSIS_RATE_LIMIT)
async def analyze_text(
    request: Request,
    payload: SentimentAnalyzeRequest,
    use_ai: bool = Query(False, description="Use AI (Gemini/OpenAI) for enhanced analysis"),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """
    Analyze sentiment of provided text.

    Set use_ai=true to use AI-powered analysis (Gemini primary, OpenAI fallback)
    including sarcasm detection, topic extraction, and nuanced understanding.
    """
    result = await get_sentiment_result(payload.text, use_ai)

    return SentimentResponse(
        text=payload.text,
        sentiment_score=result["score"],
        sentiment_label=result["label"],
        confidence=result["confidence"],
        emotions=result["emotions"],
        topics=result.get("topics", []),
        is_sarcastic=result.get("is_sarcastic", False),
        ai_powered=result.get("ai_powered", False),
    )


@router.post("/analyze/{product_id}", response_model=SentimentResponse)
@limiter.limit(ANALYSIS_RATE_LIMIT)
async def analyze_and_save(
    request: Request,
    product_id: UUID,
    payload: SentimentAnalyzeRequest,
    use_ai: bool = Query(False, description="Use AI (Gemini/OpenAI) for enhanced analysis"),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Analyze sentiment and save to database linked to a product."""
    result = await session.execute(select(Product).where(Product.id == product_id, Product.user_id == current_user.id))
    product = result.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    analysis = await get_sentiment_result(payload.text, use_ai)
    analyzer = _analyzer_name(analysis)

    # The row's source: the AI that analyzed the text, else where the caller says the text
    # came from, else "vader"
    if analyzer != "vader":
        source = analyzer
    elif payload.source:
        source = payload.source
    else:
        source = "vader"

    sentiment_record = Sentiment(
        product_id=product_id,
        source=source,
        raw_text=payload.text,
        compound_score=analysis["score"],
        positive_score=analysis["emotions"]["positive"],
        negative_score=analysis["emotions"]["negative"],
        neutral_score=analysis["emotions"]["neutral"],
        author=payload.author,
        url=payload.url,
    )
    session.add(sentiment_record)
    await session.commit()
    await session.refresh(sentiment_record)

    await _broadcast_sentiment_saved(product_id, current_user.id, sentiment_record.id, analysis, analyzer)

    return SentimentResponse(
        sentiment_id=sentiment_record.id,
        text=payload.text,
        sentiment_score=analysis["score"],
        sentiment_label=analysis["label"],
        confidence=analysis["confidence"],
        emotions=analysis["emotions"],
        topics=analysis.get("topics", []),
        is_sarcastic=analysis.get("is_sarcastic", False),
        ai_powered=analysis.get("ai_powered", False),
    )


@router.post("/analyze/{product_id}/bulk")
@limiter.limit(BULK_RATE_LIMIT)
async def analyze_bulk(
    request: Request,
    product_id: UUID,
    payload: SentimentBulkRequest,
    use_ai: bool = Query(False, description="Use AI (Gemini/OpenAI) for enhanced analysis"),
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """Analyze multiple texts and save all to database."""
    result = await session.execute(select(Product).where(Product.id == product_id, Product.user_id == current_user.id))
    product = result.scalar_one_or_none()
    if not product:
        raise HTTPException(status_code=404, detail="Product not found")

    results = []

    for item in payload.items:
        analysis = await get_sentiment_result(item.text, use_ai)

        # The row's source, and the event's analyzed_by: the analyzer
        source = _analyzer_name(analysis)

        sentiment_record = Sentiment(
            product_id=product_id,
            source=source,
            raw_text=item.text,
            compound_score=analysis["score"],
            positive_score=analysis["emotions"]["positive"],
            negative_score=analysis["emotions"]["negative"],
            neutral_score=analysis["emotions"]["neutral"],
        )
        session.add(sentiment_record)
        await session.flush()

        results.append(
            {
                "sentiment_id": str(sentiment_record.id),
                "text": item.text,
                "sentiment_score": analysis["score"],
                "sentiment_label": analysis["label"],
                "confidence": analysis["confidence"],
                "ai_powered": analysis["ai_powered"],
                "sources_used": analysis.get("sources_used", []),
            }
        )

    await session.commit()

    if results:
        # One event for the whole request, not one per row: the frontend only refetches on it.
        await _broadcast_sentiment_saved(
            product_id, current_user.id, sentiment_record.id, analysis, source, count=len(results)
        )
    return {"results": results, "count": len(results), "ai_powered": use_ai}


@router.get("/ai-status")
async def ai_status(current_user: User = Depends(get_current_user)):
    """Check if AI-powered sentiment analysis is available."""
    available_sources = hybrid_sentiment_analyzer.get_available_sources()

    # Determine primary provider
    if "gemini" in available_sources:
        primary_model = GEMINI_MODEL
        primary_provider = "gemini"
    elif "openai" in available_sources:
        primary_model = "gpt-4o-mini"
        primary_provider = "openai"
    else:
        primary_model = "vader"
        primary_provider = "vader"

    return {
        "ai_available": "gemini" in available_sources or "openai" in available_sources,
        "available_sources": available_sources,
        "primary_provider": primary_provider,
        "primary_model": primary_model,
        "features": ["sarcasm_detection", "topic_extraction", "nuanced_analysis"]
        if primary_provider != "vader"
        else [],
        # Backward compatibility
        "openai_available": "openai" in available_sources,
        "gemini_available": "gemini" in available_sources,
    }
