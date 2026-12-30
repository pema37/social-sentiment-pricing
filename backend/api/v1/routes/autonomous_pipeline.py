"""
Autonomous Pipeline API Routes
VETROX AGENTIC 3.0 - Track 3: The Hand

Endpoints for triggering and observing the autonomous pricing pipeline.
All endpoints require authentication.

FIX (2026-12-21): the two monitoring routes, POST /autonomous/monitor/{start,stop}, are gone.
Each start call began a loop that never ended on its own, and every pass of the loop ran the
whole pipeline: 3 to 12 Gemini calls, some with Google Search grounding. The flag that stopped
the loops was one for all users, so one user's stop call stopped everyone's loops. No frontend
calls these routes. POST /trigger and GET /stream/{product_id} now count as one run of the
caller's AI pipeline budget (core.rate_limit.charge_ai_pipeline: 429 when it is spent). A
failed run is logged with the error's type, its status code (services.ai_generator's
error_summary) and the place it was raised at, never its text: a provider's error text can
quote the prompt. For the same reason the 5xx answers are raised `from None`: Sentry captures
a 5xx HTTPException with its chain of causes, their texts included.

FIX (2026-12-23): a run on one of the caller's own products is given the product's name
(_own_product_name). A store sync creates products without a category, which the dashboard page
sends as it is, empty, so nothing told the agents what the product was.
"""

import asyncio
import logging
import math
import time
from datetime import UTC, datetime
from typing import NamedTuple
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from core.deps import get_current_user, get_user_and_release_connection
from core.rate_limit import charge_ai_pipeline
from db.session import get_session
from models.user import User
from services.ai_generator import AI_UNAVAILABLE, GEMINI_MODEL, ai_generator, error_summary, no_ai_answer
from services.ai_trend_analysis.autonomous_orchestrator import (
    PIPELINE_FAILED_MESSAGE,
    AgentResponseError,
    AutonomousOrchestrator,
    PricingDecision,
    error_origin,
)
from services.products.product_service import ProductService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/autonomous", tags=["Autonomous Pipeline"])

PIPELINE_UNAVAILABLE = "The autonomous pipeline is not available: its AI provider is not configured."

# Singleton orchestrator, built by the first request that needs it. Building it raises
# GeminiUnavailableError when services/ai_generator.py has no Gemini client (no
# GEMINI_API_KEY); the orchestrator sends every model call through it.
# (It used to build its own Gemini client, and at import time a missing key took the whole
# application down: main.py only tolerates ImportError around the import of this module.)
_orchestrator: AutonomousOrchestrator | None = None


def _build(component: type):
    """Build the orchestrator (`component`); 503 with a fixed message when Gemini is not configured."""
    try:
        return component()
    except Exception as exc:
        # Only the type of the error is logged, and the response text is fixed: nothing
        # an error says about credentials reaches the log or the caller. `from None`: Sentry
        # captures a 5xx with its chain of causes, texts included.
        logger.warning(
            "Autonomous pipeline unavailable: %s could not be built (%s). Is GEMINI_API_KEY set?",
            component.__name__,
            type(exc).__name__,
        )
        raise HTTPException(status_code=503, detail=PIPELINE_UNAVAILABLE) from None


def _get_orchestrator() -> AutonomousOrchestrator:
    global _orchestrator
    if _orchestrator is None:
        _orchestrator = _build(AutonomousOrchestrator)
    return _orchestrator


async def _own_product_name(product_id: str, user: User, db: AsyncSession) -> str | None:
    """
    The name of `user`'s product `product_id`, for the Scout's prompt. None when the id is not one
    of their products': the pipeline runs on any id, such as the demo page's "demo-product-001",
    and nobody learns the name of another user's product from it.
    """
    try:
        key = UUID(product_id)
    except ValueError:
        return None
    product = await ProductService(db).get_by_id(key, user.id)
    return product.name if product else None


# ---------------------------------------------------------------------------
# Request/Response Schemas
# ---------------------------------------------------------------------------


# What the pipeline can price with, on every endpoint: a product id of 1 to 255 characters, a
# finite price above 0 and a finite cost of 0 or more, each at most a billion, and a margin floor
# from 0 to 1000 percent. allow_inf_nan=False: request bodies are parsed by Python's json module,
# which reads NaN, Infinity and 1e400 (infinite), and ge=0 alone lets infinity through. The upper
# bound keeps every price the pipeline works out roundable to the cent: from a cost of about 1e26
# the minimum price could not be, and the Strategist was told "Minimum price: $nan".
# A product category is at most 100 characters: a product's own category is at most 100
# (models/product.py), and the category goes into the Scout's prompt. An empty one passes, as
# before: a product can have one, and the dashboard page sends the product's category as it is.
PRODUCT_ID_MAX_LENGTH = 255
CATEGORY_MAX_LENGTH = 100
PRICE_MAX = 1_000_000_000.0
MARGIN_FLOOR_PCT_MAX = 1000.0


def _holds_non_finite(value) -> bool:
    """Whether a parsed JSON value is, or holds at any depth, a NaN or an infinite number."""
    pending = [value]
    while pending:  # a loop, not recursion: the depth is the client's to choose
        item = pending.pop()
        if isinstance(item, float) and not math.isfinite(item):
            return True
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return False


class _PipelineRequestBody(BaseModel):
    """
    A request body of the pipeline's endpoints. NaN and infinity in it are rejected with a 422,
    like any value out of range: a validation error lists the input it rejects, and as a float
    that input cannot be written as JSON, so the 422 itself failed (a 500 instead). Before the
    fields are validated, a number field given such a value gets it as text ("nan", "inf"),
    which its own check rejects ("Input should be a finite number"); any other value that is or
    holds one becomes None, which its field rejects (as the model does, for a whole body).
    """

    @model_validator(mode="before")
    @classmethod
    def _non_finite_numbers_as_json_safe_values(cls, data):
        if not isinstance(data, dict):
            return None if _holds_non_finite(data) else data
        numeric = {name for name, field in cls.model_fields.items() if field.annotation in (float, int)}
        return {
            key: (str(value) if key in numeric and isinstance(value, float) else None)
            if _holds_non_finite(value)
            else value
            for key, value in data.items()
        }


class PipelineTriggerRequest(_PipelineRequestBody):
    """Request to trigger the autonomous pipeline."""

    product_id: str = Field(
        default="demo-product-001", min_length=1, max_length=PRODUCT_ID_MAX_LENGTH, description="Product to analyze"
    )
    current_price: float = Field(
        default=99.99, gt=0, le=PRICE_MAX, allow_inf_nan=False, description="Current product price in USD"
    )
    product_category: str = Field(default="electronics", max_length=CATEGORY_MAX_LENGTH, description="Product category")
    cost_basis: float = Field(
        default=45.00, ge=0, le=PRICE_MAX, allow_inf_nan=False, description="Cost to produce/source"
    )
    margin_floor_pct: float = Field(
        default=20.0, ge=0, le=MARGIN_FLOOR_PCT_MAX, allow_inf_nan=False, description="Minimum margin percentage"
    )


class PipelineResponse(BaseModel):
    """Full pipeline execution result."""

    success: bool
    decision: PricingDecision
    pipeline_duration_ms: int
    agents_executed: list[str] = ["Scout", "Analyst", "Strategist"]


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/trigger", response_model=PipelineResponse)
async def trigger_pipeline(
    request: PipelineTriggerRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
):
    """
    🚀 Trigger the full autonomous pricing pipeline.

    Executes: Scout → Analyst → Strategist → simulated on-chain write
    No human intervention required. A demo: the agents' functions answer with simulated data
    (the decision says so in simulated_inputs and in its reasoning), and a price change is a
    simulated on-chain write: nothing is sent to a chain, and no store price is changed.

    This is the core demonstration for VETROX AGENTIC 3.0 Track 3 "The Hand."

    Counts as one run of the caller's AI pipeline budget (core.rate_limit.charge_ai_pipeline):
    429 with Retry-After when it is spent. A request refused before that (422, or 503 when the
    orchestrator cannot be built) costs nothing.
    """
    import time

    orchestrator = _get_orchestrator()  # before the try: its 503 must not become the 500 below
    product_name = await _own_product_name(request.product_id, current_user, db)  # a failed lookup costs nothing
    await db.commit()  # the connection goes back to the pool: a run takes minutes (BUG-722)
    # After the validation and the 503, before any agent runs; before the try too, so the 429
    # is not turned into the 500 below.
    charge_ai_pipeline(current_user.id)
    start = time.monotonic()

    try:
        decision = await orchestrator.run_pipeline(
            product_id=request.product_id,
            current_price=request.current_price,
            product_category=request.product_category,
            cost_basis=request.cost_basis,
            margin_floor_pct=request.margin_floor_pct,
            product_name=product_name,
        )

        duration_ms = int((time.monotonic() - start) * 1000)

        return PipelineResponse(
            success=True,
            decision=decision,
            pipeline_duration_ms=duration_ms,
        )

    except AgentResponseError as e:
        # An agent's answer could not be used (BUG-326): the upstream answer was unusable, so 502,
        # with fixed text. What was wrong with it is logged by the orchestrator, not sent back.
        # `from None`: its causes can quote the answer, and Sentry captures a 5xx with them.
        logger.warning("Pipeline trigger stopped: the %s agent's answer could not be used", e.agent)
        raise HTTPException(status_code=502, detail=e.public_message) from None
    except Exception as e:
        # Type, status code and place only, no traceback, and `from None`: a provider's error text
        # can quote the prompt, and Sentry captures a 5xx with its chain of causes, texts included.
        logger.error("Pipeline trigger failed (%s) at %s", error_summary(e), error_origin(e))
        if no_ai_answer(e):
            raise HTTPException(status_code=503, detail=AI_UNAVAILABLE) from None
        raise HTTPException(status_code=500, detail=PIPELINE_FAILED_MESSAGE) from None


@router.get("/stream/{product_id}")
async def stream_pipeline(
    product_id: str = Path(min_length=1, max_length=PRODUCT_ID_MAX_LENGTH),
    current_price: float = Query(default=99.99, gt=0, le=PRICE_MAX, allow_inf_nan=False),
    product_category: str = Query(default="electronics", max_length=CATEGORY_MAX_LENGTH),
    cost_basis: float = Query(default=45.00, ge=0, le=PRICE_MAX, allow_inf_nan=False),
    margin_floor_pct: float = Query(default=20.0, ge=0, le=MARGIN_FLOOR_PCT_MAX, allow_inf_nan=False),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_session),
):
    """
    📡 Stream the autonomous pipeline execution via Server-Sent Events.

    Watch each agent's reasoning in real-time:
    - Scout: Market signal detection
    - Analyst: Sentiment + risk assessment
    - Strategist: Price calculation + simulated on-chain write (no store price is changed)

    Connect with EventSource in the browser or curl -N.

    Counts as one run of the caller's AI pipeline budget (core.rate_limit.charge_ai_pipeline):
    429 with Retry-After when it is spent. It is counted before the stream starts, so a spent
    budget is a 429 response, not an event inside the stream. A request refused before that
    (422, or 503 when the orchestrator cannot be built) costs nothing.
    """
    orchestrator = _get_orchestrator()  # before the response starts, so a 503 is still possible
    product_name = await _own_product_name(product_id, current_user, db)  # a failed lookup costs nothing
    await db.commit()  # the connection goes back to the pool: a run takes minutes (BUG-722)
    charge_ai_pipeline(current_user.id)  # after the 503, and here: a 429 is still possible
    return StreamingResponse(
        orchestrator.run_pipeline_streaming(
            product_id=product_id,
            current_price=current_price,
            product_category=product_category,
            cost_basis=cost_basis,
            margin_floor_pct=margin_floor_pct,
            product_name=product_name,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disable Nginx buffering
        },
    )


# The health probe is a paid model call, and any signed-in user can ask for it. Its result is
# kept in this process's memory for HEALTH_CACHE_SECONDS, a failure as long as a success, so a
# burst of requests makes one call (decided 2026-12-15). Each worker process keeps its own.
HEALTH_CACHE_SECONDS = 60.0


class _HealthProbe(NamedTuple):
    """What one probe found, and until when it is the answer."""

    gemini_status: str  # "connected" or "error": fixed texts, never what a provider said
    provider: str | None  # the provider that answered the probe; None when none did
    checked_at: str  # when the probe finished: ISO 8601, UTC
    fresh_until: float  # on _now()'s clock


_health_probe: _HealthProbe | None = None
# One probe at a time: a request that arrives while one is out waits for its result.
_health_probe_lock = asyncio.Lock()


def _now() -> float:
    """Seconds on a clock that only moves forward: the age of a result does not follow the wall clock."""
    return time.monotonic()


def _fresh_health_probe() -> _HealthProbe | None:
    """The last probe's result while it is less than HEALTH_CACHE_SECONDS old."""
    probe = _health_probe
    return probe if probe is not None and _now() < probe.fresh_until else None


async def _probe_ai_provider() -> _HealthProbe:
    """
    Whether Gemini answers: the last probe's result while it is fresh, else one model call
    through services/ai_generator.py's public generate_text (Gemini first, then OpenAI; it
    raises ValueError when every provider fails). A failed probe is a result like any other
    and is kept as long; a cancelled one keeps nothing.
    """
    global _health_probe
    cached = _fresh_health_probe()
    if cached is not None:
        return cached
    async with _health_probe_lock:
        cached = _fresh_health_probe()  # the probe this request waited for has just finished
        if cached is not None:
            return cached
        provider = None
        try:
            # 0.7 and 10 tokens: what the probe always asked for (generate_text's defaults are
            # 0.3 and 1024). They apply to the OpenAI fallback; Gemini has generate_text's own limit.
            response_text, provider = await ai_generator.generate_text(
                "You are a health check responder.",
                "Return 'OK' if you can read this.",
                temperature=0.7,
                max_tokens=10,
            )
            gemini_status = "connected" if provider == "gemini" and response_text else "error"
        except Exception as e:
            # Fixed text, and only the error type in this route's log line: what a provider says can
            # quote keys or prompts. (What services/ai_generator.py logs about the failure is its own.)
            logger.warning("Autonomous health probe failed (%s)", type(e).__name__)
            gemini_status = "error"
        _health_probe = _HealthProbe(
            gemini_status=gemini_status,
            provider=provider,
            checked_at=datetime.now(UTC).isoformat(),
            fresh_until=_now() + HEALTH_CACHE_SECONDS,
        )
        return _health_probe


@router.get("/health")
async def autonomous_health(current_user: User = Depends(get_user_and_release_connection)):
    """
    Health check for the autonomous pipeline.
    Verifies Gemini API connectivity and agent readiness.

    The probe goes through services/ai_generator.py (BUG-185), which falls back to OpenAI when
    Gemini fails. Gemini counts as connected only when Gemini itself answered; "provider" says
    which provider answered the probe (None when none did). The agents are ready only then:
    their requests have no OpenAI fallback. The probe is a plain text request: it shows that
    Gemini answers, not that it accepts the agents' own requests (tools, response schemas,
    thinking levels).

    The probe is a paid model call, so its result is reused for 60 seconds (HEALTH_CACHE_SECONDS),
    a failure included: the answer can be up to a minute old, and "checked_at" says when its
    probe finished.
    """
    _get_orchestrator()  # no agent is ready without a client: 503, as on the other endpoints

    probe = await _probe_ai_provider()
    gemini_status = probe.gemini_status
    agent_status = "ready" if gemini_status == "connected" else "unavailable"
    return {
        "status": "healthy" if gemini_status == "connected" else "degraded",
        "gemini_api": gemini_status,
        "provider": probe.provider,
        "model": GEMINI_MODEL,
        "checked_at": probe.checked_at,
        "agents": {
            "scout": agent_status,
            "analyst": agent_status,
            "strategist": agent_status,
        },
        "pipeline": "autonomous",
        "track": "VETROX AGENTIC 3.0 - The Hand",
    }
