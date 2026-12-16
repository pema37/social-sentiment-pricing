"""
Tests for two safeguards in main.py that nothing else covers.

Both were lost once already: merge ee00eac took an older copy of main.py and,
with no test to object, they stayed gone for eight months.

  * BUG-137  The application refuses to start in production when CORS_ORIGINS
             contains the wildcard "*".
  * BUG-177  Lifespan shutdown closes the HTTP clients of the ETH and BSV
             payment services.

main.py reads its configuration while it is imported, so every configuration
needs an interpreter of its own (as in tests/test_all_modules_import.py). The
child process inherits almost nothing: it is unaffected by the module fakes
other test files install, and the database, Redis and Sentry all point at a
closed port on this machine, so no real service can be reached. Importing main
connects to nothing anyway, and the lifespan's two background loops are replaced
before it runs.

Every setting the child runs with is either a fake given here or the default in
core/config.py. backend/.env, where a developer may keep real keys, is not read:
the child switches the env file off before the settings are loaded, and reports
any setting that got a value from somewhere else. It also runs in an empty
temporary directory, not in backend/: slowapi's Limiter parses ".env" in the
working directory when core.rate_limit is imported, whatever pydantic-settings does.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

BACKEND_DIR = Path(__file__).resolve().parents[1]
CLOSED_PORT = "127.0.0.1:9"  # nothing listens on the discard port: a connection is refused at once
TIMEOUT = 300  # importing the whole application takes a while on a busy machine

# The four tests share two interpreters, and each of them imports the whole application.
pytestmark = pytest.mark.slow

CHILD = """
import asyncio
import json
import logging
import os
import sys

# The child runs outside backend/ (see the module docstring); the application is imported from there.
sys.path.insert(0, sys.argv[1])

# Whatever opens an env file (pydantic-settings, slowapi's starlette Config, anything else) is reported.
env_files_opened = []


def report_env_files(event, args):
    if event == "open" and args and isinstance(args[0], (str, bytes, os.PathLike)):
        if os.path.basename(os.fsdecode(args[0])).startswith(".env"):
            env_files_opened.append(os.fsdecode(args[0]))


sys.addaudithook(report_env_files)

import pydantic_settings

logging.disable(logging.CRITICAL)

# core/config.py names backend/.env as its env file. A developer's copy holds real
# keys, so leave it unread: `_env_file=None` is pydantic-settings' own switch for that.
load_settings = pydantic_settings.BaseSettings.__init__


def load_settings_without_env_file(self, *args, **kwargs):
    kwargs.setdefault("_env_file", None)
    load_settings(self, *args, **kwargs)


pydantic_settings.BaseSettings.__init__ = load_settings_without_env_file

import core.config

settings = core.config.settings
from_elsewhere = sorted(
    name
    for name, field in type(settings).model_fields.items()
    if name not in os.environ and getattr(settings, name) != field.default
)
print("SETTINGS-NOT-FROM-THE-TEST " + json.dumps(from_elsewhere))

try:
    import main
except RuntimeError as exc:
    print("ENV-FILES-OPENED " + json.dumps(env_files_opened))
    print("RESULT refused: " + " ".join(str(exc).split()))
    sys.exit(0)
except BaseException as exc:
    print("ENV-FILES-OPENED " + json.dumps(env_files_opened))
    print("RESULT crashed: " + type(exc).__name__ + ": " + " ".join(str(exc).split()))
    sys.exit(0)
print("ENV-FILES-OPENED " + json.dumps(env_files_opened))
print("RESULT imported")

if "lifespan" not in sys.argv[1:]:
    sys.exit(0)

# FastAPI names a component schema after its model class; two classes of one name both
# get a long module-qualified name, or one of them does, depending on the order a set
# gives them, which changes from one interpreter to the next.
schema_names = main.app.openapi()["components"]["schemas"]
print("OPENAPI-QUALIFIED-SCHEMA-NAMES " + json.dumps(sorted(name for name in schema_names if "__" in name)))

import httpx

import core.websocket
import core.ws_bridge
from services.payment.bsv_service import bsv_payment_service
from services.payment.eth_service import ethereum_payment_service


async def idle():
    await asyncio.Event().wait()  # until the lifespan cancels it at shutdown


# The background loops are not under test: no WebSocket pings, no Redis subscription.
core.websocket.start_heartbeat = idle
core.ws_bridge.subscribe_loop = idle


def with_open_client(service):
    # A real client, as the service creates on first use, on a transport that goes nowhere.
    service._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(204)))
    return service._client


async def run():
    clients = {
        "eth": with_open_client(ethereum_payment_service),
        "bsv": with_open_client(bsv_payment_service),
    }
    async with main.app.router.lifespan_context(main.app):
        while_running = {name: client.is_closed for name, client in clients.items()}
    after_shutdown = {name: client.is_closed for name, client in clients.items()}
    return {"closed_while_running": while_running, "closed_after_shutdown": after_shutdown}


print("LIFESPAN " + json.dumps(asyncio.run(run()), sort_keys=True))
"""


def _hermetic_env(environment: str, cors_origins: str) -> dict[str, str]:
    """The fake part of the configuration. Only what an interpreter needs is inherited."""
    # LD_LIBRARY_PATH: a Python built as a shared library may not start without it.
    inherited = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT", "LD_LIBRARY_PATH")
    env = {name: os.environ[name] for name in inherited if name in os.environ}
    env.update(
        {
            "ENVIRONMENT": environment,
            "CORS_ORIGINS": cors_origins,
            # core/config.py does not load without these three.
            "DATABASE_URL": f"postgresql://main_guards:main_guards@{CLOSED_PORT}/main_guards",
            "JWT_SECRET_KEY": "main-guards-jwt-secret-key-32-chars-min",
            "ENCRYPTION_KEY": Fernet.generate_key().decode(),
            # Optional in core/config.py: main imports without it. Given so that the child
            # imports the application as a deployment with a key does; a fake key is never
            # sent anywhere. (tests/test_app_starts_without_gemini_key.py starts it without one.)
            "GEMINI_API_KEY": "main-guards-fake-key",
            # Unroutable on purpose. "127.0.0.1" also keeps core/rate_limit.py on its in-memory backend.
            "REDIS_URL": f"redis://{CLOSED_PORT}/15",
            "CELERY_BROKER_URL": f"redis://{CLOSED_PORT}/15",
            "SENTRY_DSN": f"http://public@{CLOSED_PORT}/1",
            "PYDANTIC_DISABLE_PLUGINS": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
        }
    )
    return env


def _run_child(*args: str, environment: str, cors_origins: str) -> subprocess.CompletedProcess:
    # An empty working directory: no .env for slowapi to find there.
    with tempfile.TemporaryDirectory(prefix="main-guards-") as working_directory:
        return subprocess.run(
            [sys.executable, "-c", CHILD, str(BACKEND_DIR), *args],
            cwd=working_directory,
            env=_hermetic_env(environment, cors_origins),
            capture_output=True,
            text=True,
            timeout=TIMEOUT - 20,
            check=False,
        )


def _reported(result: subprocess.CompletedProcess, marker: str) -> list[str]:
    """What the child printed after `marker` (the application logs to stdout as well)."""
    prefix = marker + " "
    return [line.removeprefix(prefix) for line in result.stdout.splitlines() if line.startswith(prefix)]


def _transcript(result: subprocess.CompletedProcess) -> str:
    return f"exit code {result.returncode}\n--- stdout\n{result.stdout[-2000:]}\n--- stderr\n{result.stderr[-2000:]}"


# ---------------------------------------------------------------------------
# BUG-137: no wildcard CORS origin in production
# ---------------------------------------------------------------------------


@pytest.mark.timeout(TIMEOUT)
def test_wildcard_cors_origin_stops_a_production_start():
    # One wildcard among real origins is still a wildcard. (A lone "*" takes the same
    # branch; it is not given an interpreter of its own because each one costs a full
    # import of the application.)
    result = _run_child(environment="production", cors_origins="https://app.actualprice.example, *")

    outcome = _reported(result, "RESULT")
    assert len(outcome) == 1, _transcript(result)
    assert outcome[0].startswith("refused: "), _transcript(result)  # a RuntimeError, raised by `import main`
    assert "CORS_ORIGINS" in outcome[0]
    assert "production" in outcome[0]
    assert _reported(result, "SETTINGS-NOT-FROM-THE-TEST") == ["[]"], _transcript(result)
    assert _reported(result, "ENV-FILES-OPENED") == ["[]"], _transcript(result)


@pytest.fixture(scope="module")
def staging_with_wildcard():
    """One interpreter for both tests below: import main as staging with "*", then run the lifespan once."""
    return _run_child("lifespan", environment="staging", cors_origins="*")


@pytest.mark.timeout(TIMEOUT)
def test_wildcard_cors_origin_is_tolerated_outside_production(staging_with_wildcard):
    assert _reported(staging_with_wildcard, "RESULT") == ["imported"], _transcript(staging_with_wildcard)


@pytest.mark.timeout(TIMEOUT)
def test_the_application_under_test_runs_on_fake_and_default_settings_only(staging_with_wildcard):
    """Nothing comes from backend/.env, where a developer may keep real keys: no env file is even opened."""
    reported = _reported(staging_with_wildcard, "SETTINGS-NOT-FROM-THE-TEST")

    assert reported == ["[]"], _transcript(staging_with_wildcard)
    assert _reported(staging_with_wildcard, "ENV-FILES-OPENED") == ["[]"], _transcript(staging_with_wildcard)


@pytest.mark.timeout(TIMEOUT)
def test_every_schema_in_the_openapi_document_is_named_after_its_class_alone(staging_with_wildcard):
    """
    Two models of one class name made frontend/openapi.json and the types generated from it
    differ from one run to the next (fixed 2026-12-10 by renaming the route-local
    SyncStatusResponse and TrendAnalysisResponse). A model needs a class name of its own.
    """
    assert _reported(staging_with_wildcard, "OPENAPI-QUALIFIED-SCHEMA-NAMES") == ["[]"], _transcript(
        staging_with_wildcard
    )


# ---------------------------------------------------------------------------
# BUG-177: shutdown closes the payment services' HTTP clients
# ---------------------------------------------------------------------------


@pytest.mark.timeout(TIMEOUT)
def test_shutdown_closes_both_payment_http_clients(staging_with_wildcard):
    reported = _reported(staging_with_wildcard, "LIFESPAN")
    assert len(reported) == 1, _transcript(staging_with_wildcard)
    state = json.loads(reported[0])

    # Open for as long as the application runs ...
    assert state["closed_while_running"] == {"bsv": False, "eth": False}
    # ... and each closed by its service's close() when the lifespan ends.
    assert state["closed_after_shutdown"] == {"bsv": True, "eth": True}
