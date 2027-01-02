"""
Tests for services/ai_generator.py — AIGeneratorService

Covers:
- is_available / get_available_providers / _get_primary_provider
- _call_gemini: new API, legacy API
- _call_openai: calls completions
- _generate: gemini success, gemini fail → openai fallback, both fail, no providers
- _parse_json_response: plain JSON, markdown fenced, invalid JSON
- parse_json_response (public name, 2026-12-14): the same answers, no request, one implementation
- generate_product_description: success, JSON parse failure, no provider raises
- generate_pricing_explanation: success, AI failure → fallback, no provider → fallback
- _fallback_pricing_explanation: increase/decrease
- get_health: healthy/degraded
- GEMINI_MODEL (BUG-465): the one Gemini model id, used on both SDK paths, and the only
  place any Gemini caller in services/ names a model
- BUG-076, BUG-358: the services and routes that used to build their own clients (or reach
  past the service) build none and send every request through AIGeneratorService
  (its public entry points: tests/test_ai_generator_entry_points.py); they read none of its
  private members and import none of its private names
"""

import ast
import json
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

# ---------------------------------------------------------------------------
# 1. sys.modules stub isolation
# ---------------------------------------------------------------------------
_MOCKED = [
    "db.session",
    "core.config",
    "google",
    "google.genai",
    "google.generativeai",
    "openai",
]
_originals = {m: sys.modules.get(m) for m in _MOCKED}

for _m in ("db.session",):
    if _m not in sys.modules:
        sys.modules[_m] = MagicMock()

_backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

if "services" not in sys.modules:
    _svc = ModuleType("services")
    _svc.__path__ = [os.path.join(_backend_dir, "services")]
    _svc.__package__ = "services"
    sys.modules["services"] = _svc

_config_stub = ModuleType("core.config")
_fake_settings = MagicMock()
_fake_settings.GEMINI_API_KEY = None
_fake_settings.OPENAI_API_KEY = None
_config_stub.settings = _fake_settings
sys.modules["core.config"] = _config_stub

if "core" not in sys.modules:
    _core = ModuleType("core")
    _core.__path__ = [os.path.join(_backend_dir, "core")]
    sys.modules["core"] = _core

# Suppress google/openai imports
for _m in ("google", "google.genai", "google.generativeai", "openai"):
    sys.modules[_m] = None

# ---------------------------------------------------------------------------
# 2. Import module under test
# ---------------------------------------------------------------------------
from services.ai_generator import GEMINI_MODEL, OPENAI_MODEL, AIGeneratorService

# ---------------------------------------------------------------------------
# 3. Restore sys.modules
# ---------------------------------------------------------------------------
for _m in _MOCKED:
    if _originals[_m] is None:
        sys.modules.pop(_m, None)
    else:
        sys.modules[_m] = _originals[_m]
del _m


# ===========================================================================
# Helpers
# ===========================================================================


def _make_service(gemini_client=None, openai_client=None):
    svc = AIGeneratorService.__new__(AIGeneratorService)
    svc.gemini_client = gemini_client
    svc.openai_client = openai_client
    svc.gemini_model_name = GEMINI_MODEL
    svc.openai_model = OPENAI_MODEL
    svc._using_new_api = True if gemini_client else False
    return svc


# ===========================================================================
# Tests
# ===========================================================================


class TestIsAvailable:
    def test_no_providers(self):
        assert _make_service().is_available() is False

    def test_gemini_only(self):
        assert _make_service(gemini_client=MagicMock()).is_available() is True

    def test_openai_only(self):
        assert _make_service(openai_client=MagicMock()).is_available() is True

    def test_both(self):
        assert _make_service(gemini_client=MagicMock(), openai_client=MagicMock()).is_available() is True


class TestGetAvailableProviders:
    def test_none(self):
        assert _make_service().get_available_providers() == []

    def test_gemini(self):
        assert _make_service(gemini_client=MagicMock()).get_available_providers() == ["gemini"]

    def test_both(self):
        assert _make_service(gemini_client=MagicMock(), openai_client=MagicMock()).get_available_providers() == [
            "gemini",
            "openai",
        ]


class TestGetPrimaryProvider:
    def test_gemini_preferred(self):
        assert _make_service(gemini_client=MagicMock(), openai_client=MagicMock())._get_primary_provider() == "gemini"

    def test_openai_fallback(self):
        assert _make_service(openai_client=MagicMock())._get_primary_provider() == "openai"

    def test_none(self):
        assert _make_service()._get_primary_provider() == "none"


class TestCallGemini:
    # 2026-12-29 (BUG-1110): the async client, so that a request over its time limit can be closed.
    @pytest.mark.asyncio
    async def test_new_api(self):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.text = "  Generated text  "
        mock_client.aio.models.generate_content = AsyncMock(return_value=mock_response)

        svc = _make_service(gemini_client=mock_client)
        svc._using_new_api = True

        result = await svc._call_gemini("System prompt", "User message")
        assert result == "Generated text"
        prompt = mock_client.aio.models.generate_content.await_args.kwargs["contents"]
        assert "System prompt" in prompt
        assert "User message" in prompt

    @pytest.mark.asyncio
    async def test_legacy_api(self):
        mock_client = MagicMock()
        mock_response = MagicMock()
        mock_response.text = "  Legacy result  "
        mock_client.generate_content.return_value = mock_response

        svc = _make_service(gemini_client=mock_client)
        svc._using_new_api = False

        result = await svc._call_gemini("Sys", "User")
        assert result == "Legacy result"


class TestCallOpenAI:
    @pytest.mark.asyncio
    async def test_calls_completions(self):
        mock_client = AsyncMock()
        mock_choice = MagicMock()
        mock_choice.message.content = "  OpenAI response  "
        mock_response = MagicMock()
        mock_response.choices = [mock_choice]
        mock_client.chat.completions.create = AsyncMock(return_value=mock_response)

        svc = _make_service(openai_client=mock_client)
        result = await svc._call_openai("sys", "user", temperature=0.5, max_tokens=300)

        assert result == "OpenAI response"
        mock_client.chat.completions.create.assert_awaited_once()


class TestGenerate:
    @pytest.mark.asyncio
    async def test_gemini_success(self):
        svc = _make_service(gemini_client=MagicMock())
        svc._call_gemini = AsyncMock(return_value="Gemini output")

        text, provider = await svc._generate("sys", "user")
        assert text == "Gemini output"
        assert provider == "gemini"

    @pytest.mark.asyncio
    async def test_gemini_fails_openai_fallback(self):
        svc = _make_service(gemini_client=MagicMock(), openai_client=MagicMock())
        svc._call_gemini = AsyncMock(side_effect=Exception("Gemini down"))
        svc._call_openai = AsyncMock(return_value="OpenAI fallback")

        text, provider = await svc._generate("sys", "user")
        assert text == "OpenAI fallback"
        assert provider == "openai"

    @pytest.mark.asyncio
    async def test_both_fail_raises(self):
        svc = _make_service(gemini_client=MagicMock(), openai_client=MagicMock())
        svc._call_gemini = AsyncMock(side_effect=Exception("Gemini down"))
        svc._call_openai = AsyncMock(side_effect=Exception("OpenAI down"))

        with pytest.raises(ValueError, match="All AI services failed"):
            await svc._generate("sys", "user")

    @pytest.mark.asyncio
    async def test_no_providers_raises(self):
        svc = _make_service()
        with pytest.raises(ValueError, match="No AI service available"):
            await svc._generate("sys", "user")

    @pytest.mark.asyncio
    async def test_openai_only(self):
        svc = _make_service(openai_client=MagicMock())
        svc._call_openai = AsyncMock(return_value="OpenAI direct")

        _text, provider = await svc._generate("sys", "user")
        assert provider == "openai"


class TestParseJsonResponse:
    def test_plain_json(self):
        svc = _make_service()
        result = svc._parse_json_response('{"key": "value"}')
        assert result == {"key": "value"}

    def test_markdown_fenced(self):
        svc = _make_service()
        text = '```json\n{"key": "value"}\n```'
        result = svc._parse_json_response(text)
        assert result == {"key": "value"}

    def test_markdown_fenced_no_lang(self):
        svc = _make_service()
        text = '```\n{"key": "value"}\n```'
        result = svc._parse_json_response(text)
        assert result == {"key": "value"}

    def test_invalid_json_raises(self):
        svc = _make_service()
        with pytest.raises(json.JSONDecodeError):
            svc._parse_json_response("not json at all")


class TestPublicParseJsonResponse:
    """parse_json_response: the public name callers outside ai_generator.py use (the routes of
    BUG-076 read the private _parse_json_response before 2026-12-14). It sends no request."""

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param('{"key": "value"}', id="plain"),
            pytest.param('```json\n{"key": "value"}\n```', id="json-fence"),
            pytest.param('```\n{"key": "value"}\n```', id="plain-fence"),
        ],
    )
    def test_parses_like_the_private_helper(self, text):
        svc = _make_service(gemini_client=MagicMock(), openai_client=MagicMock())

        assert svc.parse_json_response(text) == {"key": "value"} == svc._parse_json_response(text)
        svc.gemini_client.aio.models.generate_content.assert_not_called()
        svc.openai_client.chat.completions.create.assert_not_called()

    def test_invalid_json_raises_a_value_error(self):
        with pytest.raises(json.JSONDecodeError) as raised:
            _make_service().parse_json_response("not json at all")

        assert isinstance(raised.value, ValueError)

    def test_delegates_to_the_private_helper(self):
        """One implementation: a change to _parse_json_response reaches both names."""
        svc = _make_service()
        svc._parse_json_response = MagicMock(return_value={"parsed": True})

        assert svc.parse_json_response("text") == {"parsed": True}
        svc._parse_json_response.assert_called_once_with("text")


class TestGenerateProductDescription:
    @pytest.mark.asyncio
    async def test_success(self):
        svc = _make_service(gemini_client=MagicMock())
        ai_response = json.dumps(
            {
                "description": "<p>Great widget</p>",
                "seo_title": "Best Widget 2026",
                "meta_description": "Buy the best widget",
                "suggested_keywords": ["widget", "gadget"],
            }
        )
        svc._generate = AsyncMock(return_value=(ai_response, "gemini"))

        result = await svc.generate_product_description(name="Widget", category="Gadgets")

        assert result["description"] == "<p>Great widget</p>"
        assert result["seo_title"] == "Best Widget 2026"
        assert result["ai_generated"] is True
        assert result["ai_provider"] == "gemini"

    @pytest.mark.asyncio
    async def test_seo_title_truncated(self):
        svc = _make_service(gemini_client=MagicMock())
        ai_response = json.dumps(
            {
                "description": "desc",
                "seo_title": "A" * 100,
                "meta_description": "B" * 200,
                "suggested_keywords": list(range(20)),
            }
        )
        svc._generate = AsyncMock(return_value=(ai_response, "gemini"))

        result = await svc.generate_product_description(name="Widget")

        assert len(result["seo_title"]) <= 60
        assert len(result["meta_description"]) <= 160
        assert len(result["suggested_keywords"]) <= 10

    @pytest.mark.asyncio
    async def test_json_parse_failure_raises(self):
        svc = _make_service(gemini_client=MagicMock())
        svc._generate = AsyncMock(return_value=("not json", "gemini"))

        with pytest.raises(ValueError, match="Failed to generate description"):
            await svc.generate_product_description(name="Widget")

    @pytest.mark.asyncio
    async def test_no_provider_raises(self):
        svc = _make_service()

        with pytest.raises(ValueError, match="No AI API key configured"):
            await svc.generate_product_description(name="Widget")

    @pytest.mark.asyncio
    async def test_includes_optional_context(self):
        svc = _make_service(gemini_client=MagicMock())
        ai_response = json.dumps(
            {
                "description": "d",
                "seo_title": "t",
                "meta_description": "m",
                "suggested_keywords": [],
            }
        )
        svc._generate = AsyncMock(return_value=(ai_response, "gemini"))

        await svc.generate_product_description(
            name="Widget",
            category="Gadgets",
            keywords=["premium", "quality"],
            current_description="Old desc",
            tone="casual",
            length="long",
        )

        call_args = svc._generate.call_args
        user_msg = call_args[0][1]
        assert "Gadgets" in user_msg
        assert "premium" in user_msg
        assert "Old desc" in user_msg


class TestGeneratePricingExplanation:
    @pytest.mark.asyncio
    async def test_success(self):
        svc = _make_service(gemini_client=MagicMock())
        ai_response = json.dumps(
            {
                "explanation": "Price should increase due to demand.",
                "key_factors": ["demand", "sentiment"],
                "confidence_reason": "Strong data signals",
            }
        )
        svc._generate = AsyncMock(return_value=(ai_response, "gemini"))

        result = await svc.generate_pricing_explanation(
            product_name="Widget",
            current_price=19.99,
            suggested_price=24.99,
            sentiment_score=0.7,
            competitor_prices=[22.99, 25.99],
            factors=["sentiment", "competition"],
        )

        assert result["explanation"] == "Price should increase due to demand."
        assert result["ai_generated"] is True

    @pytest.mark.asyncio
    async def test_the_prices_name_another_currency(self):
        svc = _make_service(gemini_client=MagicMock())
        svc._generate = AsyncMock(side_effect=Exception("AI down"))

        result = await svc.generate_pricing_explanation(
            product_name="Widget",
            current_price=20,
            suggested_price=18.5,
            competitor_prices=[18, 19],
            currency="GBP",
        )

        asked = str(svc._generate.await_args)
        for amount in ("20.00 GBP", "18.50 GBP", "decrease by 1.50 GBP", "Competitor Average: 18.50 GBP"):
            assert amount in asked
        assert "18.50 GBP" in result["explanation"]
        assert "$" not in asked + result["explanation"]

    @pytest.mark.asyncio
    async def test_ai_failure_returns_fallback(self):
        svc = _make_service(gemini_client=MagicMock())
        svc._generate = AsyncMock(side_effect=Exception("AI down"))

        result = await svc.generate_pricing_explanation(
            product_name="Widget",
            current_price=19.99,
            suggested_price=24.99,
        )

        assert result["ai_generated"] is False
        assert result["ai_provider"] == "none"

    @pytest.mark.asyncio
    async def test_no_provider_returns_fallback(self):
        svc = _make_service()

        result = await svc.generate_pricing_explanation(
            product_name="Widget",
            current_price=19.99,
            suggested_price=14.99,
        )

        assert result["ai_generated"] is False
        assert "lowering" in result["explanation"]


class TestFallbackPricingExplanation:
    def test_price_increase(self):
        svc = _make_service()
        result = svc._fallback_pricing_explanation("Widget", 19.99, 24.99, ["demand"])
        assert "raising" in result["explanation"]
        assert result["ai_generated"] is False
        assert result["key_factors"] == ["demand"]

    def test_price_decrease(self):
        svc = _make_service()
        result = svc._fallback_pricing_explanation("Widget", 24.99, 19.99, None)
        assert "lowering" in result["explanation"]
        assert result["key_factors"] == ["Market analysis", "Sentiment data"]


class TestGetHealth:
    def test_healthy(self):
        svc = _make_service(gemini_client=MagicMock(), openai_client=MagicMock())
        result = svc.get_health()
        assert result["status"] == "healthy"
        assert result["service"] == "ai_generator"
        assert result["gemini_configured"] is True
        assert result["openai_configured"] is True

    def test_degraded(self):
        svc = _make_service()
        result = svc.get_health()
        assert result["status"] == "degraded"
        assert result["gemini_configured"] is False
        assert result["openai_configured"] is False
        assert result["primary_provider"] == "none"

    def test_models_shown_when_configured(self):
        svc = _make_service(gemini_client=MagicMock())
        result = svc.get_health()
        assert result["gemini_model"] == GEMINI_MODEL
        assert result["openai_model"] is None


# ===========================================================================
# BUG-465: one Gemini model id, gemini-3.6-flash
# ===========================================================================


@pytest.fixture
def gemini_sdks(monkeypatch):
    """Stand-ins for both Gemini SDKs, as `from google import genai` and `import google.generativeai` find them."""
    genai = MagicMock(name="google.genai")
    legacy = MagicMock(name="google.generativeai")
    google = MagicMock(name="google")
    google.genai = genai
    google.generativeai = legacy
    monkeypatch.setitem(sys.modules, "google", google)
    monkeypatch.setitem(sys.modules, "google.genai", genai)
    monkeypatch.setitem(sys.modules, "google.generativeai", legacy)
    return SimpleNamespace(genai=genai, legacy=legacy)


@pytest.fixture
def generator_module(monkeypatch):
    """services.ai_generator set up so that AIGeneratorService() builds a Gemini client: SDK found, key set, no OpenAI."""
    module = sys.modules[AIGeneratorService.__module__]
    monkeypatch.setattr(module, "GEMINI_AVAILABLE", True)
    monkeypatch.setattr(module, "OPENAI_AVAILABLE", False)
    monkeypatch.setattr(module, "settings", SimpleNamespace(GEMINI_API_KEY="test-gemini-key", OPENAI_API_KEY=None))
    return module


class TestGeminiModel:
    """gemini-2.0-flash was shut down on 2026-06-01; Google lists gemini-3.6-flash as its replacement."""

    def test_is_the_replacement_model(self):
        assert GEMINI_MODEL == "gemini-3.6-flash"

    @pytest.mark.asyncio
    async def test_new_sdk_requests_ask_for_it(self, generator_module, gemini_sdks, monkeypatch):
        monkeypatch.setattr(generator_module, "GEMINI_NEW_API", True)
        client = gemini_sdks.genai.Client.return_value
        generate_content = client.aio.models.generate_content = AsyncMock(return_value=SimpleNamespace(text="text"))
        svc = AIGeneratorService()

        await svc._call_gemini("System prompt", "User message")

        assert generate_content.await_args.kwargs["model"] == GEMINI_MODEL
        assert svc.get_health()["gemini_model"] == GEMINI_MODEL

    @pytest.mark.asyncio
    async def test_streaming_asks_for_it_by_default(self, generator_module, gemini_sdks, monkeypatch):
        # 2026-12-16 (A2): stream_content uses the async client (client.aio), whose
        # generate_content_stream is awaited for an async iterator; it no longer calls the sync one.
        monkeypatch.setattr(generator_module, "GEMINI_NEW_API", True)

        async def _one_chunk():
            yield SimpleNamespace(text="chunk")

        client = gemini_sdks.genai.Client.return_value
        stream = client.aio.models.generate_content_stream = AsyncMock(side_effect=lambda **kwargs: _one_chunk())
        svc = AIGeneratorService()

        chunks = [chunk async for chunk in svc.stream_content("prompt")]

        assert chunks == ["chunk"]
        assert stream.await_args.kwargs["model"] == GEMINI_MODEL
        client.models.generate_content_stream.assert_not_called()

    def test_legacy_sdk_model_is_it(self, generator_module, gemini_sdks, monkeypatch):
        monkeypatch.setattr(generator_module, "GEMINI_NEW_API", False)
        svc = AIGeneratorService()

        gemini_sdks.legacy.GenerativeModel.assert_called_once_with(GEMINI_MODEL)
        assert svc.gemini_model_name == GEMINI_MODEL


# Every module in services/ that sends its own Gemini requests (BUG-358 lists them). The model
# id each one asks for must be GEMINI_MODEL, so changing the model is a one-line change.
GEMINI_CALLERS = [
    "services/ai_generator.py",
    "services/ai_support_service.py",
    "services/market_trends_service.py",
    "services/market_intelligence.py",
    "services/hybrid_sentiment_analyzer.py",
    "services/ai_trend_analysis/ai_clients.py",
]


def _docstrings(tree: ast.Module) -> set[ast.AST]:
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    return {
        node.body[0].value
        for node in ast.walk(tree)
        if isinstance(node, owners)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    }


def _gemini_model_definitions(tree: ast.Module) -> list[ast.AST]:
    """The values assigned to a module-level GEMINI_MODEL."""
    return [
        statement.value
        for statement in tree.body
        if isinstance(statement, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "GEMINI_MODEL" for target in statement.targets)
    ]


def _model_literals(tree: ast.Module, *, defines_gemini_model: bool) -> list[tuple[int, str]]:
    """(line, text) of every string in the code that contains "gemini-".

    Docstrings and comments are not code. The GEMINI_MODEL definition is allowed only in the
    module that owns it.
    """
    allowed = _docstrings(tree)
    if defines_gemini_model:
        allowed |= set(_gemini_model_definitions(tree))
    return [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "gemini-" in node.value.lower()
        and node not in allowed
    ]


def _imports_gemini_model(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ImportFrom)
        and node.module == "services.ai_generator"
        and any(alias.name == "GEMINI_MODEL" for alias in node.names)
        for node in ast.walk(tree)
    )


def _model_arguments(tree: ast.Module) -> list[tuple[int, str]]:
    """(line, code) of every `model=` keyword argument the file passes."""
    return [
        (node.value.lineno, ast.unparse(node.value))
        for node in ast.walk(tree)
        if isinstance(node, ast.keyword) and node.arg == "model"
    ]


class TestGeminiModelHasOneHome:
    """No Gemini caller names a model itself: ai_generator.py defines GEMINI_MODEL, and the others either
    import it or pass no model at all, so that their requests take ai_generator's (BUG-358)."""

    @pytest.mark.parametrize("path", GEMINI_CALLERS)
    def test_no_model_literal_outside_gemini_model(self, path):
        # The files are read from this test's own backend directory (the mirror, under bt.sh).
        tree = ast.parse(Path(_backend_dir, path).read_text(encoding="utf-8"), filename=path)
        owner = path == "services/ai_generator.py"

        literals = _model_literals(tree, defines_gemini_model=owner)
        assert literals == [], f"{path} names a Gemini model itself instead of using GEMINI_MODEL"
        if owner:
            assert len(_gemini_model_definitions(tree)) == 1
        else:
            assert _imports_gemini_model(tree) or _model_arguments(tree) == [], (
                f"{path} passes a model without importing GEMINI_MODEL from services.ai_generator"
            )


# ===========================================================================
# BUG-710: every Gemini request says how much it may write and how hard the model thinks
# ===========================================================================


def _calls_in_the_application(*names: str) -> list[tuple[str, set[str | None]]]:
    """(where, the names of its keyword arguments) of every call of one of `names` in the application;
    None stands for a **dict."""
    found = []
    for package in ("api", "core", "services", "workers"):
        for path in sorted(Path(_backend_dir, package).rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            if any(name in source for name in names):  # only a few files are parsed
                found += [
                    (f"{path.relative_to(_backend_dir)}:{node.lineno}", {keyword.arg for keyword in node.keywords})
                    for node in ast.walk(ast.parse(source))
                    if isinstance(node, ast.Call)
                    and getattr(node.func, "attr", getattr(node.func, "id", None)) in names
                ]
    return found


class TestEveryRequestHasALimitAndALevel:
    """Left alone, the model may write 65,536 tokens and thinks at "medium", and a prompt can ask for that."""

    def test_every_config_names_both(self):
        configs = _calls_in_the_application("GenerateContentConfig")

        # The one from a **dict is _with_time_limit's copy of a caller's config.
        lacking = [
            at for at, given in configs if None not in given and not {"max_output_tokens", "thinking_config"} <= given
        ]
        assert len(configs) >= 8  # the scan finds them
        assert lacking == []

    def test_every_request_with_options_of_its_own_gives_a_config(self):
        requests = _calls_in_the_application("generate_content_with_config", "stream_content_with_config")

        assert len(requests) >= 7
        assert [at for at, given in requests if "config" not in given] == []


# ===========================================================================
# BUG-076, BUG-358: every model request goes through services/ai_generator.py
# ===========================================================================

# The modules that built their own Gemini or OpenAI clients (BUG-358) or reached past the service
# (BUG-076). Their requests now go through AIGeneratorService's public methods. Added on
# 2026-12-14: openai_sentiment.py, which called the private _generate, and visual_pricing.py,
# whose health check read ai_generator's SDK client through AIClients.gemini3_client. Added on
# 2026-12-16: autonomous_pipeline.py, whose /autonomous/health probe now goes through
# generate_text (BUG-185).
AI_GENERATOR_USERS = [
    "services/ai_support_service.py",
    "services/market_trends_service.py",
    "services/market_intelligence.py",
    "services/hybrid_sentiment_analyzer.py",
    "services/ai_trend_analysis/ai_clients.py",
    "services/openai_sentiment.py",
    "api/v1/routes/competitors/analysis.py",
    "api/v1/routes/alerts/crisis_detection.py",
    "api/v1/routes/visual_pricing.py",
    "api/v1/routes/autonomous_pipeline.py",
]

# Client classes of google-genai (Client), google.generativeai (GenerativeModel) and openai.
SDK_CLIENT_CLASSES = {"Client", "GenerativeModel", "OpenAI", "AsyncOpenAI", "AzureOpenAI", "AsyncAzureOpenAI"}
# Request methods of those SDKs, and AIGeneratorService's private ones.
SDK_REQUEST_METHODS = {"generate_content", "generate_content_stream", "send_message", "start_chat"}
PRIVATE_GENERATOR_METHODS = {
    "_generate",
    "_call_gemini",
    "_ask_gemini",
    "_gemini_chunks",
    "_call_openai",
    "_ask_openai",
}
# Every private member of AIGeneratorService: its private methods (_parse_json_response included)
# and the SDK flag __init__ sets. The modules above use its public names instead.
PRIVATE_GENERATOR_MEMBERS = {
    name for name in vars(AIGeneratorService) if name.startswith("_") and not name.startswith("__")
} | {"_using_new_api"}


def _source_tree(path: str) -> ast.Module:
    return ast.parse(Path(_backend_dir, path).read_text(encoding="utf-8"), filename=path)


def _called_names(tree: ast.Module) -> list[tuple[int, str]]:
    """(line, name) of every call in the file: `Client(...)` and `genai.Client(...)` both give "Client"."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            found.append((node.lineno, node.func.id))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            found.append((node.lineno, node.func.attr))
    return found


def _attribute_uses(tree: ast.Module) -> list[tuple[int, str, str]]:
    """(line, attribute, code it is read from) of every attribute read, called or not
    (asyncio.to_thread(client.generate_content, ...) passes the method without calling it)."""
    return [
        (node.lineno, node.attr, ast.unparse(node.value)) for node in ast.walk(tree) if isinstance(node, ast.Attribute)
    ]


class TestEveryRequestGoesThroughAIGenerator:
    """None of these modules builds a Gemini or OpenAI client or calls an SDK itself."""

    @pytest.mark.parametrize("path", AI_GENERATOR_USERS)
    def test_builds_no_client(self, path):
        built = [(line, name) for line, name in _called_names(_source_tree(path)) if name in SDK_CLIENT_CLASSES]
        assert built == [], f"{path} builds its own AI client"

    @pytest.mark.parametrize("path", AI_GENERATOR_USERS)
    def test_sends_no_request_itself(self, path):
        own_requests = [
            (line, f"{on}.{attribute}")
            for line, attribute, on in _attribute_uses(_source_tree(path))
            if attribute in SDK_REQUEST_METHODS | PRIVATE_GENERATOR_METHODS
            or (attribute == "create" and on.endswith("completions"))
            or (attribute == "configure" and "genai" in on)
        ]
        assert own_requests == [], f"{path} calls an SDK or a private AIGeneratorService method"

    @pytest.mark.parametrize("path", AI_GENERATOR_USERS)
    def test_imports_no_client_class_or_legacy_sdk(self, path):
        imported = [
            (node.lineno, node.module, alias.name)
            for node in ast.walk(_source_tree(path))
            if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] in ("google", "openai")
            for alias in node.names
            if alias.name in SDK_CLIENT_CLASSES | {"generativeai"} or node.module.startswith("google.generativeai")
        ]
        legacy = [
            (node.lineno, alias.name)
            for node in ast.walk(_source_tree(path))
            if isinstance(node, ast.Import)
            for alias in node.names
            if alias.name.startswith("google.generativeai")
        ]
        assert (imported, legacy) == ([], []), f"{path} imports an SDK client class"

    @pytest.mark.parametrize("path", AI_GENERATOR_USERS)
    def test_uses_services_ai_generator(self, path):
        sources = {
            node.module
            for node in ast.walk(_source_tree(path))
            if isinstance(node, ast.ImportFrom) and node.module == "services.ai_generator"
        }
        assert sources == {"services.ai_generator"}

    def test_the_private_member_list_is_complete(self):
        """The check below knows every private member, the JSON helper and the request methods included."""
        assert PRIVATE_GENERATOR_METHODS | {"_parse_json_response", "_using_new_api"} <= PRIVATE_GENERATOR_MEMBERS

    @pytest.mark.parametrize("path", AI_GENERATOR_USERS)
    def test_reads_no_private_member_of_the_service(self, path):
        """Public names only (generate_text, parse_json_response, supports_gemini_config, ...).
        A module's own private members (self._x) are its business."""
        private_reads = [
            (line, f"{on}.{attribute}")
            for line, attribute, on in _attribute_uses(_source_tree(path))
            if attribute in PRIVATE_GENERATOR_MEMBERS and on not in ("self", "cls")
        ]
        assert private_reads == [], f"{path} reads a private member of AIGeneratorService"

    @pytest.mark.parametrize("path", AI_GENERATOR_USERS)
    def test_imports_only_public_names_from_services_ai_generator(self, path):
        """error_summary, not _error_summary (BUG-475 follow-up)."""
        private_imports = [
            (node.lineno, alias.name)
            for node in ast.walk(_source_tree(path))
            if isinstance(node, ast.ImportFrom) and node.module == "services.ai_generator"
            for alias in node.names
            if alias.name.startswith("_")
        ]
        assert private_imports == [], f"{path} imports a private name of services.ai_generator"
