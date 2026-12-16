"""
Smoke test: every backend module can be imported.

Two core modules could not be imported for eight months and nothing noticed:

  * services.pricing.ecommerce_push_service - so every price apply failed with
    ImportError (the approval service imports it lazily, inside the request).
  * services.integration.handlers.product_sync_handler

A bulk `ruff check --fix` had deleted "unused" imports that other modules
re-imported from them. The application still started, because neither module is
loaded at startup, and the unit tests still passed, because they replace those
modules in sys.modules with fakes.

The checks run in fresh interpreters, so they are not affected by the module fakes
other test files install. The settings that decide what an import could reach
(database, Redis, Celery broker, Sentry, JWT secret, encryption key, environment,
CORS origins) are replaced by fixed fake values; every other setting comes from the
parent environment and, where one exists, from backend/.env. Importing connects to
nothing.

Covered: main.py and every module under core/, db/, models/, schemas/, services/,
api/ and workers/. Not covered: scripts/, alembic/ and init_db.py.

main.py is imported first, so a module that can only be imported after the
application would go unnoticed. The Celery entry point, which production starts
without main.py, is therefore imported once more in an interpreter of its own.

The run that imports everything also answers a second question: which functions did
slowapi record as rate limited, and can each of them be called? That is what
tests/test_rate_limit_signatures.py checks by reading the source. The scan is fast
and names file and function, but it only knows the decorator spellings listed
there; this check asks the limiter itself.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

# Each test starts an interpreter that imports the whole backend.
pytestmark = [pytest.mark.slow, pytest.mark.timeout(300)]

BACKEND_DIR = Path(__file__).resolve().parents[1]
PACKAGES = ["core", "db", "models", "schemas", "services", "api", "workers"]

IMPORT_EVERYTHING = """
import importlib, inspect, logging, pathlib, sys, typing

logging.disable(logging.CRITICAL)
names = ["main"]
for package in sys.argv[1:]:
    for path in sorted(pathlib.Path(package).rglob("*.py")):
        parts = list(path.with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        names.append(".".join(parts))

def first_line(exc):
    return str(exc).splitlines()[0] if str(exc) else ""

for name in names:
    try:
        importlib.import_module(name)
    except BaseException as exc:
        print(f"IMPORT-FAIL {name}: {type(exc).__name__}: {first_line(exc)}", file=sys.stderr)
print(f"IMPORT-COUNT {len(names)}", file=sys.stderr)

# The functions behind every rate-limit decorator, as slowapi recorded them while
# the modules above were imported - however the decorator was spelled.
try:
    from starlette.requests import Request
    from core.rate_limit import limiter
    marked = limiter._Limiter__marked_for_limiting
except BaseException as exc:
    print(f"RATE-LIMIT-REGISTRY-MISSING {type(exc).__name__}: {first_line(exc)}", file=sys.stderr)
else:
    def request_annotation(function):
        # Only this one parameter is evaluated. typing.get_type_hints() resolves every
        # annotation of the function and fails on names that exist for the type
        # checker alone (`db: AsyncSession` imported under TYPE_CHECKING), which
        # FastAPI tolerates for parameters that have a Depends() default.
        parameter = inspect.signature(function).parameters.get("request")
        annotation = parameter.annotation if parameter else None
        if isinstance(annotation, str):  # from __future__ import annotations
            annotation = eval(annotation, inspect.unwrap(function).__globals__)
        if typing.get_origin(annotation) is typing.Annotated:
            annotation = typing.get_args(annotation)[0]
        return annotation

    functions = [function for group in marked.values() for function in group]
    for function in functions:
        try:
            annotation = request_annotation(function)
        except Exception as exc:
            annotation = f"unreadable ({type(exc).__name__}: {first_line(exc)})"
        if not (isinstance(annotation, type) and issubclass(annotation, Request)):
            label = f"{function.__module__}.{function.__qualname__}"
            print(f"RATE-LIMIT-BAD {label}: `request` is {annotation!r}", file=sys.stderr)
    print(f"RATE-LIMIT-COUNT {len(functions)}", file=sys.stderr)
"""

IMPORT_WORKER_ENTRY_POINT = """
import importlib, logging, sys

logging.disable(logging.CRITICAL)
from workers.celery_app import celery_app

task_modules = list(celery_app.conf.include)
for name in task_modules:
    importlib.import_module(name)
print(f"TASK-MODULES {len(task_modules)}", file=sys.stderr)
"""


def _hermetic_env() -> dict[str, str]:
    """The parent's environment, with the settings that decide what an import could reach replaced by fakes."""
    env = dict(os.environ)
    env.update(
        {
            "DATABASE_URL": "postgresql://import_check:import_check@localhost:5432/import_check",
            "REDIS_URL": "redis://localhost:6379/15",
            "CELERY_BROKER_URL": "redis://localhost:6379/15",
            "JWT_SECRET_KEY": "import-check-jwt-secret-key-32-chars-min",
            "ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "ENVIRONMENT": "test",
            "CORS_ORIGINS": "http://localhost:3000",
            "SENTRY_DSN": "http://public@127.0.0.1:9/1",  # unroutable: nothing is ever sent
            "PYDANTIC_DISABLE_PLUGINS": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
    )
    return env


def _run(script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", script, *args],
        cwd=BACKEND_DIR,
        env=_hermetic_env(),
        capture_output=True,
        text=True,
        timeout=280,
        check=False,
    )


def _reported(result: subprocess.CompletedProcess, prefix: str) -> list[str]:
    return [line.removeprefix(prefix) for line in result.stderr.splitlines() if line.startswith(prefix)]


@pytest.fixture(scope="module")
def import_run() -> subprocess.CompletedProcess:
    """One interpreter that imports everything; the two checks below read its report."""
    return _run(IMPORT_EVERYTHING, *PACKAGES)


def test_every_backend_module_imports(import_run):
    failures = _reported(import_run, "IMPORT-FAIL ")
    counts = [int(count) for count in _reported(import_run, "IMPORT-COUNT ")]

    assert import_run.returncode == 0, f"import run crashed:\n{import_run.stderr[-2000:]}"
    assert counts and counts[0] > 200, f"expected to import the whole backend, got {counts}"
    assert not failures, "modules that cannot be imported:\n  " + "\n  ".join(failures)


def test_every_rate_limited_function_takes_the_request(import_run):
    """
    slowapi (0.1.9) finds the request by the parameter NAME `request` and then
    requires a Starlette Request. A rate-limited function whose `request` is
    something else decorates and imports cleanly and fails on every call.
    """
    assert import_run.returncode == 0, f"import run crashed:\n{import_run.stderr[-2000:]}"
    if _reported(import_run, "RATE-LIMIT-REGISTRY-MISSING "):
        pytest.skip("slowapi no longer exposes the functions it limits; tests/test_rate_limit_signatures.py remains")
    counts = [int(count) for count in _reported(import_run, "RATE-LIMIT-COUNT ")]
    broken = _reported(import_run, "RATE-LIMIT-BAD ")

    assert counts and counts[0] >= 50, f"expected slowapi to know the rate-limited routes, got {counts}"
    assert not broken, (
        "rate-limited functions that slowapi will reject on every call "
        "(the parameter named `request` must be the Starlette Request):\n  " + "\n  ".join(broken)
    )


def test_worker_entry_point_imports_without_the_application():
    """`celery -A workers.celery_app` loads this module and its task modules; main.py is never imported there."""
    result = _run(IMPORT_WORKER_ENTRY_POINT)

    assert result.returncode == 0, f"the Celery entry point cannot be imported on its own:\n{result.stderr[-2000:]}"
    counts = [int(count) for count in _reported(result, "TASK-MODULES ")]
    assert counts and counts[0] > 0, f"expected the worker to list its task modules, got {counts}"
