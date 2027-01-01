"""
Test Suite: Autonomous Pipeline API Routes
============================================
HTTP-level tests for every autonomous pipeline endpoint.

These are what hackathon judges see first — proof the API contract works.
Uses FastAPI TestClient with fully mocked Gemini to run without API key.

Endpoints tested:
  POST /api/v1/autonomous/trigger      — one-shot pipeline execution
  GET  /api/v1/autonomous/stream/{id}  — SSE streaming pipeline
  GET  /api/v1/autonomous/health       — Gemini connectivity check

Every endpoint requires a signed-in user (BUG-184): the `client` fixture acts
as one, `anonymous_client` sends no credentials. The trigger and the stream each
count as one run of the caller's AI pipeline budget; that budget is not counted
here (tests/integration_security/test_ai_spend_autonomous.py checks it).

Run: pytest backend/tests/test_autonomous_api.py -v
"""

import asyncio
import importlib.util
import json
import os
import sys
import types
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, create_autospec

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

# ---------------------------------------------------------------------------
# Environment must be set BEFORE importing app code
# ---------------------------------------------------------------------------
os.environ.setdefault("GEMINI_API_KEY", "test-key-not-real")
os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")


def _load_autonomous_pipeline_module():
    """
    Load autonomous_pipeline.py directly via importlib to avoid triggering
    backend/api/v1/routes/__init__.py, which imports ALL routes.

    The module itself imports core.deps (auth) → db.session, so the caller
    must run _stub_db_session() first.
    """
    module_path = os.path.join(os.path.dirname(__file__), "..", "api", "v1", "routes", "autonomous_pipeline.py")
    module_path = os.path.normpath(module_path)
    spec = importlib.util.spec_from_file_location("autonomous_pipeline_isolated", module_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def _fake_get_session():
    """
    Stand-in for db.session.get_session. No test here reaches the database: any use of the session fails but
    the commit before a model is asked (BUG-722).
    """
    yield MagicMock(spec=["commit"], commit=AsyncMock())


def _stub_db_session(monkeypatch):
    """
    Let core.deps be imported without building real database engines.

    db/session.py creates its engines at import time from settings.DATABASE_URL.
    Under the autouse core.config mock that URL is a MagicMock, and
    create_async_engine() fails with "not enough values to unpack". Only fill the
    gap: a db.session that is already imported (or stubbed by another test module)
    is left alone.
    """
    if "db.session" not in sys.modules:
        stub = types.ModuleType("db.session")
        stub.get_session = _fake_get_session
        monkeypatch.setitem(sys.modules, "db.session", stub)


def _fake_current_user():
    """Stand-in for core.deps.get_current_user: the request comes from a signed-in user."""
    return MagicMock(name="current_user", is_active=True)


def _ai_budget_not_counted(module, monkeypatch):
    """
    The trigger and the stream each count one run of the caller's AI pipeline budget
    (core.rate_limit.charge_ai_pipeline). Not in this file: the stand-in user's id is a new
    mock on every request. tests/integration_security/test_ai_spend_autonomous.py checks it.
    """
    monkeypatch.setattr(module, "charge_ai_pipeline", lambda user_id: None)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_mock_gemini_response(response_json: dict) -> MagicMock:
    """Create a mock Gemini response that returns structured JSON."""
    mock_resp = MagicMock()
    mock_resp.text = json.dumps(response_json)
    mock_resp.candidates = [MagicMock()]
    mock_resp.candidates[0].finish_reason = "STOP"  # the answer ended normally
    mock_resp.candidates[0].content.parts = [MagicMock()]
    mock_resp.candidates[0].content.parts[0].function_call = None
    mock_resp.candidates[0].content.parts[0].text = json.dumps(response_json)
    return mock_resp


STRATEGIST_REASONING = "Match the competitor within the safe range."


def _make_mock_write_response(new_price: float, confidence: float) -> types.SimpleNamespace:
    """A Strategist answer that explains itself, then calls write_price_to_chain (shaped like google-genai's)."""
    call = types.SimpleNamespace(
        name="write_price_to_chain",
        args={"product_id": "test-001", "new_price": new_price, "confidence": confidence},
        id=None,
    )
    parts = [
        types.SimpleNamespace(text=STRATEGIST_REASONING, function_call=None, thought=None),
        types.SimpleNamespace(text=None, function_call=call, thought=None),
    ]
    content = types.SimpleNamespace(role="model", parts=parts)
    return types.SimpleNamespace(
        text=STRATEGIST_REASONING, candidates=[types.SimpleNamespace(content=content, finish_reason="STOP")]
    )


def _make_fake_ai(scout_confidence: float = 0.85, analyst_text: str | None = None, strategist_writes: bool = True):
    """
    The service of services/ai_generator.py (every model call of the pipeline goes through it,
    BUG-358), replaced with its signatures: Gemini on google-genai, answering with valid
    pipeline data (or `analyst_text` as the Analyst's answer). The Strategist calls
    write_price_to_chain with $89.99 and a confidence of 0.9 (within the allowed range from
    $99.99: $85.00 to $99.99), or answers in text only when `strategist_writes` is False.
    """
    from services.ai_generator import AIGeneratorService

    fake_ai = create_autospec(AIGeneratorService, instance=True, name="ai_generator")
    fake_ai.supports_gemini_config.return_value = True

    scout_data = {
        "competitor_name": "TestCompetitor",
        "competitor_price": 84.99,
        "price_change_pct": -15.1,
        "signal_type": "price_drop",
        "product_category": "electronics",
        "source": "google_search",
        "confidence": scout_confidence,
        "raw_data": {},
        "timestamp": "2026-02-07T00:00:00+00:00",
    }
    analyst_data = {
        "sentiment_score": -0.42,
        "sentiment_label": "bearish",
        "demand_elasticity": -1.8,
        "risk_level": "medium",
        "risk_factors": ["Competitor price 15% below current"],
        "opportunity_score": 0.65,
        "market_context": "Competitor dropped price. Bearish sentiment.",
        "recommended_direction": "decrease",
        "max_safe_change_pct": 15.0,
    }

    # generate_content_with_config returns different data per call
    call_count = {"n": 0}
    responses = [
        _make_mock_gemini_response(scout_data),
        _make_mock_gemini_response(analyst_data),
        # The Strategist: its own write call (BUG-143: nothing is written without one), or text only
        _make_mock_write_response(89.99, 0.9) if strategist_writes else _make_mock_gemini_response({}),
    ]
    if analyst_text is not None:
        responses[1].text = analyst_text
        responses[1].candidates[0].content.parts[0].text = analyst_text

    async def mock_generate_content(*args, **kwargs):
        idx = min(call_count["n"], len(responses) - 1)
        call_count["n"] += 1
        return responses[idx]

    fake_ai.generate_content_with_config.side_effect = mock_generate_content
    return fake_ai


@pytest.fixture
def ai_private_generate(monkeypatch):
    """
    ai_generator._generate, the private method under generate_text, replaced by a
    signature-checked async mock: the route calls no private member of the service (BUG-358),
    and no test here reaches a provider.
    """
    from services.ai_generator import ai_generator

    mock = create_autospec(ai_generator._generate, return_value=("OK", "gemini"))
    monkeypatch.setattr(ai_generator, "_generate", mock)
    return mock


@pytest.fixture
def ai_generate(monkeypatch, ai_private_generate):
    """
    ai_generator.generate_text, the public AI entry point the health check goes
    through (BUG-185), replaced by a signature-checked async mock.
    """
    from services.ai_generator import ai_generator

    mock = create_autospec(ai_generator.generate_text, return_value=("OK", "gemini"))
    monkeypatch.setattr(ai_generator, "generate_text", mock)
    return mock


@pytest.fixture
def route_module(monkeypatch, ai_generate):
    """The autonomous route module, loaded in isolation with every AI call mocked."""
    _stub_db_session(monkeypatch)
    module = _load_autonomous_pipeline_module()

    # The module builds its orchestrator on first use; this one is built now, handed a fake
    # of the service of services/ai_generator.py (constructor injection).
    module._orchestrator = module.AutonomousOrchestrator(ai=_make_fake_ai())
    _ai_budget_not_counted(module, monkeypatch)

    return module


def _sign_in(app, module):
    """
    A user is signed in, for get_user_and_release_connection of core/deps.py too. Its session is the
    one core.deps was imported with: in a run of the whole suite, another file's mock.
    """
    from core.deps import get_session

    app.dependency_overrides[module.get_current_user] = _fake_current_user
    app.dependency_overrides[get_session] = _fake_get_session


@pytest.fixture
def app_with_mocked_gemini(route_module):
    """Create isolated test app with autonomous routes + mocked Gemini, called by a signed-in user."""
    app = FastAPI(title="Test - Autonomous Pipeline")
    app.include_router(route_module.router, prefix="/api/v1")
    _sign_in(app, route_module)
    yield app


@pytest.fixture
def client(app_with_mocked_gemini) -> TestClient:
    """Synchronous TestClient for endpoint testing."""
    return TestClient(app_with_mocked_gemini)


@pytest.fixture
def anonymous_client(route_module) -> TestClient:
    """TestClient that sends no credentials: the real get_current_user dependency runs."""
    from core.deps import get_session

    app = FastAPI(title="Test - Autonomous Pipeline (anonymous)")
    app.include_router(route_module.router, prefix="/api/v1")
    # get_current_user is handed a DB session before it looks at the credentials
    app.dependency_overrides[get_session] = _fake_get_session
    return TestClient(app)


# ---------------------------------------------------------------------------
# Authentication — required on every endpoint (BUG-184)
# ---------------------------------------------------------------------------

PROTECTED_ENDPOINTS = [
    pytest.param("POST", "/api/v1/autonomous/trigger", {"product_id": "test-001"}, id="trigger"),
    pytest.param("GET", "/api/v1/autonomous/stream/test-001", None, id="stream"),
    pytest.param("GET", "/api/v1/autonomous/health", None, id="health"),
]


class TestAuthenticationRequired:
    """Triggering, streaming and the health probe all sit behind get_current_user."""

    @pytest.mark.parametrize(("method", "path", "body"), PROTECTED_ENDPOINTS)
    def test_rejects_request_without_credentials(self, anonymous_client, route_module, ai_generate, method, path, body):
        response = anonymous_client.request(method, path, json=body)

        assert response.status_code == 401
        # ...and nothing behind the auth check ran
        route_module._orchestrator.ai.generate_content_with_config.assert_not_awaited()
        ai_generate.assert_not_awaited()


# ---------------------------------------------------------------------------
# No Gemini key: the module still loads, and its endpoints answer 503
# ---------------------------------------------------------------------------

PIPELINE_UNAVAILABLE = "The autonomous pipeline is not available: its AI provider is not configured."


def _signed_in_client(module) -> TestClient:
    app = FastAPI(title="Test - Autonomous Pipeline (no fixtures)")
    app.include_router(module.router, prefix="/api/v1")
    _sign_in(app, module)
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def no_gemini_key(monkeypatch):
    """
    services/ai_generator.py has no Gemini client, as when GEMINI_API_KEY is not set: the
    orchestrator, which needs one (BUG-358), raises GeminiUnavailableError when it is built.

    The service the orchestrator module uses by default is changed for the test only, and
    its real supports_gemini_config() decides. tests/test_app_starts_without_gemini_key.py
    makes the same checks against the real application without a key, in an interpreter
    of its own.
    """
    _stub_db_session(monkeypatch)
    orchestrator_module = importlib.import_module("services.ai_trend_analysis.autonomous_orchestrator")
    monkeypatch.setattr(orchestrator_module.ai_generator, "gemini_client", None)


@pytest.fixture
def unconfigured_module(no_gemini_key, ai_generate):
    return _load_autonomous_pipeline_module()


class TestWithoutGeminiKey:
    """
    The module used to build its Gemini client while it was imported. Without a key
    the SDK raised ValueError, main.py only tolerates ImportError around that import,
    and the whole application failed to start. Since BUG-358 the orchestrator has no
    client of its own: without a Gemini client in services/ai_generator.py it raises
    GeminiUnavailableError when it is built, on first use.
    """

    def test_module_loads_and_builds_nothing(self, no_gemini_key):
        module = _load_autonomous_pipeline_module()

        assert module._orchestrator is None

    @pytest.mark.parametrize(("method", "path", "body"), PROTECTED_ENDPOINTS)
    def test_endpoint_answers_503_with_a_fixed_message(self, unconfigured_module, ai_generate, method, path, body):
        response = _signed_in_client(unconfigured_module).request(method, path, json=body)

        assert response.status_code == 503
        # Fixed text: nothing of what the SDK raised is passed on to the caller.
        assert response.json() == {"detail": PIPELINE_UNAVAILABLE}
        assert unconfigured_module._orchestrator is None
        ai_generate.assert_not_awaited()

    @pytest.mark.parametrize(("method", "path", "body"), PROTECTED_ENDPOINTS)
    def test_authentication_is_still_checked_first(self, unconfigured_module, method, path, body):
        """Whether the pipeline is configured is not something an anonymous caller gets to learn."""
        from core.deps import get_session

        app = FastAPI(title="Test - Autonomous Pipeline (anonymous, no key)")
        app.include_router(unconfigured_module.router, prefix="/api/v1")
        app.dependency_overrides[get_session] = _fake_get_session

        response = TestClient(app).request(method, path, json=body)

        assert response.status_code == 401

    def test_cause_is_logged_as_a_warning_that_names_the_setting(self, unconfigured_module, caplog):
        with caplog.at_level("WARNING", logger=unconfigured_module.logger.name):
            response = _signed_in_client(unconfigured_module).post("/api/v1/autonomous/trigger", json={})

        assert response.status_code == 503
        records = [record for record in caplog.records if record.name == unconfigured_module.logger.name]
        assert [record.levelname for record in records] == ["WARNING"]
        assert "GEMINI_API_KEY" in records[0].getMessage()
        assert "GeminiUnavailableError" in records[0].getMessage()  # the type of the error, never its text
        assert "needs Gemini" not in records[0].getMessage()  # what GeminiUnavailableError says


class TestBuiltOnFirstUse:
    """With a key, the orchestrator is built once, by the first request that needs it."""

    @pytest.fixture
    def module(self, monkeypatch, ai_generate):
        _stub_db_session(monkeypatch)
        module = _load_autonomous_pipeline_module()
        _ai_budget_not_counted(module, monkeypatch)
        return module

    def test_orchestrator_is_built_once_and_reused(self, module, monkeypatch):
        built = []

        def build():
            orchestrator = MagicMock(name="orchestrator")
            orchestrator.run_pipeline_streaming = MagicMock(side_effect=lambda **kwargs: iter(["data: {}\n\n"]))
            built.append(orchestrator)
            return orchestrator

        monkeypatch.setattr(module, "AutonomousOrchestrator", build)
        client = _signed_in_client(module)
        assert built == []  # nothing is built by loading the module

        first = client.get("/api/v1/autonomous/stream/test-001")
        second = client.get("/api/v1/autonomous/stream/test-002")

        assert (first.status_code, second.status_code) == (200, 200)
        assert len(built) == 1
        assert built[0].run_pipeline_streaming.call_count == 2


# ---------------------------------------------------------------------------
# POST /api/v1/autonomous/trigger
# ---------------------------------------------------------------------------


class TestTriggerEndpoint:
    """One-shot pipeline execution."""

    def test_trigger_returns_200_with_valid_request(self, client):
        response = client.post(
            "/api/v1/autonomous/trigger",
            json={
                "product_id": "test-001",
                "current_price": 99.99,
                "product_category": "electronics",
                "cost_basis": 45.00,
                "margin_floor_pct": 20.0,
            },
        )
        assert response.status_code == 200

    def test_trigger_returns_pipeline_response_shape(self, client):
        response = client.post(
            "/api/v1/autonomous/trigger",
            json={
                "product_id": "test-001",
                "current_price": 99.99,
            },
        )
        data = response.json()
        assert "success" in data
        assert "decision" in data
        assert "pipeline_duration_ms" in data
        assert "agents_executed" in data

    def test_trigger_decision_contains_pricing_fields(self, client):
        response = client.post(
            "/api/v1/autonomous/trigger",
            json={
                "product_id": "test-001",
                "current_price": 99.99,
            },
        )
        decision = response.json()["decision"]
        assert "recommended_price" in decision
        assert "current_price" in decision
        assert "change_pct" in decision
        assert "confidence_score" in decision
        assert "reasoning" in decision
        assert "action" in decision

    def test_trigger_decision_has_tx_hash_on_execute(self, client):
        response = client.post(
            "/api/v1/autonomous/trigger",
            json={
                "product_id": "test-001",
                "current_price": 99.99,
            },
        )
        decision = response.json()["decision"]
        # The mocked Strategist calls write_price_to_chain within the allowed range with a confidence
        # of 0.9, and the Scout signal is confident (0.85): the (simulated) write is made.
        assert decision["action"] == "execute"
        assert decision["recommended_price"] == 89.99
        assert decision["tx_hash"] is not None
        assert decision["tx_hash"].startswith("0x")

    def test_trigger_escalates_when_signal_confidence_is_low(self, client, route_module):
        """The Strategist's write is refused below the prompt's 0.7: nothing is written, and the run is escalated."""
        route_module._orchestrator.ai = _make_fake_ai(scout_confidence=0.4)

        response = client.post(
            "/api/v1/autonomous/trigger",
            json={
                "product_id": "test-001",
                "current_price": 99.99,
            },
        )
        assert response.status_code == 200
        decision = response.json()["decision"]
        assert decision["action"] == "escalate"
        assert decision["recommended_price"] == 99.99
        assert decision["tx_hash"] is None
        assert decision["executed_at"] is None
        # Whose confidence failed, and that confidence (it said "the confidence", next to any confidence).
        assert decision["reasoning"].startswith(
            "Based on simulated demo data. Not executed: the Scout signal's confidence is not above 0.7."
        )
        assert decision["confidence_score"] == 0.4

    def test_trigger_writes_nothing_without_the_strategists_write_call(self, client, route_module):
        """BUG-143: a confident signal used to be written by the fallback when the model called nothing."""
        route_module._orchestrator.ai = _make_fake_ai(scout_confidence=0.95, strategist_writes=False)

        decision = client.post("/api/v1/autonomous/trigger", json={"product_id": "test-001"}).json()["decision"]

        assert (decision["action"], decision["recommended_price"], decision["tx_hash"]) == ("escalate", 99.99, None)
        assert decision["reasoning"].startswith(
            "Based on simulated demo data. Not executed: the Strategist did not request a price change."
        )

    def test_trigger_reports_the_write_as_simulated_with_no_explorer_link(self, client):
        response = client.post("/api/v1/autonomous/trigger", json={"product_id": "test-001"})

        decision = response.json()["decision"]
        assert decision["action"] == "execute"
        assert decision["reasoning"] == (
            "Based on simulated demo data. Simulated on-chain write of $89.99: no store price was changed. "
            f"{STRATEGIST_REASONING}"
        )
        assert decision["simulated_inputs"] is True
        for claim in ("bscscan", "explorer", "BNB Chain Testnet"):
            assert claim not in response.text

    def test_trigger_records_pipeline_duration(self, client):
        response = client.post(
            "/api/v1/autonomous/trigger",
            json={
                "product_id": "test-001",
                "current_price": 99.99,
            },
        )
        duration = response.json()["pipeline_duration_ms"]
        assert isinstance(duration, int)
        assert duration >= 0

    def test_trigger_lists_all_agents_executed(self, client):
        response = client.post(
            "/api/v1/autonomous/trigger",
            json={
                "product_id": "test-001",
            },
        )
        agents = response.json()["agents_executed"]
        assert "Scout" in agents
        assert "Analyst" in agents
        assert "Strategist" in agents

    def test_trigger_uses_default_values(self, client):
        """Should work with empty body using defaults."""
        response = client.post("/api/v1/autonomous/trigger", json={})
        assert response.status_code == 200
        decision = response.json()["decision"]
        assert decision["current_price"] == 99.99  # default

    def test_trigger_accepts_custom_product_category(self, client):
        response = client.post(
            "/api/v1/autonomous/trigger",
            json={
                "product_id": "fashion-001",
                "product_category": "fashion",
                "current_price": 149.99,
            },
        )
        assert response.status_code == 200

    def test_trigger_preserves_current_price(self, client):
        response = client.post(
            "/api/v1/autonomous/trigger",
            json={
                "product_id": "test-001",
                "current_price": 249.99,
            },
        )
        decision = response.json()["decision"]
        assert decision["current_price"] == 249.99


# ---------------------------------------------------------------------------
# A run that cannot complete (BUG-326): fixed text, nothing priced
# ---------------------------------------------------------------------------

ANALYST_STOPPED = (
    "The Analyst agent's answer could not be read, so the pipeline stopped before pricing. No price was changed."
)
PIPELINE_FAILED = "The pipeline failed before completing. No price was changed."


def _stream_events(response) -> list[dict]:
    return [json.loads(line.removeprefix("data: ")) for line in response.text.splitlines() if line.startswith("data: ")]


class TestRunThatCannotComplete:
    """
    An agent answer that cannot be used stops the run: no made-up assessment, no price, no
    on-chain write. The merchant gets fixed text, never what the parser or the SDK said.
    """

    def test_trigger_answers_502_with_the_fixed_message(self, client, route_module):
        route_module._orchestrator.ai = _make_fake_ai(analyst_text="not json")

        response = client.post("/api/v1/autonomous/trigger", json={"product_id": "test-001"})

        assert response.status_code == 502
        assert response.json() == {"detail": ANALYST_STOPPED}
        assert route_module._orchestrator.ai.generate_content_with_config.await_count == 2  # no Strategist

    def test_stream_ends_with_the_fixed_error_event(self, client, route_module):
        route_module._orchestrator.ai = _make_fake_ai(analyst_text="not json")

        events = _stream_events(client.get("/api/v1/autonomous/stream/test-001"))

        assert events[-1]["agent"] == "error"
        assert events[-1]["content"] == ANALYST_STOPPED
        assert events[-1]["data"] == {"failed_agent": "analyst", "reason": "unreadable_response"}
        assert not {"strategist", "execution", "pipeline"} & {event["agent"] for event in events}
        assert route_module._orchestrator.ai.generate_content_with_config.await_count == 2

    def test_trigger_answers_500_with_fixed_text_on_an_unexpected_error(self, client, route_module):
        failing = _make_fake_ai()
        failing.generate_content_with_config.side_effect = RuntimeError("upstream detail 4f2c")
        route_module._orchestrator.ai = failing

        response = client.post("/api/v1/autonomous/trigger", json={})

        assert response.status_code == 500
        assert response.json() == {"detail": PIPELINE_FAILED}
        assert "4f2c" not in response.text


# ---------------------------------------------------------------------------
# GET /api/v1/autonomous/stream/{product_id}
# ---------------------------------------------------------------------------


class TestStreamEndpoint:
    """SSE streaming pipeline — real-time agent reasoning."""

    def test_stream_returns_200_with_event_stream_content_type(self, client):
        response = client.get(
            "/api/v1/autonomous/stream/test-001",
            params={"current_price": 99.99},
        )
        assert response.status_code == 200
        assert "text/event-stream" in response.headers.get("content-type", "")

    def test_stream_returns_sse_formatted_events(self, client):
        response = client.get("/api/v1/autonomous/stream/test-001")
        content = response.text
        # SSE events start with "data: "
        lines = [line for line in content.strip().split("\n") if line.startswith("data: ")]
        assert len(lines) > 0, "No SSE data lines in response"

    def test_stream_events_are_valid_json(self, client):
        response = client.get("/api/v1/autonomous/stream/test-001")
        content = response.text
        data_lines = [line for line in content.strip().split("\n") if line.startswith("data: ")]
        for line in data_lines:
            json_str = line.replace("data: ", "", 1).strip()
            parsed = json.loads(json_str)  # Should not throw
            assert "agent" in parsed
            assert "content" in parsed

    def test_stream_includes_scout_events(self, client):
        response = client.get("/api/v1/autonomous/stream/test-001")
        agents_seen = set()
        for line in response.text.strip().split("\n"):
            if line.startswith("data: "):
                parsed = json.loads(line.replace("data: ", "", 1))
                agents_seen.add(parsed["agent"])
        assert "scout" in agents_seen

    def test_stream_includes_analyst_events(self, client):
        response = client.get("/api/v1/autonomous/stream/test-001")
        agents_seen = set()
        for line in response.text.strip().split("\n"):
            if line.startswith("data: "):
                parsed = json.loads(line.replace("data: ", "", 1))
                agents_seen.add(parsed["agent"])
        assert "analyst" in agents_seen

    def test_stream_includes_strategist_events(self, client):
        response = client.get("/api/v1/autonomous/stream/test-001")
        agents_seen = set()
        for line in response.text.strip().split("\n"):
            if line.startswith("data: "):
                parsed = json.loads(line.replace("data: ", "", 1))
                agents_seen.add(parsed["agent"])
        assert "strategist" in agents_seen

    def test_stream_ends_with_pipeline_complete(self, client):
        response = client.get("/api/v1/autonomous/stream/test-001")
        data_lines = [line for line in response.text.strip().split("\n") if line.startswith("data: ")]
        assert len(data_lines) > 0
        last_event = json.loads(data_lines[-1].replace("data: ", "", 1))
        assert last_event["agent"] == "pipeline"
        assert last_event["is_complete"] is True

    def test_stream_accepts_query_params(self, client):
        response = client.get(
            "/api/v1/autonomous/stream/test-001",
            params={
                "current_price": 149.99,
                "product_category": "fashion",
                "cost_basis": 60.00,
                "margin_floor_pct": 25.0,
            },
        )
        assert response.status_code == 200

    def test_stream_has_cache_control_headers(self, client):
        response = client.get("/api/v1/autonomous/stream/test-001")
        assert response.headers.get("cache-control") == "no-cache"


# ---------------------------------------------------------------------------
# GET /api/v1/autonomous/health
# ---------------------------------------------------------------------------


class TestHealthEndpoint:
    """Gemini connectivity and agent readiness check."""

    def test_health_returns_200(self, client):
        response = client.get("/api/v1/autonomous/health")
        assert response.status_code == 200

    def test_health_checks_gemini_through_ai_generator(self, client, ai_generate):
        """BUG-185: the connectivity probe goes through services/ai_generator.py, not a Gemini client of its own."""
        response = client.get("/api/v1/autonomous/health")
        data = response.json()
        ai_generate.assert_awaited_once()
        assert data["status"] == "healthy"
        assert data["gemini_api"] == "connected"

    def test_the_probe_is_the_services_public_generate_text(self, client, ai_generate, ai_private_generate):
        """
        The probe called ai_generator._generate, a private method. It is generate_text now, the
        service's public entry point for text, with the request the probe always made: 0.7 and
        10 tokens are what _generate was given (generate_text's own defaults are 0.3 and 1024).
        """
        response = client.get("/api/v1/autonomous/health")

        assert response.status_code == 200
        ai_generate.assert_awaited_once_with(
            "You are a health check responder.", "Return 'OK' if you can read this.", temperature=0.7, max_tokens=10
        )
        ai_private_generate.assert_not_awaited()

    def test_health_reports_agent_readiness(self, client):
        response = client.get("/api/v1/autonomous/health")
        data = response.json()
        assert data["agents"]["scout"] == "ready"
        assert data["agents"]["analyst"] == "ready"
        assert data["agents"]["strategist"] == "ready"

    def test_health_reports_model_name(self, client):
        response = client.get("/api/v1/autonomous/health")
        data = response.json()
        assert data["model"] == "gemini-3.6-flash"

    def test_health_reports_track(self, client):
        response = client.get("/api/v1/autonomous/health")
        data = response.json()
        assert "VETROX" in data["track"]

    def test_health_degrades_when_gemini_fails(self, client, ai_generate):
        ai_generate.side_effect = Exception("API down")

        response = client.get("/api/v1/autonomous/health")
        data = response.json()
        assert data["status"] == "degraded"
        assert "error" in data["gemini_api"]

    def test_health_reports_which_provider_answered(self, client):
        data = client.get("/api/v1/autonomous/health").json()

        assert (data["status"], data["gemini_api"], data["provider"]) == ("healthy", "connected", "gemini")

    def test_gemini_is_not_reported_connected_when_openai_answered(self, client, ai_generate):
        """ai_generator.generate_text falls back to OpenAI: an answer from OpenAI says nothing about Gemini."""
        ai_generate.return_value = ("OK", "openai")

        data = client.get("/api/v1/autonomous/health").json()

        assert (data["status"], data["gemini_api"], data["provider"]) == ("degraded", "error", "openai")

    def test_an_empty_gemini_answer_is_not_connected(self, client, ai_generate):
        ai_generate.return_value = ("", "gemini")

        data = client.get("/api/v1/autonomous/health").json()

        assert (data["status"], data["gemini_api"], data["provider"]) == ("degraded", "error", "gemini")

    @pytest.mark.parametrize(
        "probe",
        [
            pytest.param({"side_effect": ValueError("All AI services failed")}, id="no-provider-answered"),
            pytest.param({"return_value": ("OK", "openai")}, id="openai-answered"),
            pytest.param({"return_value": ("", "gemini")}, id="gemini-answered-nothing"),
        ],
    )
    def test_no_agent_is_ready_when_gemini_is_not_connected(self, client, ai_generate, probe):
        """The agents need Gemini itself (their requests have no OpenAI fallback): every agent used to say "ready"."""
        for name, value in probe.items():
            setattr(ai_generate, name, value)

        data = client.get("/api/v1/autonomous/health").json()

        assert data["gemini_api"] == "error"
        assert data["agents"] == {"scout": "unavailable", "analyst": "unavailable", "strategist": "unavailable"}

    def test_a_failed_probe_is_reported_with_fixed_text(self, client, ai_generate, caplog):
        """
        What the providers said stays out of the answer and out of this route's own log line, which
        names the error type only. (The probe, services/ai_generator.py's generate_text, is mocked
        here: what it logs itself is that file's own concern.)
        """
        ai_generate.side_effect = ValueError("All AI services failed: key sk-4f2c rejected")

        response = client.get("/api/v1/autonomous/health")

        data = response.json()
        assert (data["status"], data["gemini_api"], data["provider"]) == ("degraded", "error", None)
        assert "4f2c" not in response.text
        assert "4f2c" not in caplog.text
        assert "ValueError" in caplog.text

    def test_health_reports_the_model_of_services_ai_generator(self, monkeypatch, ai_generate):
        """One model constant for the app: the health check reports services.ai_generator.GEMINI_MODEL."""
        import services.ai_generator as ai_generator_module

        monkeypatch.setattr(ai_generator_module, "GEMINI_MODEL", "gemini-model-under-test")
        _stub_db_session(monkeypatch)
        module = _load_autonomous_pipeline_module()  # imports the constant now, after the patch
        module._orchestrator = module.AutonomousOrchestrator(ai=_make_fake_ai())

        data = _signed_in_client(module).get("/api/v1/autonomous/health").json()

        assert data["model"] == "gemini-model-under-test"


class _Clock:
    """The route module's clock (its _now), moved by hand."""

    def __init__(self, start: float = 1_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestHealthProbeIsCached:
    """
    The probe is a paid model call, and any signed-in user can ask for it. Decided 2026-12-15:
    its result is kept in the process's memory for 60 seconds, a failure as long as a success,
    so a burst of requests makes one model call.
    """

    HEALTH = "/api/v1/autonomous/health"
    UNAVAILABLE = {"scout": "unavailable", "analyst": "unavailable", "strategist": "unavailable"}

    @pytest.fixture
    def clock(self, route_module, monkeypatch) -> _Clock:
        clock = _Clock()
        monkeypatch.setattr(route_module, "_now", clock)
        return clock

    def test_the_result_is_kept_for_60_seconds(self, route_module):
        assert route_module.HEALTH_CACHE_SECONDS == 60

    def test_a_second_request_within_60_seconds_makes_no_model_call(self, client, ai_generate, clock):
        first = client.get(self.HEALTH).json()
        clock.advance(59)
        ai_generate.return_value = ("", "gemini")  # a probe sent now would find Gemini answering nothing
        second = client.get(self.HEALTH).json()

        assert ai_generate.await_count == 1
        assert (first["status"], first["gemini_api"], first["provider"]) == ("healthy", "connected", "gemini")
        assert second == first

    def test_the_probe_runs_again_once_60_seconds_have_passed(self, client, ai_generate, clock):
        first = client.get(self.HEALTH).json()
        clock.advance(60)
        ai_generate.return_value = ("OK", "openai")  # by now Gemini fails and OpenAI answers
        second = client.get(self.HEALTH).json()

        assert ai_generate.await_count == 2
        assert first["status"] == "healthy"
        assert (second["status"], second["gemini_api"], second["provider"]) == ("degraded", "error", "openai")

    def test_every_provider_failing_is_cached_for_the_same_60_seconds(self, client, ai_generate, clock):
        ai_generate.side_effect = ValueError("All AI services failed: key sk-4f2c rejected")
        first = client.get(self.HEALTH)
        ai_generate.side_effect = None  # the providers answer again
        clock.advance(59)
        second = client.get(self.HEALTH)
        clock.advance(1)
        third = client.get(self.HEALTH)

        assert ai_generate.await_count == 2  # the first request's probe, then the third's
        for response in (first, second):
            data = response.json()
            assert response.status_code == 200
            assert (data["status"], data["gemini_api"], data["provider"]) == ("degraded", "error", None)
            assert data["agents"] == self.UNAVAILABLE
            assert "4f2c" not in response.text  # fixed text, from the cache too
        assert second.json() == first.json()
        assert third.json()["status"] == "healthy"

    def test_the_answer_says_when_the_probe_ran(self, client, clock):
        """An answer can be up to a minute old: "checked_at" is when its probe finished (ISO 8601, UTC)."""
        before = datetime.now(UTC)
        first = client.get(self.HEALTH).json()
        after = datetime.now(UTC)
        clock.advance(30)
        second = client.get(self.HEALTH).json()

        assert before <= datetime.fromisoformat(first["checked_at"]) <= after
        assert second["checked_at"] == first["checked_at"]

    async def test_a_burst_of_requests_makes_one_model_call(self, route_module, ai_generate):
        """Requests that arrive while the probe is still out wait for its result: none starts a probe of its own."""
        provider_answers = asyncio.Event()

        async def slow_probe(*args, **kwargs):
            await provider_answers.wait()
            return "OK", "gemini"

        ai_generate.side_effect = slow_probe
        user = _fake_current_user()
        burst = [asyncio.ensure_future(route_module.autonomous_health(current_user=user)) for _ in range(5)]
        for _ in range(10):  # every request gets to its probe, or to its wait for the one that is out
            await asyncio.sleep(0)
        probes_while_the_first_is_out = ai_generate.await_count
        provider_answers.set()
        answers = await asyncio.gather(*burst)

        assert (probes_while_the_first_is_out, ai_generate.await_count) == (1, 1)
        assert [answer["status"] for answer in answers] == ["healthy"] * 5
        assert len({answer["checked_at"] for answer in answers}) == 1

    async def test_a_cancelled_probe_is_not_cached(self, route_module, ai_generate):
        """A request cancelled while its probe is out leaves nothing behind: the next request asks again."""
        user = _fake_current_user()
        ai_generate.side_effect = asyncio.CancelledError()
        with pytest.raises(asyncio.CancelledError):
            await route_module.autonomous_health(current_user=user)
        ai_generate.side_effect = None

        answer = await route_module.autonomous_health(current_user=user)

        assert ai_generate.await_count == 2
        assert (answer["status"], answer["provider"]) == ("healthy", "gemini")

    def test_each_process_starts_with_nothing_cached(self, route_module, ai_generate):
        """Loading the module asks no provider: the first request does."""
        ai_generate.assert_not_awaited()
        assert route_module._health_probe is None


# ---------------------------------------------------------------------------
# Request Validation (422 errors)
# ---------------------------------------------------------------------------


class TestRequestValidation:
    """Pydantic schema validation at the API boundary."""

    def test_trigger_rejects_negative_price(self, client, route_module):
        """It used to accept it ("a documentation test": the status could be 200 or 422)."""
        route_module._orchestrator.ai = _make_fake_ai()
        response = client.post(
            "/api/v1/autonomous/trigger",
            json={
                "product_id": "test-001",
                "current_price": -10.00,
            },
        )
        assert response.status_code == 422
        route_module._orchestrator.ai.generate_content_with_config.assert_not_awaited()

    def test_trigger_rejects_invalid_json(self, client):
        response = client.post(
            "/api/v1/autonomous/trigger",
            content="this is not json",
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422

    def test_stream_with_nonexistent_product_still_runs(self, client):
        """Pipeline should work with any product_id — it's not DB-bound."""
        response = client.get("/api/v1/autonomous/stream/nonexistent-product-xyz")
        assert response.status_code == 200


TRIGGER = "/api/v1/autonomous/trigger"
STREAM = "/api/v1/autonomous/stream/test-001"
# JSON literals Python's json module reads as floats that are not finite (1e400 overflows to infinity).
NOT_FINITE = ["NaN", "Infinity", "-Infinity", "1e400"]


def _post_json_text(client, path: str, body: str):
    """POST a JSON body given as text: NaN and Infinity are literals json.loads reads, and httpx will not write."""
    return client.post(path, content=body, headers={"Content-Type": "application/json"})


class TestInputValidation:
    """
    The trigger and the stream accepted any price, cost and margin: a zero or negative price, NaN
    or infinity, a price or cost of 1e26 and more (too large to round to the cent: the Strategist
    was told "- Minimum price: $nan"), a margin of a million percent, an empty or very long product
    id. Each is now rejected with 422 before anything runs; the defaults are unchanged.
    """

    @pytest.fixture
    def model_calls(self, route_module):
        route_module._orchestrator.ai = _make_fake_ai()
        return route_module._orchestrator.ai.generate_content_with_config

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("current_price", 0),
            ("current_price", -0.01),
            ("current_price", 1_000_000_000.01),
            ("current_price", 1e26),
            ("cost_basis", -0.01),
            ("cost_basis", 1_000_000_000.01),
            ("cost_basis", 1e26),
            ("cost_basis", 1e300),
            ("margin_floor_pct", -0.01),
            ("margin_floor_pct", 1000.01),
            ("margin_floor_pct", 1_000_000),
            ("product_id", ""),
            ("product_id", "p" * 256),
        ],
    )
    @pytest.mark.parametrize("path", [TRIGGER])
    def test_rejects_a_value_out_of_range(self, client, model_calls, path, field, value):
        response = client.post(path, json={"product_id": "test-001", field: value})

        assert response.status_code == 422
        assert field in response.text
        model_calls.assert_not_awaited()

    @pytest.mark.parametrize("literal", NOT_FINITE)
    @pytest.mark.parametrize("field", ["current_price", "cost_basis", "margin_floor_pct"])
    @pytest.mark.parametrize("path", [TRIGGER])
    def test_rejects_a_number_that_is_not_finite(self, client, model_calls, path, field, literal):
        """
        A 422 that names the field. FastAPI's 422 lists the rejected input, and a NaN or infinite
        input cannot be written as JSON: the response failed (500) until the body turned it into text.
        """
        response = _post_json_text(client, path, f'{{"product_id": "test-001", "{field}": {literal}}}')

        assert response.status_code == 422
        (error,) = response.json()["detail"]
        assert (error["loc"], error["msg"]) == (["body", field], "Input should be a finite number")
        model_calls.assert_not_awaited()

    @pytest.mark.parametrize(
        ("path", "field"),
        [
            (TRIGGER, "product_id"),
            (TRIGGER, "product_category"),
        ],
    )
    def test_rejects_a_non_finite_number_in_any_other_field(self, client, model_calls, path, field):
        response = _post_json_text(client, path, f'{{"{field}": NaN}}')

        assert response.status_code == 422
        assert [error["loc"] for error in response.json()["detail"]] == [["body", field]]
        model_calls.assert_not_awaited()

    @pytest.mark.parametrize(
        ("body", "loc"),
        [
            ('{"product_id": [NaN]}', ["body", "product_id"]),
            ('{"product_id": {"a": [1, Infinity]}}', ["body", "product_id"]),
            ('{"current_price": [NaN]}', ["body", "current_price"]),
            ("NaN", ["body"]),
            ("[-Infinity]", ["body"]),
        ],
    )
    @pytest.mark.parametrize("path", [TRIGGER])
    def test_rejects_a_non_finite_number_held_at_any_depth(self, client, model_calls, path, body, loc):
        response = _post_json_text(client, path, body)

        assert response.status_code == 422
        assert [error["loc"] for error in response.json()["detail"]] == [loc]
        model_calls.assert_not_awaited()

    @pytest.mark.parametrize("path", [TRIGGER])
    def test_a_non_finite_number_under_an_unknown_key_changes_nothing(self, client, path):
        """Keys the request does not have are ignored, as before; so is what they hold."""
        assert _post_json_text(client, path, '{"note": NaN}').status_code == 200

    @pytest.mark.parametrize(
        "body",
        [
            {"current_price": 0.01},
            {"current_price": 1_000_000_000},
            {"cost_basis": 0},
            {"cost_basis": 1_000_000_000},
            {"margin_floor_pct": 0},
            {"margin_floor_pct": 1000},
            {"cost_basis": 1_000_000_000, "margin_floor_pct": 1000},
            {"product_id": "p"},
            {"product_id": "p" * 255},
        ],
    )
    @pytest.mark.parametrize("path", [TRIGGER])
    def test_accepts_the_edges_of_each_range(self, client, path, body):
        assert client.post(path, json=body).status_code == 200

    def test_the_largest_cost_and_margin_give_a_minimum_price_the_strategist_is_told(self, client, model_calls):
        """With a cost of 1e26 or more, the Strategist was told "- Minimum price: $nan"."""
        response = client.post(
            TRIGGER, json={"product_id": "test-001", "cost_basis": 1_000_000_000, "margin_floor_pct": 1000}
        )

        assert response.status_code == 200
        strategist_prompt = model_calls.await_args_list[2].kwargs["contents"]
        assert "- Minimum price: $11000000000.00\n" in strategist_prompt
        assert "$nan" not in strategist_prompt

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("current_price", "0"),
            ("current_price", "-1"),
            ("current_price", "1000000000.01"),
            ("cost_basis", "-0.01"),
            ("cost_basis", "1000000000.01"),
            ("cost_basis", "1e26"),
            ("margin_floor_pct", "-1"),
            ("margin_floor_pct", "1000.5"),
            *[
                (name, literal)
                for name in ("current_price", "cost_basis", "margin_floor_pct")
                for literal in ("nan", "inf", "-inf", "1e400")
            ],
        ],
    )
    def test_the_stream_rejects_a_query_value_out_of_range(self, client, model_calls, name, value):
        response = client.get(STREAM, params={name: value})

        assert response.status_code == 422
        model_calls.assert_not_awaited()

    def test_the_stream_rejects_an_over_long_product_id(self, client, model_calls):
        response = client.get(f"/api/v1/autonomous/stream/{'p' * 256}")

        assert response.status_code == 422
        model_calls.assert_not_awaited()

    @pytest.mark.parametrize(
        "params",
        [
            pytest.param({"current_price": 0.01, "cost_basis": 0, "margin_floor_pct": 1000}, id="lowest"),
            pytest.param(
                {"current_price": 1_000_000_000, "cost_basis": 1_000_000_000, "margin_floor_pct": 1000}, id="highest"
            ),
        ],
    )
    def test_the_stream_accepts_the_edges_of_each_range(self, client, params):
        response = client.get(f"/api/v1/autonomous/stream/{'p' * 255}", params=params)

        assert response.status_code == 200


# ---------------------------------------------------------------------------
# Response Headers & CORS
# ---------------------------------------------------------------------------


class TestResponseHeaders:
    """Verify response headers are correct for SSE and caching."""

    def test_stream_has_no_cache_header(self, client):
        response = client.get("/api/v1/autonomous/stream/test-001")
        assert response.headers.get("cache-control") == "no-cache"

    def test_stream_has_keep_alive_connection(self, client):
        response = client.get("/api/v1/autonomous/stream/test-001")
        assert response.headers.get("connection") == "keep-alive"

    def test_trigger_returns_json_content_type(self, client):
        response = client.post("/api/v1/autonomous/trigger", json={})
        assert "application/json" in response.headers.get("content-type", "")
