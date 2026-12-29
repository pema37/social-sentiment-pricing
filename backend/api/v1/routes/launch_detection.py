"""Launch Detection API - SSE streaming endpoint.

FIX (2026-12-15): every request runs the three launch agents (three or more Gemini streams,
one with the screenshot) on the caller's text, and nothing counted the requests. Both routes
now count against the signed-in user's AI pipeline budget (core/rate_limit.py). `competitor`
and `your_product` are at most NAME_MAX_LENGTH characters. The screenshot must be an image of
at most core.uploads.MAX_IMAGE_BYTES and is checked before the stream starts: it was read into
memory inside the stream, whatever its size and type. A failure ends the stream with a fixed
text: the exception's text went to the client inside a hand-built JSON string, which a quote
in it broke.

FIX (2026-12-23, BUG-545): the agents read real posts. Both routes gave them posts made up from
the competitor's name, whatever `simulate_launch` said. They now read what Reddit has of the last
30 days that names the competitor (services/ai_trend_analysis/launch_signals.py); the made-up
posts are for `simulate_launch` only. The stream says what is read before the first agent
starts. With nothing to read, no post and no screenshot, no agent is asked, and the stream says
so; when Reddit could not be read at all it ends with an "error" event that says why.
"""

import json
from collections.abc import AsyncGenerator

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi.responses import StreamingResponse

from core.deps import get_user_and_release_connection
from core.logging import get_logger
from core.rate_limit import charge_ai_pipeline
from core.uploads import read_image_upload, takes_an_image
from models.user import User
from services.ai_trend_analysis.ai_clients import ThoughtType
from services.ai_trend_analysis.launch_detector import LaunchAgent, LaunchMessage, launch_detector
from services.ai_trend_analysis.launch_signals import (
    NOT_CONNECTED,
    POSTS_MAX_AGE_DAYS,
    find_launch_posts,
    sample_launch_signals,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/launch", tags=["Launch Detection"])

# Both names go into the agents' prompts. A product's name is at most 255 characters
# (models/product.py).
NAME_MAX_LENGTH = 255

# What the client is told when an analysis fails; the exception goes to the log.
ANALYSIS_FAILED = "Launch analysis failed."

# What the stream says about its posts.
SIMULATED = "Simulated run: the posts analysed are made-up examples that announce a launch."
SCREENSHOT_ALONE = "The analysis reads the screenshot alone."
ADD_A_SCREENSHOT = "Add a screenshot of the competitor's product to have it analysed."
TRY_AGAIN = "Please try again in a few minutes."


def _found_text(competitor: str, count: int, has_image: bool) -> str:
    """What the search on Reddit found, for the merchant."""
    period = f"of the last {POSTS_MAX_AGE_DAYS} days"
    if count:
        posts = "1 Reddit post" if count == 1 else f"{count} Reddit posts"
        return f"Found {posts} {period} naming {competitor}."
    text = f"No Reddit post {period} names {competitor}."
    return f"{text} {SCREENSHOT_ALONE}" if has_image else text


def _frame(event: dict) -> str:
    return f"data: {json.dumps(event)}\n\n"


def _message_frame(msg: LaunchMessage) -> str:
    return _frame(
        {
            "agent": msg.agent.value,
            "thought_type": msg.thought_type.value if msg.thought_type else None,
            "content": msg.content,
            "is_final": msg.is_final,
            "metadata": msg.metadata,
        }
    )


def _says(text: str) -> str:
    """The frame of a message about the posts: the scanner's, whose work they are."""
    return _message_frame(LaunchMessage(LaunchAgent.SCANNER, ThoughtType.OBSERVATION, text))


def _stream_analysis(
    competitor: str,
    your_product: str,
    simulate_launch: bool,
    image_data: bytes | None = None,
    image_type: str = "png",
) -> StreamingResponse:
    """
    What is read, then the agents' messages, as Server-Sent Events, ended by a "done" or an
    "error" event.
    """

    async def event_generator() -> AsyncGenerator[str]:
        try:
            if simulate_launch:
                signals = sample_launch_signals(competitor)
                yield _says(SIMULATED)
            else:
                yield _says(f"Searching Reddit for posts of the last {POSTS_MAX_AGE_DAYS} days about {competitor}...")
                posts = await find_launch_posts(competitor)
                if posts.problem and not image_data:
                    what_next = ADD_A_SCREENSHOT if posts.problem == NOT_CONNECTED else TRY_AGAIN
                    yield _frame({"error": f"{posts.problem} {what_next}"})
                    return
                signals = posts.signals
                yield _says(
                    f"{posts.problem} {SCREENSHOT_ALONE}"
                    if posts.problem
                    else _found_text(competitor, len(signals), bool(image_data))
                )

            async for msg in launch_detector.analyze(
                signals=signals,
                competitor_name=competitor,
                your_product=your_product,
                image_data=image_data,
                image_type=image_type,
            ):
                yield _message_frame(msg)

            yield _frame({"done": True})

        except Exception:
            logger.exception("Launch analysis failed")
            yield _frame({"error": ANALYSIS_FAILED})

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


@router.post("/analyze/stream")
@takes_an_image
async def stream_launch_analysis(
    competitor: str = Form(..., min_length=1, max_length=NAME_MAX_LENGTH, description="Competitor name"),
    your_product: str = Form(..., min_length=1, max_length=NAME_MAX_LENGTH, description="Your product name"),
    simulate_launch: bool = Form(False, description="Simulate launch for demo"),
    image: UploadFile | None = File(None, description="Product screenshot"),
    current_user: User = Depends(get_user_and_release_connection),
):
    """
    Stream launch detection analysis via SSE.

    Reads the Reddit posts of the last 30 days that name the competitor; with `simulate_launch`,
    made-up posts instead. Accepts optional image upload for multimodal analysis. Counts as one
    multi-agent run of the caller's AI pipeline budget (429 when it is spent).
    """
    image_data = None
    image_type = "png"
    # A form sent with its file field left empty carries a part with no file name. Such a
    # part, or an empty file, is no screenshot: the analysis runs without one, as it did.
    if image is not None and image.filename and image.size:
        image_data, image_type = await read_image_upload(image)

    charge_ai_pipeline(current_user.id)

    return _stream_analysis(competitor, your_product, simulate_launch, image_data, image_type)


@router.get("/analyze/stream")
async def stream_launch_analysis_get(
    competitor: str = Query(..., min_length=1, max_length=NAME_MAX_LENGTH, description="Competitor name"),
    your_product: str = Query(..., min_length=1, max_length=NAME_MAX_LENGTH, description="Your product name"),
    simulate_launch: bool = Query(False, description="Simulate launch for demo"),
    current_user: User = Depends(get_user_and_release_connection),
):
    """
    GET version for simple testing without image upload. Counts as one multi-agent run of the
    caller's AI pipeline budget (429 when it is spent).
    """
    charge_ai_pipeline(current_user.id)

    return _stream_analysis(competitor, your_product, simulate_launch)


@router.get("/health")
async def health():
    """Health check for launch detection service."""
    return {"status": "ok", "service": "launch-detector"}
