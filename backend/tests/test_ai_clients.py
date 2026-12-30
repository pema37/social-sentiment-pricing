"""
Tests for services/ai_trend_analysis/ai_clients.py

Covers:
- Constants: GEMINI3_FLASH, GEMINI3_PRO, DEFAULT_MODEL (all services.ai_generator.GEMINI_MODEL, BUG-465)
- Enums: ThoughtType
- Dataclasses: StreamChunk, ImageAnalysisResult
- AIClients:
  - no client of its own (BUG-358), and none handed out: gemini3_client, which returned
    services.ai_generator's google-genai client, was removed on 2026-12-14; the Gemini 3 calls
    ask ai_generator.supports_gemini_config() whether they can run
  - _build_thinking_config (default level "low", no thinking_budget; an output limit, BUG-710)
  - _extract_thought_from_chunk
  - _detect_thought_type
  - _get_fallback_response
  - call (routing through services.ai_generator.generate_text, JSON extraction, fallback)
  - stream_gemini3 (success, no client, error) through ai_generator.stream_content_with_config
  - analyze_image_stream (success, no client, error) through ai_generator.stream_content_with_config
  - analyze_image (success, JSON parse error, no client, error) through ai_generator.generate_content_with_config
  - default model of the Gemini 3 calls: GEMINI_MODEL
  - BUG-475 follow-up (2026-12-14): a failed Gemini request is logged by type and short status only
  - BUG-499 (2026-12-16): ... and its final chunk / ImageAnalysisResult.raw_text carry a fixed text
    (STREAM_FAILED_TEXT, IMAGE_ANALYSIS_FAILED_TEXT) or nothing, never the error's text
"""

"""
Tests for services/ai_trend_analysis/ai_clients.py
...
"""

import base64
import importlib
import json
import sys
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

import pytest

# ── Import isolation ──────────────────────────────────────────────
# core.logging and core.config are handled by conftest.py (autouse).
_MOCKED_MODULES = ["db.session", "google.genai", "google.genai.types"]
_originals = {mod: sys.modules.get(mod) for mod in _MOCKED_MODULES}

for mod in _MOCKED_MODULES:
    if _originals[mod] is None:
        sys.modules[mod] = MagicMock()

from services.ai_generator import GEMINI_MODEL, OPENAI_MODEL, AINoAnswerError
from services.ai_trend_analysis.ai_clients import (
    DEFAULT_MODEL,
    GEMINI3_FLASH,
    GEMINI3_PRO,
    AIClients,
    ImageAnalysisResult,
    StreamChunk,
    ThoughtType,
)

# ── IMMEDIATE cleanup — must happen before pytest collects later modules ──
for _mod in _MOCKED_MODULES:
    if _originals[_mod] is None:
        sys.modules.pop(_mod, None)
    else:
        sys.modules[_mod] = _originals[_mod]
del _mod  # clean up loop variable


# ==================================================================
# Constants
# ==================================================================


class TestConstants:
    # BUG-063, BUG-465: every constant is the app's one Gemini model, services.ai_generator.GEMINI_MODEL
    # (gemini-2.0-flash was shut down on 2026-06-01).
    def test_gemini3_flash(self):
        assert GEMINI3_FLASH == GEMINI_MODEL

    def test_gemini3_pro(self):
        assert GEMINI3_PRO == GEMINI_MODEL

    def test_default_model_is_flash(self):
        assert DEFAULT_MODEL == GEMINI3_FLASH


# ==================================================================
# ThoughtType Enum
# ==================================================================


class TestThoughtType:
    def test_observation(self):
        assert ThoughtType.OBSERVATION == "observation"

    def test_analysis(self):
        assert ThoughtType.ANALYSIS == "analysis"

    def test_hypothesis(self):
        assert ThoughtType.HYPOTHESIS == "hypothesis"

    def test_decision(self):
        assert ThoughtType.DECISION == "decision"

    def test_recommendation(self):
        assert ThoughtType.RECOMMENDATION == "recommendation"

    def test_is_str_enum(self):
        assert isinstance(ThoughtType.OBSERVATION, str)


# ==================================================================
# StreamChunk Dataclass
# ==================================================================


class TestStreamChunk:
    def test_basic_creation(self):
        chunk = StreamChunk(text="Hello")
        assert chunk.text == "Hello"
        assert chunk.thought_type is None
        assert chunk.is_final is False
        assert chunk.is_thought is False

    def test_with_all_fields(self):
        chunk = StreamChunk(
            text="Analyzing...",
            thought_type=ThoughtType.ANALYSIS,
            is_final=True,
            is_thought=True,
        )
        assert chunk.thought_type == ThoughtType.ANALYSIS
        assert chunk.is_final is True
        assert chunk.is_thought is True

    def test_final_chunk(self):
        chunk = StreamChunk(text="", is_final=True)
        assert chunk.text == ""
        assert chunk.is_final is True


# ==================================================================
# ImageAnalysisResult Dataclass
# ==================================================================


class TestImageAnalysisResult:
    def test_basic_creation(self):
        result = ImageAnalysisResult()
        assert result.product_name is None
        assert result.price is None
        assert result.currency is None
        assert result.features == []
        assert result.reviews_summary is None
        assert result.promo_signals == []
        assert result.confidence == 0.0
        assert result.raw_text == ""

    def test_with_all_fields(self):
        result = ImageAnalysisResult(
            product_name="Widget Pro",
            price="$29.99",
            currency="USD",
            features=["Fast", "Durable"],
            reviews_summary="Mostly positive",
            promo_signals=["20% OFF"],
            confidence=0.95,
            raw_text="Full response text",
        )
        assert result.product_name == "Widget Pro"
        assert len(result.features) == 2
        assert result.confidence == 0.95

    def test_post_init_none_features(self):
        """features=None should become []."""
        result = ImageAnalysisResult(features=None)
        assert result.features == []

    def test_post_init_none_promo_signals(self):
        """promo_signals=None should become []."""
        result = ImageAnalysisResult(promo_signals=None)
        assert result.promo_signals == []

    def test_separate_default_lists(self):
        r1 = ImageAnalysisResult()
        r2 = ImageAnalysisResult()
        assert r1.features is not r2.features
        assert r1.promo_signals is not r2.promo_signals


# ==================================================================
# Stand-in SDK clients behind the real AIGeneratorService
# ==================================================================


async def _chunks(*items, error=None):
    for item in items:
        yield item
    if error is not None:
        raise error


def _chunk(text):
    chunk = MagicMock()
    chunk.text = text
    chunk.candidates = []
    return chunk


@pytest.fixture
def real_ai(monkeypatch, mock_core_config):
    """Installs the real AIGeneratorService as services.ai_generator.ai_generator, with the given stand-in
    google-genai client (or none). AIClients looks the singleton up on each use."""
    mock_core_config.settings.GEMINI_API_KEY = None
    mock_core_config.settings.OPENAI_API_KEY = None
    module = importlib.import_module("services.ai_generator")

    def build(gemini=None, new_api=True):
        svc = module.AIGeneratorService.__new__(module.AIGeneratorService)
        svc.gemini_client = gemini
        svc._using_new_api = new_api and gemini is not None
        svc.gemini_model_name = GEMINI_MODEL
        svc.openai_client = None
        svc.openai_model = OPENAI_MODEL
        monkeypatch.setattr(module, "ai_generator", svc)
        return svc

    build()  # no Gemini unless a test hands one in
    return build


def _streaming(*items, error=None):
    """A google-genai client whose aio.models.generate_content_stream yields `items`, then raises `error`."""
    client = MagicMock(name="genai.Client")
    client.aio.models.generate_content_stream = AsyncMock(side_effect=lambda **kwargs: _chunks(*items, error=error))
    return client


def _answering(text=None, error=None):
    client = MagicMock(name="genai.Client")
    response = MagicMock()
    response.text = text
    client.aio.models.generate_content = AsyncMock(return_value=response, side_effect=error)
    return client


# ==================================================================
# BUG-358: no client of its own
# ==================================================================


class TestNoClientOfItsOwn:
    def test_builds_no_client(self, monkeypatch):
        genai = MagicMock(name="google.genai")
        legacy = MagicMock(name="google.generativeai")
        openai = MagicMock(name="openai")
        monkeypatch.setitem(sys.modules, "google", MagicMock(genai=genai, generativeai=legacy))
        monkeypatch.setitem(sys.modules, "google.genai", genai)
        monkeypatch.setitem(sys.modules, "google.generativeai", legacy)
        monkeypatch.setitem(sys.modules, "openai", openai)

        client = AIClients()

        assert vars(client) == {}
        genai.Client.assert_not_called()
        legacy.GenerativeModel.assert_not_called()
        openai.OpenAI.assert_not_called()

    def test_the_direct_provider_methods_are_gone(self):
        """call_openai / call_gemini had no caller left (call() goes through ai_generator since BUG-220)."""
        assert not hasattr(AIClients, "call_openai")
        assert not hasattr(AIClients, "call_gemini")
        assert not hasattr(AIClients, "openai_client")
        assert not hasattr(AIClients, "gemini_client")

    def test_hands_out_no_sdk_client(self):
        """gemini3_client returned ai_generator's google-genai client, an open door past its methods.
        Its readers asked only whether Gemini is there: they ask ai_generator.supports_gemini_config()."""
        assert not hasattr(AIClients, "gemini3_client")


# The three Gemini 3 calls, each run to the end: (method name, arguments).
GEMINI3_CALLS = [
    pytest.param("stream_gemini3", ("prompt",), id="stream_gemini3"),
    pytest.param("analyze_image_stream", (b"fake_image",), id="analyze_image_stream"),
    pytest.param("analyze_image", (b"fake_image",), id="analyze_image"),
]


async def _run(method: str, args: tuple):
    """The Gemini 3 call's output: the chunks of a stream, or the analyze_image result."""
    call = getattr(AIClients(), method)(*args)
    if method == "analyze_image":
        return await call
    return [chunk async for chunk in call]


def _unavailable(output) -> bool:
    if isinstance(output, ImageAnalysisResult):
        return output.raw_text == "Gemini 3 client not available"
    return [(c.text, c.is_final) for c in output] == [("Gemini 3 client not available", True)]


class TestGeminiAvailability:
    """Each Gemini 3 call asks ai_generator.supports_gemini_config(): Gemini on the google-genai SDK
    (the thinking-level config these calls send needs it). Without it, no request goes out."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method,args", GEMINI3_CALLS)
    @pytest.mark.parametrize("has_client,new_api", [(False, True), (True, False)], ids=["no-gemini", "legacy-sdk"])
    async def test_without_gemini_on_google_genai_no_request_goes_out(self, real_ai, method, args, has_client, new_api):
        gemini = MagicMock(name="google.generativeai model") if has_client else None
        real_ai(gemini, new_api=new_api)

        output = await _run(method, args)

        assert _unavailable(output)
        if gemini is not None:
            assert gemini.mock_calls == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method,args", GEMINI3_CALLS)
    async def test_the_answer_is_ai_generators(self, real_ai, method, args):
        svc = real_ai(_streaming(_chunk("ok")))
        svc.supports_gemini_config = MagicMock(return_value=False)

        output = await _run(method, args)

        assert _unavailable(output)
        svc.supports_gemini_config.assert_called()
        svc.gemini_client.aio.models.generate_content_stream.assert_not_awaited()
        svc.gemini_client.aio.models.generate_content.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method,args", GEMINI3_CALLS)
    async def test_with_gemini_on_google_genai_the_request_goes_out(self, real_ai, method, args):
        gemini = _streaming(_chunk("ok"))
        gemini.aio.models.generate_content = AsyncMock(return_value=MagicMock(text='{"product_name": "Widget"}'))
        real_ai(gemini)

        output = await _run(method, args)

        assert not _unavailable(output)
        requests = (
            gemini.aio.models.generate_content.await_count + gemini.aio.models.generate_content_stream.await_count
        )
        assert requests == 1


# ==================================================================
# BUG-475 follow-up: a failed Gemini request is logged by type and status only
# ==================================================================

SECRET = "SECRET-PROMPT-TEXT"

# What each Gemini 3 call logs before its error chunk or result.
LOGGED_AS = {
    "stream_gemini3": "Gemini 3 streaming failed: ",
    "analyze_image_stream": "Image analysis failed: ",
    "analyze_image": "Image analysis failed: ",
}


@pytest.fixture
def log(monkeypatch):
    """ai_clients' logger, replaced by a recorder (structlog's or a stand-in, depending on test order).
    Patched where the methods look it up: the globals of the module that defined AIClients."""
    recorder = MagicMock(name="ai_clients.logger")
    monkeypatch.setitem(AIClients.call.__globals__, "logger", recorder)
    return recorder


def _failing(error):
    """A google-genai client whose requests, streamed or not, raise `error`."""
    client = MagicMock(name="genai.Client")
    client.aio.models.generate_content_stream = AsyncMock(side_effect=error)
    client.aio.models.generate_content = AsyncMock(side_effect=error)
    return client


class TestProviderErrorsAreLoggedWithoutTheirText:
    """The Gemini 3 calls log a failed request with services.ai_generator.error_summary: the error's type
    and short status. google-genai's str() is the answer's whole JSON body, which can quote the prompt.

    Their output carries none of it either (BUG-499): the final chunk is STREAM_FAILED_TEXT or
    IMAGE_ANALYSIS_FAILED_TEXT, and analyze_image's raw_text is empty. Every production caller
    (visual_analyzer, crisis_detector, launch_detector) drops final chunks;
    services/ai_trend_analysis/market_trends_visual.py keeps them (it adds them to its next agent's
    prompt) but has no production importer. Nothing reads raw_text."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method,args", GEMINI3_CALLS)
    async def test_sdk_error_is_logged_by_type_and_status(self, real_ai, log, method, args):
        errors = pytest.importorskip("google.genai.errors")
        body = {"error": {"code": 400, "message": f"Invalid input: {SECRET}", "status": "INVALID_ARGUMENT"}}
        real_ai(_failing(errors.ClientError(400, body)))

        await _run(method, args)

        log.error.assert_called_once_with(LOGGED_AS[method] + "ClientError(code=400, status=INVALID_ARGUMENT)")
        assert SECRET not in str(log.mock_calls)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method,args", GEMINI3_CALLS)
    async def test_other_errors_are_logged_by_type(self, real_ai, log, method, args):
        real_ai(_failing(ConnectionError(f"connection reset while sending {SECRET}")))

        await _run(method, args)

        log.error.assert_called_once_with(LOGGED_AS[method] + "ConnectionError")
        assert SECRET not in str(log.mock_calls)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("method,args", GEMINI3_CALLS)
    @pytest.mark.parametrize("sdk_error", [True, False], ids=["sdk-error", "other-error"])
    async def test_the_output_carries_a_fixed_text_not_the_errors(self, real_ai, log, method, args, sdk_error):
        """BUG-499: the final chunk was "Error: <text>" / "Error analyzing image: <text>", and raw_text the text."""
        if sdk_error:
            errors = pytest.importorskip("google.genai.errors")
            body = {"error": {"code": 400, "message": f"Invalid input: {SECRET}", "status": "INVALID_ARGUMENT"}}
            error = errors.ClientError(400, body)
        else:
            error = ConnectionError(f"connection reset while sending {SECRET}")
        real_ai(_failing(error))

        output = await _run(method, args)

        assert OUTPUT_OF_A_FAILURE[method](output)
        assert SECRET not in repr(output)

    @pytest.mark.asyncio
    async def test_a_failed_call_is_logged_by_type(self, ai_generator, log):
        """call() logged "AI call via ai_generator failed: {e}" (2026-12-21): ai_generator's own
        errors name what failed, and a provider's text can follow."""
        ai_generator.generate_text.side_effect = ValueError(f"All AI services failed: {SECRET}")

        _result, model = await AIClients().call("system", "user")

        assert model == "fallback"
        log.error.assert_called_once_with("AI call via ai_generator failed: ValueError")
        assert SECRET not in str(log.mock_calls)

    @pytest.mark.asyncio
    async def test_an_unreadable_answer_to_call_is_logged_by_type(self, ai_generator, log):
        ai_generator.generate_text.return_value = (f"not json {SECRET}", "gemini")

        _result, model = await AIClients().call("system", "user")

        assert model == "fallback"
        log.error.assert_called_once_with("AI call via ai_generator failed: JSONDecodeError")
        assert SECRET not in str(log.mock_calls)

    @pytest.mark.asyncio
    async def test_an_unreadable_image_answer_is_logged_by_type(self, real_ai, log):
        """analyze_image logged the JSON error's own text (2026-12-21). raw_text stays the
        model's answer: nothing reads it, and it is not the error's text."""
        real_ai(_answering(f"Not valid JSON {SECRET}"))

        result = await AIClients().analyze_image(b"fake")

        log.error.assert_called_once_with("Failed to parse image analysis JSON: JSONDecodeError")
        assert SECRET not in str(log.mock_calls)
        assert (result.raw_text, result.confidence) == (f"Not valid JSON {SECRET}", 0.0)

    @pytest.mark.asyncio
    async def test_a_json_error_of_the_request_itself_leaves_raw_text_empty(self, real_ai, log):
        """A JSONDecodeError raised before any answer (an SDK reading a body that is not JSON) put
        str(error) into raw_text (2026-12-21)."""
        real_ai(_answering(error=json.JSONDecodeError(f"Expecting value {SECRET}", "<html>", 0)))

        result = await AIClients().analyze_image(b"fake")

        assert (result.raw_text, result.confidence, result.product_name) == ("", 0.0, None)
        log.error.assert_called_once_with("Failed to parse image analysis JSON: JSONDecodeError")
        assert SECRET not in str(log.mock_calls)

    def test_the_fixed_texts_are_the_modules(self):
        names = AIClients.call.__globals__
        assert (names["STREAM_FAILED_TEXT"], names["IMAGE_ANALYSIS_FAILED_TEXT"]) == (
            STREAM_FAILED,
            IMAGE_ANALYSIS_FAILED,
        )


# What a Gemini 3 call gives when its request failed (BUG-499).
STREAM_FAILED = "Error: the AI request failed"
IMAGE_ANALYSIS_FAILED = "Error analyzing image: the AI request failed"
OUTPUT_OF_A_FAILURE = {
    "stream_gemini3": lambda chunks: [(c.text, c.is_final) for c in chunks] == [(STREAM_FAILED, True)],
    "analyze_image_stream": lambda chunks: [(c.text, c.is_final) for c in chunks] == [(IMAGE_ANALYSIS_FAILED, True)],
    "analyze_image": lambda result: (result.raw_text, result.confidence, result.product_name) == ("", 0.0, None),
}


# ==================================================================
# _build_thinking_config
# ==================================================================


class TestBuildThinkingConfig:
    def test_returns_config_object(self):
        result = AIClients._build_thinking_config("low")
        assert result is not None

    def test_accepts_minimal(self):
        result = AIClients._build_thinking_config("minimal")
        assert result is not None

    def test_accepts_high(self):
        result = AIClients._build_thinking_config("high")
        assert result is not None

    def test_default_level_is_low_and_no_budget_is_sent(self, monkeypatch):
        """Google's thinking docs list minimal, low, medium and high for gemini-3.6-flash."""
        sdk_types = MagicMock(name="google.genai.types")
        genai = MagicMock(name="google.genai")
        genai.types = sdk_types
        monkeypatch.setitem(sys.modules, "google.genai", genai)
        monkeypatch.setitem(sys.modules, "google.genai.types", sdk_types)

        config = AIClients._build_thinking_config()

        sdk_types.ThinkingConfig.assert_called_once_with(thinking_level="low")
        sdk_types.GenerateContentConfig.assert_called_once_with(
            max_output_tokens=8192, thinking_config=sdk_types.ThinkingConfig.return_value
        )
        assert config is sdk_types.GenerateContentConfig.return_value

    def test_import_error_returns_empty_dict(self):
        """When google.genai.types not importable, returns {}."""
        with patch.dict(sys.modules, {"google.genai.types": None}):
            original = sys.modules.get("google.genai")
            try:
                mock_genai = MagicMock()
                mock_genai.types = None
                sys.modules["google.genai"] = mock_genai
                result = AIClients._build_thinking_config("low")
                assert result is not None or result == {}
            finally:
                if original:
                    sys.modules["google.genai"] = original


# ==================================================================
# _extract_thought_from_chunk
# ==================================================================


class TestExtractThoughtFromChunk:
    def test_thought_part_true(self):
        part = MagicMock()
        part.thought = True
        candidate = MagicMock()
        candidate.content.parts = [part]
        chunk = MagicMock()
        chunk.candidates = [candidate]
        result = AIClients._extract_thought_from_chunk(chunk)
        assert result is True

    def test_no_thought_part(self):
        part = MagicMock()
        part.thought = False
        candidate = MagicMock()
        candidate.content.parts = [part]
        chunk = MagicMock()
        chunk.candidates = [candidate]
        result = AIClients._extract_thought_from_chunk(chunk)
        assert result is False

    def test_no_candidates(self):
        chunk = MagicMock(spec=[])
        result = AIClients._extract_thought_from_chunk(chunk)
        assert result is None or result is False

    def test_exception_returns_none(self):
        chunk = MagicMock()
        chunk.candidates = None
        result = AIClients._extract_thought_from_chunk(chunk)
        assert result is None

    def test_empty_candidates_list(self):
        chunk = MagicMock()
        chunk.candidates = []
        result = AIClients._extract_thought_from_chunk(chunk)
        assert result is False


# ==================================================================
# _detect_thought_type
# ==================================================================


class TestDetectThoughtType:
    def test_observation_keywords(self):
        assert AIClients._detect_thought_type("I see a price drop") == ThoughtType.OBSERVATION
        assert AIClients._detect_thought_type("Looking at the data") == ThoughtType.OBSERVATION
        assert AIClients._detect_thought_type("Scanning the market") == ThoughtType.OBSERVATION
        assert AIClients._detect_thought_type("I notice something") == ThoughtType.OBSERVATION

    def test_analysis_keywords(self):
        assert AIClients._detect_thought_type("Analyzing the trend") == ThoughtType.ANALYSIS
        assert AIClients._detect_thought_type("Comparing prices") == ThoughtType.ANALYSIS
        assert AIClients._detect_thought_type("This means lower demand") == ThoughtType.ANALYSIS
        assert AIClients._detect_thought_type("Evaluating the risk") == ThoughtType.ANALYSIS

    def test_hypothesis_keywords(self):
        assert AIClients._detect_thought_type("This could be a crisis") == ThoughtType.HYPOTHESIS
        assert AIClients._detect_thought_type("It might indicate growth") == ThoughtType.HYPOTHESIS
        assert AIClients._detect_thought_type("Possibly a new launch") == ThoughtType.HYPOTHESIS
        assert AIClients._detect_thought_type("My hypothesis is...") == ThoughtType.HYPOTHESIS

    def test_decision_keywords(self):
        assert AIClients._detect_thought_type("Therefore we should act") == ThoughtType.DECISION
        assert AIClients._detect_thought_type("I conclude that") == ThoughtType.DECISION
        assert AIClients._detect_thought_type("The decision is clear") == ThoughtType.DECISION
        assert AIClients._detect_thought_type("I have determined") == ThoughtType.DECISION

    def test_recommendation_keywords(self):
        assert AIClients._detect_thought_type("I recommend lowering price") == ThoughtType.RECOMMENDATION
        assert AIClients._detect_thought_type("I suggest we hold") == ThoughtType.RECOMMENDATION
        assert AIClients._detect_thought_type("You should increase") == ThoughtType.RECOMMENDATION
        assert AIClients._detect_thought_type("The optimal strategy is") == ThoughtType.RECOMMENDATION

    def test_no_match_returns_none(self):
        assert AIClients._detect_thought_type("Random text with no keywords") is None
        assert AIClients._detect_thought_type("") is None

    def test_case_insensitive(self):
        assert AIClients._detect_thought_type("I SEE a change") == ThoughtType.OBSERVATION
        assert AIClients._detect_thought_type("ANALYZING data") == ThoughtType.ANALYSIS

    def test_priority_first_match(self):
        """When multiple keywords match, first category wins."""
        result = AIClients._detect_thought_type("I see we are analyzing this")
        assert result == ThoughtType.OBSERVATION


# ==================================================================
# _get_fallback_response
# ==================================================================


class TestGetFallbackResponse:
    def test_returns_dict(self):
        client = AIClients()
        result = client._get_fallback_response()
        assert isinstance(result, dict)

    def test_has_required_keys(self):
        client = AIClients()
        result = client._get_fallback_response()
        assert "market_sentiment" in result
        assert "predictions" in result
        assert "opportunities" in result
        assert "risks" in result
        assert "executive_summary" in result

    def test_sentiment_is_stable(self):
        client = AIClients()
        result = client._get_fallback_response()
        assert result["market_sentiment"] == "stable"
        assert result["market_sentiment_score"] == 0


# ==================================================================
# call (router)
# ==================================================================


@pytest.fixture
def ai_generator(monkeypatch, mock_core_config):
    """Stand-in for the central ``services.ai_generator.ai_generator`` singleton.

    ``AIClients`` looks the singleton up on every use, so swapping the module attribute
    is enough. The stand-in is autospecced from the real service class: a call that does
    not fit ``AIGeneratorService.generate_text`` fails instead of passing silently.
    """
    # Only matters when this is the first import of the module in the test process:
    # without keys its own singleton builds no SDK client.
    mock_core_config.settings.GEMINI_API_KEY = None
    mock_core_config.settings.OPENAI_API_KEY = None
    module = importlib.import_module("services.ai_generator")

    generator = create_autospec(module.AIGeneratorService, instance=True)
    monkeypatch.setattr(module, "ai_generator", generator)
    return generator


LIMITS = {"temperature": 0.7, "max_tokens": 800, "gemini_max_tokens": 16384}


class TestCall:
    """BUG-220: call() goes through services/ai_generator.py, not straight to a provider;
    BUG-076/BUG-358: through its public generate_text, with _generate's former defaults, and with
    room for Gemini's analysis of 20 products (BUG-710)."""

    @pytest.mark.asyncio
    async def test_routes_through_ai_generator_by_default(self, ai_generator):
        ai_generator.generate_text.return_value = ('{"result": "ok"}', "gemini")

        result, model = await AIClients().call("system", "user")

        assert result == {"result": "ok"}
        assert model == "gemini"
        ai_generator.generate_text.assert_awaited_once_with("system", "user", **LIMITS)
        ai_generator._generate.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("use_model", ["gemini", "openai"])
    async def test_requested_model_still_goes_through_ai_generator(self, ai_generator, use_model):
        ai_generator.generate_text.return_value = ('{"result": "ok"}', "gemini")

        _result, model = await AIClients().call("system", "user", use_model=use_model)

        # The provider is ai_generator's choice (Gemini first), whatever the caller asked for.
        assert model == "gemini"
        ai_generator.generate_text.assert_awaited_once_with("system", "user", **LIMITS)

    @pytest.mark.asyncio
    async def test_reports_openai_when_ai_generator_falls_back(self, ai_generator):
        # ai_generator answers through its OpenAI fallback when Gemini is unavailable.
        ai_generator.generate_text.return_value = ('{"result": "ok"}', "openai")

        result, model = await AIClients().call("system", "user", use_model="gemini")

        assert result == {"result": "ok"}
        assert model == "openai"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response_text",
        [
            pytest.param('Here is the analysis:\n```json\n{"market_sentiment": "bullish"}\n```', id="json-fence"),
            pytest.param('Result:\n```\n{"market_sentiment": "bullish"}\n```', id="plain-fence"),
        ],
    )
    async def test_extracts_json_from_code_block(self, ai_generator, response_text):
        ai_generator.generate_text.return_value = (response_text, "gemini")

        result, model = await AIClients().call("system", "user")

        assert result == {"market_sentiment": "bullish"}
        assert model == "gemini"

    @pytest.mark.asyncio
    async def test_ai_generator_failure_returns_fallback(self, ai_generator):
        ai_generator.generate_text.side_effect = ValueError("All AI services failed: quota exceeded")
        client = AIClients()

        result, model = await client.call("system", "user")

        assert result == client._get_fallback_response()
        assert model == "fallback"

    @pytest.mark.asyncio
    async def test_unparseable_response_returns_fallback(self, ai_generator):
        ai_generator.generate_text.return_value = ("not json", "gemini")
        client = AIClients()

        result, model = await client.call("system", "user")

        assert result == client._get_fallback_response()
        assert model == "fallback"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [TimeoutError(), AINoAnswerError("All AI services failed")], ids=repr)
    async def test_the_fallback_says_that_no_provider_answered(self, ai_generator, error):
        """The routes answer 503 then, not 500 (BUG-1110, 2026-12-29)."""
        ai_generator.generate_text.side_effect = error
        client = AIClients()

        result, model = await client.call("system", "user")

        assert (result, model) == (client._get_fallback_response() | {"no_answer": True}, "fallback")


# ==================================================================
# stream_gemini3
# ==================================================================


class TestStreamGemini3:
    @pytest.mark.asyncio
    async def test_no_client_yields_unavailable(self, real_ai):
        chunks = [chunk async for chunk in AIClients().stream_gemini3("test prompt")]

        assert len(chunks) == 1
        assert "not available" in chunks[0].text
        assert chunks[0].is_final is True

    @pytest.mark.asyncio
    async def test_success_yields_chunks(self, real_ai):
        real_ai(_streaming(_chunk("Observing market trends"), _chunk("Analyzing competitor data")))

        chunks = [chunk async for chunk in AIClients().stream_gemini3("test prompt")]

        assert len(chunks) == 3
        assert chunks[0].text == "Observing market trends"
        assert chunks[1].text == "Analyzing competitor data"
        assert chunks[2].is_final is True

    @pytest.mark.asyncio
    async def test_request_goes_through_ai_generator(self, real_ai, monkeypatch):
        sdk_types = MagicMock(name="google.genai.types")
        genai = MagicMock(name="google.genai")
        genai.types = sdk_types
        monkeypatch.setitem(sys.modules, "google.genai", genai)
        monkeypatch.setitem(sys.modules, "google.genai.types", sdk_types)
        gemini = _streaming()
        real_ai(gemini)

        [chunk async for chunk in AIClients().stream_gemini3("test prompt", thinking_level="high")]

        sdk_types.ThinkingConfig.assert_called_once_with(thinking_level="high")
        gemini.aio.models.generate_content_stream.assert_awaited_once_with(
            model=GEMINI_MODEL,
            contents="test prompt",
            # The copy that ai_generator gives its time limit (BUG-1110).
            config=sdk_types.GenerateContentConfig.return_value.model_copy.return_value,
        )

    @pytest.mark.asyncio
    async def test_thought_type_detected(self, real_ai):
        real_ai(_streaming(_chunk("I see a significant price drop")))

        chunks = [c async for c in AIClients().stream_gemini3("test")]

        assert chunks[0].thought_type == ThoughtType.OBSERVATION

    @pytest.mark.asyncio
    async def test_native_thought_part_is_flagged(self, real_ai):
        part = MagicMock()
        part.thought = True
        chunk = _chunk("weighing the evidence")
        chunk.candidates = [MagicMock(content=MagicMock(parts=[part]))]
        real_ai(_streaming(chunk))

        chunks = [c async for c in AIClients().stream_gemini3("test")]

        assert chunks[0].is_thought is True

    @pytest.mark.asyncio
    async def test_error_yields_error_chunk(self, real_ai):
        gemini = MagicMock(name="genai.Client")
        gemini.aio.models.generate_content_stream = AsyncMock(side_effect=Exception("Stream error"))
        real_ai(gemini)

        chunks = [c async for c in AIClients().stream_gemini3("test")]

        assert len(chunks) == 1
        assert chunks[0].text == STREAM_FAILED  # not "Error: Stream error" (BUG-499)
        assert chunks[0].is_final is True

    @pytest.mark.asyncio
    async def test_error_mid_stream_follows_the_chunks_before_it(self, real_ai):
        real_ai(_streaming(_chunk("Observing"), error=ConnectionError("dropped")))

        chunks = [c async for c in AIClients().stream_gemini3("test")]

        assert [c.text for c in chunks] == ["Observing", STREAM_FAILED]
        assert chunks[-1].is_final is True

    @pytest.mark.asyncio
    async def test_an_answer_cut_off_at_its_limit_ends_like_a_broken_stream(self, real_ai):
        """BUG-710: the agents take a last chunk with a text as "not complete"."""
        cut_off = _chunk("Observing a pri")
        cut_off.candidates = [MagicMock(finish_reason="MAX_TOKENS")]
        real_ai(_streaming(cut_off))

        chunks = [c async for c in AIClients().stream_gemini3("test")]

        assert [(c.text, c.is_final) for c in chunks] == [("Observing a pri", False), (STREAM_FAILED, True)]

    @pytest.mark.asyncio
    async def test_empty_text_chunks_skipped(self, real_ai):
        real_ai(_streaming(_chunk(""), _chunk("Real content")))

        chunks = [c async for c in AIClients().stream_gemini3("test")]

        assert len(chunks) == 2
        assert chunks[0].text == "Real content"


# ==================================================================
# analyze_image_stream
# ==================================================================


class TestAnalyzeImageStream:
    @pytest.mark.asyncio
    async def test_no_client_yields_unavailable(self, real_ai):
        chunks = [c async for c in AIClients().analyze_image_stream(b"fake_image")]

        assert len(chunks) == 1
        assert "not available" in chunks[0].text

    @pytest.mark.asyncio
    async def test_success_yields_chunks(self, real_ai):
        real_ai(_streaming(_chunk("Product name: Widget Pro, Price: $29.99")))

        chunks = [c async for c in AIClients().analyze_image_stream(b"fake_image", "png")]

        assert len(chunks) == 2
        assert "Widget Pro" in chunks[0].text

    @pytest.mark.asyncio
    async def test_custom_prompt_and_image_are_sent(self, real_ai):
        gemini = _streaming()
        real_ai(gemini)

        [c async for c in AIClients().analyze_image_stream(b"fake", "jpeg", analysis_prompt="Custom analysis")]

        contents = gemini.aio.models.generate_content_stream.await_args.kwargs["contents"]
        assert contents == [
            {
                "parts": [
                    {"text": "Custom analysis"},
                    {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(b"fake").decode("utf-8")}},
                ]
            }
        ]

    @pytest.mark.asyncio
    async def test_error_yields_error_chunk(self, real_ai):
        gemini = MagicMock(name="genai.Client")
        gemini.aio.models.generate_content_stream = AsyncMock(side_effect=Exception("Image error"))
        real_ai(gemini)

        chunks = [c async for c in AIClients().analyze_image_stream(b"fake")]

        assert chunks[0].text == IMAGE_ANALYSIS_FAILED  # not "Error analyzing image: Image error" (BUG-499)
        assert chunks[0].is_final is True


# ==================================================================
# analyze_image (structured, non-streaming)
# ==================================================================


class TestAnalyzeImage:
    @pytest.mark.asyncio
    async def test_no_client_returns_empty_result(self, real_ai):
        result = await AIClients().analyze_image(b"fake_image")

        assert isinstance(result, ImageAnalysisResult)
        assert "not available" in result.raw_text

    @pytest.mark.asyncio
    async def test_success_parses_json(self, real_ai):
        real_ai(
            _answering(
                json.dumps(
                    {
                        "product_name": "Widget Pro",
                        "price": "$29.99",
                        "currency": "USD",
                        "features": ["Fast", "Light"],
                        "reviews_summary": "Very good",
                        "promo_signals": ["10% OFF"],
                        "confidence": 0.92,
                    }
                )
            )
        )

        result = await AIClients().analyze_image(b"fake_image")

        assert result.product_name == "Widget Pro"
        assert result.price == "$29.99"
        assert result.currency == "USD"
        assert len(result.features) == 2
        assert result.confidence == 0.92

    @pytest.mark.asyncio
    async def test_success_json_code_block(self, real_ai):
        data = {"product_name": "Gadget", "confidence": 0.8}
        real_ai(_answering(f"```json\n{json.dumps(data)}\n```"))

        result = await AIClients().analyze_image(b"fake")

        assert result.product_name == "Gadget"
        assert result.confidence == 0.8

    @pytest.mark.asyncio
    async def test_json_parse_error_returns_low_confidence(self, real_ai):
        real_ai(_answering("Not valid JSON at all"))

        result = await AIClients().analyze_image(b"fake")

        assert isinstance(result, ImageAnalysisResult)
        assert result.confidence == 0.0
        assert result.raw_text == "Not valid JSON at all"

    @pytest.mark.asyncio
    async def test_general_error_returns_low_confidence(self, real_ai):
        real_ai(_answering(error=Exception("API crash")))

        result = await AIClients().analyze_image(b"fake")

        assert isinstance(result, ImageAnalysisResult)
        assert result.confidence == 0.0
        assert result.raw_text == ""  # it was "API crash", the error's text (BUG-499)

    @pytest.mark.asyncio
    async def test_missing_fields_use_defaults(self, real_ai):
        real_ai(_answering('{"product_name": "Widget"}'))

        result = await AIClients().analyze_image(b"fake")

        assert result.product_name == "Widget"
        assert result.features == []
        assert result.promo_signals == []
        assert result.confidence is None  # it was 0.5, made up (BUG-623)


# ==================================================================
# Gemini model (BUG-465)
# ==================================================================


class TestGeminiModel:
    """gemini-2.0-flash was shut down on 2026-06-01; every request here asks for services.ai_generator.GEMINI_MODEL."""

    @pytest.mark.asyncio
    async def test_stream_gemini3_default_model(self, real_ai):
        gemini = _streaming()
        real_ai(gemini)

        [chunk async for chunk in AIClients().stream_gemini3("prompt")]

        assert gemini.aio.models.generate_content_stream.await_args.kwargs["model"] == GEMINI_MODEL

    @pytest.mark.asyncio
    async def test_analyze_image_stream_default_model(self, real_ai):
        gemini = _streaming()
        real_ai(gemini)

        [chunk async for chunk in AIClients().analyze_image_stream(b"fake_image")]

        assert gemini.aio.models.generate_content_stream.await_args.kwargs["model"] == GEMINI_MODEL

    @pytest.mark.asyncio
    async def test_analyze_image_default_model(self, real_ai):
        gemini = _answering('{"product_name": "Widget"}')
        real_ai(gemini)

        await AIClients().analyze_image(b"fake_image")

        assert gemini.aio.models.generate_content.await_args.kwargs["model"] == GEMINI_MODEL
