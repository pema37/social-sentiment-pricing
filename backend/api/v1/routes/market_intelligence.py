"""
Market Intelligence API Routes

Multi-agent market position analysis powered by You.com (search) + Gemini (synthesis).
Wired into the (dashboard)/analytics/market/ page — JWT auth required to prevent
unauthenticated callers from draining the paid You.com API quota.

Endpoints:
- POST /api/v1/market-intelligence/analyze - Streaming multi-agent analysis via SSE (auth required)
- GET  /api/v1/market-intelligence/analyze - Same as POST, query-param variant (auth required)
- GET  /api/v1/market-intelligence/health  - Health check (public)

FIX (2026-12-15): signing in was the only bound. Every request runs two or three paid
You.com searches (retried up to three times each) and two Gemini calls, and nothing counted
the requests: both analyze routes now count against the signed-in user's AI pipeline budget
(core/rate_limit.py), 429 with Retry-After when it is spent. `features`, which is written
into the prompts, takes at most FEATURES_MAX items of FEATURE_MAX_LENGTH characters. A
failure ended the stream with the exception's text (You.com's or Gemini's message): it is
logged, and the client gets a fixed text.

FIX (2026-12-21, BUG-607): the health check called the service ready without Gemini, on the
strength of a made-up price the pipeline no longer gives, and the 503 without the search key
named the setting to the merchant.

FIX (2026-12-23, BUG-653): both analyze routes take the currency of the price (`currency`, a
three-letter code, USD when it is left out). The dashboard's form offered one and nothing sent it.
"""

import json
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StringConstraints

from core.config import settings
from core.deps import get_user_and_release_connection
from core.logging import get_logger
from core.rate_limit import charge_ai_pipeline
from models.user import User
from services.ai_answer import MAX_PRICE, MIN_PRICE
from services.market_intelligence import (
    IntelligenceRequest,
    MarketIntelligencePipeline,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/market-intelligence", tags=["Market Intelligence"])

# The product's features go into the Analyst's and the Strategist's prompts.
FEATURES_MAX = 20
FEATURE_MAX_LENGTH = 200

# A currency goes into the prompts too: three capital letters, whichever they are.
CURRENCY_PATTERN = r"^[A-Z]{3}$"
CURRENCY_DESCRIPTION = "ISO 4217 code of your price and of the recommendation"

# What the client is told when an analysis fails; the exception goes to the log.
ANALYSIS_FAILED = "Market analysis failed."
# The 503 when web search is not configured; the health check says that this is why.
NOT_AVAILABLE = "Market Intelligence is not available right now."


# =============================================================================
# SCHEMAS
# =============================================================================


class IntelligenceQueryRequest(BaseModel):
    """Request body for market intelligence analysis."""

    product_name: str = Field(..., min_length=1, max_length=200, description="Product name to analyze")
    current_price: float | None = Field(
        default=None, ge=MIN_PRICE, le=MAX_PRICE, allow_inf_nan=False, description="Your current price"
    )
    brand: str | None = Field(default=None, max_length=100, description="Brand name")
    category: str | None = Field(default=None, max_length=100, description="Product category")
    features: list[Annotated[str, StringConstraints(max_length=FEATURE_MAX_LENGTH)]] | None = Field(
        default=None, max_length=FEATURES_MAX, description="List of product features"
    )
    currency: str = Field(default="USD", pattern=CURRENCY_PATTERN, description=CURRENCY_DESCRIPTION)


class IntelligenceHealthResponse(BaseModel):
    """Health check response."""

    status: str
    youcom_configured: bool
    gemini_configured: bool
    demo_ready: bool
    message: str


# =============================================================================
# HELPER
# =============================================================================


def _web_search_is_configured() -> bool:
    """Whether there is a You.com key. One of blanks is none: the client strips it, and the analysis fails."""
    return bool((getattr(settings, "YOUCOM_API_KEY", None) or "").strip())


async def generate_sse_stream(request: IntelligenceRequest):
    """Generate Server-Sent Events from the multi-agent pipeline."""
    pipeline: MarketIntelligencePipeline | None = None
    try:
        pipeline = MarketIntelligencePipeline()

        async for event in pipeline.run(request):
            data = json.dumps(event.to_dict())
            yield f"data: {data}\n\n"

        # Done signal
        yield f"data: {json.dumps({'done': True})}\n\n"

    except Exception as exc:
        # The type only: the text of an exception is not for the log either.
        logger.error("Market intelligence analysis failed", error_type=type(exc).__name__)
        yield f"data: {json.dumps({'error': ANALYSIS_FAILED})}\n\n"

    finally:
        if pipeline:
            await pipeline.close()


# =============================================================================
# ENDPOINTS
# =============================================================================


@router.get("/health", response_model=IntelligenceHealthResponse)
async def intelligence_health_check():
    """
    Health check for the Market Intelligence service.

    Verifies that You.com and Gemini APIs are configured. Public — no auth.
    """
    youcom_ok = _web_search_is_configured()
    gemini_ok = bool(settings.GEMINI_API_KEY)
    demo_ready = youcom_ok and gemini_ok

    if demo_ready:
        msg = "Market Intelligence is ready."
    elif youcom_ok:
        msg = "Gemini not configured: the web search runs, but there is no analysis and no recommendation."
    else:
        msg = "Web search is not configured: Market Intelligence cannot run."

    return IntelligenceHealthResponse(
        status="healthy" if demo_ready else "degraded",
        youcom_configured=youcom_ok,
        gemini_configured=gemini_ok,
        demo_ready=demo_ready,
        message=msg,
    )


@router.post("/analyze")
async def analyze_market_streaming(
    body: IntelligenceQueryRequest,
    current_user: User = Depends(get_user_and_release_connection),
):
    """
    Analyze a product's market position with streaming multi-agent response.

    Runs Scout → Analyst → Strategist pipeline:
    1. Scout searches live web via You.com APIs (parallel searches)
    2. Analyst synthesizes market position via Gemini
    3. Strategist recommends optimal price with confidence score

    Returns Server-Sent Events (SSE) stream. Requires authentication.
    """
    if not _web_search_is_configured():
        raise HTTPException(
            status_code=503,
            detail=NOT_AVAILABLE,
        )

    charge_ai_pipeline(current_user.id)

    request = IntelligenceRequest(
        product_name=body.product_name,
        current_price=body.current_price,
        brand=body.brand,
        category=body.category,
        features=body.features,
        currency=body.currency,
    )

    logger.info(
        "Starting market intelligence analysis",
        user_id=str(current_user.id),
        product=body.product_name,
        price=body.current_price,
        currency=body.currency,
        brand=body.brand,
        category=body.category,
    )

    return StreamingResponse(
        generate_sse_stream(request),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disable nginx buffering (Railway)
        },
    )


@router.get("/analyze")
async def analyze_market_streaming_get(
    product_name: str = Query(..., min_length=1, max_length=200, description="Product name"),
    current_price: float | None = Query(
        default=None, ge=MIN_PRICE, le=MAX_PRICE, allow_inf_nan=False, description="Your current price"
    ),
    brand: str | None = Query(default=None, max_length=100, description="Brand name"),
    category: str | None = Query(default=None, max_length=100, description="Product category"),
    currency: str = Query(default="USD", pattern=CURRENCY_PATTERN, description=CURRENCY_DESCRIPTION),
    current_user: User = Depends(get_user_and_release_connection),
):
    """
    GET version of /analyze for easy browser and curl testing. Requires authentication.

    Example:
        curl -N -H "Authorization: Bearer <jwt>" \\
            "http://localhost:8000/api/v1/market-intelligence/analyze?product_name=Nike+Air+Max+90&current_price=130"
    """
    if not _web_search_is_configured():
        raise HTTPException(
            status_code=503,
            detail=NOT_AVAILABLE,
        )

    charge_ai_pipeline(current_user.id)

    request = IntelligenceRequest(
        product_name=product_name,
        current_price=current_price,
        brand=brand,
        category=category,
        currency=currency,
    )

    logger.info(
        "Starting market intelligence analysis (GET)",
        user_id=str(current_user.id),
        product=product_name,
        price=current_price,
        currency=currency,
    )

    return StreamingResponse(
        generate_sse_stream(request),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
