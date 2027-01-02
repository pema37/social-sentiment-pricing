# backend/services/ai_generator.py
"""
AI Content Generation Service
=============================
Uses Google Gemini (primary, GEMINI_MODEL) with OpenAI as the fallback (OPENAI_MODEL).
"""

import asyncio
import base64
import contextvars
import json
import logging
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from typing import Any

from core.ai_payer import one_more_ai_call
from core.ai_spend import ai_spend_left, count_ai_spend
from core.config import settings
from services.price_text import amount_text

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

# Dollars for a million tokens, (read, written), as the providers' price lists have them on 2026-12-31:
# what core/ai_spend.py counts by. They change with the models. Google's is the one from 2027-01-01, twice
# that of 2026.
GEMINI_PRICE = (1.50, 7.50)
OPENAI_PRICE = (0.10, 0.50)

# How long a request may take, in seconds (BUG-1110). Left alone, Google's library waits for ever and
# OpenAI's ten minutes, three times over.
GEMINI_TEXT_SECONDS = 60  # plain text: someone waits for it, and OpenAI is asked next
GEMINI_REQUEST_SECONDS = 120  # with a config (tools, thinking): slower, and no second provider. The client's limit too
GEMINI_SILENCE_SECONDS = 120  # a stream until its first chunk, and between two: a model that thinks sends nothing
GEMINI_STREAM_SECONDS = 600  # a whole stream
OPENAI_SECONDS = 60  # each try
OPENAI_CONNECT_SECONDS = 5  # the library's own; it is gone when the client gets one number for all
OPENAI_MORE_TRIES = 1
OPENAI_PAUSE_SECONDS = 10  # between two tries, where the library would wait two minutes if OpenAI says so

# What a Gemini request may write, in tokens, the model's thinking included (BUG-710). Left alone it may
# write 65,536 and thinks at "medium", all of it billed as output. A model that reaches the limit while
# it thinks gives a cut-off answer or none, and that is billed too: so each limit is far above the
# longest answer its prompts ask for (at 3 characters a token).
GEMINI_TEXT_TOKENS = 8192  # up to 2,100: a description, an explanation, one agent's text
GEMINI_LONG_TEXT_TOKENS = 16384  # up to 8,700: an analysis of 20 products, 50 trends
GEMINI_TEXT_THINKING_LEVEL = "low"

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
# Their timeouts are among them.
_NO_CONNECTION = {"TransportError", "APIConnectionError"}
_TIMEOUTS = {"TimeoutException", "APITimeoutError"}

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

    no_answer = True  # for core/sentry.py


class AISpendLimitError(AINoAnswerError):
    """No provider was asked: what they may cost today is spent (core/ai_spend.py)."""


class UnusableAnswerError(ValueError):
    """A provider answered, and bills it, but the answer is of no use: no text, or cut off at the
    request's output limit. The provider works, so no_ai_answer() is False for it."""


# What a route answers with its 503 when no_ai_answer() says so.
AI_UNAVAILABLE = "AI service is temporarily unavailable. Please try again later."


def no_ai_answer(exc: BaseException) -> bool:
    """True when `exc` says that no AI provider answered: none is configured or reachable, it is
    over its limit or failing (408, 429, 5xx), or it took too long. False for anything else: a
    request the provider refused (another 4xx) and an error in our own code are faults."""
    if isinstance(exc, (AINoAnswerError, GeminiUnavailableError, OpenAIUnavailableError, TimeoutError)):
        return True
    if any(cls.__name__ in _NO_CONNECTION for cls in type(exc).__mro__):
        return True
    no_answer = getattr(exc, "no_answer", None)  # GeminiStreamError, and errors that callers raise for a provider's
    if isinstance(no_answer, bool):
        return no_answer
    for attr in ("status_code", "code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value in (408, 429) or value >= 500
    return False


def ran_out_of_time(exc: BaseException) -> bool:
    """True when a provider did not answer within the time limit of the request, or says so itself (504)."""
    if isinstance(exc, TimeoutError) or any(cls.__name__ in _TIMEOUTS for cls in type(exc).__mro__):
        return True
    return any(getattr(exc, attr, None) == 504 for attr in ("status_code", "code"))


def hit_output_limit(response: Any) -> bool:
    """True when Gemini stopped writing at the request's max_output_tokens: the text, if any, breaks
    off. For a response, or for a chunk of a stream (the last one says it)."""
    candidates = getattr(response, "candidates", None)
    reason = getattr(candidates[0], "finish_reason", None) if candidates else None
    return getattr(reason, "name", reason) == "MAX_TOKENS"


def openai_may_follow(error: BaseException) -> bool:
    """Whether OpenAI may be asked after Gemini failed with `error` (BUG-710).

    An answer that cannot be used is billed, so OpenAI is a second paid call: counted here for the user
    of this request, and not made when the budget has none left. A request that got no answer (no
    connection, 429, 5xx, the time limit) and OpenAI's are one call together, although Google may bill
    a request that ran out of time: whether it did, nobody here can know. When the day's spend is used
    up, OpenAI is not asked either.
    """
    if isinstance(error, AISpendLimitError):
        return False
    if not isinstance(error, UnusableAnswerError) or one_more_ai_call():
        return True
    logger.warning("OpenAI is not asked: it would be a second paid call, and the user's AI budget is spent")
    return False


# An outage is one line in this time for each purpose and process, not one for each request or post.
NO_PROVIDER_LEFT_SECONDS = 600
_no_provider_left_logged: dict[str, float] = {}  # purpose: when, by time.monotonic()


def log_no_provider_left(purpose: str, error: BaseException) -> None:
    """The error line, which Sentry gets, of a feature that goes on without the model because no provider
    is left to ask after `error`: nobody would hear of an outage otherwise (BUG-1042). Of a spent day
    core/ai_spend.py has told already."""
    if isinstance(error, AISpendLimitError):
        return
    now, last = time.monotonic(), _no_provider_left_logged.get(purpose)
    if last is None or now - last >= NO_PROVIDER_LEFT_SECONDS:
        _no_provider_left_logged[purpose] = now
        logger.error("No AI provider is left to answer: purpose=%s error=%s", purpose, type(error).__name__)


def _refuse_when_spent() -> None:
    """In front of each request to a provider."""
    if not ai_spend_left():
        raise AISpendLimitError("What the AI providers may cost today is spent")


def _count_tokens(price: tuple[float, float], usage: Any, read: tuple[str, ...], written: tuple[str, ...]) -> None:
    """Count what an answer cost, by the token counts of these names in its `usage`."""

    def tokens(names: tuple[str, ...]) -> int:
        counts = (getattr(usage, name, None) for name in names)
        return sum(count for count in counts if isinstance(count, int) and not isinstance(count, bool))

    count_ai_spend(tokens(read) * price[0] + tokens(written) * price[1])


def _count_gemini(usage: Any) -> None:
    """Of a Gemini answer: its usage_metadata."""
    read = ("prompt_token_count", "tool_use_prompt_token_count")
    _count_tokens(GEMINI_PRICE, usage, read, ("candidates_token_count", "thoughts_token_count"))


def gemini_text_config(max_output_tokens: int = GEMINI_TEXT_TOKENS) -> Any:
    """The config of a Gemini request for plain text: its output limit and GEMINI_TEXT_THINKING_LEVEL."""
    from google.genai import types

    return types.GenerateContentConfig(
        max_output_tokens=max_output_tokens,
        thinking_config=types.ThinkingConfig(thinking_level=GEMINI_TEXT_THINKING_LEVEL),
    )


def _with_time_limit(config: Any, seconds: float) -> tuple[Any, float]:
    """`config` for a google-genai request, with a time limit, and that limit in seconds: the
    config's own (http_options.timeout), else `seconds`. The caller's object is never changed."""
    if not config:
        return {"http_options": {"timeout": round(seconds * 1000)}}, seconds
    from google.genai import types

    if isinstance(config, dict):
        config = types.GenerateContentConfig(**config)
    options = config.http_options or types.HttpOptions()
    if isinstance(options.timeout, int) and options.timeout > 0:
        return config, options.timeout / 1000
    options = options.model_copy(update={"timeout": round(seconds * 1000)})
    return config.model_copy(update={"http_options": options}), seconds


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
                    api_key=settings.GEMINI_API_KEY,
                    http_options={"api_version": GEMINI_API_VERSION, "timeout": round(GEMINI_REQUEST_SECONDS * 1000)},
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
            from openai import Timeout

            self.openai_client = AsyncOpenAI(
                api_key=settings.OPENAI_API_KEY,
                timeout=Timeout(OPENAI_SECONDS, connect=OPENAI_CONNECT_SECONDS),
                max_retries=OPENAI_MORE_TRIES,
            )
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

    async def _ask_gemini(self, model: str, contents: Any, config: Any, seconds: float) -> Any:
        """One Gemini request, within the config's own time limit, else within `seconds`.

        The SDK's limit counts each wait by itself (to connect, to send, for every piece of the
        answer), so the whole is measured here. A request that is over it, or cancelled, is closed.
        """
        _refuse_when_spent()
        config, seconds = _with_time_limit(config, seconds)
        async with asyncio.timeout(seconds):
            answer = await self.gemini_client.aio.models.generate_content(model=model, contents=contents, config=config)
        _count_gemini(getattr(answer, "usage_metadata", None))
        return answer

    async def _gemini_chunks(self, model: str, contents: Any, config: Any = None) -> AsyncGenerator[Any, None]:
        """The chunks of one Gemini stream. TimeoutError when Gemini is silent for longer than
        GEMINI_SILENCE_SECONDS, or when all waits together take longer than the config's own limit,
        else GEMINI_STREAM_SECONDS. What the caller does between two chunks does not count. The
        connection is closed at the end, also when the caller stops reading early.
        """
        _refuse_when_spent()
        config, left = _with_time_limit(config, GEMINI_STREAM_SECONDS)
        chunks = usage = None
        # Whom it costs: when its reader is gone, the garbage collector may end it during another's request.
        this_request = contextvars.copy_context()
        try:
            while True:
                asked_at = time.monotonic()
                async with asyncio.timeout(min(GEMINI_SILENCE_SECONDS, left)):
                    if chunks is None:
                        stream = await self.gemini_client.aio.models.generate_content_stream(
                            model=model, contents=contents, config=config
                        )
                        chunks = aiter(stream)
                    try:
                        chunk = await anext(chunks)
                    except StopAsyncIteration:
                        return
                left -= time.monotonic() - asked_at
                usage = getattr(chunk, "usage_metadata", None) or usage  # of all chunks up to this one
                yield chunk
        finally:
            this_request.run(_count_gemini, usage)
            if chunks is not None:
                # One more read, cancelled at once: the SDK closes its connection when a read fails.
                # Its stream's own aclose() leaves the connection open for the garbage collector.
                with suppress(Exception):
                    async with asyncio.timeout(0):
                        async for _ in chunks:
                            pass

    async def _call_gemini(
        self, system_prompt: str, user_message: str, max_output_tokens: int = GEMINI_TEXT_TOKENS
    ) -> str:
        """Plain text from Gemini. UnusableAnswerError without a whole text."""
        full_prompt = f"{system_prompt}\n\n---\n\n{user_message}"
        if self._using_new_api:
            config = gemini_text_config(max_output_tokens)
            response = await self._ask_gemini(self.gemini_model_name, full_prompt, config, GEMINI_TEXT_SECONDS)
        else:
            _refuse_when_spent()
            response = await asyncio.to_thread(
                self.gemini_client.generate_content,
                full_prompt,
                generation_config={"max_output_tokens": max_output_tokens},
                request_options={"timeout": GEMINI_TEXT_SECONDS},
            )
            _count_gemini(getattr(response, "usage_metadata", None))
        text = "" if hit_output_limit(response) else (response.text or "").strip()
        if not text:
            raise UnusableAnswerError("The answer has no text or was cut off")
        return text

    async def _call_openai(
        self, system_prompt: str, user_message: str, temperature: float = 0.7, max_tokens: int = 800
    ) -> str:
        """Call OpenAI API."""
        response = await self._ask_openai(
            [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_message}],
            _openai_options(temperature, max_tokens),
        )
        return response.choices[0].message.content.strip()

    async def _ask_openai(
        self, messages: list[dict[str, str]], options: dict[str, Any], max_retries: int | None = None
    ) -> Any:
        """One chat request to the OpenAI model, sent again when it fails: max_retries times, else
        OPENAI_MORE_TRIES. Each try has options["timeout"] seconds, else OPENAI_SECONDS.

        As in _ask_gemini, the SDK's limit counts each wait by itself, so the whole is measured here.
        """
        _refuse_when_spent()
        client, more_tries = self.openai_client, OPENAI_MORE_TRIES
        if max_retries is not None:  # the SDK takes it for a client only; the copy shares the connections
            client, more_tries = client.with_options(max_retries=max_retries), max_retries
        seconds = options.get("timeout", OPENAI_SECONDS)
        async with asyncio.timeout(seconds + more_tries * (OPENAI_PAUSE_SECONDS + seconds)):
            answer = await client.chat.completions.create(model=self.openai_model, messages=messages, **options)
        _count_tokens(OPENAI_PRICE, getattr(answer, "usage", None), ("prompt_tokens",), ("completion_tokens",))
        return answer

    async def _generate(
        self,
        system_prompt: str,
        user_message: str,
        temperature: float = 0.7,
        max_tokens: int = 800,
        gemini_max_tokens: int = GEMINI_TEXT_TOKENS,
        purpose: str = "",
    ) -> tuple:
        """
        Generate text using Gemini (primary) with OpenAI fallback.
        Returns (response_text, provider_used)
        """
        _refuse_when_spent()
        no_answer = True  # until a provider asked fails in another way
        ask_openai = self.openai_client is not None
        # Try Gemini first (primary)
        if self.gemini_client:
            try:
                result = await self._call_gemini(system_prompt, user_message, gemini_max_tokens)
                return result, "gemini"
            except Exception as e:
                logger.warning("Gemini failed, trying OpenAI: %s", _error_summary(e))
                no_answer = no_ai_answer(e)
                if ask_openai:
                    ask_openai = openai_may_follow(e)
                elif purpose:
                    log_no_provider_left(purpose, e)

        # Fallback to OpenAI
        if ask_openai:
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
        currency: str | None = None,
    ) -> dict:
        """Generate human-readable explanation for a price recommendation. currency: of all the prices, ISO 4217."""
        if not self.is_available():
            return self._fallback_pricing_explanation(product_name, current_price, suggested_price, factors, currency)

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
Current Price: {amount_text(current_price, currency)}
Suggested Price: {amount_text(suggested_price, currency)}
Change: {direction} by {amount_text(abs(price_change), currency)}"""

        if sentiment_score is not None:
            sentiment_label = (
                "positive" if sentiment_score > 0.2 else "negative" if sentiment_score < -0.2 else "neutral"
            )
            user_message += f"\nSocial Sentiment: {sentiment_label} ({sentiment_score:.2f})"
        if competitor_prices:
            avg_competitor = sum(competitor_prices) / len(competitor_prices)
            user_message += f"\nCompetitor Average: {amount_text(avg_competitor, currency)}"
        if factors:
            user_message += f"\nFactors considered: {', '.join(factors)}"

        try:
            result_text, provider = await self._generate(
                system_prompt, user_message, temperature=0.5, max_tokens=300, purpose="pricing.explanation"
            )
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
            return self._fallback_pricing_explanation(product_name, current_price, suggested_price, factors, currency)

    def _fallback_pricing_explanation(
        self,
        product_name: str,
        current_price: float,
        suggested_price: float,
        factors: list[str] | None,
        currency: str | None = None,
    ) -> dict:
        """Fallback when AI is unavailable."""
        price_change = suggested_price - current_price
        return {
            "explanation": f"Based on current market conditions, we recommend {'raising' if price_change > 0 else 'lowering'} the price to {amount_text(suggested_price, currency)}.",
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
        stream breaks off, also at GEMINI_TEXT_TOKENS, or ends without any text (a blocked answer).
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

        A failure, when the request is refused, or the stream breaks off or has no text, is logged as
        `failure_log` with the error's type and short status (never its message) and raised as
        GeminiStreamError, outside the except block so that it carries no cause or context. A
        stream the caller stops reading early is closed with it.
        """
        no_answer = None  # set by a failure
        cut_off = any_text = False
        try:
            async with aclosing(self._gemini_chunks(model, contents, gemini_text_config())) as chunks:
                async for chunk in chunks:
                    cut_off = cut_off or hit_output_limit(chunk)
                    if chunk.text:
                        any_text = any_text or not chunk.text.isspace()
                        yield chunk.text
            if cut_off or not any_text:
                raise UnusableAnswerError("The answer has no text or was cut off")
        except Exception as e:
            logger.error("%s: %s", failure_log, _error_summary(e))
            no_answer = no_ai_answer(e)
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
        SDK. Raises GeminiStreamError (fixed text) when the request fails or the stream breaks off,
        also at GEMINI_TEXT_TOKENS, or ends without any text.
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
        timeout: float | None = None,
    ) -> Any:
        """Send one Gemini request with the SDK's own config (tools, response schema, thinking level).

        The shared entry point for Gemini calls that need more than text in and text out.
        Returns the SDK response unchanged. There is no OpenAI fallback: tools, schemas and
        thinking have no equivalent there. The config has to hold an output limit and a thinking level
        that fit the purpose (BUG-710; see GEMINI_TEXT_TOKENS), and the caller has to notice an answer
        that was cut off (hit_output_limit). The answer must come within the config's own time limit
        (http_options.timeout, in milliseconds), else within `timeout` seconds, else within
        GEMINI_REQUEST_SECONDS: TimeoutError after that. Raises GeminiUnavailableError when Gemini
        is not configured on the google-genai SDK. An SDK error is logged by type only (never its
        message, which can quote the prompt) and re-raised.
        """
        if not self.supports_gemini_config():
            raise GeminiUnavailableError("Gemini is not configured with the google-genai SDK")
        model_name = model or self.gemini_model_name
        logger.debug("Gemini request: purpose=%s model=%s", purpose, model_name)
        try:
            return await self._ask_gemini(model_name, contents, config, timeout or GEMINI_REQUEST_SECONDS)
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
        gemini_max_tokens: int = GEMINI_TEXT_TOKENS,
        purpose: str = "",
    ) -> tuple[str, str]:
        """Plain text in, plain text out: Gemini first, OpenAI (OPENAI_MODEL) when Gemini fails.

        The shared entry point for callers outside this module that want text with the app's
        provider order. Returns (text, provider), provider "gemini" or "openai". Gemini gets the
        system prompt and the message as one prompt, a time limit, GEMINI_TEXT_THINKING_LEVEL and
        gemini_max_tokens, which counts its thinking too; temperature and max_tokens apply to the
        OpenAI fallback. After an answer of Gemini's that cannot be used, OpenAI is a second call of
        the user's AI budget (openai_may_follow). Raises ValueError when no provider is configured or
        every provider failed. Provider errors are logged by type and short status only. A caller that
        hides the failure names its `purpose`: Sentry hears of an outage then (log_no_provider_left).
        """
        return await self._generate(
            system_prompt,
            user_message,
            temperature=temperature,
            max_tokens=max_tokens,
            gemini_max_tokens=gemini_max_tokens,
            purpose=purpose,
        )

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
        look for thoughts). There is no OpenAI fallback. The config has to hold an output limit and a
        thinking level (see generate_content_with_config). Raises GeminiUnavailableError when
        Gemini is not configured on the google-genai SDK. An SDK error, when the request fails
        or when the stream breaks off, and the TimeoutError of a stream that took too long (see
        _gemini_chunks) are logged by type only and re-raised, and so is the UnusableAnswerError of an
        answer that was cut off at the output limit. A stream the caller stops reading early is closed
        with it.
        """
        if not self.supports_gemini_config():
            raise GeminiUnavailableError("Gemini is not configured with the google-genai SDK")
        model_name = model or self.gemini_model_name
        logger.debug("Gemini stream: purpose=%s model=%s", purpose, model_name)
        cut_off = False
        try:
            async with aclosing(self._gemini_chunks(model_name, contents, config)) as chunks:
                async for chunk in chunks:
                    cut_off = cut_off or hit_output_limit(chunk)
                    yield chunk
            if cut_off:
                raise UnusableAnswerError("The answer was cut off")
        except Exception as exc:
            logger.warning(
                "Gemini stream failed: purpose=%s model=%s error=%s", purpose, model_name, type(exc).__name__
            )
            raise

    async def generate_openai_chat(
        self,
        messages: list[dict[str, str]],
        *,
        temperature: float = 0.7,
        max_tokens: int = 800,
        timeout: float | None = None,
        max_retries: int | None = None,
        purpose: str = "",
        cut_off_note: str = "",
    ) -> str | None:
        """Send one chat-completions request to the OpenAI fallback model (OPENAI_MODEL), with no Gemini attempt.

        cut_off_note is for a caller that shows the text: it is added to one that was cut off at max_tokens.

        For callers that run their own provider order: a chat whose history goes as messages,
        or a caller that handles rate limits itself. Returns the message content unchanged (None
        when the model sent no text). timeout (seconds, for each try) is sent only when given:
        openai reads timeout=None as no timeout at all, so the client's own default applies
        otherwise. max_retries is how often a request that failed or timed out is sent again,
        when not as often as the client does (OPENAI_MORE_TRIES). Raises OpenAIUnavailableError
        when no OpenAI client is configured. An SDK error (rate limits included) is logged by type
        and short status only and re-raised unchanged, as is the TimeoutError of _ask_openai.
        """
        if self.openai_client is None:
            raise OpenAIUnavailableError("OpenAI is not configured")
        options = _openai_options(temperature, max_tokens)
        if timeout is not None:
            options["timeout"] = timeout
        try:
            response = await self._ask_openai(messages, options, max_retries)
        except Exception as exc:
            logger.warning("OpenAI request failed: purpose=%s error=%s", purpose, _error_summary(exc))
            raise
        answer = response.choices[0]
        text = answer.message.content
        return text + cut_off_note if text and cut_off_note and answer.finish_reason == "length" else text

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
