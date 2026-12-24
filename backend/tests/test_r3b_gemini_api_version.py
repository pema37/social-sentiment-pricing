"""
Every Gemini request goes to the API version the app names, v1beta (BUG-935, 2026-12-23).

google-genai 3.0.0 (2026-11-06) changed its default from v1beta to v1, and the app's client named
no version. The next build would have moved every AI feature to another version of Google's API,
and no test would have shown it: the other tests give the service a stand-in for the library.

Here the real library runs, and a small server on this machine stands in for Google
(GOOGLE_GEMINI_BASE_URL is the library's own switch for that). It records the path of each request.
"""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from services.ai_generator import GEMINI_MODEL, AIGeneratorService

PLAIN = f"/v1beta/models/{GEMINI_MODEL}:generateContent"
STREAM = f"/v1beta/models/{GEMINI_MODEL}:streamGenerateContent?alt=sse"


@pytest.fixture
def requested_paths(monkeypatch):
    """The paths Google was asked for: a stand-in on this machine answers every request with "ok"."""
    paths: list[str] = []

    class Google(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            paths.append(self.path)
            answer = json.dumps({"candidates": [{"content": {"role": "model", "parts": [{"text": "ok"}]}}]})
            streams = ":streamGenerateContent" in self.path
            body = (f"data: {answer}\n\n" if streams else answer).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream" if streams else "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            """Not on stderr."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Google)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    yield paths
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def generator(requested_paths, monkeypatch):
    """The app's AI service as it builds itself, with a Gemini key and no OpenAI key."""
    module = sys.modules[AIGeneratorService.__module__]
    monkeypatch.setattr(module, "GEMINI_AVAILABLE", True)
    monkeypatch.setattr(module, "GEMINI_NEW_API", True)
    monkeypatch.setattr(module, "settings", SimpleNamespace(GEMINI_API_KEY="test-gemini-key", OPENAI_API_KEY=None))
    return AIGeneratorService()


@pytest.mark.asyncio
async def test_a_plain_request_asks_for_v1beta(generator, requested_paths):
    assert await generator.generate_text("System prompt", "User message") == ("ok", "gemini")
    assert requested_paths == [PLAIN]


@pytest.mark.asyncio
async def test_a_request_with_options_of_its_own_asks_for_v1beta(generator, requested_paths):
    """The autonomous pipeline sets a timeout per request: HttpOptions of its own, without a version."""
    from google.genai import types

    config = types.GenerateContentConfig(http_options=types.HttpOptions(timeout=30_000))

    response = await generator.generate_content_with_config("Prompt", config=config, purpose="test")

    assert response.text == "ok"
    assert requested_paths == [PLAIN]


@pytest.mark.asyncio
async def test_a_stream_asks_for_v1beta(generator, requested_paths):
    assert [text async for text in generator.stream_content("Prompt")] == ["ok"]
    assert requested_paths == [STREAM]
