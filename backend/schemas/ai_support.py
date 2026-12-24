# backend/schemas/ai_support.py
"""
Pydantic schemas for AI Support Chat feature.
"""

from datetime import UTC, datetime

from pydantic import BaseModel, Field

# The support page sends the last 10 messages and the service reads the last 20; a longer
# history is only a larger request to parse.
CONVERSATION_HISTORY_MAX_ITEMS = 50
TOPIC_MAX_LENGTH = 100


class ChatMessageSchema(BaseModel):
    """A single message in the conversation history."""

    role: str = Field(..., pattern="^(user|assistant)$")
    content: str = Field(..., min_length=1, max_length=5000)


class SupportChatRequest(BaseModel):
    """Request body for POST /api/v1/support/chat"""

    message: str = Field(..., min_length=1, max_length=2000)
    conversation_history: list[ChatMessageSchema] = Field(
        default_factory=list, max_length=CONVERSATION_HISTORY_MAX_ITEMS
    )
    topic: str | None = Field(default=None, max_length=TOPIC_MAX_LENGTH)


class SupportChatResponse(BaseModel):
    """Response body from POST /api/v1/support/chat"""

    message: str
    topic_detected: str | None = None
    suggested_actions: list[str] = Field(default_factory=list)
    timestamp: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())


class TopicSuggestion(BaseModel):
    """A single topic suggestion."""

    id: str
    label: str
    description: str


class SupportTopicsResponse(BaseModel):
    """Response body from GET /api/v1/support/topics"""

    topics: list[TopicSuggestion]
    default_greeting: str
    suggested_questions: list[str]


class SupportHealthResponse(BaseModel):
    """Response body from GET /api/v1/support/health"""

    status: str
    service: str = "ai_support"
    openai_configured: bool
    model: str
    features: list[str]
