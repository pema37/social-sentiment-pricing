"""AIGeneratorService.generate_content_with_config: the shared Gemini entry point for
requests that need the SDK's own options (tools, response schemas, thinking)."""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.genai import types

from services.ai_generator import GEMINI_MODEL, AIGeneratorService, GeminiUnavailableError


def _service(client=None, new_api=True):
    svc = AIGeneratorService.__new__(AIGeneratorService)
    svc.gemini_client = client
    svc._using_new_api = new_api
    svc.gemini_model_name = GEMINI_MODEL
    svc.openai_client = None
    return svc


def _client(result=None, error=None):
    client = MagicMock()
    client.aio.models.generate_content = AsyncMock(return_value=result, side_effect=error)
    return client


def test_supports_gemini_config_requires_a_new_sdk_client():
    assert _service(_client(), new_api=True).supports_gemini_config() is True
    assert _service(_client(), new_api=False).supports_gemini_config() is False
    assert _service(None).supports_gemini_config() is False


async def test_passes_the_request_through_and_returns_the_sdk_response_unchanged():
    response = object()
    client = _client(result=response)
    config = {"thinking_config": {"thinking_level": "low"}}

    out = await _service(client).generate_content_with_config(["hi"], config=config, purpose="unit")

    assert out is response
    # The config and a time limit (BUG-1110): tests/test_ai_time_limits.py.
    client.aio.models.generate_content.assert_awaited_once_with(
        model=GEMINI_MODEL,
        contents=["hi"],
        config=types.GenerateContentConfig(**config, http_options=types.HttpOptions(timeout=120_000)),
    )


async def test_model_defaults_to_the_app_model_and_can_be_overridden():
    client = _client(result="ok")
    svc = _service(client)

    await svc.generate_content_with_config("x")
    await svc.generate_content_with_config("x", model="other-model")

    models = [call.kwargs["model"] for call in client.aio.models.generate_content.await_args_list]
    assert models == [GEMINI_MODEL, "other-model"]


@pytest.mark.parametrize("has_client,new_api", [(False, True), (True, False)])
async def test_raises_when_the_gemini_sdk_is_unavailable(has_client, new_api):
    client = _client() if has_client else None
    svc = _service(client, new_api=new_api)

    with pytest.raises(GeminiUnavailableError):
        await svc.generate_content_with_config("x")

    if client is not None:
        client.aio.models.generate_content.assert_not_awaited()


async def test_an_sdk_error_is_logged_by_type_only_and_reraised(caplog):
    client = _client(error=ValueError("secret prompt text"))

    with caplog.at_level(logging.WARNING, logger="services.ai_generator"):
        with pytest.raises(ValueError, match="secret prompt text"):
            await _service(client).generate_content_with_config("x", purpose="scout")

    assert "ValueError" in caplog.text and "scout" in caplog.text
    assert "secret prompt text" not in caplog.text
