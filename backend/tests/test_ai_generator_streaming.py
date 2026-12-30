"""
AIGeneratorService.stream_content and stream_image_analysis (2026-12-16, review findings A2/F8).

They iterated the synchronous google-genai stream (client.models.generate_content_stream) inside
async generators. The API runs one uvicorn worker (start.sh), so every other request (webhooks,
OAuth callbacks, health checks, other merchants) waited while a stream ran, and a failure ended
the stream silently: the Market Trends agents then reported "complete" on an empty answer.

Now:
- both use the async client: `await client.aio.models.generate_content_stream(...)` returns an
  async iterator (in google-genai 1.60.0 and 3.10.0 alike), so the event loop keeps serving
  other coroutines while a slow stream is read;
- a failure, on the request or in the middle of the stream, raises GeminiStreamError with the
  fixed text GEMINI_STREAM_FAILED and no cause or context, after the chunks already yielded;
  the SDK error is logged by type and short status only (its text can quote the prompt);
- a successful stream yields exactly what it did before (the text of each chunk that has text);
- an answer that was cut off at the request's output limit is a failed stream too (BUG-710);
- not configured: nothing, as before;
- a stream the caller stops reading early is closed.

The one production caller, api/v1/routes/market_trends_visual (service + router), is checked
in tests/integration_security/test_market_trends_visual_stream_failure.py (it needs the real
application modules): a failed stream ends the SSE stream with the router's fixed error text,
and the chart-only analysis returns a fixed text instead of an empty "success".
"""

import asyncio
import base64
import logging
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from google.genai import types

from services.ai_generator import (
    GEMINI_MODEL,
    GEMINI_STREAM_FAILED,
    OPENAI_MODEL,
    AIGeneratorService,
    GeminiStreamError,
)

SECRET = "SECRET-PROMPT-TEXT"

# All that a text stream's request asks for beside its model and contents: what it may write and how hard
# the model thinks (BUG-710), and ten minutes (BUG-1110).
REQUEST_CONFIG = types.GenerateContentConfig(
    max_output_tokens=8192,
    thinking_config=types.ThinkingConfig(thinking_level="low"),
    http_options=types.HttpOptions(timeout=600_000),
)


class _ProviderError(Exception):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def _service(gemini_client=None, new_api=True):
    svc = AIGeneratorService.__new__(AIGeneratorService)
    svc.gemini_client = gemini_client
    svc._using_new_api = new_api and gemini_client is not None
    svc.gemini_model_name = GEMINI_MODEL
    svc.openai_client = None
    svc.openai_model = OPENAI_MODEL
    return svc


class _Stream:
    """An async stream of chunks like google-genai's: an async generator that records whether
    it was closed, sleeps `delay` seconds before each chunk, and raises `error` after `items`.
    With a finish_reason, a last chunk without text gives it, as Gemini does."""

    def __init__(self, *texts, error=None, delay=0.0, finish_reason=None):
        self.texts = texts
        self.error = error
        self.delay = delay
        self.finish_reason = finish_reason
        self.closed = False
        self.sent = 0

    async def _gen(self):
        try:
            for text in self.texts:
                if self.delay:
                    await asyncio.sleep(self.delay)
                self.sent += 1
                yield SimpleNamespace(text=text)
            if self.finish_reason is not None:
                yield types.GenerateContentResponse(candidates=[types.Candidate(finish_reason=self.finish_reason)])
            if self.error is not None:
                raise self.error
        finally:
            self.closed = True


def _client(stream=None, request_error=None):
    """A google-genai client: client.aio streams `stream`; the sync stream must not be used."""
    client = MagicMock(name="genai.Client")
    if request_error is not None:
        client.aio.models.generate_content_stream = AsyncMock(side_effect=request_error)
    else:
        # Awaiting the mock returns the async generator, as awaiting the SDK call does.
        client.aio.models.generate_content_stream = AsyncMock(side_effect=lambda **kwargs: stream._gen())
    client.models.generate_content_stream.side_effect = AssertionError("the sync stream was used")
    return client


async def _read(agen):
    return [text async for text in agen]


def _image_call(svc):
    return svc.stream_image_analysis(b"\x89PNG-bytes", "png", "Describe the chart")


def _text_call(svc):
    return svc.stream_content("Analyse this")


CALLS = pytest.mark.parametrize("call", [_text_call, _image_call], ids=["stream_content", "stream_image_analysis"])


# ===========================================================================
# A successful stream: the same texts as before, from the async client
# ===========================================================================


class TestSuccessfulStream:
    async def test_stream_content_yields_each_text_from_the_async_client(self):
        client = _client(_Stream("Hello", "", None, " world"))

        texts = await _read(_service(client).stream_content("Analyse this"))

        # Chunks without text (empty or None) are skipped, as before.
        assert texts == ["Hello", " world"]
        client.aio.models.generate_content_stream.assert_awaited_once_with(
            model=GEMINI_MODEL, contents="Analyse this", config=REQUEST_CONFIG
        )
        client.models.generate_content_stream.assert_not_called()

    async def test_stream_content_passes_the_model_it_is_given(self):
        client = _client(_Stream("x"))

        await _read(_service(client).stream_content("p", model="other-model"))

        assert client.aio.models.generate_content_stream.await_args.kwargs["model"] == "other-model"

    async def test_stream_image_analysis_sends_the_same_contents_as_before(self):
        client = _client(_Stream("A line chart", " rising"))

        texts = await _read(_service(client).stream_image_analysis(b"img-bytes", "jpeg", "Describe it"))

        assert texts == ["A line chart", " rising"]
        client.aio.models.generate_content_stream.assert_awaited_once_with(
            model=GEMINI_MODEL,
            contents=[
                {
                    "parts": [
                        {"text": "Describe it"},
                        {
                            "inline_data": {
                                "mime_type": "image/jpeg",
                                "data": base64.b64encode(b"img-bytes").decode("utf-8"),
                            }
                        },
                    ]
                }
            ],
            config=REQUEST_CONFIG,
        )
        client.models.generate_content_stream.assert_not_called()

    @CALLS
    @pytest.mark.parametrize("client, new_api", [(None, True), (MagicMock(name="legacy-model"), False)])
    async def test_without_gemini_on_google_genai_nothing_is_yielded_and_nothing_raised(self, call, client, new_api):
        svc = _service(client, new_api=new_api)

        assert await _read(call(svc)) == []
        if client is not None:
            client.aio.models.generate_content_stream.assert_not_called()
            client.models.generate_content_stream.assert_not_called()


# ===========================================================================
# The event loop stays free while a slow stream is read
# ===========================================================================


class TestTheEventLoopStaysFree:
    @CALLS
    async def test_another_coroutine_keeps_running_while_a_slow_stream_is_read(self, call):
        """A stand-in for the old blocking path is set on the sync client too: if the method used
        it, time.sleep would hold the loop and the ticker would not advance during the stream."""
        stream = _Stream("a", "b", "c", "d", "e", delay=0.03)
        client = _client(stream)

        def _blocking_stream(**kwargs):
            for text in stream.texts:
                time.sleep(stream.delay)
                yield SimpleNamespace(text=text)

        client.models.generate_content_stream.side_effect = _blocking_stream

        ticks = 0
        done = asyncio.Event()

        async def _ticker():
            nonlocal ticks
            while not done.is_set():
                await asyncio.sleep(0.005)
                ticks += 1

        ticker = asyncio.create_task(_ticker())
        await asyncio.sleep(0)  # let the ticker start
        before = ticks
        try:
            texts = await _read(call(_service(client)))
        finally:
            done.set()
            await ticker

        assert texts == ["a", "b", "c", "d", "e"]
        # About 150 ms of stream: the ticker (every 5 ms) runs many times meanwhile. A blocked
        # loop gives it no turn at all until the stream ends.
        assert ticks - before >= 5


# ===========================================================================
# A failed stream reaches the caller as GeminiStreamError, with a fixed text
# ===========================================================================


def _assert_fixed_error(excinfo):
    error = excinfo.value
    assert type(error) is GeminiStreamError
    assert str(error) == GEMINI_STREAM_FAILED
    assert error.args == (GEMINI_STREAM_FAILED,)
    # No cause and no (unsuppressed) context: a traceback logged by the caller cannot carry
    # the SDK's message.
    assert error.__cause__ is None
    assert error.__context__ is None


class TestFailedStream:
    @CALLS
    async def test_a_failure_in_the_middle_comes_after_the_chunks_already_sent(self, call, caplog):
        stream = _Stream("first", "second", error=_ProviderError(f"stream broke: {SECRET}", status_code=503))
        client = _client(stream)
        received = []

        with caplog.at_level(logging.DEBUG, logger="services.ai_generator"):
            with pytest.raises(GeminiStreamError) as excinfo:
                async for text in call(_service(client)):
                    received.append(text)

        assert received == ["first", "second"]
        _assert_fixed_error(excinfo)
        assert SECRET not in caplog.text
        assert "_ProviderError(status_code=503)" in caplog.text

    @CALLS
    async def test_a_refused_request_raises_before_any_chunk(self, call, caplog):
        client = _client(request_error=_ProviderError(f"429 quota: {SECRET}", status_code=429))

        with caplog.at_level(logging.DEBUG, logger="services.ai_generator"):
            with pytest.raises(GeminiStreamError) as excinfo:
                await _read(call(_service(client)))

        _assert_fixed_error(excinfo)
        assert SECRET not in caplog.text
        assert "_ProviderError(status_code=429)" in caplog.text

    @CALLS
    async def test_an_answer_cut_off_at_its_limit_is_a_failed_stream(self, call, caplog):
        """BUG-710: the caller announces its agent as complete when the stream just ends."""
        client = _client(_Stream("Prices fell because", finish_reason="MAX_TOKENS"))
        received = []

        with pytest.raises(GeminiStreamError) as excinfo:
            async for text in call(_service(client)):
                received.append(text)

        assert received == ["Prices fell because"]
        _assert_fixed_error(excinfo)
        assert excinfo.value.no_answer is False  # Gemini works
        assert "UnusableAnswerError" in caplog.text

    @CALLS
    @pytest.mark.parametrize("texts", [(), (None, "", " \n")], ids=["no-chunk", "no-text"])
    @pytest.mark.parametrize("finish_reason", ["SAFETY", "STOP", None])
    async def test_an_answer_without_any_text_is_a_failed_stream(self, call, finish_reason, texts, caplog):
        """A blocked answer ends like a finished one: the agents reported their default values as a result."""
        client = _client(_Stream(*texts, finish_reason=finish_reason))

        with pytest.raises(GeminiStreamError) as excinfo:
            await _read(call(_service(client)))

        _assert_fixed_error(excinfo)
        assert excinfo.value.no_answer is False  # Gemini works
        assert "UnusableAnswerError" in caplog.text

    @CALLS
    async def test_an_answer_that_ends_by_itself_is_none(self, call):
        client = _client(_Stream("Prices fell.", finish_reason="STOP"))

        assert await _read(call(_service(client))) == ["Prices fell."]

    @pytest.mark.parametrize(
        "call, log_text",
        [(_text_call, "Gemini streaming failed"), (_image_call, "Gemini image streaming failed")],
        ids=["stream_content", "stream_image_analysis"],
    )
    async def test_the_log_line_keeps_its_text(self, call, log_text, caplog):
        client = _client(request_error=RuntimeError(SECRET))

        with caplog.at_level(logging.DEBUG, logger="services.ai_generator"):
            with pytest.raises(GeminiStreamError):
                await _read(call(_service(client)))

        errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
        assert errors == [f"{log_text}: RuntimeError"]

    @CALLS
    async def test_cancellation_is_not_turned_into_a_stream_error(self, call):
        client = _client(request_error=asyncio.CancelledError())

        with pytest.raises(asyncio.CancelledError):
            await _read(call(_service(client)))


class TestEarlyStop:
    @CALLS
    async def test_a_stream_the_caller_stops_reading_is_closed(self, call):
        stream = _Stream("one", "two", "three", delay=0.01)  # the next chunk has not come yet
        agen = call(_service(_client(stream)))

        assert await agen.__anext__() == "one"
        await agen.aclose()

        assert stream.closed is True
        assert stream.sent == 1
