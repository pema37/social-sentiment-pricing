"""
The application starts without a Gemini key.

api/v1/routes/autonomous_pipeline.py used to build its Gemini client while it was
imported. The SDK raises ValueError when it finds no API key, main.py only tolerates
ImportError around that import, and so a missing (or misspelled) GEMINI_API_KEY took
the whole API down, health checks included.

Now the client is built by the first request that needs it. Without a key the
autonomous endpoints answer 503 with a fixed message, and everything else works.

main.py reads its configuration while it is imported, so this needs an interpreter of
its own (as in tests/test_all_modules_import.py and tests/test_main_guards.py): the
real application and the real SDK, untouched by the stand-in modules other test files
install. The child's environment is built here, not inherited: fake values for the
settings that decide what an import could reach (database, Redis and Sentry point at
a closed port on this machine) and no Gemini or Google key at all. backend/.env, where
a developer may keep a real key, is not read: the child switches the env file off
before the settings are loaded (as tests/test_main_guards.py does), and reports what
it found, so that "no key" is checked and not assumed. No request is sent anywhere:
the only endpoints called are the root page and the autonomous ones, which stop
before they would reach a provider.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

# One interpreter that imports the whole application.
pytestmark = [pytest.mark.slow, pytest.mark.timeout(300)]

BACKEND_DIR = Path(__file__).resolve().parents[1]
CLOSED_PORT = "127.0.0.1:9"  # nothing listens on the discard port: a connection is refused at once

PIPELINE_UNAVAILABLE = "The autonomous pipeline is not available: its AI provider is not configured."
AUTONOMOUS_CALLS = {
    "trigger": ["POST", "/api/v1/autonomous/trigger", {"product_id": "test-001"}],
    "stream": ["GET", "/api/v1/autonomous/stream/test-001", None],
    "monitor-start": ["POST", "/api/v1/autonomous/monitor/start", {"product_id": "test-001"}],
    "monitor-stop": ["POST", "/api/v1/autonomous/monitor/stop", None],
    "health": ["GET", "/api/v1/autonomous/health", None],
}

CHILD = """
import json
import logging
import os
import sys

import pydantic_settings

logging.disable(logging.CRITICAL)

# core/config.py names backend/.env as its env file. A developer's copy may hold a
# Gemini key, so leave it unread: `_env_file=None` is pydantic-settings' own switch.
load_settings = pydantic_settings.BaseSettings.__init__


def load_settings_without_env_file(self, *args, **kwargs):
    kwargs.setdefault("_env_file", None)
    load_settings(self, *args, **kwargs)


pydantic_settings.BaseSettings.__init__ = load_settings_without_env_file

from core.config import settings

# Everywhere the application or the google-genai SDK could find a key. Names only, never a value.
in_environment = sorted(name for name in os.environ if name.startswith(("GEMINI", "GOOGLE")))
print("KEYS " + json.dumps({"setting_is_set": settings.GEMINI_API_KEY is not None, "environment": in_environment}))
if settings.GEMINI_API_KEY is not None or in_environment:
    # Not the case under test, and with a key /autonomous/monitor/start would run the real,
    # endless monitoring loop: stop here, and let the KEYS line above say why.
    print("RESULT not-run: a Gemini or Google key is present")
    sys.exit(0)

try:
    import main
except BaseException as exc:
    print("RESULT crashed: " + type(exc).__name__ + ": " + " ".join(str(exc).split())[:300])
    sys.exit(0)
print("RESULT imported")

paths = sorted(route.path for route in main.app.routes if "/autonomous/" in getattr(route, "path", ""))
print("MOUNTED " + json.dumps({"has_autonomous": main.HAS_AUTONOMOUS, "paths": paths}))

from fastapi.testclient import TestClient

from core.deps import get_current_user

main.app.dependency_overrides[get_current_user] = lambda: object()  # a signed-in user
# Not entered as a context manager: the lifespan (WebSocket heartbeat, Redis bridge) does not run.
client = TestClient(main.app, raise_server_exceptions=False)

calls = {"root": ["GET", "/", None], **json.loads(sys.argv[1])}
answers = {}
for name, (method, path, body) in calls.items():
    response = client.request(method, path, json=body)
    try:
        answers[name] = [response.status_code, response.json()]
    except ValueError:
        answers[name] = [response.status_code, response.text[:300]]
print("HTTP " + json.dumps(answers, sort_keys=True))
"""


def _environment_without_a_gemini_key() -> dict[str, str]:
    inherited = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT")
    env = {name: os.environ[name] for name in inherited if name in os.environ}
    env.update(
        {
            "ENVIRONMENT": "test",
            "CORS_ORIGINS": "http://localhost:3000",
            # core/config.py does not load without these three.
            "DATABASE_URL": f"postgresql://no_gemini_key:no_gemini_key@{CLOSED_PORT}/no_gemini_key",
            "JWT_SECRET_KEY": "no-gemini-key-jwt-secret-key-32-chars-min",
            "ENCRYPTION_KEY": Fernet.generate_key().decode(),
            # Unroutable on purpose. "127.0.0.1" also keeps core/rate_limit.py on its in-memory backend.
            "REDIS_URL": f"redis://{CLOSED_PORT}/15",
            "CELERY_BROKER_URL": f"redis://{CLOSED_PORT}/15",
            "SENTRY_DSN": f"http://public@{CLOSED_PORT}/1",
            "PYDANTIC_DISABLE_PLUGINS": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    # Not set, and not inherited: GEMINI_API_KEY, and everything else the google-genai SDK
    # would take for credentials when it is handed no key (GOOGLE_API_KEY, GOOGLE_GENAI_USE_VERTEXAI, ...).
    return env


def _reported(result: subprocess.CompletedProcess, marker: str) -> list[str]:
    """What the child printed after `marker` (the application logs to stdout as well)."""
    prefix = marker + " "
    return [line.removeprefix(prefix) for line in result.stdout.splitlines() if line.startswith(prefix)]


def _transcript(result: subprocess.CompletedProcess) -> str:
    return f"exit code {result.returncode}\n--- stdout\n{result.stdout[-2000:]}\n--- stderr\n{result.stderr[-2000:]}"


@pytest.fixture(scope="module")
def without_key() -> subprocess.CompletedProcess:
    """One interpreter for all the tests below: import main with no Gemini key, then call it."""
    return subprocess.run(
        [sys.executable, "-c", CHILD, json.dumps(AUTONOMOUS_CALLS)],
        cwd=BACKEND_DIR,
        env=_environment_without_a_gemini_key(),
        capture_output=True,
        text=True,
        timeout=280,
        check=False,
    )


def test_child_really_has_no_gemini_key(without_key):
    """The premise of this file: not in the settings (nothing came from backend/.env), not in the environment."""
    reported = _reported(without_key, "KEYS")
    assert len(reported) == 1, _transcript(without_key)

    assert json.loads(reported[0]) == {"setting_is_set": False, "environment": []}


def test_application_imports_without_a_gemini_key(without_key):
    assert _reported(without_key, "RESULT") == ["imported"], _transcript(without_key)


def test_autonomous_routes_are_still_mounted(without_key):
    """Not "fixed" by a router that quietly fails to import: main.py would leave it out and every path would be a 404."""
    reported = _reported(without_key, "MOUNTED")
    assert len(reported) == 1, _transcript(without_key)
    mounted = json.loads(reported[0])

    called = [path.replace("test-001", "{product_id}") for _method, path, _body in AUTONOMOUS_CALLS.values()]
    assert mounted["has_autonomous"] is True
    assert mounted["paths"] == sorted(called)


def test_autonomous_endpoints_answer_503_and_the_rest_of_the_api_works(without_key):
    reported = _reported(without_key, "HTTP")
    assert len(reported) == 1, _transcript(without_key)
    answers = json.loads(reported[0])

    status, body = answers.pop("root")
    assert (status, body["status"]) == (200, "running")

    assert sorted(answers) == sorted(AUTONOMOUS_CALLS)
    for name, (status, body) in answers.items():
        assert status == 503, f"{name}: {status} {body}"
        # main.py's handler for HTTPException puts the detail under "error": the fixed text, nothing from the SDK.
        assert body["error"] == PIPELINE_UNAVAILABLE, f"{name}: {body}"
