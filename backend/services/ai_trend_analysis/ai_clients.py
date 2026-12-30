"""
AI helpers for the trend-analysis agents: text with JSON extraction (call), Gemini 3 streaming
with thought types (stream_gemini3), and product-screenshot analysis (analyze_image_stream,
analyze_image).

Every request goes through services/ai_generator.py, the app's one AI entry point (BUG-358):
call() through generate_text (Gemini first, OpenAI fallback), the Gemini 3 calls through
stream_content_with_config / generate_content_with_config (google-genai SDK, thinking level).
This module builds no client of its own.

Whether the Gemini 3 calls can run is ai_generator.supports_gemini_config(). The gemini3_client
property, which handed out ai_generator's SDK client for that check, was removed on 2026-12-14:
its last outside reader, api/v1/routes/visual_pricing.py's health check, asks ai_generator now.

Every Gemini request here asks for services.ai_generator.GEMINI_MODEL (BUG-465).

FIX (2026-12-16, BUG-499): a failed Gemini 3 request ended its stream with a final chunk
"Error: <the error's text>" / "Error analyzing image: <the error's text>", and analyze_image
returned the text as ImageAnalysisResult.raw_text. The provider's text can quote the prompt,
and services/ai_trend_analysis/market_trends_visual.py adds final chunks to the next agent's
prompt. The final chunk is now STREAM_FAILED_TEXT / IMAGE_ANALYSIS_FAILED_TEXT, and raw_text
is empty; the log has the error's type and status (error_summary).

FIX (2026-12-21, BUG-475 follow-up): two failures were still logged with the error's own text:
call() ("AI call via ai_generator failed: {e}"; ai_generator's errors can carry a provider's
text) and analyze_image's unreadable JSON. Both log error_summary now. When the JSON error came
from the request itself, before any answer, raw_text was that error's text; it is empty now, and
otherwise the model's own answer, as before.
"""

import base64
import json
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from core.logging import get_logger
from services.ai_generator import (
    GEMINI_LONG_TEXT_TOKENS,
    GEMINI_MODEL,
    GEMINI_TEXT_TOKENS,
    error_summary,
    no_ai_answer,
)

logger = get_logger(__name__)


def _ai():
    """services.ai_generator's singleton, looked up on each use (tests swap it)."""
    from services.ai_generator import ai_generator

    return ai_generator


# ---------------------------------------------------------------------------
# Gemini 3 model constants: all of them are the app's one Gemini model (BUG-465)
# ---------------------------------------------------------------------------
GEMINI3_FLASH = GEMINI_MODEL
GEMINI3_PRO = GEMINI_MODEL
DEFAULT_MODEL = GEMINI3_FLASH  # Fast streaming for demos

# The final chunk of a Gemini 3 stream whose request failed (BUG-499): fixed texts, never the
# error's own.
STREAM_FAILED_TEXT = "Error: the AI request failed"
IMAGE_ANALYSIS_FAILED_TEXT = "Error analyzing image: the AI request failed"


class ThoughtType(StrEnum):
    """Types of AI reasoning steps (thought signatures)."""

    OBSERVATION = "observation"
    ANALYSIS = "analysis"
    HYPOTHESIS = "hypothesis"
    DECISION = "decision"
    RECOMMENDATION = "recommendation"


@dataclass
class StreamChunk:
    """A chunk of streamed AI response."""

    text: str
    thought_type: ThoughtType | None = None
    is_final: bool = False
    is_thought: bool = False  # True if this came from Gemini 3 thinking


@dataclass
class ImageAnalysisResult:
    """Result from analyzing a product screenshot."""

    product_name: str | None = None
    price: str | None = None
    currency: str | None = None
    features: list[str] = None
    reviews_summary: str | None = None
    promo_signals: list[str] = None
    confidence: float | None = 0.0  # as the model gave it; None when it gave none
    raw_text: str = ""

    def __post_init__(self):
        if self.features is None:
            self.features = []
        if self.promo_signals is None:
            self.promo_signals = []


class AIClients:
    """The trend-analysis agents' AI calls, all through services/ai_generator.py (no client of its own)."""

    # ------------------------------------------------------------------
    # Thinking-level config builder (Gemini 3 feature)
    # ------------------------------------------------------------------

    @staticmethod
    def _build_thinking_config(
        thinking_level: str = "low",
    ) -> dict:
        """
        Build Gemini 3 GenerateContentConfig with thinking level and output limit (GEMINI_TEXT_TOKENS).

        Levels gemini-3.6-flash supports (Google's thinking docs, checked 2026-12-11):
          - "minimal" : fastest, almost no internal reasoning
          - "low"     : light reasoning, ideal for streaming demos
          - "medium"  : the model's default when no level is sent
          - "high"    : deep reasoning, best quality

        Only thinking_level is sent: Google's gemini-3.6-flash migration guide replaces
        thinking_budget with it.
        """
        try:
            from google.genai import types

            return types.GenerateContentConfig(
                max_output_tokens=GEMINI_TEXT_TOKENS,
                thinking_config=types.ThinkingConfig(
                    thinking_level=thinking_level,
                ),
            )
        except (ImportError, AttributeError):
            logger.warning("google.genai.types not available; skipping thinking config")
            return {}

    # ------------------------------------------------------------------
    # Text with JSON extraction (services/ai_generator.py's generate_text)
    # ------------------------------------------------------------------

    async def call(
        self,
        system_prompt: str,
        user_prompt: str,
        use_model: str = "openai",
    ) -> tuple[dict, str]:
        """
        Call the specified AI model via centralized ai_generator service.

        The provider is ai_generator's choice (Gemini first, OpenAI when Gemini fails), whatever
        use_model says. The OpenAI fallback gets temperature 0.7 and max_tokens 800.

        Returns:
            Tuple of (response_dict, model_used). When the call failed, model_used is "fallback" and
            the dict is _get_fallback_response(), with "no_answer" when no provider answered at all.
        """
        try:
            result_text, provider = await _ai().generate_text(
                system_prompt, user_prompt, temperature=0.7, max_tokens=800, gemini_max_tokens=GEMINI_LONG_TEXT_TOKENS
            )
            text = result_text
            if "```json" in text:
                text = text.split("```json")[1].split("```")[0]
            elif "```" in text:
                text = text.split("```")[1].split("```")[0]
            return json.loads(text.strip()), provider
        except Exception as e:
            # Type and status only: ai_generator's errors can carry a provider's text (BUG-475).
            logger.error(f"AI call via ai_generator failed: {error_summary(e)}")
            fallback = self._get_fallback_response()
            if no_ai_answer(e):
                fallback["no_answer"] = True
            return fallback, "fallback"

    def _get_fallback_response(self) -> dict:
        """Return a safe fallback response when AI fails."""
        return {
            "market_sentiment": "stable",
            "market_sentiment_score": 0,
            "predictions": [],
            "opportunities": [],
            "risks": [],
            "executive_summary": "Unable to generate AI analysis at this time. Please try again later.",
            "recommended_actions": ["Review your data manually", "Ensure sentiment collection is running"],
            "key_insights": ["AI analysis temporarily unavailable"],
        }

    # ------------------------------------------------------------------
    # THOUGHT SIGNATURE DETECTION
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_thought_from_chunk(chunk) -> bool | None:
        """
        Try to extract native Gemini 3 thought indicator from a chunk.

        Gemini 3 responses can include thought parts where
        ``part.thought == True``. Returns True/False/None.
        """
        try:
            for candidate in getattr(chunk, "candidates", []):
                for part in getattr(candidate.content, "parts", []):
                    if getattr(part, "thought", False):
                        return True
            return False
        except Exception:
            return None

    @staticmethod
    def _detect_thought_type(text: str) -> ThoughtType | None:
        """
        Keyword-based fallback for thought type detection.

        Used when native thought signatures aren't available or to
        classify the *kind* of thought (observation vs. analysis, etc.)
        which Gemini 3's boolean ``thought`` flag doesn't distinguish.
        """
        text_lower = text.lower()

        if any(w in text_lower for w in ["i see", "looking at", "observing", "notice", "scanning"]):
            return ThoughtType.OBSERVATION
        elif any(w in text_lower for w in ["analyzing", "comparing", "examining", "this means", "evaluating"]):
            return ThoughtType.ANALYSIS
        elif any(w in text_lower for w in ["could be", "might", "possibly", "hypothesis", "if we"]):
            return ThoughtType.HYPOTHESIS
        elif any(w in text_lower for w in ["therefore", "conclude", "decision", "determined", "verdict"]):
            return ThoughtType.DECISION
        elif any(w in text_lower for w in ["recommend", "suggest", "should", "optimal", "strategy"]):
            return ThoughtType.RECOMMENDATION

        return None

    # ------------------------------------------------------------------
    # GEMINI 3 STREAMING
    # ------------------------------------------------------------------

    async def stream_gemini3(
        self,
        prompt: str,
        model: str = DEFAULT_MODEL,
        thinking_level: str = "low",
    ) -> AsyncGenerator[StreamChunk]:
        """
        Stream response from Gemini 3 with thought signatures.

        Args:
            prompt: The prompt to send
            model: Gemini 3 model string
            thinking_level: "minimal" | "low" | "medium" | "high"

        Yields:
            StreamChunk objects with text and optional thought type
        """
        try:
            if not _ai().supports_gemini_config():
                yield StreamChunk(text="Gemini 3 client not available", is_final=True)
                return

            config = self._build_thinking_config(thinking_level)

            buffer = ""
            async for chunk in _ai().stream_content_with_config(
                prompt, config=config, model=model, purpose="ai_trend_analysis.stream"
            ):
                if chunk.text:
                    buffer += chunk.text

                    # Check for native Gemini 3 thought signature
                    is_thought = self._extract_thought_from_chunk(chunk)

                    # Classify the thought type (keyword-based)
                    thought_type = self._detect_thought_type(buffer)

                    yield StreamChunk(
                        text=chunk.text,
                        thought_type=thought_type,
                        is_final=False,
                        is_thought=bool(is_thought),
                    )

            yield StreamChunk(text="", is_final=True)

        except Exception as e:
            # Type and status only: the provider's text can quote the prompt (BUG-475).
            logger.error(f"Gemini 3 streaming failed: {error_summary(e)}")
            yield StreamChunk(text=STREAM_FAILED_TEXT, is_final=True)

    # ------------------------------------------------------------------
    # GEMINI 3 IMAGE ANALYSIS (streaming)
    # ------------------------------------------------------------------

    async def analyze_image_stream(
        self,
        image_data: bytes,
        image_type: Literal["png", "jpeg", "webp"] = "png",
        analysis_prompt: str | None = None,
        model: str = DEFAULT_MODEL,
        thinking_level: str = "low",
    ) -> AsyncGenerator[StreamChunk]:
        """
        Analyze a product screenshot with streaming response.

        Args:
            image_data: Raw image bytes
            image_type: Image MIME type
            analysis_prompt: Custom prompt (uses default if not provided)
            model: Gemini 3 model to use
            thinking_level: Controls reasoning depth

        Yields:
            StreamChunk objects with analysis text and thought signatures
        """
        try:
            if not _ai().supports_gemini_config():
                yield StreamChunk(text="Gemini 3 client not available", is_final=True)
                return

            if analysis_prompt is None:
                analysis_prompt = """Analyze this product screenshot and extract:

1. OBSERVATION: What do you see? (product name, brand, visual elements)
2. ANALYSIS: Extract specific details:
   - Product name
   - Price (include currency)
   - Key features listed
   - Any promotional signals (discounts, badges, limited time offers)
   - Customer reviews summary if visible
3. HYPOTHESIS: What market positioning does this suggest?
4. RECOMMENDATION: How should a competitor respond to this pricing?

Be specific and structured in your analysis. Start each section with the thought type."""

            image_base64 = base64.b64encode(image_data).decode("utf-8")

            contents = [
                {
                    "parts": [
                        {"text": analysis_prompt},
                        {
                            "inline_data": {
                                "mime_type": f"image/{image_type}",
                                "data": image_base64,
                            }
                        },
                    ]
                }
            ]

            config = self._build_thinking_config(thinking_level)

            buffer = ""
            async for chunk in _ai().stream_content_with_config(
                contents, config=config, model=model, purpose="ai_trend_analysis.image_stream"
            ):
                if chunk.text:
                    buffer += chunk.text
                    is_thought = self._extract_thought_from_chunk(chunk)
                    thought_type = self._detect_thought_type(chunk.text)

                    yield StreamChunk(
                        text=chunk.text,
                        thought_type=thought_type,
                        is_final=False,
                        is_thought=bool(is_thought),
                    )

            yield StreamChunk(text="", is_final=True)

        except Exception as e:
            logger.error(f"Image analysis failed: {error_summary(e)}")
            yield StreamChunk(text=IMAGE_ANALYSIS_FAILED_TEXT, is_final=True)

    # ------------------------------------------------------------------
    # GEMINI 3 IMAGE ANALYSIS (structured, non-streaming)
    # ------------------------------------------------------------------

    async def analyze_image(
        self,
        image_data: bytes,
        image_type: Literal["png", "jpeg", "webp"] = "png",
        model: str = DEFAULT_MODEL,
        thinking_level: str = "low",
    ) -> ImageAnalysisResult:
        """
        Analyze a product screenshot and return structured result.

        Args:
            image_data: Raw image bytes
            image_type: Image MIME type
            model: Gemini 3 model to use
            thinking_level: Controls reasoning depth

        Returns:
            ImageAnalysisResult with extracted product information
        """
        answer = ""  # the model's text: raw_text when it is not the JSON asked for
        try:
            if not _ai().supports_gemini_config():
                return ImageAnalysisResult(raw_text="Gemini 3 client not available")

            image_base64 = base64.b64encode(image_data).decode("utf-8")

            extraction_prompt = """Analyze this product screenshot and respond with ONLY a JSON object:

{
  "product_name": "exact product name visible",
  "price": "the price it sells for now, as shown (e.g., '$29.99' or '29,99 €'); on a sale, the new price, not the old one",
  "currency": "USD/EUR/GBP/etc",
  "features": ["feature 1", "feature 2"],
  "reviews_summary": "brief summary of reviews if visible, null otherwise",
  "promo_signals": ["any discount badges", "limited time offers", "sale indicators"],
  "confidence": 0.0 to 1.0 based on image clarity
}

Respond with ONLY the JSON, no other text."""

            contents = [
                {
                    "parts": [
                        {"text": extraction_prompt},
                        {
                            "inline_data": {
                                "mime_type": f"image/{image_type}",
                                "data": image_base64,
                            }
                        },
                    ]
                }
            ]

            config = self._build_thinking_config(thinking_level)

            response = await _ai().generate_content_with_config(
                contents, config=config, model=model, purpose="ai_trend_analysis.image"
            )

            text = answer = response.text

            # Parse JSON from response
            if "```json" in text:
                text = text.split("```json")[1].split("```")[0]
            elif "```" in text:
                text = text.split("```")[1].split("```")[0]

            data = json.loads(text.strip())

            return ImageAnalysisResult(
                product_name=data.get("product_name"),
                price=data.get("price"),
                currency=data.get("currency"),
                features=data.get("features", []),
                reviews_summary=data.get("reviews_summary"),
                promo_signals=data.get("promo_signals", []),
                confidence=data.get("confidence"),  # none made up (BUG-623)
                raw_text=response.text,
            )

        except json.JSONDecodeError as e:
            # Type only, never the error's text (BUG-475).
            logger.error(f"Failed to parse image analysis JSON: {error_summary(e)}")
            return ImageAnalysisResult(raw_text=answer, confidence=0.0)
        except Exception as e:
            logger.error(f"Image analysis failed: {error_summary(e)}")
            return ImageAnalysisResult(raw_text="", confidence=0.0)


# Singleton instance
ai_clients = AIClients()
