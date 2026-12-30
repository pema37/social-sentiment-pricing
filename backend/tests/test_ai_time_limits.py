"""
Every request to an AI model ends in time (BUG-1110, 2026-12-29).

Google's library waits for ever unless it is told a limit, and only the autonomous pipeline told it
one. With Google's service under load a request got no answer for minutes: whoever had asked waited
with it, and the job that scores mentions ran into its own time limit twice.

Here the real libraries run against a server on this machine that takes a request and then falls
silent at some point, or sends for ever and never comes to the end. The limits are lowered to
fractions of a second. Each entry point of services/ai_generator.py must come back in time, say in
the way its callers know that no provider answered, and leave no connection behind.

The scoring of one mention is checked in test_hybrid_sentiment_analyzer.py, its job in
integration_security/test_mention_scoring_time.py, and what the routes answer in
integration_security/test_ai_routes_hold_no_connection.py.
"""

import ast
import asyncio
import copy
import json
import platform
import sys
from contextlib import aclosing, asynccontextmanager
from itertools import chain, cycle
from pathlib import Path
from types import SimpleNamespace

import httpx
import httpx2
import openai
import pytest
import pytest_asyncio
from google.genai import errors, types

from services.ai_generator import (
    OPENAI_MODEL,
    AIGeneratorService,
    AINoAnswerError,
    GeminiStreamError,
    no_ai_answer,
    ran_out_of_time,
)

# The module AIGeneratorService came from, whatever other test files did to sys.modules.
MODULE = sys.modules[AIGeneratorService.__module__]

BACKEND = Path(__file__).parents[1]


# ---------------------------------------------------------------------------
# Google and OpenAI on this machine
# ---------------------------------------------------------------------------

SILENCE = None  # a step of an answer: nothing more, until the client hangs up


def _head(kind="application/json", status="200 OK"):
    # No length: the answer ends when the server closes the connection.
    return f"HTTP/1.1 {status}\r\nContent-Type: {kind}\r\nConnection: close\r\n\r\n".encode()


def _gemini(text="ok"):
    return json.dumps({"candidates": [{"content": {"role": "model", "parts": [{"text": text}]}}]}).encode()


def _event(text):
    return b"data: " + _gemini(text) + b"\n\n"


def _openai(text="from OpenAI"):
    choice = {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": text}}
    return json.dumps(
        {"id": "1", "object": "chat.completion", "created": 1, "model": OPENAI_MODEL, "choices": [choice]}
    ).encode()


JSON = _head()
EVENTS = _head("text/event-stream")


def _answers(*steps):
    """An answer: bytes to send, seconds to pause, or SILENCE. After the last step the connection is closed."""
    return lambda: steps


# What a request without an end looks like.
HANGS = {
    "before the headers": _answers(SILENCE),
    "after the headers": _answers(JSON, SILENCE),
    "in the middle of the body": _answers(JSON + _gemini()[:20], SILENCE),
    # The library's own limit counts each wait by itself, so this never reaches it.
    "a byte now and then": lambda: chain([JSON], cycle([b" ", 0.05])),
}
STREAM_HANGS = {
    "before the headers": ([], _answers(SILENCE)),
    "after the headers": ([], _answers(EVENTS, SILENCE)),
    "after one chunk": (["one"], _answers(EVENTS + _event("one"), SILENCE)),
    "empty lines after one chunk": (["one"], lambda: chain([EVENTS + _event("one")], cycle([b"\n", 0.05]))),
}
hangs = pytest.mark.parametrize("hang", HANGS.values(), ids=HANGS)
stream_hangs = pytest.mark.parametrize(("before", "hang"), STREAM_HANGS.values(), ids=STREAM_HANGS)


class Providers:
    """Both providers' servers. `gemini` and `openai` say what a request is answered."""

    def __init__(self):
        self.gemini = self.openai = _answers(SILENCE)
        self.asked: list[SimpleNamespace] = []  # provider, headers and body of each request, in order
        self.open: set[asyncio.StreamWriter] = set()

    async def serve(self, reader, writer):
        self.open.add(writer)
        try:
            first, *lines = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
            headers = {name.lower(): value for name, value in (line.split(": ", 1) for line in lines if line)}
            body = json.loads(await reader.readexactly(int(headers["content-length"])))
            provider = "gemini" if "/models/" in first else "openai"
            self.asked.append(SimpleNamespace(provider=provider, headers=headers, body=body))
            client_left = asyncio.create_task(reader.read())
            for step in getattr(self, provider)():
                if isinstance(step, bytes):
                    writer.write(step)
                    await writer.drain()
                else:
                    await asyncio.wait([client_left], timeout=step)
                if client_left.done():
                    break
            client_left.cancel()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # the client left
        finally:
            writer.close()
            self.open.discard(writer)

    async def all_closed(self):
        """Waits until no connection is open any more."""
        async with asyncio.timeout(10):
            while self.open:
                await asyncio.sleep(0.01)


@pytest_asyncio.fixture
async def providers(monkeypatch):
    stand_in = Providers()
    server = await asyncio.start_server(stand_in.serve, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    # The libraries' own switches for another host.
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", url)
    monkeypatch.setenv("OPENAI_BASE_URL", url)
    yield stand_in
    server.close()
    for writer in list(stand_in.open):
        writer.transport.abort()


def _limits(monkeypatch, **seconds):
    for name, value in seconds.items():
        monkeypatch.setattr(MODULE, name, value, raising=False)


@pytest.fixture
def make_service(providers, monkeypatch):
    """The app's AI service as it builds itself, with a key for both providers."""
    monkeypatch.setattr(MODULE, "settings", SimpleNamespace(GEMINI_API_KEY="test-gemini", OPENAI_API_KEY="sk-test"))
    # Another test file may have imported the module without the libraries.
    for name in ("GEMINI_AVAILABLE", "GEMINI_NEW_API", "OPENAI_AVAILABLE"):
        monkeypatch.setattr(MODULE, name, True)
    monkeypatch.setattr(MODULE, "AsyncOpenAI", openai.AsyncOpenAI, raising=False)
    # OpenAI's library asks for this before its first request. It starts a program (uname), which took
    # minutes on a busy machine.
    monkeypatch.setattr(platform, "platform", lambda *_args, **_options: "test")
    return AIGeneratorService


@pytest.fixture
def service(make_service, monkeypatch):
    """The service with limits a test can wait for."""
    _limits(
        monkeypatch,
        GEMINI_TEXT_SECONDS=0.3,
        GEMINI_REQUEST_SECONDS=0.3,
        GEMINI_SILENCE_SECONDS=0.3,
        GEMINI_STREAM_SECONDS=30,
        OPENAI_SECONDS=0.3,
    )
    return make_service()


@asynccontextmanager
async def in_time(seconds=60):
    """Fails when what is inside takes longer. The error of a limit under test passes through."""
    try:
        async with asyncio.timeout(seconds) as guard:
            yield
    finally:
        assert not guard.expired(), "no limit ended the request"


async def _texts(chunks):
    async with aclosing(chunks):
        async for chunk in chunks:
            yield chunk.text


MESSAGES = [{"role": "user", "content": "Hello"}]

# The entry points that send one request and wait for the whole answer.
REQUESTS = {
    "generate_text": lambda service: service.generate_text("Be brief", "Hello"),
    "generate_content_with_config": lambda service: service.generate_content_with_config("Hello"),
    "generate_openai_chat": lambda service: service.generate_openai_chat(MESSAGES),
}
STREAMS = {
    "stream_content": lambda service: service.stream_content("Hello"),
    "stream_image_analysis": lambda service: service.stream_image_analysis(b"png", "png", "Hello"),
    "stream_content_with_config": lambda service: _texts(service.stream_content_with_config("Hello")),
}
streams = pytest.mark.parametrize("stream", STREAMS.values(), ids=STREAMS)


# ---------------------------------------------------------------------------
# Plain text: Gemini, then OpenAI
# ---------------------------------------------------------------------------


class TestPlainText:
    @hangs
    async def test_openai_answers_when_gemini_does_not(self, hang, providers, service, monkeypatch):
        providers.gemini, providers.openai = hang, _answers(JSON + _openai())
        _limits(monkeypatch, OPENAI_SECONDS=30)
        service.openai_client.timeout = 30

        async with in_time():
            assert await service.generate_text("Be brief", "Hello") == ("from OpenAI", "openai")

        await providers.all_closed()

    @hangs
    async def test_no_provider_answers(self, hang, providers, service):
        providers.gemini, providers.openai = hang, _answers(SILENCE)

        async with in_time():
            with pytest.raises(AINoAnswerError):
                await service.generate_text("Be brief", "Hello")

        await providers.all_closed()
        asked = [request.provider for request in providers.asked]
        assert asked.count("gemini") <= 1 and asked.count("openai") <= 2

    async def test_a_product_description_says_that_no_provider_answered(self, service):
        """The route answers 503 for this error (AI_UNAVAILABLE)."""
        async with in_time():
            with pytest.raises(AINoAnswerError):
                await service.generate_product_description("Serum")

    async def test_a_price_explanation_is_written_without_a_model(self, service):
        async with in_time():
            explanation = await service.generate_pricing_explanation("Serum", 10.0, 12.0)

        assert explanation["ai_generated"] is False

    async def test_a_late_answer_is_taken(self, providers, service, monkeypatch):
        _limits(monkeypatch, GEMINI_TEXT_SECONDS=30)
        providers.gemini = _answers(0.4, JSON, 0.2, _gemini("late"))

        async with in_time():
            assert await service.generate_text("Be brief", "Hello") == ("late", "gemini")


# ---------------------------------------------------------------------------
# A request with the SDK's own config
# ---------------------------------------------------------------------------


class TestARequestWithItsOwnConfig:
    @hangs
    async def test_it_ends_at_the_limit(self, hang, providers, service):
        providers.gemini = hang

        async with in_time():
            with pytest.raises(Exception) as raised:
                await service.generate_content_with_config("Hello", purpose="unit")

        assert no_ai_answer(raised.value)
        await providers.all_closed()

    @pytest.mark.parametrize(
        "request_options",
        [
            {"timeout": 0.3},
            {"config": {"http_options": {"timeout": 300}}},
            {"config": types.GenerateContentConfig(http_options=types.HttpOptions(timeout=300)), "timeout": 60},
        ],
        ids=["the call's", "the config's", "the config's before the call's"],
    )
    async def test_the_callers_limit_counts(self, request_options, providers, service, monkeypatch):
        _limits(monkeypatch, GEMINI_REQUEST_SECONDS=60)
        providers.gemini = HANGS["a byte now and then"]

        async with in_time():
            with pytest.raises(Exception) as raised:
                await service.generate_content_with_config("Hello", **request_options)

        assert no_ai_answer(raised.value)

    async def test_a_request_added_without_a_limit_gets_the_clients(self, providers, service):
        """Nothing in the app sends one (see TestNoRequestWithoutALimit)."""
        async with in_time():
            with pytest.raises(Exception) as raised:
                await service.gemini_client.aio.models.generate_content(model="a-model", contents="Hello")

        assert no_ai_answer(raised.value)


# ---------------------------------------------------------------------------
# Streams
# ---------------------------------------------------------------------------


class TestStreams:
    @streams
    @stream_hangs
    async def test_a_silent_stream_ends_as_a_failed_one(self, stream, before, hang, providers, service, monkeypatch):
        providers.gemini = hang
        if before:  # time for them to come
            _limits(monkeypatch, GEMINI_SILENCE_SECONDS=3)
        texts = []

        async with in_time():
            with pytest.raises(Exception) as raised:
                async for text in stream(service):
                    texts.append(text)

        assert texts == before
        assert no_ai_answer(raised.value)
        await providers.all_closed()

    @pytest.mark.parametrize("name", ["stream_content", "stream_image_analysis"])
    async def test_the_text_streams_raise_their_own_error(self, name, service):
        async with in_time():
            with pytest.raises(GeminiStreamError) as raised:
                [text async for text in STREAMS[name](service)]

        assert raised.value.no_answer is True

    @streams
    async def test_a_slow_consumer_is_not_cut_off(self, stream, providers, service, monkeypatch):
        """Its own work between two chunks counts neither as silence nor as time of the stream."""
        _limits(monkeypatch, GEMINI_SILENCE_SECONDS=3, GEMINI_STREAM_SECONDS=3)
        providers.gemini = _answers(EVENTS + _event("one"), 0.1, _event("two"))
        texts = []

        async with in_time():
            async for text in stream(service):
                texts.append(text)
                if text == "one":
                    await asyncio.sleep(3.5)

        assert texts == ["one", "two"]

    @streams
    async def test_a_stream_without_an_end_is_ended(self, stream, providers, service, monkeypatch):
        """It is never silent, so only the limit of the whole stream ends it."""
        _limits(monkeypatch, GEMINI_SILENCE_SECONDS=30, GEMINI_STREAM_SECONDS=3)
        providers.gemini = lambda: chain([EVENTS], cycle([_event("more"), 0.05]))
        texts = []

        async with in_time():
            with pytest.raises(Exception) as raised:
                async for text in stream(service):
                    texts.append(text)

        assert set(texts) == {"more"}
        assert no_ai_answer(raised.value)
        await providers.all_closed()

    async def test_the_callers_limit_is_the_limit_of_the_stream(self, providers, service, monkeypatch):
        _limits(monkeypatch, GEMINI_SILENCE_SECONDS=30)
        providers.gemini = lambda: chain([EVENTS], cycle([_event("more"), 0.05]))
        config = types.GenerateContentConfig(http_options=types.HttpOptions(timeout=500))

        async with in_time():
            with pytest.raises(Exception) as raised:
                [chunk async for chunk in service.stream_content_with_config("Hello", config=config)]

        assert no_ai_answer(raised.value)

    @streams
    async def test_a_stream_the_caller_leaves_is_closed(self, stream, providers, service, monkeypatch):
        _limits(monkeypatch, GEMINI_SILENCE_SECONDS=30)
        providers.gemini = lambda: chain([EVENTS], cycle([_event("more"), 0.05]))

        async with in_time():
            texts = stream(service)
            assert await anext(texts) == "more"
            await texts.aclose()

        await providers.all_closed()


# ---------------------------------------------------------------------------
# OpenAI
# ---------------------------------------------------------------------------


class TestOpenAI:
    @pytest.mark.parametrize(("options", "requests"), [({}, 2), ({"max_retries": 0}, 1), ({"max_retries": 2}, 3)])
    async def test_a_silent_request_is_tried_as_often_as_asked(
        self, options, requests, providers, service, monkeypatch
    ):
        """Once more, unless the caller names a number: before, twice more after ten minutes each."""
        _limits(monkeypatch, OPENAI_SECONDS=30)
        service.openai_client.timeout = httpx2.Timeout(30, read=0.3)  # only the wait for an answer is short

        async with in_time():
            with pytest.raises(openai.APITimeoutError) as raised:
                await service.generate_openai_chat(MESSAGES, **options)

        assert no_ai_answer(raised.value)
        await providers.all_closed()
        assert len(providers.asked) == requests

    @hangs
    @pytest.mark.parametrize("ask", [REQUESTS["generate_openai_chat"], REQUESTS["generate_text"]], ids=["chat", "text"])
    async def test_it_ends_at_the_limit(self, ask, hang, providers, service, monkeypatch):
        _limits(monkeypatch, OPENAI_PAUSE_SECONDS=0.5)
        service.gemini_client = None
        providers.openai = hang

        async with in_time():
            with pytest.raises(Exception) as raised:
                await ask(service)

        assert no_ai_answer(raised.value)
        await providers.all_closed()

    async def test_a_long_pause_before_the_second_try_is_not_waited_for(self, providers, service, monkeypatch):
        """The library waits up to two minutes when OpenAI asks it to."""
        _limits(monkeypatch, OPENAI_PAUSE_SECONDS=0.5)
        providers.openai = _answers(_head(status="429 Too Many Requests\r\nRetry-After: 100") + b"{}")

        async with in_time():
            with pytest.raises(Exception) as raised:
                await service.generate_openai_chat(MESSAGES)

        assert no_ai_answer(raised.value)
        assert len(providers.asked) <= 1


# ---------------------------------------------------------------------------
# What the providers are told, and the caller's config
# ---------------------------------------------------------------------------


def _config(**options):
    return types.GenerateContentConfig(temperature=0.1, http_options=types.HttpOptions(**options))


class TestTheLimitOfARequest:
    """The numbers as they are, read from the request: Google ends its work at X-Server-Timeout."""

    @pytest.mark.parametrize(
        ("ask", "seconds"),
        [
            (REQUESTS["generate_text"], "60"),
            (REQUESTS["generate_content_with_config"], "120"),
            (lambda service: service.generate_content_with_config("Hello", timeout=25), "25"),
            (lambda service: service.gemini_client.aio.models.generate_content(model="m", contents="Hello"), "120"),
        ],
        ids=["plain text", "a config", "the call's own", "the client's"],
    )
    async def test_of_a_whole_answer(self, ask, seconds, providers, make_service):
        providers.gemini = _answers(JSON + _gemini())

        async with in_time():
            await ask(make_service())

        assert [request.headers["x-server-timeout"] for request in providers.asked] == [seconds]

    @streams
    async def test_of_a_stream(self, stream, providers, make_service):
        providers.gemini = _answers(EVENTS + _event("ok"))

        async with in_time():
            assert [text async for text in stream(make_service())] == ["ok"]

        assert [request.headers["x-server-timeout"] for request in providers.asked] == ["600"]

    async def test_between_two_chunks(self):
        assert MODULE.GEMINI_SILENCE_SECONDS == 120

    @pytest.mark.parametrize(("options", "seconds"), [({}, "60"), ({"timeout": 25.0}, "25.0")])
    async def test_of_openai(self, options, seconds, providers, make_service):
        providers.openai = _answers(JSON + _openai())

        async with in_time():
            assert await make_service().generate_openai_chat(MESSAGES, **options) == "from OpenAI"

        assert [request.headers["x-stainless-read-timeout"] for request in providers.asked] == [seconds]

    async def test_until_openai_is_known_to_be_out_of_reach(self, make_service):
        limit = make_service().openai_client.timeout

        assert (limit.connect, limit.read) == (5, 60)

    @pytest.mark.parametrize(
        ("config", "seconds"),
        [
            ({}, "120"),
            ({"temperature": 0.1}, "120"),
            ({"temperature": 0.1, "http_options": {"timeout": 30_000}}, "30"),
            ({"temperature": 0.1, "httpOptions": {"timeout": 30_000}}, "30"),
            ({"temperature": 0.1, "http_options": {"headers": {"x-own": "1"}}}, "120"),
            ({"temperature": 0.1, "http_options": types.HttpOptions(headers={"x-own": "1"})}, "120"),
            (types.GenerateContentConfig(temperature=0.1), "120"),
            (_config(timeout=30_000), "30"),
            (_config(headers={"x-own": "1"}), "120"),
            (_config(timeout=0), "120"),  # the library reads 0 as "no limit"
        ],
    )
    @pytest.mark.parametrize("streams", [False, True], ids=["whole", "stream"])
    async def test_the_config_keeps_everything_else(self, config, seconds, streams, providers, make_service):
        providers.gemini = _answers(EVENTS + _event("ok") if streams else JSON + _gemini())
        service = make_service()
        before = copy.deepcopy(config)

        async with in_time():
            if streams:
                [chunk async for chunk in service.stream_content_with_config("Hello", config=config)]
                seconds = {"120": "600"}.get(seconds, seconds)
            else:
                await service.generate_content_with_config("Hello", config=config)

        [request] = providers.asked
        assert request.headers["x-server-timeout"] == seconds
        assert request.body.get("generationConfig", {}) == ({"temperature": 0.1} if config else {})
        own = "x-own" in repr(config)
        assert (request.headers.get("x-own") == "1") is own
        assert config == before  # the caller's object is as it was


# ---------------------------------------------------------------------------
# No request without a limit
# ---------------------------------------------------------------------------


def _senders():
    """(file, function) of every place in the app that names one of the SDK's request methods."""
    found = set()
    for folder in ("api", "core", "db", "models", "schemas", "services", "workers"):
        for path in (BACKEND / folder).rglob("*.py"):
            for function in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    found |= {
                        (path.relative_to(BACKEND).as_posix(), function.name)
                        for node in ast.walk(function)
                        if isinstance(node, ast.Attribute)
                        and node.attr in {"generate_content", "generate_content_stream"}
                    }
    return found


class TestNoRequestWithoutALimit:
    def test_every_gemini_request_is_sent_where_it_gets_its_limit(self):
        """_call_gemini itself sends only with the legacy library. The tests above show that the other two
        name a limit; a new request goes through one of them."""
        file = "services/ai_generator.py"

        assert _senders() == {(file, "_ask_gemini"), (file, "_gemini_chunks"), (file, "_call_gemini")}

    async def test_a_cancelled_request_is_closed(self, providers, service, monkeypatch):
        """A merchant who leaves the page, or a job at its time limit: nothing goes on without them."""
        _limits(monkeypatch, GEMINI_TEXT_SECONDS=60, GEMINI_REQUEST_SECONDS=60, GEMINI_SILENCE_SECONDS=60)

        async def read(stream):
            return [text async for text in stream]

        for ask in [*REQUESTS.values(), *(lambda service, s=stream: read(s(service)) for stream in STREAMS.values())]:
            asked = len(providers.asked)
            request = asyncio.create_task(ask(service))
            async with in_time():
                while len(providers.asked) == asked:
                    await asyncio.sleep(0.01)
                request.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request
            await providers.all_closed()


# ---------------------------------------------------------------------------
# How a limit shows itself
# ---------------------------------------------------------------------------

_REQUEST = httpx2.Request("POST", "http://127.0.0.1/")

OUT_OF_TIME = [
    TimeoutError(),
    httpx2.ReadTimeout("", request=_REQUEST),
    httpx2.ConnectTimeout("", request=_REQUEST),
    httpx.ReadTimeout(""),
    openai.APITimeoutError(request=_REQUEST),
    errors.ServerError(504, {"error": {"code": 504, "status": "DEADLINE_EXCEEDED"}}),
]


@pytest.mark.parametrize("error", OUT_OF_TIME, ids=lambda error: type(error).__name__)
def test_a_limit_is_no_answer(error):
    assert no_ai_answer(error) is True
    assert ran_out_of_time(error) is True


def test_an_error_of_our_own_is_still_a_fault():
    assert not any(no_ai_answer(error) for error in (ValueError(), OSError(), RuntimeError(), KeyError()))


def test_another_failure_did_not_run_out_of_time():
    refused = errors.ServerError(503, {"error": {"code": 503, "status": "UNAVAILABLE"}})
    unreachable = httpx2.ConnectError("", request=_REQUEST)

    assert not any(ran_out_of_time(error) for error in (refused, unreachable, ValueError()))
