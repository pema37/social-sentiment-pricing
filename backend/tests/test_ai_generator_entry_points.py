"""
AIGeneratorService's public entry points for model calls made outside services/ai_generator.py
(BUG-076, BUG-358):

- generate_text: plain text in and out; Gemini first, OpenAI (OPENAI_MODEL) when Gemini fails.
- stream_content_with_config: the streaming sibling of generate_content_with_config (the
  SDK's own config: system instruction, thinking level, output cap); no OpenAI fallback.
- generate_openai_chat: one OpenAI chat-completions request, for callers that run their
  own provider order (the support chat's conversation, per-mention sentiment).

Provider errors are logged by type and short status only: their text can echo the prompt.
"""

import logging
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.ai_generator import (
    GEMINI_MODEL,
    OPENAI_MODEL,
    AIGeneratorService,
    GeminiUnavailableError,
    OpenAIUnavailableError,
)

SECRET = "SECRET-PROMPT-TEXT"


class _ProviderError(Exception):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def _service(gemini_client=None, openai_client=None, new_api=True):
    svc = AIGeneratorService.__new__(AIGeneratorService)
    svc.gemini_client = gemini_client
    svc._using_new_api = new_api and gemini_client is not None
    svc.gemini_model_name = GEMINI_MODEL
    svc.openai_client = openai_client
    svc.openai_model = OPENAI_MODEL
    return svc


def _gemini_sync_client(text=None, error=None):
    """A google-genai client whose sync generate_content answers `text` (what _generate uses)."""
    client = MagicMock(name="genai.Client")
    if error is not None:
        client.models.generate_content.side_effect = error
    else:
        client.models.generate_content.return_value.text = text
    return client


def _openai_client(content=None, error=None):
    client = MagicMock(name="AsyncOpenAI")
    response = MagicMock()
    response.choices = [MagicMock()]
    response.choices[0].message.content = content
    client.chat.completions.create = AsyncMock(return_value=response, side_effect=error)
    return client


async def _chunks(*items, error=None):
    for item in items:
        yield item
    if error is not None:
        raise error


def _gemini_stream_client(stream=None, error=None):
    client = MagicMock(name="genai.Client")
    client.aio.models.generate_content_stream = AsyncMock(return_value=stream, side_effect=error)
    return client


# ===========================================================================
# generate_text
# ===========================================================================


class TestGenerateText:
    async def test_gemini_answers_first(self):
        gemini = _gemini_sync_client(text="  Gemini answer  ")
        openai = _openai_client(content="unused")

        result = await _service(gemini, openai).generate_text("System prompt", "User message")

        assert result == ("Gemini answer", "gemini")
        # One prompt, no request config: no output cap, the model's default thinking level.
        gemini.models.generate_content.assert_called_once_with(
            model=GEMINI_MODEL, contents="System prompt\n\n---\n\nUser message"
        )
        openai.chat.completions.create.assert_not_awaited()

    async def test_openai_fallback_gets_the_temperature_and_token_limit(self):
        gemini = _gemini_sync_client(error=_ProviderError(f"404 echo {SECRET}"))
        openai = _openai_client(content="  OpenAI answer  ")

        result = await _service(gemini, openai).generate_text("sys", "msg", temperature=0.5, max_tokens=300)

        assert result == ("OpenAI answer", "openai")
        openai.chat.completions.create.assert_awaited_once_with(
            model=OPENAI_MODEL,
            messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "msg"}],
            reasoning_effort="none",
            temperature=0.5,
            max_completion_tokens=300,
        )

    async def test_defaults_apply_to_the_openai_fallback(self):
        openai = _openai_client(content="answer")

        await _service(openai_client=openai).generate_text("sys", "msg")

        kwargs = openai.chat.completions.create.await_args.kwargs
        assert (kwargs["temperature"], kwargs["max_completion_tokens"]) == (0.3, 1024)

    async def test_legacy_sdk_client(self):
        legacy = MagicMock(name="GenerativeModel")
        legacy.generate_content.return_value.text = " legacy answer "

        result = await _service(legacy, new_api=False).generate_text("sys", "msg")

        assert result == ("legacy answer", "gemini")
        legacy.generate_content.assert_called_once_with("sys\n\n---\n\nmsg")

    async def test_every_provider_failing_raises_value_error_without_provider_text(self, caplog):
        gemini = _gemini_sync_client(error=_ProviderError(f"Gemini echoed {SECRET}"))
        openai = _openai_client(error=_ProviderError(f"OpenAI echoed {SECRET}", status_code=429))

        with caplog.at_level(logging.WARNING, logger="services.ai_generator"):
            with pytest.raises(ValueError, match="All AI services failed") as raised:
                await _service(gemini, openai).generate_text("sys", "msg")

        assert SECRET not in str(raised.value)
        assert SECRET not in caplog.text

    async def test_no_provider_raises_value_error(self):
        with pytest.raises(ValueError, match="No AI service available"):
            await _service().generate_text("sys", "msg")


# ===========================================================================
# stream_content_with_config
# ===========================================================================


class TestStreamContentWithConfig:
    async def test_yields_the_sdk_chunks_unchanged(self):
        first, second = MagicMock(text="one"), MagicMock(text="two")
        client = _gemini_stream_client(stream=_chunks(first, second))
        config = object()

        chunks = [c async for c in _service(client).stream_content_with_config("prompt", config=config)]

        assert chunks[0] is first and chunks[1] is second and len(chunks) == 2
        client.aio.models.generate_content_stream.assert_awaited_once_with(
            model=GEMINI_MODEL, contents="prompt", config=config
        )

    async def test_model_defaults_to_the_app_model_and_can_be_overridden(self):
        client = MagicMock(name="genai.Client")
        client.aio.models.generate_content_stream = AsyncMock(side_effect=lambda **kwargs: _chunks())
        svc = _service(client)

        [c async for c in svc.stream_content_with_config("x")]
        [c async for c in svc.stream_content_with_config("x", model="other-model")]

        calls = client.aio.models.generate_content_stream.await_args_list
        assert [call.kwargs["model"] for call in calls] == [GEMINI_MODEL, "other-model"]
        assert calls[0].kwargs["config"] is None

    @pytest.mark.parametrize("has_client,new_api", [(False, True), (True, False)])
    async def test_raises_when_gemini_is_not_on_the_google_genai_sdk(self, has_client, new_api):
        client = _gemini_stream_client(stream=_chunks()) if has_client else None
        svc = _service(client, new_api=new_api)

        with pytest.raises(GeminiUnavailableError):
            [c async for c in svc.stream_content_with_config("x")]

        if client is not None:
            client.aio.models.generate_content_stream.assert_not_awaited()

    async def test_a_failed_request_is_logged_by_type_only_and_reraised(self, caplog):
        client = _gemini_stream_client(error=ValueError(f"404 echo {SECRET}"))

        with caplog.at_level(logging.WARNING, logger="services.ai_generator"):
            with pytest.raises(ValueError, match=SECRET):
                [c async for c in _service(client).stream_content_with_config("x", purpose="unit.stream")]

        assert "ValueError" in caplog.text and "unit.stream" in caplog.text
        assert SECRET not in caplog.text

    async def test_an_error_mid_stream_comes_after_the_chunks_before_it(self, caplog):
        first = MagicMock(text="partial")
        client = _gemini_stream_client(stream=_chunks(first, error=ConnectionError(SECRET)))
        received = []

        with caplog.at_level(logging.WARNING, logger="services.ai_generator"):
            with pytest.raises(ConnectionError):
                async for chunk in _service(client).stream_content_with_config("x", purpose="unit.stream"):
                    received.append(chunk)

        assert received == [first]
        assert "ConnectionError" in caplog.text and SECRET not in caplog.text

    async def test_closing_the_stream_early_closes_the_sdk_stream(self):
        closed = []

        async def sdk_stream():
            try:
                yield MagicMock(text="one")
                yield MagicMock(text="two")
            finally:
                closed.append(True)

        client = _gemini_stream_client(stream=sdk_stream())
        stream = _service(client).stream_content_with_config("x")

        await stream.__anext__()
        await stream.aclose()

        assert closed == [True]


# ===========================================================================
# generate_openai_chat
# ===========================================================================


MESSAGES = [
    {"role": "system", "content": "You are helpful."},
    {"role": "user", "content": "Q1"},
    {"role": "assistant", "content": "A1"},
    {"role": "user", "content": "Q2"},
]


class TestGenerateOpenAIChat:
    async def test_sends_the_messages_and_returns_the_content_unchanged(self):
        openai = _openai_client(content="  Answer with spaces  ")

        answer = await _service(openai_client=openai).generate_openai_chat(
            MESSAGES, temperature=0.1, max_tokens=300, timeout=25.0, purpose="unit"
        )

        assert answer == "  Answer with spaces  "
        openai.chat.completions.create.assert_awaited_once_with(
            model=OPENAI_MODEL,
            messages=MESSAGES,
            reasoning_effort="none",
            temperature=0.1,
            max_completion_tokens=300,
            timeout=25.0,
        )

    async def test_sends_no_timeout_unless_one_is_given(self):
        """openai treats timeout=None as "no timeout at all"; leaving it out keeps the client's own."""
        openai = _openai_client(content="ok")

        await _service(openai_client=openai).generate_openai_chat(MESSAGES)

        kwargs = openai.chat.completions.create.await_args.kwargs
        assert "timeout" not in kwargs
        assert (kwargs["temperature"], kwargs["max_completion_tokens"]) == (0.7, 800)

    async def test_never_asks_gemini(self):
        gemini = _gemini_sync_client(text="unused")
        openai = _openai_client(content="ok")

        await _service(gemini, openai).generate_openai_chat(MESSAGES)

        gemini.models.generate_content.assert_not_called()
        gemini.aio.models.generate_content.assert_not_called()

    async def test_no_text_is_returned_as_none(self):
        openai = _openai_client(content=None)

        assert await _service(openai_client=openai).generate_openai_chat(MESSAGES) is None

    async def test_raises_when_openai_is_not_configured(self):
        gemini = _gemini_sync_client(text="unused")

        with pytest.raises(OpenAIUnavailableError):
            await _service(gemini).generate_openai_chat(MESSAGES)

        gemini.models.generate_content.assert_not_called()

    async def test_an_sdk_error_is_logged_without_its_text_and_reraised_unchanged(self, caplog):
        error = _ProviderError(f"429 echo {SECRET}", status_code=429)
        openai = _openai_client(error=error)

        with caplog.at_level(logging.WARNING, logger="services.ai_generator"):
            with pytest.raises(_ProviderError) as raised:
                await _service(openai_client=openai).generate_openai_chat(MESSAGES, purpose="unit.chat")

        assert raised.value is error
        assert "_ProviderError(status_code=429)" in caplog.text and "unit.chat" in caplog.text
        assert SECRET not in caplog.text
