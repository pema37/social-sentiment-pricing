"""
Visual Pricing Intelligence API Routes

Endpoints:
- POST /api/v1/visual-pricing/analyze       - Upload screenshot + streaming analysis (auth)
- POST /api/v1/visual-pricing/analyze-sync  - Non-streaming version (auth)
- WS   /api/v1/visual-pricing/ws/analyze    - WebSocket variant (auth via ?token= or cookie)
- GET  /api/v1/visual-pricing/health        - Health check (public)

FIX (2026-12-15): an analysis is four Gemini calls, two of them with the screenshot, and
nothing counted them. Each analysis, over HTTP or the WebSocket, now counts against the
signed-in user's AI pipeline budget (core/rate_limit.py): 429 with Retry-After over HTTP, an
{"error": ...} message on the socket. The texts of a request, which are written into the
prompts, have a length bound. The screenshot is read with core.uploads.read_image_upload,
which reads no more than the size bound into memory; the WebSocket's had no size check.

FIX (2026-12-16, BUG-499): an analysis that failed ended the SSE stream with
{"error": str(e)}, answered AnalyzeResponse(error=str(e)) and sent {"error": str(e)} on the
socket, and each logged the exception's text: an SDK's or a library's message can quote
addresses, keys or the prompt. The caller now gets ANALYSIS_FAILED, and the log the
exception's type.

FIX (2026-12-21, BUG-623): /analyze-sync answered success=True when there was no recommendation.
Now it answers success=False with the reason the stream gives, and what the agents did find.
A product's price must be a finite number: "inf" and "nan" were four paid requests about nothing.
Since 2026-12-23 it must also be one a product can have (MIN_PRICE to MAX_PRICE): against a price
far below a cent, the change in percent overflowed to one the browser cannot read.
"""

import contextlib
import json

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Query,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from api.v1.routes.websockets import authenticate_websocket
from core.deps import get_user_and_release_connection
from core.logging import get_logger
from core.rate_limit import RATE_LIMITED_MESSAGE, ai_pipeline_allowed, charge_ai_pipeline
from core.uploads import (
    IMAGE_TOO_LARGE,
    MAX_IMAGE_BYTES,
    NOT_AN_IMAGE,
    image_type_of,
    read_image_upload,
    takes_an_image,
)
from models.user import User
from services.ai_answer import MAX_PRICE, MIN_PRICE
from services.ai_trend_analysis import (
    AgentMessage,
    AgentRole,
    visual_analyzer,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/visual-pricing", tags=["Visual Pricing Demo"])

# The texts of a request go into the agents' prompts. A product's name is at most 255
# characters (models/product.py).
NAME_MAX_LENGTH = 255
CURRENCY_MAX_LENGTH = 10
# All of a product's features together: as one comma-separated text over HTTP, as a list on
# the WebSocket.
FEATURES_MAX_LENGTH = 2000

# What a WebSocket request is told when one of its texts is not a text, or is over its bound.
TEXTS_NOT_VALID = (
    "product_name and product_currency must be texts and product_features a list of texts, within the length limits"
)

# What a WebSocket request is told when its price is not a number within the bounds.
PRICE_NOT_VALID = f"product_price must be a number from {MIN_PRICE} to {MAX_PRICE:,.2f}"

# What a caller is told when an analysis fails, on each of the three routes (BUG-499): never
# the exception's text.
ANALYSIS_FAILED = "Analysis failed. Please try again."


# =============================================================================
# SCHEMAS
# =============================================================================


class AgentMessageResponse(BaseModel):
    """Single agent message in the response stream."""

    agent: str
    thought_type: str | None
    content: str
    is_final: bool
    metadata: dict | None = None


class AnalyzeResponse(BaseModel):
    """Final response from analysis."""

    success: bool
    competitor_data: dict | None = None
    analysis: dict | None = None
    recommendation: dict | None = None
    error: str | None = None


class DemoHealthResponse(BaseModel):
    """Health check response for demo."""

    status: str
    gemini_available: bool
    demo_ready: bool
    message: str


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


def _texts_fit(product_name: object, product_currency: object, product_features: object) -> bool:
    """Whether a WebSocket request's texts are texts within the bounds of the HTTP form's."""
    if not isinstance(product_name, str) or len(product_name) > NAME_MAX_LENGTH:
        return False
    if not isinstance(product_currency, str) or len(product_currency) > CURRENCY_MAX_LENGTH:
        return False
    if not isinstance(product_features, list) or not all(isinstance(feature, str) for feature in product_features):
        return False
    return sum(len(feature) for feature in product_features) <= FEATURES_MAX_LENGTH


def agent_message_to_dict(msg: AgentMessage) -> dict:
    """Convert AgentMessage to JSON-serializable dict."""
    return {
        "agent": msg.agent.value,
        "thought_type": msg.thought_type.value if msg.thought_type else None,
        "content": msg.content,
        "is_final": msg.is_final,
        "metadata": msg.metadata if msg.metadata else None,
    }


async def generate_sse_stream(
    image_data: bytes,
    image_type: str,
    product_name: str,
    product_price: float,
    product_currency: str,
    product_features: list[str],
):
    """Generate Server-Sent Events stream from agent analysis."""
    try:
        async for msg in visual_analyzer.analyze(
            image_data=image_data,
            image_type=image_type,
            your_product_name=product_name,
            your_product_price=product_price,
            your_product_currency=product_currency,
            your_product_features=product_features,
        ):
            data = json.dumps(agent_message_to_dict(msg))
            yield f"data: {data}\n\n"

        # Send done signal
        yield f"data: {json.dumps({'done': True})}\n\n"

    except Exception as e:
        logger.error(f"SSE stream error: {type(e).__name__}")
        yield f"data: {json.dumps({'error': ANALYSIS_FAILED})}\n\n"


# =============================================================================
# WS AUTH
# =============================================================================
# The handshake is api/v1/routes/websockets.py's authenticate_websocket(): the token from
# ?token= or the session cookie, and with the cookie only from a frontend origin. This
# module had its own copy, which accepted the cookie from any site's page (2026-12-01).


# =============================================================================
# ENDPOINTS
# =============================================================================


@router.get("/health", response_model=DemoHealthResponse)
async def demo_health_check():
    """
    Health check for the Visual Pricing demo.

    Verifies that Gemini 3 is available and the demo is ready. Public — no auth.
    """
    from services.ai_generator import ai_generator

    # The demo's analyses need Gemini on the google-genai SDK (thinking levels, image input).
    gemini_available = ai_generator.supports_gemini_config()

    return DemoHealthResponse(
        status="healthy" if gemini_available else "degraded",
        gemini_available=gemini_available,
        demo_ready=gemini_available,
        message="Visual Pricing Intelligence demo is ready!"
        if gemini_available
        else "Gemini 3 client not configured. Check GEMINI_API_KEY.",
    )


@router.post("/analyze")
@takes_an_image
async def analyze_competitor_streaming(
    screenshot: UploadFile = File(..., description="Competitor product screenshot"),
    product_name: str = Form(..., max_length=NAME_MAX_LENGTH, description="Your product name"),
    product_price: float = Form(..., ge=MIN_PRICE, le=MAX_PRICE, allow_inf_nan=False, description="Your current price"),
    product_currency: str = Form(default="USD", max_length=CURRENCY_MAX_LENGTH, description="Currency code"),
    product_features: str = Form(
        default="", max_length=FEATURES_MAX_LENGTH, description="Comma-separated list of features"
    ),
    current_user: User = Depends(get_user_and_release_connection),
):
    """
    Analyze competitor screenshot with streaming multi-agent response.

    This is the main demo endpoint. It:
    1. Accepts a competitor product screenshot
    2. Runs Scout → Analyst → Strategist agents
    3. Streams their "thinking" in real-time via SSE

    Returns Server-Sent Events (SSE) stream.
    """
    # 400 when the file is not an image or is too large.
    image_data, image_type = await read_image_upload(screenshot)

    # Parse features
    features = [f.strip() for f in product_features.split(",") if f.strip()] if product_features else []

    # One analysis of the caller's AI pipeline budget: 429 when it is spent.
    charge_ai_pipeline(current_user.id)

    logger.info(f"Starting visual analysis for product: {product_name} at {product_price} {product_currency}")

    return StreamingResponse(
        generate_sse_stream(
            image_data=image_data,
            image_type=image_type,
            product_name=product_name,
            product_price=product_price,
            product_currency=product_currency,
            product_features=features,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        },
    )


@router.post("/analyze-sync", response_model=AnalyzeResponse)
@takes_an_image
async def analyze_competitor_sync(
    screenshot: UploadFile = File(..., description="Competitor product screenshot"),
    product_name: str = Form(..., max_length=NAME_MAX_LENGTH, description="Your product name"),
    product_price: float = Form(..., ge=MIN_PRICE, le=MAX_PRICE, allow_inf_nan=False, description="Your current price"),
    product_currency: str = Form(default="USD", max_length=CURRENCY_MAX_LENGTH, description="Currency code"),
    product_features: str = Form(
        default="", max_length=FEATURES_MAX_LENGTH, description="Comma-separated list of features"
    ),
    current_user: User = Depends(get_user_and_release_connection),
):
    """
    Analyze competitor screenshot (non-streaming version).

    Same as /analyze but waits for complete response.
    Useful for integrations that don't support SSE.
    """
    # 400 when the file is not an image or is too large.
    image_data, image_type = await read_image_upload(screenshot)

    features = [f.strip() for f in product_features.split(",") if f.strip()] if product_features else []

    # One analysis of the caller's AI pipeline budget: 429 when it is spent.
    charge_ai_pipeline(current_user.id)

    try:
        competitor_data = None
        analysis_data = None
        recommendation_data = None
        failure = None

        async for msg in visual_analyzer.analyze(
            image_data=image_data,
            image_type=image_type,
            your_product_name=product_name,
            your_product_price=product_price,
            your_product_currency=product_currency,
            your_product_features=features,
        ):
            # Capture final messages from each agent
            if msg.is_final:
                if msg.agent == AgentRole.SCOUT and msg.metadata:
                    competitor_data = msg.metadata.get("extracted_data")
                elif msg.agent == AgentRole.ANALYST and msg.metadata:
                    analysis_data = msg.metadata.get("analysis")
                elif msg.agent == AgentRole.STRATEGIST and msg.metadata:
                    recommendation_data = msg.metadata.get("recommendation")
                failure = msg.metadata.get("failure") or failure

        return AnalyzeResponse(
            success=recommendation_data is not None,
            competitor_data=competitor_data,
            analysis=analysis_data,
            recommendation=recommendation_data,
            error=None if recommendation_data else failure or ANALYSIS_FAILED,
        )

    except Exception as e:
        logger.error(f"Analysis failed: {type(e).__name__}")
        return AnalyzeResponse(success=False, error=ANALYSIS_FAILED)


@router.websocket("/ws/analyze")
async def analyze_websocket(
    websocket: WebSocket,
    token: str | None = Query(default=None),
):
    """
    WebSocket endpoint for real-time analysis.

    Requires JWT authentication via either the `token` query parameter or the
    `ssp_access_token` httpOnly cookie, the cookie only from a frontend origin
    (authenticate_websocket in routes/websockets.py).

    Protocol:
    1. Client connects with auth (cookie or ?token=<jwt>)
    2. Client sends JSON: {"image_base64": "...", "product_name": "...", ...}
    3. Server streams AgentMessage objects
    4. Server sends {"done": true} when complete
    """
    user_id = await authenticate_websocket(websocket, token)
    if not user_id:
        return

    await websocket.accept()

    try:
        # Receive analysis request
        data = await websocket.receive_json()

        import base64

        # Parse request
        image_base64 = data.get("image_base64")
        if not image_base64:
            await websocket.send_json({"error": "image_base64 is required"})
            await websocket.close()
            return

        try:
            image_data = base64.b64decode(image_base64)
        except Exception:
            await websocket.send_json({"error": "Invalid base64 image data"})
            await websocket.close()
            return

        image_type = image_type_of(image_data)  # the bytes say it, not the message's "image_type"
        product_name = data.get("product_name", "My Product")
        product_price = float(data.get("product_price", 0))
        product_currency = data.get("product_currency", "USD")
        product_features = data.get("product_features", [])

        if not MIN_PRICE <= product_price <= MAX_PRICE:
            await websocket.send_json({"error": PRICE_NOT_VALID})
            await websocket.close()
            return

        # The bounds of the HTTP routes, then the caller's AI pipeline budget (a socket cannot
        # answer 429: the refusal is a message).
        refusal = None
        if len(image_data) > MAX_IMAGE_BYTES:
            refusal = IMAGE_TOO_LARGE
        elif image_type is None:
            refusal = NOT_AN_IMAGE
        elif not _texts_fit(product_name, product_currency, product_features):
            refusal = TEXTS_NOT_VALID
        elif not ai_pipeline_allowed(user_id):
            refusal = RATE_LIMITED_MESSAGE
        if refusal:
            await websocket.send_json({"error": refusal})
            await websocket.close()
            return

        # Stream analysis
        async for msg in visual_analyzer.analyze(
            image_data=image_data,
            image_type=image_type,
            your_product_name=product_name,
            your_product_price=product_price,
            your_product_currency=product_currency,
            your_product_features=product_features,
        ):
            await websocket.send_json(agent_message_to_dict(msg))

        # Send completion signal
        await websocket.send_json({"done": True})

    except WebSocketDisconnect:
        logger.info(f"WebSocket client disconnected (user_id={user_id})")
    except Exception as e:
        logger.error(f"WebSocket error: {type(e).__name__}")
        with contextlib.suppress(BaseException):
            await websocket.send_json({"error": ANALYSIS_FAILED})
    finally:
        with contextlib.suppress(BaseException):
            await websocket.close()
