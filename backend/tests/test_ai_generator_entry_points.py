"""
AIGeneratorService's public entry points for model calls made outside services/ai_generator.py
(BUG-076, BUG-358):

- generate_text: plain text in and out; Gemini first, OpenAI (OPENAI_MODEL) when Gemini fails.
- stream_content_with_config: the streaming sibling of generate_content_with_config (the
  SDK's own config: system instruction, thinking level, output cap); no OpenAI fallback.
- generate_openai_chat: one OpenAI chat-completions request, for callers that run their
  own provider order (the support chat's conversation, per-mention sentiment).

Provider errors are logged by type and short status only: their text can echo the prompt.

BUG-710: what an answer may hold, what happens with one that is of no use, and who pays when OpenAI
is asked after it. BUG-1042: the error line of a feature that no provider is left to answer.
"""

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.genai import types

from services.ai_generator import (
    GEMINI_MODEL,
    OPENAI_MODEL,
    AIGeneratorService,
    GeminiUnavailableError,
    OpenAIUnavailableError,
    no_ai_answer,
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


def _gemini_client(text=None, error=None, answer=None):
    """A google-genai client whose generate_content answers `text`, or `answer` as it is."""
    client = MagicMock(name="genai.Client")
    client.aio.models.generate_content = AsyncMock(return_value=answer or MagicMock(text=text), side_effect=error)
    return client


def _answer(text, finish_reason="STOP"):
    """One answer of Gemini's (or one chunk of a stream), as google-genai gives it."""
    parts = [] if text is None else [types.Part(text=text)]
    candidate = types.Candidate(content=types.Content(role="model", parts=parts), finish_reason=finish_reason)
    return types.GenerateContentResponse(candidates=[candidate])


def _text_config(max_output_tokens=8192):
    """What a plain text request asks for: a limit and a level (BUG-710), and a time limit (BUG-1110)."""
    return types.GenerateContentConfig(
        max_output_tokens=max_output_tokens,
        thinking_config=types.ThinkingConfig(thinking_level="low"),
        http_options=types.HttpOptions(timeout=60_000),
    )


def _openai_client(content=None, error=None, finish_reason="stop"):
    client = MagicMock(name="AsyncOpenAI")
    response = MagicMock()
    response.choices = [MagicMock(finish_reason=finish_reason)]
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
        gemini = _gemini_client(text="  Gemini answer  ")
        openai = _openai_client(content="unused")

        result = await _service(gemini, openai).generate_text("System prompt", "User message")

        assert result == ("Gemini answer", "gemini")
        gemini.aio.models.generate_content.assert_awaited_once_with(
            model=GEMINI_MODEL, contents="System prompt\n\n---\n\nUser message", config=_text_config()
        )
        openai.chat.completions.create.assert_not_awaited()

    async def test_a_caller_of_long_lists_may_ask_for_more(self):
        gemini = _gemini_client(text="answer")

        await _service(gemini).generate_text("sys", "msg", gemini_max_tokens=16_384)

        assert gemini.aio.models.generate_content.await_args.kwargs["config"] == _text_config(16_384)

    async def test_openai_fallback_gets_the_temperature_and_token_limit(self):
        gemini = _gemini_client(error=_ProviderError(f"404 echo {SECRET}"))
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
        legacy.generate_content.assert_called_once_with(
            "sys\n\n---\n\nmsg", generation_config={"max_output_tokens": 8192}, request_options={"timeout": 60}
        )

    async def test_every_provider_failing_raises_value_error_without_provider_text(self, caplog):
        gemini = _gemini_client(error=_ProviderError(f"Gemini echoed {SECRET}"))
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
# An answer that was billed and is of no use (BUG-710)
# ===========================================================================


OF_NO_USE = {
    "no text": _answer(None, "MAX_TOKENS"),  # the model was still thinking when it reached the limit
    "blank": _answer(" \n"),
    "cut off": _answer('{"summary": "Reviews turned after', "MAX_TOKENS"),
}


@pytest.fixture
def budget(monkeypatch):
    """The AI budget of the user who asks: `left` calls are left, `asked` counts who wanted one more. How
    core/rate_limit.py gets there: tests/integration_security/test_ai_budgets.py."""
    state = SimpleNamespace(left=5, asked=0)

    def one_more_ai_call():
        state.asked += 1
        state.left -= 1
        return state.left >= 0

    monkeypatch.setitem(AIGeneratorService._generate.__globals__, "one_more_ai_call", one_more_ai_call)
    return state


class TestAnAnswerOfNoUse:
    @pytest.mark.parametrize("answer", OF_NO_USE.values(), ids=OF_NO_USE)
    async def test_openai_is_asked_as_a_second_call(self, budget, answer):
        openai = _openai_client(content="OpenAI answer")

        result = await _service(_gemini_client(answer=answer), openai).generate_text("sys", "msg")

        assert result == ("OpenAI answer", "openai")
        assert budget.asked == 1

    @pytest.mark.parametrize("answer", OF_NO_USE.values(), ids=OF_NO_USE)
    async def test_openai_is_not_asked_when_the_budget_has_no_second_call(self, budget, answer):
        budget.left = 0
        openai = _openai_client(content="OpenAI answer")

        with pytest.raises(ValueError, match="No AI service available"):
            await _service(_gemini_client(answer=answer), openai).generate_text("sys", "msg")

        openai.chat.completions.create.assert_not_awaited()

    @pytest.mark.parametrize("answer", OF_NO_USE.values(), ids=OF_NO_USE)
    async def test_without_openai_the_caller_gets_an_error_and_not_half_a_text(self, answer):
        with pytest.raises(ValueError, match="No AI service available") as raised:
            await _service(_gemini_client(answer=answer)).generate_text("sys", "msg")

        assert no_ai_answer(raised.value) is False  # Gemini works: no 503 for the merchant

    @pytest.mark.parametrize(
        "error",
        [ConnectionError("no route"), TimeoutError(), *(_ProviderError("refused", code) for code in (400, 429, 503))],
        ids=["no connection", "time limit", "400", "429", "503"],
    )
    async def test_a_request_without_an_answer_and_openai_are_one_call(self, budget, error):
        budget.left = 0
        openai = _openai_client(content="OpenAI answer")

        result = await _service(_gemini_client(error=error), openai).generate_text("sys", "msg")

        assert result == ("OpenAI answer", "openai")
        assert budget.asked == 0

    async def test_a_whole_answer_is_one_call(self, budget):
        assert await _service(_gemini_client(answer=_answer("Fine.")), _openai_client()).generate_text("s", "m") == (
            "Fine.",
            "gemini",
        )
        assert budget.asked == 0


# ===========================================================================
# No provider is left to answer (BUG-1042)
# ===========================================================================


@pytest.fixture
def clock(monkeypatch):
    """The time by which the error lines are bounded; none was written before the test."""
    names = AIGeneratorService._generate.__globals__
    now = SimpleNamespace(seconds=1000.0)
    monkeypatch.setitem(names, "_no_provider_left_logged", {})
    monkeypatch.setitem(names, "time", SimpleNamespace(monotonic=lambda: now.seconds))
    return now


def _error_lines(caplog):
    return [record.getMessage() for record in caplog.records if record.levelno >= logging.ERROR]


class TestNoProviderIsLeft:
    LINE = "No AI provider is left to answer: purpose={} error={}"

    async def test_the_explanation_of_a_price_says_so(self, clock, caplog):
        svc = _service(_gemini_client(error=_ProviderError(f"429 echo {SECRET}", status_code=429)))

        explanation = await svc.generate_pricing_explanation("Mug", 10.0, 12.0)

        assert explanation["ai_generated"] is False  # the merchant reads the built-in text
        assert _error_lines(caplog) == [self.LINE.format("pricing.explanation", "_ProviderError")]

    async def test_one_line_in_ten_minutes(self, clock, caplog):
        svc = _service(_gemini_client(error=ConnectionError(SECRET)))
        line = self.LINE.format("pricing.explanation", "ConnectionError")

        async def lines_after(seconds):
            clock.seconds += seconds
            for _request in range(3):
                await svc.generate_pricing_explanation("Mug", 10.0, 12.0)
            return _error_lines(caplog)

        assert await lines_after(0) == [line]
        assert await lines_after(599) == [line]
        assert await lines_after(1) == [line, line]

    async def test_each_purpose_has_its_own_line(self, clock, caplog):
        svc = _service(_gemini_client(error=ConnectionError(SECRET)))

        for purpose in ("one", "two", "one"):
            with pytest.raises(ValueError):
                await svc.generate_text("sys", "msg", purpose=purpose)

        assert _error_lines(caplog) == [self.LINE.format(name, "ConnectionError") for name in ("one", "two")]

    async def test_an_answer_of_no_use_counts_too(self, clock, caplog):
        await _service(_gemini_client(answer=OF_NO_USE["cut off"])).generate_pricing_explanation("Mug", 10.0, 12.0)

        assert _error_lines(caplog) == [self.LINE.format("pricing.explanation", "UnusableAnswerError")]

    async def test_openai_failing_too_has_its_own_line(self, clock, caplog):
        svc = _service(_gemini_client(error=ConnectionError()), _openai_client(error=ConnectionError()))

        await svc.generate_pricing_explanation("Mug", 10.0, 12.0)

        assert _error_lines(caplog) == ["OpenAI also failed: ConnectionError"]

    async def test_a_spent_budget_is_no_outage(self, clock, budget, caplog):
        budget.left = 0
        svc = _service(_gemini_client(answer=OF_NO_USE["blank"]), _openai_client(content="unused"))

        explanation = await svc.generate_pricing_explanation("Mug", 10.0, 12.0)

        assert explanation["ai_generated"] is False
        assert _error_lines(caplog) == []

    async def test_a_caller_without_a_purpose_logs_the_failure_itself(self, clock, caplog):
        with pytest.raises(ValueError):
            await _service(_gemini_client(error=ConnectionError())).generate_text("sys", "msg")

        assert _error_lines(caplog) == []


# ===========================================================================
# stream_content_with_config
# ===========================================================================


class TestStreamContentWithConfig:
    async def test_yields_the_sdk_chunks_unchanged(self):
        first, second = MagicMock(text="one"), MagicMock(text="two")
        client = _gemini_stream_client(stream=_chunks(first, second))

        chunks = [c async for c in _service(client).stream_content_with_config("prompt", config={"temperature": 0.1})]

        assert chunks[0] is first and chunks[1] is second and len(chunks) == 2
        # The config and a time limit (BUG-1110): tests/test_ai_time_limits.py.
        client.aio.models.generate_content_stream.assert_awaited_once_with(
            model=GEMINI_MODEL,
            contents="prompt",
            config=types.GenerateContentConfig(temperature=0.1, http_options=types.HttpOptions(timeout=600_000)),
        )

    async def test_model_defaults_to_the_app_model_and_can_be_overridden(self):
        client = MagicMock(name="genai.Client")
        client.aio.models.generate_content_stream = AsyncMock(side_effect=lambda **kwargs: _chunks())
        svc = _service(client)

        [c async for c in svc.stream_content_with_config("x")]
        [c async for c in svc.stream_content_with_config("x", model="other-model")]

        calls = client.aio.models.generate_content_stream.await_args_list
        assert [call.kwargs["model"] for call in calls] == [GEMINI_MODEL, "other-model"]
        assert calls[0].kwargs["config"] == {"http_options": {"timeout": 600_000}}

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

    async def test_an_answer_cut_off_at_its_limit_ends_with_an_error(self):
        """The callers announce their agent as complete when the stream just ends (BUG-710)."""
        client = _gemini_stream_client(stream=_chunks(_answer("The market", None), _answer(" is", "MAX_TOKENS")))
        received = []

        with pytest.raises(ValueError, match="cut off"):
            async for chunk in _service(client).stream_content_with_config("x"):
                received.append(chunk.text)

        assert received == ["The market", " is"]

    async def test_a_whole_answer_ends_without_one(self):
        client = _gemini_stream_client(stream=_chunks(_answer("The market", None), _answer(" is flat.", "STOP")))

        chunks = [c.text async for c in _service(client).stream_content_with_config("x")]

        assert chunks == ["The market", " is flat."]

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
        gemini = _gemini_client(text="unused")
        openai = _openai_client(content="ok")

        await _service(gemini, openai).generate_openai_chat(MESSAGES)

        gemini.aio.models.generate_content.assert_not_called()

    async def test_no_text_is_returned_as_none(self):
        openai = _openai_client(content=None)

        assert await _service(openai_client=openai).generate_openai_chat(MESSAGES) is None

    @pytest.mark.parametrize(
        "content, finish_reason, answer",
        [("Half a", "length", "Half a (cut off)"), ("Whole.", "stop", "Whole."), (None, "length", None)],
    )
    async def test_a_caller_that_shows_the_text_can_have_a_note_on_one_that_was_cut_off(
        self, content, finish_reason, answer
    ):
        svc = _service(openai_client=_openai_client(content=content, finish_reason=finish_reason))

        assert await svc.generate_openai_chat(MESSAGES, cut_off_note=" (cut off)") == answer
        assert await svc.generate_openai_chat(MESSAGES) == content

    async def test_raises_when_openai_is_not_configured(self):
        gemini = _gemini_client(text="unused")

        with pytest.raises(OpenAIUnavailableError):
            await _service(gemini).generate_openai_chat(MESSAGES)

        gemini.aio.models.generate_content.assert_not_called()

    async def test_an_sdk_error_is_logged_without_its_text_and_reraised_unchanged(self, caplog):
        error = _ProviderError(f"429 echo {SECRET}", status_code=429)
        openai = _openai_client(error=error)

        with caplog.at_level(logging.WARNING, logger="services.ai_generator"):
            with pytest.raises(_ProviderError) as raised:
                await _service(openai_client=openai).generate_openai_chat(MESSAGES, purpose="unit.chat")

        assert raised.value is error
        assert "_ProviderError(status_code=429)" in caplog.text and "unit.chat" in caplog.text
        assert SECRET not in caplog.text
