"""
Market Trends Visual - API Router

Thin routing layer that:
- Defines API endpoints
- Validates input via Pydantic schemas
- Delegates business logic to service layer
- Formats responses

Follows FastAPI best practices with clear separation from business logic.

FIX (2026-12-11, auth-rv-2): a failure answered 500, or ended a stream with an
{"error": ...} event, carrying the exception's text (the AI provider's or SDK's message),
which the frontend shows. It is logged with its traceback, and the client gets a fixed text.

FIX (2026-12-15): the four analysis routes ask the model three times a request (four with a
chart, once for a chart alone) and had no limit. A run of the three agents counts against the
signed-in user's AI pipeline budget, a chart alone against the AI call budget
(core/rate_limit.py): 429 with Retry-After when it is spent. The texts of a request, which
are written into the prompts, have a length bound (schemas.py), and a chart is at most
core.uploads.MAX_IMAGE_BYTES: an upload of any size was read into memory and sent on.
"""

import json

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse

from core.deps import get_current_user, get_user_and_release_connection
from core.logging import get_logger
from core.rate_limit import charge_ai_call, charge_ai_pipeline
from core.uploads import read_image_upload, takes_an_image
from models.user import User
from services.ai_generator import AI_UNAVAILABLE, no_ai_answer

from .schemas import (
    LABEL_MAX_LENGTH,
    NAME_MAX_LENGTH,
    MarketDataInput,
    TrendHealthResponse,
    VisualTrendAnalysisResponse,
)
from .service import market_trends_analyzer

logger = get_logger(__name__)

router = APIRouter(prefix="/trends-visual", tags=["Market Trends Visual"])

# What the client is told when an analysis fails; the exception goes to the log.
ANALYSIS_FAILED = "Failed to analyze market trends."
IMAGE_ANALYSIS_FAILED = "Failed to analyze the chart image."


# =========================================================================
# ENDPOINTS
# =========================================================================


@router.post("/analyze", response_model=VisualTrendAnalysisResponse)
async def analyze_trends(data: MarketDataInput, current_user: User = Depends(get_user_and_release_connection)):
    """
    Analyze market trends for a product (non-streaming).

    Runs all three agents (Observer → Analyst → Forecaster) and returns
    a summary of the analysis.
    """
    # Outside the try: a refused request answers 429, not the 500 of a failed analysis.
    charge_ai_pipeline(current_user.id)
    try:
        market_data = data.to_dict()

        # Collect all messages
        message_count = 0
        async for _msg in market_trends_analyzer.analyze_stream(
            product=data.product, category=data.category, market_data=market_data
        ):
            message_count += 1

        return VisualTrendAnalysisResponse(
            status="success",
            message=f"Analysis complete. {message_count} messages generated.",
            product=data.product,
            category=data.category,
            message_count=message_count,
        )

    except Exception as e:
        logger.exception("Trend analysis failed")
        if no_ai_answer(e):
            raise HTTPException(status_code=503, detail=AI_UNAVAILABLE) from None
        raise HTTPException(status_code=500, detail=ANALYSIS_FAILED) from e


@router.post("/analyze/stream")
async def analyze_trends_stream(data: MarketDataInput, current_user: User = Depends(get_user_and_release_connection)):
    """
    Analyze market trends with streaming response.

    Returns Server-Sent Events (SSE) with real-time analysis updates
    from each agent as they process.

    Event format:
    ```
    data: {"agent": "observer", "thought_type": "observation", "content": "...", "is_final": false}
    ```
    """
    charge_ai_pipeline(current_user.id)
    market_data = data.to_dict()

    async def generate():
        try:
            async for msg in market_trends_analyzer.analyze_stream(
                product=data.product, category=data.category, market_data=market_data
            ):
                yield f"data: {json.dumps(msg.to_dict())}\n\n"

            yield f"data: {json.dumps({'done': True})}\n\n"

        except Exception:
            logger.exception("Streaming analysis failed")
            yield f"data: {json.dumps({'error': ANALYSIS_FAILED})}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        },
    )


@router.post("/analyze/with-image")
@takes_an_image
async def analyze_trends_with_image(
    product: str = Form(..., max_length=NAME_MAX_LENGTH, description="Product name"),
    category: str = Form(..., max_length=NAME_MAX_LENGTH, description="Product category"),
    sentiment_score: float = Form(0.0),
    sentiment_trend: str = Form("stable", max_length=LABEL_MAX_LENGTH),
    volume_24h: int = Form(0),
    volume_trend: str = Form("stable", max_length=LABEL_MAX_LENGTH),
    price_change_7d: float = Form(0.0),
    price_change_30d: float = Form(0.0),
    social_mentions: int = Form(0),
    social_trend: str = Form("stable", max_length=LABEL_MAX_LENGTH),
    competitor_activity: str = Form("normal", max_length=LABEL_MAX_LENGTH),
    market_position: str = Form("mid", max_length=LABEL_MAX_LENGTH),
    seasonality: str = Form("normal", max_length=LABEL_MAX_LENGTH),
    image: UploadFile = File(..., description="Chart/graph image for visual analysis"),
    current_user: User = Depends(get_user_and_release_connection),
):
    """
    Analyze market trends including visual chart analysis.

    Accepts an image file (chart/graph) for multimodal analysis.
    The Observer agent will analyze the chart patterns in addition
    to the numerical market data. A chart that cannot be read is
    reported in the stream, which goes on with the numbers alone.

    Returns streaming SSE response.
    """
    # 400 when the file is not an image of a type we take, or is too large.
    image_bytes, image_type = await read_image_upload(image)

    charge_ai_pipeline(current_user.id)

    market_data = {
        "sentiment_score": sentiment_score,
        "sentiment_trend": sentiment_trend,
        "volume_24h": volume_24h,
        "volume_trend": volume_trend,
        "price_change_7d": price_change_7d,
        "price_change_30d": price_change_30d,
        "social_mentions": social_mentions,
        "social_trend": social_trend,
        "competitor_activity": competitor_activity,
        "market_position": market_position,
        "seasonality": seasonality,
    }

    async def generate():
        try:
            async for msg in market_trends_analyzer.analyze_stream(
                product=product,
                category=category,
                market_data=market_data,
                image_bytes=image_bytes,
                image_type=image_type,
            ):
                yield f"data: {json.dumps(msg.to_dict())}\n\n"

            yield f"data: {json.dumps({'done': True})}\n\n"

        except Exception:
            logger.exception("Image analysis failed")
            yield f"data: {json.dumps({'error': ANALYSIS_FAILED})}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/analyze/image-only")
@takes_an_image
async def analyze_image_only(
    product: str = Form(..., max_length=NAME_MAX_LENGTH),
    category: str = Form(..., max_length=NAME_MAX_LENGTH),
    image: UploadFile = File(...),
    current_user: User = Depends(get_user_and_release_connection),
):
    """
    Analyze just a chart image without additional market data.

    Useful for quick visual pattern recognition on uploaded charts.
    Returns the visual analysis as plain text; 503 when no model answers, 500 when the chart
    cannot be read.
    """
    # 400 when the file is not an image of a type we take, or is too large.
    image_bytes, image_type = await read_image_upload(image)

    # One model call, not a run of the three agents.
    charge_ai_call(current_user.id)

    try:
        analysis = await market_trends_analyzer.analyze_image(
            image_bytes=image_bytes, image_type=image_type, product=product, category=category
        )

        return {"status": "success", "product": product, "category": category, "analysis": analysis}

    except Exception as e:
        logger.exception("Image-only analysis failed")
        if no_ai_answer(e):
            raise HTTPException(status_code=503, detail=AI_UNAVAILABLE) from None
        raise HTTPException(status_code=500, detail=IMAGE_ANALYSIS_FAILED) from e


@router.get("/health", response_model=TrendHealthResponse)
async def trends_visual_health():
    """
    Health check for trends visual analyzer.

    Returns service status, model info, and available agents.
    """
    return TrendHealthResponse(
        status="healthy",
        service="market-trends-visual",
        model=market_trends_analyzer.model,
        agents=["observer", "analyst", "forecaster"],
    )


@router.get("/agents")
async def list_agents(current_user: User = Depends(get_current_user)):
    """
    List available analysis agents and their roles.
    """
    return {
        "agents": [
            {
                "name": "observer",
                "role": "Scans market data and visual charts for patterns",
                "outputs": ["patterns", "signals", "anomalies"],
            },
            {
                "name": "analyst",
                "role": "Interprets correlations, drivers, and risks",
                "outputs": ["trend_strength", "risks", "opportunities"],
            },
            {
                "name": "forecaster",
                "role": "Predicts trends and recommends pricing actions",
                "outputs": ["direction", "recommendation", "timing"],
            },
        ],
        "flow": "observer → analyst → forecaster",
        "supports_multimodal": True,
    }
