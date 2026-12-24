"""
The OpenAI backup model is gpt-6-luna, and a request carries only options it takes (BUG-945, 2026-12-23).

OpenAI switches gpt-4o-mini off on 2027-01-14 and names gpt-6-luna as its replacement. That model can
think before it answers, and OpenAI's documentation has three rules for such a model in Chat Completions:

* the limit is max_completion_tokens: some of these models refuse the older max_tokens. Thinking counts
  against the limit, so a short one could be used up before the first word of the answer;
* it thinks unless the request says reasoning_effort "none" (its default is "medium");
* a temperature is refused unless the reasoning effort is "none".

The callers keep giving temperature and max_tokens to services/ai_generator.py, which puts them into
the request. Here the real library sends it to a small server on this machine that stands in for
OpenAI (OPENAI_BASE_URL is the library's own switch for that) and records the body.
"""

import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.ai_generator import AIGeneratorService

BACKEND = Path(__file__).resolve().parents[1]
MESSAGES = [{"role": "system", "content": "System prompt"}, {"role": "user", "content": "User message"}]


@pytest.fixture
def request_bodies(monkeypatch):
    """The bodies of the chat requests OpenAI got: a stand-in on this machine answers each with "ok"."""
    bodies: list[dict] = []

    class OpenAI(BaseHTTPRequestHandler):
        def do_POST(self):
            bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            choice = {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}
            answer = {"id": "chatcmpl-1", "object": "chat.completion", "created": 1, "model": "m", "choices": [choice]}
            body = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            """Not on stderr."""

    server = ThreadingHTTPServer(("127.0.0.1", 0), OpenAI)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("OPENAI_BASE_URL", f"http://127.0.0.1:{server.server_port}/v1")
    yield bodies
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.fixture
def generator(request_bodies, monkeypatch):
    """The app's AI service as it builds itself, with an OpenAI key and no Gemini key."""
    from openai import AsyncOpenAI

    module = sys.modules[AIGeneratorService.__module__]
    monkeypatch.setattr(module, "OPENAI_AVAILABLE", True)
    monkeypatch.setattr(module, "AsyncOpenAI", AsyncOpenAI, raising=False)
    monkeypatch.setattr(module, "settings", SimpleNamespace(GEMINI_API_KEY=None, OPENAI_API_KEY="test-openai-key"))
    return AIGeneratorService()


@pytest.mark.asyncio
async def test_a_text_request_asks_gpt_6_luna_not_to_think(generator, request_bodies):
    answer = await generator.generate_text("System prompt", "User message", temperature=0.5, max_tokens=300)

    assert answer == ("ok", "openai")
    assert request_bodies == [
        {
            "model": "gpt-6-luna",
            "messages": MESSAGES,
            "reasoning_effort": "none",
            "temperature": 0.5,
            "max_completion_tokens": 300,
        }
    ]


@pytest.mark.asyncio
async def test_a_chat_request_asks_the_same(generator, request_bodies):
    answer = await generator.generate_openai_chat(MESSAGES, temperature=0.1, max_tokens=500, timeout=25.0)

    assert answer == "ok"
    assert request_bodies == [
        {
            "model": "gpt-6-luna",
            "messages": MESSAGES,
            "reasoning_effort": "none",
            "temperature": 0.1,
            "max_completion_tokens": 500,
        }
    ]


def test_health_names_the_model(generator):
    assert generator.get_health()["openai_model"] == "gpt-6-luna"


def test_only_ai_generator_names_an_openai_model():
    """Every other module takes services.ai_generator.OPENAI_MODEL, or says "OpenAI"."""
    folders = ("api", "core", "models", "schemas", "services", "workers")
    modules = [path for folder in folders for path in sorted((BACKEND / folder).rglob("*.py"))]
    naming = [
        path.relative_to(BACKEND).as_posix()
        for path in modules
        if re.search(r"\bgpt-\d", path.read_text(encoding="utf-8"), re.IGNORECASE)
    ]
    assert naming == ["services/ai_generator.py"]
