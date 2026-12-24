"""
GET /api/v1/visual-pricing/health (public) says whether the Visual Pricing demo can run: whether
services/ai_generator.py runs Gemini on the google-genai SDK, `ai_generator.supports_gemini_config()`.
The demo's analyses send thinking levels and images, which need that SDK.

Until 2026-12-14 the check read `ai_clients.gemini3_client is not None`, a property of AIClients that
handed out ai_generator's SDK client to whoever asked (BUG-358 follow-up). The property is gone; the
answers are the same for every configuration.

The real route module, mounted where main.py mounts it and driven by Starlette's TestClient, with the
real AIGeneratorService holding stand-in SDK clients. Nothing leaves the process, and the health check
sends no request to any provider.
"""

import importlib
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

HEALTH = "/api/v1/visual-pricing/health"
READY = {
    "status": "healthy",
    "gemini_available": True,
    "demo_ready": True,
    "message": "Visual Pricing Intelligence demo is ready!",
}
NOT_READY = {
    "status": "degraded",
    "gemini_available": False,
    "demo_ready": False,
    "message": "Gemini 3 client not configured. Check GEMINI_API_KEY.",
}


@pytest.fixture(scope="module")
def visual_pricing(real_application_modules):
    """The route module, imported the way main.py imports it."""
    return importlib.import_module("api.v1.routes.visual_pricing")


@pytest.fixture
def client(visual_pricing):
    app = FastAPI()
    app.include_router(visual_pricing.router, prefix="/api/v1")
    with TestClient(app, base_url="https://api.actualprice.test") as test_client:
        yield test_client


@pytest.fixture
def ai(visual_pricing, monkeypatch):
    """Installs the real AIGeneratorService, with the given stand-in SDK clients, as
    services.ai_generator.ai_generator (the route looks the singleton up when it runs)."""
    module = importlib.import_module("services.ai_generator")

    def build(gemini=None, openai=None, new_api=True):
        svc = module.AIGeneratorService.__new__(module.AIGeneratorService)
        svc.gemini_client = gemini
        svc._using_new_api = new_api and gemini is not None
        svc.gemini_model_name = module.GEMINI_MODEL
        svc.openai_client = openai
        svc.openai_model = module.OPENAI_MODEL
        monkeypatch.setattr(module, "ai_generator", svc)
        return svc

    return build


def test_gemini_on_google_genai_is_ready(client, ai):
    gemini, openai = MagicMock(name="genai.Client"), MagicMock(name="AsyncOpenAI")
    ai(gemini, openai)

    response = client.get(HEALTH)

    assert (response.status_code, response.json()) == (200, READY)
    assert (gemini.mock_calls, openai.mock_calls) == ([], [])  # checking health sends no request


@pytest.mark.parametrize(
    "gemini,openai,new_api",
    [
        pytest.param(None, None, True, id="no-provider"),
        pytest.param(None, MagicMock(name="AsyncOpenAI"), True, id="openai-only"),
        pytest.param(MagicMock(name="GenerativeModel"), MagicMock(name="AsyncOpenAI"), False, id="legacy-sdk"),
    ],
)
def test_without_gemini_on_google_genai_it_is_degraded(client, ai, gemini, openai, new_api):
    ai(gemini, openai, new_api=new_api)

    response = client.get(HEALTH)

    assert (response.status_code, response.json()) == (200, NOT_READY)


def test_the_answer_is_ai_generators_supports_gemini_config(client, ai):
    svc = ai(MagicMock(name="genai.Client"))
    svc.supports_gemini_config = MagicMock(return_value=False)

    assert client.get(HEALTH).json() == NOT_READY
    svc.supports_gemini_config.assert_called_once_with()
