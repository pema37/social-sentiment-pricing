# backend/api/v1/routes/sentiment/analysis.py
"""
Sentiment analysis endpoints.

FIX (2026-12-15): use_ai=true had no limit per account. The slowapi limits of these routes
counted per client address and per URL path, so every product id had a counter of its own,
and one bulk request made one model call per text for as many texts as it carried. Every
model call is now taken from the signed-in user's AI budget (core.rate_limit.grant_ai_calls)
as it is made, and a text the budget does not cover is analyzed without the model (VADER):
the answer says so in ai_powered. The bounds on the texts are in schemas/sentiment.py.

FIX (2026-12-15): an AI provider's own rate limit answered 500. The hybrid analyzer raises
RateLimitError for it and nothing here caught it. The text is analyzed without the model
instead, and a bulk request asks the model for no further text.
"""

import asyncio
import logging
from typing import Any
from uuid import UUID

from anyio import CapacityLimiter
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from core.rate_limit import ANALYSIS_RATE_LIMIT, BULK_RATE_LIMIT, grant_ai_calls, limiter
from core.websocket import broadcast_sentiment_update
from db.session import get_session
from models import Product, Sentiment, User
from schemas.sentiment import (
    SentimentAnalyzeRequest,
    SentimentBulkRequest,
    SentimentResponse,
)

# Changed: Use hybrid analyzer (Gemini primary, OpenAI fallback) instead of OpenAI-only
from services.ai_generator import GEMINI_MODEL, OPENAI_MODEL
from services.hybrid_sentiment_analyzer import RateLimitError, hybrid_sentiment_analyzer
from services.sentiment_analyzer import sentiment_analyzer

logger = logging.getLogger(__name__)

router = APIRouter()

# The longest a saved analysis waits on its realtime event. A publish to Redis takes
# milliseconds; this bound keeps a hung or unreachable Redis from holding up the response
# (core.websocket's helpers swallow Redis errors but set no timeout of their own).
_BROADCAST_TIMEOUT_SECONDS = 1.0

# Nobody else is served while VADER scores a text. So the texts of all requests take turns, and everybody else has
# one in between: ten bulk requests at once had one text each scored in a row, and kept the others waiting for
# seconds (BUG-677).
_ONE_TEXT = CapacityLimiter(1)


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
        logger.warning(f"sentiment_update event not sent for product {product_id}: {type(e).__name__}")


def _analyzer_name(analysis: dict[str, Any]) -> str:
    """
    The analyzer that produced an analysis, for the rows' `analyzer` and the events' analyzed_by:
    "gemini" or "openai" when an AI model did, "vader" otherwise.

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


def _row_source(analyzer: str, source: str | None) -> str:
    """The row's source: the AI that analyzed the text, else where the caller says it came from, else "vader"."""
    return analyzer if analyzer != "vader" else source or "vader"


# Set on a result that is rule-based because the AI provider refused the text at its own rate
# limit, or did not answer in time. Internal to this module: no response or event carries it.
_PROVIDER_RATE_LIMITED = "provider_rate_limited"


def _ai_granted(use_ai: bool, user_id: UUID) -> bool:
    """Whether this analysis may ask the model: asked for, and within the user's AI budget."""
    return use_ai and grant_ai_calls(user_id) == 1


async def _rule_based_result(text: str) -> dict[str, Any]:
    """The analysis of a text by VADER alone: no model is asked."""
    async with _ONE_TEXT:
        await asyncio.sleep(0)  # the turn of everybody else: the scoring itself never waits
        result = await sentiment_analyzer.analyze(text)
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


async def get_sentiment_result(text: str, use_ai: bool = False):
    """Get sentiment using VADER, Gemini, or OpenAI (hybrid approach)."""
    if not use_ai:
        # VADER-only for speed (no AI)
        return await _rule_based_result(text)

    # The hybrid analyzer begins with VADER, so this text needs a turn, too. The place is given back before that: a
    # slow model must not hold up other texts, and the next one runs only when VADER is done with this one.
    async with _ONE_TEXT:
        await asyncio.sleep(0)
    # Use hybrid analyzer: Gemini (primary) → OpenAI (fallback) → VADER (baseline)
    try:
        result = await hybrid_sentiment_analyzer.analyze(text, use_ai=True)
    except RateLimitError as exc:
        logger.warning(
            "AI sentiment analysis: %s %s: the text is analyzed without the model",
            exc.api_name,
            "does not keep up" if exc.overloaded else "is over its rate limit",
        )
        return {**await _rule_based_result(text), _PROVIDER_RATE_LIMITED: True}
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
    # The connection goes back to the pool while the text waits for its turn, or for the model (BUG-722)
    await session.commit()
    result = await get_sentiment_result(payload.text, _ai_granted(use_ai, current_user.id))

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

    # The connection goes back to the pool while the text waits for its turn, or for the model (BUG-722)
    await session.commit()
    analysis = await get_sentiment_result(payload.text, _ai_granted(use_ai, current_user.id))
    analyzer = _analyzer_name(analysis)

    sentiment_record = Sentiment(
        product_id=product_id,
        source=_row_source(analyzer, payload.source),
        raw_text=payload.text,
        compound_score=analysis["score"],
        positive_score=analysis["emotions"]["positive"],
        negative_score=analysis["emotions"]["negative"],
        neutral_score=analysis["emotions"]["neutral"],
        sentiment_label=analysis["label"],
        confidence=analysis["confidence"],
        analyzer=analyzer,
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
@limiter.shared_limit(BULK_RATE_LIMIT, scope="sentiment-bulk")  # all products together, not each by itself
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

    # The connection goes back to the pool while the texts are analyzed: by a model (BUG-722), or without one,
    # which can take seconds too (BUG-672)
    await session.commit()
    results = []

    # One model call per text, each taken from the user's AI budget as it is made. Once the
    # budget or the provider's own rate limit refuses one, or no provider answers one in time,
    # the rest of the request is analyzed without the model.
    ask_model = use_ai
    for item in payload.items:
        ask_model = _ai_granted(ask_model, current_user.id)
        analysis = await get_sentiment_result(item.text, ask_model)
        if analysis.get(_PROVIDER_RATE_LIMITED):
            ask_model = False

        analyzer = _analyzer_name(analysis)  # the event's analyzed_by too

        sentiment_record = Sentiment(
            product_id=product_id,
            source=_row_source(analyzer, item.source),
            raw_text=item.text,
            compound_score=analysis["score"],
            positive_score=analysis["emotions"]["positive"],
            negative_score=analysis["emotions"]["negative"],
            neutral_score=analysis["emotions"]["neutral"],
            sentiment_label=analysis["label"],
            confidence=analysis["confidence"],
            analyzer=analyzer,
            author=item.author,
            url=item.url,
        )
        # Written with the others, after the loop: a flush here takes a connection again and keeps
        # it while the model works on the next text. The row has its id already.
        session.add(sentiment_record)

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
            product_id, current_user.id, sentiment_record.id, analysis, analyzer, count=len(results)
        )
    # Whether a model analyzed any of the texts, not whether the request asked for one.
    return {"results": results, "count": len(results), "ai_powered": any(row["ai_powered"] for row in results)}


@router.get("/ai-status")
async def ai_status(current_user: User = Depends(get_current_user)):
    """Check if AI-powered sentiment analysis is available."""
    available_sources = hybrid_sentiment_analyzer.get_available_sources()

    # Determine primary provider
    if "gemini" in available_sources:
        primary_model = GEMINI_MODEL
        primary_provider = "gemini"
    elif "openai" in available_sources:
        primary_model = OPENAI_MODEL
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
