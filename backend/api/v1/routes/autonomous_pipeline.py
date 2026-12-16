"""
Autonomous Pipeline API Routes
VETROX AGENTIC 3.0 - Track 3: The Hand

Endpoints for triggering and observing the autonomous pricing pipeline.
All endpoints require authentication.
"""

import logging
import math

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Path, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, model_validator

from core.deps import get_current_user
from models.user import User
from services.ai_generator import GEMINI_MODEL, ai_generator
from services.ai_trend_analysis.autonomous_orchestrator import (
    PIPELINE_FAILED_MESSAGE,
    AgentResponseError,
    AutonomousOrchestrator,
    AutonomousTrigger,
    PricingDecision,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/autonomous", tags=["Autonomous Pipeline"])

PIPELINE_UNAVAILABLE = "The autonomous pipeline is not available: its AI provider is not configured."

# Singleton orchestrator and trigger, built by the first request that needs them.
# Building either one raises GeminiUnavailableError when services/ai_generator.py has no
# Gemini client (no GEMINI_API_KEY); the orchestrator sends every model call through it.
# (It used to build its own Gemini client, and at import time a missing key took the whole
# application down: main.py only tolerates ImportError around the import of this module.)
_orchestrator: AutonomousOrchestrator | None = None
_trigger: AutonomousTrigger | None = None


def _build(component: type):
    """Build the orchestrator or the trigger; 503 with a fixed message when Gemini is not configured."""
    try:
        return component()
    except Exception as exc:
        # Only the type of the error is logged, and the response text is fixed: nothing
        # an error says about credentials reaches the log or the caller.
        logger.warning(
            "Autonomous pipeline unavailable: %s could not be built (%s). Is GEMINI_API_KEY set?",
            component.__name__,
            type(exc).__name__,
        )
        raise HTTPException(status_code=503, detail=PIPELINE_UNAVAILABLE) from exc


def _get_orchestrator() -> AutonomousOrchestrator:
    global _orchestrator
    if _orchestrator is None:
        _orchestrator = _build(AutonomousOrchestrator)
    return _orchestrator


def _get_trigger() -> AutonomousTrigger:
    global _trigger
    if _trigger is None:
        _trigger = _build(AutonomousTrigger)
    return _trigger


# ---------------------------------------------------------------------------
# Request/Response Schemas
# ---------------------------------------------------------------------------


# What the pipeline can price with, on every endpoint: a product id of 1 to 255 characters, a
# finite price above 0 and a finite cost of 0 or more, each at most a billion, and a margin floor
# from 0 to 1000 percent. allow_inf_nan=False: request bodies are parsed by Python's json module,
# which reads NaN, Infinity and 1e400 (infinite), and ge=0 alone lets infinity through. The upper
# bound keeps every price the pipeline works out roundable to the cent: from a cost of about 1e26
# the minimum price could not be, and the Strategist was told "Minimum price: $nan".
PRODUCT_ID_MAX_LENGTH = 255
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
    product_category: str = Field(default="electronics", description="Product category")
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


class MonitoringStartRequest(_PipelineRequestBody):
    """Request to start autonomous monitoring."""

    product_id: str = Field(default="demo-product-001", min_length=1, max_length=PRODUCT_ID_MAX_LENGTH)
    current_price: float = Field(default=99.99, gt=0, le=PRICE_MAX, allow_inf_nan=False)
    # Whole seconds, from a minute to an hour: the loop waits this long after each run.
    check_interval_seconds: int = Field(default=300, ge=60, le=3600)
    # The product's own: the minimum price of every run is cost_basis * (1 + margin_floor_pct / 100).
    cost_basis: float = Field(
        default=45.00, ge=0, le=PRICE_MAX, allow_inf_nan=False, description="Cost to produce/source"
    )
    margin_floor_pct: float = Field(
        default=20.0, ge=0, le=MARGIN_FLOOR_PCT_MAX, allow_inf_nan=False, description="Minimum margin percentage"
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/trigger", response_model=PipelineResponse)
async def trigger_pipeline(request: PipelineTriggerRequest, current_user: User = Depends(get_current_user)):
    """
    🚀 Trigger the full autonomous pricing pipeline.

    Executes: Scout → Analyst → Strategist → simulated on-chain write
    No human intervention required. A demo: the agents' functions answer with simulated data
    (the decision says so in simulated_inputs and in its reasoning), and a price change is a
    simulated on-chain write: nothing is sent to a chain, and no store price is changed.

    This is the core demonstration for VETROX AGENTIC 3.0 Track 3 "The Hand."
    """
    import time

    orchestrator = _get_orchestrator()  # before the try: its 503 must not become the 500 below
    start = time.monotonic()

    try:
        decision = await orchestrator.run_pipeline(
            product_id=request.product_id,
            current_price=request.current_price,
            product_category=request.product_category,
            cost_basis=request.cost_basis,
            margin_floor_pct=request.margin_floor_pct,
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
        logger.warning("Pipeline trigger stopped: the %s agent's answer could not be used", e.agent)
        raise HTTPException(status_code=502, detail=e.public_message) from e
    except Exception as e:
        logger.exception("Pipeline trigger failed")
        raise HTTPException(status_code=500, detail=PIPELINE_FAILED_MESSAGE) from e


@router.get("/stream/{product_id}")
async def stream_pipeline(
    product_id: str = Path(min_length=1, max_length=PRODUCT_ID_MAX_LENGTH),
    current_price: float = Query(default=99.99, gt=0, le=PRICE_MAX, allow_inf_nan=False),
    product_category: str = Query(default="electronics"),
    cost_basis: float = Query(default=45.00, ge=0, le=PRICE_MAX, allow_inf_nan=False),
    margin_floor_pct: float = Query(default=20.0, ge=0, le=MARGIN_FLOOR_PCT_MAX, allow_inf_nan=False),
    current_user: User = Depends(get_current_user),
):
    """
    📡 Stream the autonomous pipeline execution via Server-Sent Events.

    Watch each agent's reasoning in real-time:
    - Scout: Market signal detection
    - Analyst: Sentiment + risk assessment
    - Strategist: Price calculation + simulated on-chain write (no store price is changed)

    Connect with EventSource in the browser or curl -N.
    """
    orchestrator = _get_orchestrator()  # before the response starts, so a 503 is still possible
    return StreamingResponse(
        orchestrator.run_pipeline_streaming(
            product_id=product_id,
            current_price=current_price,
            product_category=product_category,
            cost_basis=cost_basis,
            margin_floor_pct=margin_floor_pct,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disable Nginx buffering
        },
    )


@router.post("/monitor/start")
async def start_monitoring(
    request: MonitoringStartRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
):
    """
    🔄 Start autonomous monitoring loop.

    The system will continuously scan for market changes and
    automatically trigger the pricing pipeline when signals are detected.
    This runs in the background — no human oversight needed. A demo: its runs may rest on
    simulated market data, and its price writes are simulated (no store price is changed).
    """
    background_tasks.add_task(
        _get_trigger().start_monitoring,
        product_id=request.product_id,
        check_interval_seconds=request.check_interval_seconds,
        current_price=request.current_price,
        cost_basis=request.cost_basis,
        margin_floor_pct=request.margin_floor_pct,
    )
    return {
        "status": "monitoring_started",
        "product_id": request.product_id,
        "interval_seconds": request.check_interval_seconds,
        "message": (
            "Autonomous monitoring is now active. This is a demo: its runs may use simulated market data, "
            "and its price writes are simulated on-chain writes that change no store price."
        ),
    }


@router.post("/monitor/stop")
async def stop_monitoring(current_user: User = Depends(get_current_user)):
    """⏹️ Stop the autonomous monitoring loop."""
    _get_trigger().stop_monitoring()
    return {"status": "monitoring_stopped"}


@router.get("/health")
async def autonomous_health(current_user: User = Depends(get_current_user)):
    """
    Health check for the autonomous pipeline.
    Verifies Gemini API connectivity and agent readiness.

    The probe goes through services/ai_generator.py (BUG-185), which falls back to OpenAI when
    Gemini fails. Gemini counts as connected only when Gemini itself answered; "provider" says
    which provider answered the probe (None when none did). The agents are ready only then:
    their requests have no OpenAI fallback. The probe is a plain text request: it shows that
    Gemini answers, not that it accepts the agents' own requests (tools, response schemas,
    thinking levels).
    """
    _get_orchestrator()  # no agent is ready without a client: 503, as on the other endpoints

    provider = None
    try:
        response_text, provider = await ai_generator._generate(
            system_prompt="You are a health check responder.",
            user_message="Return 'OK' if you can read this.",
            max_tokens=10,
        )
        gemini_status = "connected" if provider == "gemini" and response_text else "error"
    except Exception as e:
        # Fixed text, and only the error type in this route's log line: what a provider says can
        # quote keys or prompts. (What services/ai_generator.py logs about the failure is its own.)
        logger.warning("Autonomous health probe failed (%s)", type(e).__name__)
        gemini_status = "error"

    agent_status = "ready" if gemini_status == "connected" else "unavailable"
    return {
        "status": "healthy" if gemini_status == "connected" else "degraded",
        "gemini_api": gemini_status,
        "provider": provider,
        "model": GEMINI_MODEL,
        "agents": {
            "scout": agent_status,
            "analyst": agent_status,
            "strategist": agent_status,
        },
        "pipeline": "autonomous",
        "track": "VETROX AGENTIC 3.0 - The Hand",
    }
