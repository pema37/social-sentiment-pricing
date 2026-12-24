# backend/services/ai_generator.py
"""
AI Content Generation Service
=============================
Uses Google Gemini (primary, GEMINI_MODEL) with OpenAI as the fallback (OPENAI_MODEL).
"""

import asyncio
import base64
import inspect
import json
import logging
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any

from core.config import settings

logger = logging.getLogger(__name__)

# The one Gemini model the app uses. Other modules import this name; change the model here only.
# gemini-2.0-flash was shut down on 2026-06-01; Google lists gemini-3.6-flash as its replacement.
GEMINI_MODEL = "gemini-3.6-flash"

# The version of Google's API every Gemini request goes to. google-genai calls v1beta before its
# release 3.0.0 and v1 since, unless the client names a version: without this line, an update of the
# library also moves the app to another API (BUG-935). Google lists some features for v1beta only.
GEMINI_API_VERSION = "v1beta"

# The one OpenAI model the app uses, only when Gemini fails. Other modules import this name; change
# the model here, and check _openai_options below against the new one. gpt-4o-mini, used until
# 2026-12-23, is switched off on 2027-01-14; OpenAI lists gpt-6-luna as its replacement (BUG-945).
OPENAI_MODEL = "gpt-6-luna"

# Try to import Google GenAI (primary)
GEMINI_AVAILABLE = False
GEMINI_NEW_API = False

# These two imports only probe which Gemini SDK is installed; the client itself is
# imported where it is constructed.
try:
    from google import genai  # noqa: F401

    GEMINI_AVAILABLE = True
    GEMINI_NEW_API = True
except ImportError:
    try:
        import google.generativeai as genai_legacy  # noqa: F401

        GEMINI_AVAILABLE = True
        logger.info("Using legacy google.generativeai package")
    except ImportError:
        logger.warning("Google GenAI not installed. Gemini unavailable.")

# What the providers' SDKs raise when no answer arrives at all, by name: google-genai the
# TransportError of httpx2, or of httpx where httpx2 is not installed; the OpenAI SDK its own.
_NO_CONNECTION = {"TransportError", "APIConnectionError"}

# Try to import OpenAI (fallback)
OPENAI_AVAILABLE = False
try:
    from openai import AsyncOpenAI

    OPENAI_AVAILABLE = True
except ImportError:
    logger.warning("OpenAI not installed. OpenAI fallback unavailable.")


def _error_summary(exc: BaseException) -> str:
    """The exception's type plus any short status or code the SDK exposes, never its message:
    provider error text can echo the prompt or other request details, which must not reach logs."""
    parts = []
    for attr in ("status_code", "code", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            continue
        text = str(value)
        if text and len(text) <= 40:
            parts.append(f"{attr}={text}")
    name = type(exc).__name__
    return f"{name}({', '.join(parts)})" if parts else name


# The public name of _error_summary, for modules that log an AI provider's error themselves
# (for example services/hybrid_sentiment_analyzer.py). The same function: callers here keep
# the private name.
error_summary = _error_summary


def _openai_options(temperature: float, max_tokens: int) -> dict[str, Any]:
    """The options of a chat request to OPENAI_MODEL.

    The model can think before it answers, and does unless told not to. Thinking would count
    against the token limit, and a request that lets the model think may not set a temperature.
    max_tokens, the limit's older name, is deprecated, and some of these models refuse it.
    """
    return {"reasoning_effort": "none", "temperature": temperature, "max_completion_tokens": max_tokens}


class GeminiUnavailableError(RuntimeError):
    """A caller needs the Gemini SDK's own request options (tools, response schemas,
    thinking), but no google-genai Gemini client is configured. Those calls have no
    OpenAI fallback."""


class OpenAIUnavailableError(RuntimeError):
    """A caller asked for OpenAI itself (generate_openai_chat), but no OpenAI client is configured."""


class AINoAnswerError(ValueError):
    """No provider is configured, or each one asked gave no answer (see no_ai_answer)."""


# What a route answers with its 503 when no_ai_answer() says so.
AI_UNAVAILABLE = "AI service is temporarily unavailable. Please try again later."


def no_ai_answer(exc: BaseException) -> bool:
    """True when `exc` says that no AI provider answered: none is configured or reachable, or it
    is over its limit or failing (408, 429, 5xx). False for anything else: a request the provider
    refused (another 4xx) and an error in our own code are faults."""
    if isinstance(exc, (AINoAnswerError, GeminiUnavailableError, OpenAIUnavailableError)):
        return True
    if any(cls.__name__ in _NO_CONNECTION for cls in type(exc).__mro__):
        return True
    if isinstance(exc, GeminiStreamError):
        return exc.no_answer
    for attr in ("status_code", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value in (408, 429) or value >= 500
    return False


# The text of every GeminiStreamError: fixed, so a caller that logs or shows it never passes on
# the SDK's message (which can quote the prompt).
GEMINI_STREAM_FAILED = "The Gemini stream failed."


class GeminiStreamError(RuntimeError):
    """stream_content or stream_image_analysis could not finish: Gemini refused the request or
    the stream broke off. The text is always GEMINI_STREAM_FAILED and the error carries no
    cause; the SDK error is logged by type and short status only. Chunks already yielded stay
    with the caller. `no_answer` is what no_ai_answer said of the SDK error."""

    def __init__(self, no_answer: bool = False) -> None:
        super().__init__(GEMINI_STREAM_FAILED)
        self.no_answer = no_answer


class AIGeneratorService:
    """AI-powered content generation with Gemini (primary) + OpenAI (fallback)."""

    def __init__(self):
        # Gemini (primary)
        self.gemini_client = None
        self.gemini_model_name = GEMINI_MODEL
        self._using_new_api = False

        if GEMINI_AVAILABLE and getattr(settings, "GEMINI_API_KEY", None):
            if GEMINI_NEW_API:
                from google import genai

                self.gemini_client = genai.Client(
                    api_key=settings.GEMINI_API_KEY, http_options={"api_version": GEMINI_API_VERSION}
                )
                self._using_new_api = True
                logger.info("Gemini client initialized (primary) - new API")
            else:
                import google.generativeai as genai_legacy

                genai_legacy.configure(api_key=settings.GEMINI_API_KEY)
                self.gemini_client = genai_legacy.GenerativeModel(GEMINI_MODEL)
                logger.info("Gemini client initialized (primary) - legacy API")

        # OpenAI (fallback)
        self.openai_client = None
        self.openai_model = OPENAI_MODEL
        if OPENAI_AVAILABLE and settings.OPENAI_API_KEY and settings.OPENAI_API_KEY != "sk-xxxx":
            self.openai_client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
            logger.info("OpenAI client initialized (fallback)")

        logger.info(
            f"AI Generator - Gemini: {self.gemini_client is not None}, OpenAI: {self.openai_client is not None}"
        )

    def is_available(self) -> bool:
        """Check if any AI service is configured."""
        return self.gemini_client is not None or self.openai_client is not None

    def get_available_providers(self) -> list[str]:
        """Return list of available providers."""
        providers = []
        if self.gemini_client:
            providers.append("gemini")
        if self.openai_client:
            providers.append("openai")
        return providers

    def _get_primary_provider(self) -> str:
        """Return which provider will be tried first."""
        if self.gemini_client:
            return "gemini"
        elif self.openai_client:
            return "openai"
        return "none"

    def _call_gemini_sync(self, system_prompt: str, user_message: str) -> str:
        """Call Gemini API (sync)."""
        full_prompt = f"{system_prompt}\n\n---\n\n{user_message}"

        if self._using_new_api:
            response = self.gemini_client.models.generate_content(model=self.gemini_model_name, contents=full_prompt)
            return response.text.strip()
        else:
            response = self.gemini_client.generate_content(full_prompt)
            return response.text.strip()

    async def _call_gemini(self, system_prompt: str, user_message: str) -> str:
        """Call Gemini API with async wrapper."""
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, self._call_gemini_sync, system_prompt, user_message)

    async def _call_openai(
        self, system_prompt: str, user_message: str, temperature: float = 0.7, max_tokens: int = 800
    ) -> str:
        """Call OpenAI API."""
        response = await self.openai_client.chat.completions.create(
            model=self.openai_model,
            messages=[{"role": "system", "content": system_prompt}, {"role": "user", "content": user_message}],
            **_openai_options(temperature, max_tokens),
        )
        return response.choices[0].message.content.strip()

    async def _generate(
        self, system_prompt: str, user_message: str, temperature: float = 0.7, max_tokens: int = 800
    ) -> tuple:
        """
        Generate text using Gemini (primary) with OpenAI fallback.
        Returns (response_text, provider_used)
        """
        no_answer = True  # until a provider asked fails in another way
        # Try Gemini first (primary)
        if self.gemini_client:
            try:
                result = await self._call_gemini(system_prompt, user_message)
                return result, "gemini"
            except Exception as e:
                logger.warning("Gemini failed, trying OpenAI: %s", _error_summary(e))
                no_answer = no_ai_answer(e)

        # Fallback to OpenAI
        if self.openai_client:
            try:
                result = await self._call_openai(system_prompt, user_message, temperature, max_tokens)
                return result, "openai"
            except Exception as e:
                logger.error("OpenAI also failed: %s", _error_summary(e))
                error = AINoAnswerError if no_answer and no_ai_answer(e) else ValueError
                raise error(f"All AI services failed: {_error_summary(e)}") from e

        raise (AINoAnswerError if no_answer else ValueError)("No AI service available")

    def _parse_json_response(self, text: str) -> dict:
        """Parse JSON from AI response, handling markdown code blocks."""
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        return json.loads(text.strip())

    def parse_json_response(self, text: str) -> dict:
        """The JSON in an AI answer, inside a markdown code fence or not: the public name of
        _parse_json_response, for callers outside this module (the text that generate_text
        returns, for example). Sends no request. Raises json.JSONDecodeError, a ValueError, when
        the text is not JSON."""
        return self._parse_json_response(text)

    async def generate_product_description(
        self,
        name: str,
        category: str | None = None,
        keywords: list[str] | None = None,
        current_description: str | None = None,
        tone: str = "professional",
        length: str = "medium",
    ) -> dict:
        """Generate SEO-optimized product description."""
        if not self.is_available():
            raise AINoAnswerError("No AI API key configured (Gemini or OpenAI)")

        length_words = {"short": 50, "medium": 100, "long": 200}.get(length, 100)

        system_prompt = f"""You are an expert e-commerce copywriter specializing in SEO-optimized product descriptions.

Write in a {tone} tone.
Target length: approximately {length_words} words for the main description.

Return ONLY valid JSON with these exact fields:
{{
    "description": "The main product description (HTML allowed: <p>, <ul>, <li>, <strong>)",
    "seo_title": "SEO-optimized title (max 60 characters)",
    "meta_description": "Meta description for search engines (max 160 characters)",
    "suggested_keywords": ["keyword1", "keyword2", "keyword3"]
}}

Focus on benefits over features, emotional connection, natural keyword integration."""

        user_message = f"Generate a product description for:\n\nProduct Name: {name}"
        if category:
            user_message += f"\nCategory: {category}"
        if keywords:
            user_message += f"\nKeywords to include: {', '.join(keywords)}"
        if current_description:
            user_message += f"\n\nCurrent description (improve this):\n{current_description}"

        try:
            result_text, provider = await self._generate(system_prompt, user_message)
            result = self._parse_json_response(result_text)

            return {
                "description": result.get("description", ""),
                "seo_title": result.get("seo_title", name)[:60],
                "meta_description": result.get("meta_description", "")[:160],
                "suggested_keywords": result.get("suggested_keywords", [])[:10],
                "ai_generated": True,
                "ai_provider": provider,
            }
        except json.JSONDecodeError as e:
            logger.error("Failed to parse AI response: %s", _error_summary(e))
            raise ValueError("Failed to generate description") from e
        except Exception as e:
            logger.error("AI generation failed: %s", _error_summary(e))
            # A fixed text (R10-F): e's text can be a provider's, which can echo the prompt
            # (BUG-475). The error stays chained for the caller's log of types.
            error = AINoAnswerError if no_ai_answer(e) else ValueError
            raise error("AI generation failed") from e

    async def generate_pricing_explanation(
        self,
        product_name: str,
        current_price: float,
        suggested_price: float,
        sentiment_score: float | None = None,
        competitor_prices: list[float] | None = None,
        factors: list[str] | None = None,
    ) -> dict:
        """Generate human-readable explanation for a price recommendation."""
        if not self.is_available():
            return self._fallback_pricing_explanation(product_name, current_price, suggested_price, factors)

        price_change = suggested_price - current_price
        direction = "increase" if price_change > 0 else "decrease" if price_change < 0 else "maintain"

        system_prompt = """You are a pricing strategy expert explaining price recommendations to e-commerce merchants.

Return ONLY valid JSON:
{
    "explanation": "2-3 sentence explanation of why this price is recommended",
    "key_factors": ["factor1", "factor2", "factor3"],
    "confidence_reason": "Why we're confident in this recommendation"
}

Be specific, data-driven, and actionable."""

        user_message = f"""Explain this price recommendation:

Product: {product_name}
Current Price: ${current_price:.2f}
Suggested Price: ${suggested_price:.2f}
Change: {direction} by ${abs(price_change):.2f}"""

        if sentiment_score is not None:
            sentiment_label = (
                "positive" if sentiment_score > 0.2 else "negative" if sentiment_score < -0.2 else "neutral"
            )
            user_message += f"\nSocial Sentiment: {sentiment_label} ({sentiment_score:.2f})"
        if competitor_prices:
            avg_competitor = sum(competitor_prices) / len(competitor_prices)
            user_message += f"\nCompetitor Average: ${avg_competitor:.2f}"
        if factors:
            user_message += f"\nFactors considered: {', '.join(factors)}"

        try:
            result_text, provider = await self._generate(system_prompt, user_message, temperature=0.5, max_tokens=300)
            result = self._parse_json_response(result_text)

            return {
                "explanation": result.get("explanation", ""),
                "key_factors": result.get("key_factors", []),
                "confidence_reason": result.get("confidence_reason", ""),
                "ai_generated": True,
                "ai_provider": provider,
            }
        except Exception as e:
            logger.warning("AI pricing explanation failed: %s", _error_summary(e))
            return self._fallback_pricing_explanation(product_name, current_price, suggested_price, factors)

    def _fallback_pricing_explanation(
        self, product_name: str, current_price: float, suggested_price: float, factors: list[str] | None
    ) -> dict:
        """Fallback when AI is unavailable."""
        price_change = suggested_price - current_price
        return {
            "explanation": f"Based on current market conditions, we recommend {'raising' if price_change > 0 else 'lowering'} the price to ${suggested_price:.2f}.",
            "key_factors": factors or ["Market analysis", "Sentiment data"],
            "confidence_reason": "Based on available data",
            "ai_generated": False,
            "ai_provider": "none",
        }

    async def stream_content(
        self,
        prompt: str,
        model: str | None = None,
    ) -> AsyncGenerator[str, None]:
        """Stream text content from Gemini. Central entry point for streaming AI calls.

        Yields the text of each chunk. Yields nothing when Gemini is not configured on the
        google-genai SDK. Raises GeminiStreamError (fixed text) when the request fails or the
        stream breaks off.
        """
        if not self.gemini_client or not self._using_new_api:
            logger.warning("Gemini streaming not available (client not configured or legacy API)")
            return

        model = model or self.gemini_model_name

        # FIX (2026-12-16, A2/F8): the synchronous SDK stream ran inside this async generator, so
        # the one API worker's event loop stopped for the whole stream, and a failure ended the
        # stream silently. It uses the async client now, and a failure raises GeminiStreamError.
        async with aclosing(self._stream_gemini_text(model, prompt, "Gemini streaming failed")) as texts:
            async for text in texts:
                yield text

    async def _stream_gemini_text(self, model: str, contents: Any, failure_log: str) -> AsyncGenerator[str, None]:
        """Yield the text of each chunk of one Gemini stream (client.aio: the event loop stays free).

        A failure, when the request is refused or the stream breaks off, is logged as
        `failure_log` with the error's type and short status (never its message) and raised as
        GeminiStreamError, outside the except block so that it carries no cause or context. A
        stream the caller stops reading early is closed with it.
        """
        stream = None
        no_answer = None  # set by a failure
        try:
            stream = await self.gemini_client.aio.models.generate_content_stream(model=model, contents=contents)
            async for chunk in stream:
                if chunk.text:
                    yield chunk.text
        except Exception as e:
            logger.error("%s: %s", failure_log, _error_summary(e))
            no_answer = no_ai_answer(e)
        finally:
            if inspect.isasyncgen(stream):
                await stream.aclose()
        if no_answer is not None:
            raise GeminiStreamError(no_answer)

    async def stream_image_analysis(
        self,
        image_data: bytes,
        image_type: str,
        prompt: str,
        model: str | None = None,
    ) -> AsyncGenerator[str, None]:
        """Stream image analysis from Gemini. Central entry point for multimodal streaming.

        Yields the text of each chunk; nothing when Gemini is not configured on the google-genai
        SDK. Raises GeminiStreamError (fixed text) when the request fails or the stream breaks off.
        """
        if not self.gemini_client or not self._using_new_api:
            logger.warning("Gemini image streaming not available")
            return

        model = model or self.gemini_model_name
        image_base64 = base64.b64encode(image_data).decode("utf-8")

        contents = [
            {
                "parts": [
                    {"text": prompt},
                    {
                        "inline_data": {
                            "mime_type": f"image/{image_type}",
                            "data": image_base64,
                        }
                    },
                ]
            }
        ]

        # FIX (2026-12-16, A2/F8): the async client, and GeminiStreamError on a failure (see stream_content).
        async with aclosing(self._stream_gemini_text(model, contents, "Gemini image streaming failed")) as texts:
            async for text in texts:
                yield text

    def supports_gemini_config(self) -> bool:
        """True when Gemini runs on the google-genai SDK, so SDK request configs can be passed through."""
        return self.gemini_client is not None and self._using_new_api

    async def generate_content_with_config(
        self,
        contents: Any,
        *,
        config: Any = None,
        model: str | None = None,
        purpose: str = "",
    ) -> Any:
        """Send one Gemini request with the SDK's own config (tools, response schema, thinking level).

        The shared entry point for Gemini calls that need more than text in and text out.
        Returns the SDK response unchanged. There is no OpenAI fallback: tools, schemas and
        thinking have no equivalent there. Raises GeminiUnavailableError when Gemini is not
        configured on the google-genai SDK. An SDK error is logged by type only (never its
        message, which can quote the prompt) and re-raised.
        """
        if not self.supports_gemini_config():
            raise GeminiUnavailableError("Gemini is not configured with the google-genai SDK")
        model_name = model or self.gemini_model_name
        logger.debug("Gemini request: purpose=%s model=%s", purpose, model_name)
        try:
            return await self.gemini_client.aio.models.generate_content(
                model=model_name, contents=contents, config=config
            )
        except Exception as exc:
            logger.warning(
                "Gemini request failed: purpose=%s model=%s error=%s", purpose, model_name, type(exc).__name__
            )
            raise

    async def generate_text(
        self,
        system_prompt: str,
        user_message: str,
        *,
        temperature: float = 0.3,
        max_tokens: int = 1024,
    ) -> tuple[str, str]:
        """Plain text in, plain text out: Gemini first, OpenAI (OPENAI_MODEL) when Gemini fails.

        The shared entry point for callers outside this module that want text with the app's
        provider order. Returns (text, provider), provider "gemini" or "openai". Gemini gets the
        system prompt and the message as one prompt with no request config (no output cap, the
        model's default thinking level); temperature and max_tokens apply to the OpenAI fallback.
        Raises ValueError when no provider is configured or every provider failed. Provider
        errors are logged by type and short status only.
        """
        return await self._generate(system_prompt, user_message, temperature=temperature, max_tokens=max_tokens)

    async def stream_content_with_config(
        self,
        contents: Any,
        *,
        config: Any = None,
        model: str | None = None,
        purpose: str = "",
    ) -> AsyncGenerator[Any, None]:
        """Stream one Gemini request with the SDK's own config (system instruction, thinking
        level, output cap): the streaming sibling of generate_content_with_config.

        Yields the SDK's response chunks unchanged (chunk.text, and the parts for callers that
        look for thoughts). There is no OpenAI fallback. Raises GeminiUnavailableError when
        Gemini is not configured on the google-genai SDK. An SDK error, when the request fails
        or when the stream breaks off, is logged by type only and re-raised. A stream the caller
        stops reading early is closed with it.
        """
        if not self.supports_gemini_config():
            raise GeminiUnavailableError("Gemini is not configured with the google-genai SDK")
        model_name = model or self.gemini_model_name
        logger.debug("Gemini stream: purpose=%s model=%s", purpose, model_name)
        stream = None
        try:
            stream = await self.gemini_client.aio.models.generate_content_stream(
                model=model_name, contents=contents, config=config
            )
            async for chunk in stream:
                yield chunk
        except Exception as exc:
            logger.warning(
                "Gemini stream failed: purpose=%s model=%s error=%s", purpose, model_name, type(exc).__name__
            )
            raise
        finally:
            if inspect.isasyncgen(stream):
                await stream.aclose()

    async def generate_openai_chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.7,
        max_tokens: int = 800,
        timeout: float | None = None,
        purpose: str = "",
    ) -> str | None:
        """Send one chat-completions request to the OpenAI fallback model (OPENAI_MODEL), with no Gemini attempt.

        For callers that run their own provider order: a chat whose history goes as messages,
        or a caller that handles rate limits itself. Returns the message content unchanged (None
        when the model sent no text). timeout (seconds) is sent only when given: openai reads
        timeout=None as no timeout at all, so the client's own default applies otherwise. Raises
        OpenAIUnavailableError when no OpenAI client is configured. An SDK error (rate limits
        included) is logged by type and short status only and re-raised unchanged.
        """
        if self.openai_client is None:
            raise OpenAIUnavailableError("OpenAI is not configured")
        options = _openai_options(temperature, max_tokens)
        if timeout is not None:
            options["timeout"] = timeout
        try:
            response = await self.openai_client.chat.completions.create(
                model=self.openai_model, messages=messages, **options
            )
        except Exception as exc:
            logger.warning("OpenAI request failed: purpose=%s error=%s", purpose, _error_summary(exc))
            raise
        return response.choices[0].message.content

    def get_health(self) -> dict:
        """Health check for the service."""
        return {
            "status": "healthy" if self.is_available() else "degraded",
            "service": "ai_generator",
            "gemini_configured": self.gemini_client is not None,
            "openai_configured": self.openai_client is not None,
            "primary_provider": self._get_primary_provider(),
            "available_providers": self.get_available_providers(),
            "gemini_model": self.gemini_model_name if self.gemini_client else None,
            "openai_model": self.openai_model if self.openai_client else None,
        }


# Singleton instance
ai_generator = AIGeneratorService()
