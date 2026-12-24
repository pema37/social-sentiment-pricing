"""Crisis Detection API - SSE streaming endpoint.

FIX (2026-12-15): GET /crisis/analyze/stream needed no sign-in and nothing counted its
requests: anyone who knew the URL could run one to three Gemini streams per request on text of
their own, on the API key the production sentiment scoring uses. It now needs a signed-in user
and counts against that user's AI pipeline budget (core/rate_limit.py). `product` is at most
PRODUCT_MAX_LENGTH characters, `baseline` is a sentiment score, and a failure ends the stream
with a fixed text: the exception's text went to the client inside a hand-built JSON string,
which a quote in it broke.

FIX (2026-12-21, BUG-544): whatever the product, the stream analysed 24 hourly points made up by
generate_mock_data, and the dashboard's crisis page showed that analysis as the merchant's
product sentiment. A request now names one of two inputs:
  - product_id, one of the caller's products (the dashboard): the detector analyses that
    product's stored sentiment (services/ai_trend_analysis/crisis_data.py). Another user's
    product answers 404, like one that does not exist. When the product has no mention in the
    window, the stream says so in a notice and asks no model, at no cost to the AI budget.
  - product, a name (the demo page): made-up data, as before, with simulate_crisis and baseline.
"""

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from core.deps import get_current_user
from core.logging import get_logger
from core.rate_limit import charge_ai_pipeline
from db.session import get_session
from models.user import User
from services.ai_trend_analysis.crisis_data import WINDOW_HOURS, CrisisDataService
from services.ai_trend_analysis.crisis_detector import SentimentDataPoint, crisis_detector

logger = get_logger(__name__)
router = APIRouter(prefix="/crisis", tags=["Crisis Detection"])

# `product` goes into the prompts of all three agents. The page sends a product's name, which
# is at most 255 characters (models/product.py).
PRODUCT_MAX_LENGTH = 255

# What the client is told when an analysis fails; the exception goes to the log.
ANALYSIS_FAILED = "Crisis analysis failed."

# The answers to a request that names no input, or both, or a product that is not the caller's.
ONE_INPUT = "Send either product_id (one of your products) or product (demo data)."
SIMULATION_IS_DEMO_ONLY = "simulate_crisis applies to the demo data only."
PRODUCT_NOT_FOUND = "Product not found"

# The stream's only event before "done" when the product has nothing, or too little, to analyse.
# The detector needs points in crisis_detector.minimum_mentions hours (10): with fewer it answers
# "Insufficient data" without asking a model, so the route says why and charges nothing.
NO_MENTIONS = (
    f"No mentions of this product were analysed in the last {WINDOW_HOURS} hours, so there is nothing to assess yet."
)


def too_few_hours(hours: int, needed: int) -> str:
    return (
        f"Mentions of this product were analysed in {hours} of the last {WINDOW_HOURS} hours; "
        f"the analysis needs mentions in at least {needed} of them."
    )


STREAM_HEADERS = {"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"}


def generate_mock_data(product: str, crisis: bool = False) -> list[SentimentDataPoint]:
    """Made-up sentiment data for the demo page (never for a merchant's product: BUG-544)."""
    import random

    now = datetime.now(UTC)
    data = []

    for i in range(24):  # 24 hours of data
        hours_ago = 24 - i
        base_score = 0.3 if not crisis else (0.3 if i < 12 else -0.4)

        data.append(
            SentimentDataPoint(
                timestamp=now - timedelta(hours=hours_ago),
                score=base_score + random.uniform(-0.2, 0.2),
                volume=random.randint(10, 50) if not crisis else random.randint(10, 150),
                source=random.choice(["twitter", "reddit", "news"]),
                sample_text=f"Sample mention about {product}" if random.random() > 0.5 else None,
            )
        )

    return data


def _notice_stream(text: str):
    async def events():
        yield f"data: {json.dumps({'notice': text})}\n\n"
        yield 'data: {"done": true}\n\n'

    return StreamingResponse(events(), media_type="text/event-stream", headers=STREAM_HEADERS)


@router.get("/analyze/stream")
async def stream_crisis_analysis(
    product_id: UUID | None = Query(None, description="One of your products: its stored sentiment is analysed"),
    product: str | None = Query(
        None, min_length=1, max_length=PRODUCT_MAX_LENGTH, description="Demo: the product name of made-up data"
    ),
    simulate_crisis: bool = Query(False, description="Demo: put a crisis into the made-up data"),
    baseline: float = Query(
        0.3, ge=-1.0, le=1.0, allow_inf_nan=False, description="Demo: the normal sentiment of the made-up data"
    ),
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Stream crisis detection analysis via SSE.

    Returns Server-Sent Events with agent thinking in real-time. Requires authentication, and
    counts as one multi-agent run of the caller's AI pipeline budget (429 when it is spent).
    With product_id, the baseline is the product's own (the `baseline` parameter is for the demo).
    """
    if (product_id is None) == (product is None):
        raise HTTPException(status_code=422, detail=ONE_INPUT)

    if product_id is not None:
        if simulate_crisis:
            raise HTTPException(status_code=422, detail=SIMULATION_IS_DEMO_ONLY)
        service = CrisisDataService(session)
        own = await service.product_of(current_user.id, product_id)
        if own is None:
            raise HTTPException(status_code=404, detail=PRODUCT_NOT_FOUND)
        found = await service.crisis_data(own.id)
        if not found.points:
            return _notice_stream(NO_MENTIONS)
        if len(found.points) < crisis_detector.minimum_mentions:
            return _notice_stream(too_few_hours(len(found.points), crisis_detector.minimum_mentions))
        data, name, normal = found.points, own.name, found.baseline
    else:
        data, name, normal = generate_mock_data(product, crisis=simulate_crisis), product, baseline

    await session.commit()  # the connection goes back to the pool: the analysis takes minutes (BUG-722)
    charge_ai_pipeline(current_user.id)

    async def event_generator():
        try:
            async for msg in crisis_detector.analyze(data, name, normal):
                event = {
                    "agent": msg.agent.value,
                    "thought_type": msg.thought_type.value if msg.thought_type else None,
                    "content": msg.content,
                    "is_final": msg.is_final,
                    "metadata": msg.metadata,
                }
                yield f"data: {json.dumps(event)}\n\n"

            yield 'data: {"done": true}\n\n'

        except Exception as exc:
            # The type only: a provider's error text can quote the request or a key.
            logger.error("Crisis analysis failed", error_type=type(exc).__name__)
            yield f"data: {json.dumps({'error': ANALYSIS_FAILED})}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream", headers=STREAM_HEADERS)


@router.get("/health")
async def health():
    """Health check for crisis detection service."""
    return {"status": "ok", "service": "crisis-detector"}
