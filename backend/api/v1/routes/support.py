# backend/api/v1/routes/support.py
"""
AI Support Chat API routes.

FIX (2026-12-11, auth-rv-2): a failed chat answered 500 with the exception's text (the AI
provider's or SDK's message), which the frontend shows. It is logged, and the answer is a
fixed text.

FIX (2026-12-15): POST /chat had no limit (BUG-204 said one was added; none was). Each
message takes one call from the signed-in user's AI budget (core.rate_limit.charge_ai_call)
and answers 429 with Retry-After once it is used up.

FIX (2026-12-15): GET /health answered 500 for everyone: it read health["model"], a key
AISupportService.get_health() does not return (KeyError). It reports the model of the
provider that is configured, Gemini's first.
"""

import logging
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException

from core.deps import get_current_user, get_user_and_release_connection
from core.rate_limit import charge_ai_call
from models.user import User
from schemas.ai_support import (
    SupportChatRequest,
    SupportChatResponse,
    SupportHealthResponse,
    SupportTopicsResponse,
)
from services.ai_support_service import ai_support_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/support", tags=["AI Support"])


@router.post("/chat", response_model=SupportChatResponse)
async def chat_with_support(
    request: SupportChatRequest, current_user: User = Depends(get_user_and_release_connection)
) -> SupportChatResponse:
    """Send a message to the AI support assistant."""
    # Outside the try: a refused request answers 429, not the 500 of a failed chat.
    charge_ai_call(current_user.id)
    try:
        history = (
            [{"role": msg.role, "content": msg.content} for msg in request.conversation_history]
            if request.conversation_history
            else None
        )

        result = await ai_support_service.chat(
            message=request.message, conversation_history=history, topic=request.topic
        )

        return SupportChatResponse(
            message=result["message"],
            topic_detected=result.get("topic_detected"),
            suggested_actions=result.get("suggested_actions", []),
            timestamp=datetime.now(UTC).isoformat(),
        )
    except Exception as e:
        logger.exception("Support chat failed for user %s", current_user.id)
        raise HTTPException(status_code=500, detail="Failed to get an answer from the support assistant.") from e


@router.get("/topics", response_model=SupportTopicsResponse)
async def get_support_topics(current_user: User = Depends(get_current_user)) -> SupportTopicsResponse:
    """Get available support topics for the chat UI."""
    data = ai_support_service.get_topics()
    return SupportTopicsResponse(
        topics=[{"id": t["id"], "label": t["label"], "description": t["description"]} for t in data["topics"]],
        default_greeting=data["default_greeting"],
        suggested_questions=data["suggested_questions"],
    )


@router.get("/health", response_model=SupportHealthResponse)
async def support_health_check(current_user: User = Depends(get_current_user)) -> SupportHealthResponse:
    """Check if AI support service is operational."""
    health = ai_support_service.get_health()
    return SupportHealthResponse(
        status=health.get("status", "degraded"),
        service=health.get("service", "ai_support"),
        openai_configured=bool(health.get("openai_configured", False)),
        model=health.get("gemini_model") or health.get("openai_model") or "none",
        features=health.get("features", []),
    )
