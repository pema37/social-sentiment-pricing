"""
Global test configuration — shared fixtures for sys.modules isolation.

Only core.logging and core.config are handled here (autouse).
Other modules (db.session, google.genai, etc.) stay in individual
test files until their batch migration.

And no test asks another machine than this one (autouse, asked_the_network).
"""

import contextlib
import errno
import ipaddress
import os
import socket
import sys
import types
from unittest.mock import MagicMock, NonCallableMock

import pytest
from celery.app import base as celery_app_base
from cryptography.fernet import Fernet

# A real (throwaway) Fernet key for the mocked settings object.
#
# core/encryption.py validates settings.ENCRYPTION_KEY when it is imported. With a
# bare MagicMock in its place that import raised
#   TypeError: argument should be a bytes-like object or ASCII string, not 'MagicMock'
# for any test that reached the real module (directly, or through a service such as
# services.pricing.ecommerce_push_service) unless another test file had already
# stubbed sys.modules["core.encryption"] earlier in the same run.
#
# This removes that import-time error only. A test that then calls the real
# decrypt_token still has to supply real ciphertext or patch the function itself.
TEST_ENCRYPTION_KEY = Fernet.generate_key().decode()

# Celery gives every task to each app that is finalized later in the process, too. Production has
# one app. Here several test files import workers.celery_app and the task modules anew, and such an
# app took an earlier file's copy of a task, which the patches of the file being run do not reach:
# 15 tests failed when one process ran all files, as in CI (2026-12-24). A task stays in its own app.
celery_app_base.connect_on_app_finalize = lambda callback: callback

# ─────────────────────────────────────────────────────────────────
# NO TEST ASKS THE NETWORK
# ─────────────────────────────────────────────────────────────────
#
# The code under test takes a refused connection for a shop that does not answer just now, and goes on. So a
# test without a stand-in for the shop passed, in CI after it had asked a real address, and one of them hid a
# fault (BUG-1173). Here only this machine can be asked. Anything else is refused, and the test that the
# question came from fails at its end.

_asked_the_network: list[str] = []
_real_getaddrinfo = socket.getaddrinfo


def _text(host: object) -> str:
    return host.decode("ascii", "replace") if isinstance(host, bytes) else str(host or "localhost")


def _address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """None for a name that another machine would have to look up."""
    host = "127.0.0.1" if host.rstrip(".").lower() == "localhost" else host.split("%")[0]
    with contextlib.suppress(ValueError):
        return ipaddress.ip_address(host)
    with contextlib.suppress(OSError):
        return ipaddress.IPv4Address(socket.inet_aton(host))  # 127.1 is an address too
    return None


def _getaddrinfo(host, *args, **kwargs):
    if _address(_text(host)) is None:
        _asked_the_network.append(_text(host))
        raise socket.gaierror(socket.EAI_NONAME, "no test asks another machine")
    return _real_getaddrinfo(host, *args, **kwargs)


def _only_to_this_machine(method: str):
    real = getattr(socket.socket, method)

    def call(self, *args):
        to = args[-1]  # the address is the last argument of all three; no tuple: a socket file
        host = _text(to[0]) if isinstance(to, tuple) else "localhost"
        address = _address(host)
        if address is None or not (address.is_loopback or address.is_unspecified):
            _asked_the_network.append(host)
            raise ConnectionRefusedError(errno.ECONNREFUSED, "no test asks another machine")
        return real(self, *args)

    return call


socket.getaddrinfo = _getaddrinfo
for _method in ("connect", "connect_ex", "sendto"):
    setattr(socket.socket, _method, _only_to_this_machine(_method))


@pytest.fixture(autouse=True)
def asked_the_network():
    """The machines the test has asked for. One that means to ask takes them out of the list."""
    yield _asked_the_network
    asked, _asked_the_network[:] = sorted(set(_asked_the_network)), []
    assert asked == [], "the code under test asked the network; give the test a stand-in for what it asks"


# ─────────────────────────────────────────────────────────────────
# AUTOUSE FIXTURES — core.logging + core.config only
# ─────────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _mock_core_logging(monkeypatch):
    """Fresh core.logging mock for each test."""
    mock_log = MagicMock()
    mock_log.get_logger = MagicMock(return_value=MagicMock())
    monkeypatch.setitem(sys.modules, "core.logging", mock_log)
    return mock_log


@pytest.fixture(autouse=True)
def _mock_core_config(monkeypatch):
    """Fresh core.config mock for each test."""
    mock_config = MagicMock()
    mock_config.settings = MagicMock()
    mock_config.settings.ENCRYPTION_KEY = TEST_ENCRYPTION_KEY
    monkeypatch.setitem(sys.modules, "core.config", mock_config)
    return mock_config


# ─────────────────────────────────────────────────────────────────
# OPT-IN FIXTURES
# ─────────────────────────────────────────────────────────────────


@pytest.fixture
def mock_core_logging(_mock_core_logging):
    """Public accessor for tests that need to configure the logging mock."""
    return _mock_core_logging


@pytest.fixture
def mock_core_config(_mock_core_config):
    """Public accessor for tests that need to configure settings."""
    return _mock_core_config


# ─────────────────────────────────────────────────────────────────
# IMPORT-TIME FAKE ISOLATION
# ─────────────────────────────────────────────────────────────────
#
# Many test files prepare their imports by installing fakes while the file itself
# is being imported, for example
#
#     sys.modules["models.product"] = MagicMock()                          # a stand-in module
#     sys.modules["sqlmodel"].select = MagicMock()                         # an attribute of a real module
#     sys.modules["models.integration"].IntegrationStatus = _FakeStatus
#
# and most never undo it. pytest imports every test file before it runs a single
# test, so those fakes were in place for every other file in the run: whether a
# file passed depended on which files were collected with it, and anything that
# needed the real application (tests/test_api_health.py) failed in every full run.
#
# The hook and fixture below confine each file's import-time fakes to that file:
#   1. while a test file is collected, record every stand-in module it leaves in
#      sys.modules, every attribute of a real, already-loaded module that it
#      replaces with a test double, and every environment variable it sets, changes
#      or removes; put the originals back as soon as that file's collection has
#      finished;
#   2. re-install exactly those fakes while that file's own tests run, and remove
#      them again afterwards.
#
# What this does NOT cover - a file can still reach another one through:
#   * module names outside _WATCHED_TOP_LEVEL;
#   * values that are not recognisable as test doubles. Only mocks, module objects
#     that were not loaded from anywhere and objects defined in the test file are
#     recorded; a plain value assigned to a real module's attribute is not;
#   * real modules that a file imports, or imports again, while its fakes are
#     installed. They keep the names they bound for as long as they stay cached in
#     sys.modules (tests/test_api_health.py sets such copies aside for that reason);
#   * state that is neither a module attribute nor an environment variable: class
#     attributes, the logging configuration, registries inside libraries;
#   * fakes that a test installs while it runs and does not remove;
#   * fixtures of a wider than module scope, which may be set up before the file's
#     fakes are back in place.

_WATCHED_TOP_LEVEL = {
    # first-party
    "api", "core", "db", "main", "models", "schemas", "services", "workers",
    # third-party modules the tests are known to replace or patch
    "celery", "fastapi", "google", "httpx", "openai", "redis", "sqlalchemy", "sqlmodel", "starlette",
    "vaderSentiment",
}  # fmt: skip
_ABSENT = object()
# test file node id -> (stand-in modules, replaced attributes, changed environment variables)
_import_time_fakes: dict[str, tuple[list, list, dict]] = {}


def _is_watched(module_name: str) -> bool:
    return module_name.split(".", 1)[0] in _WATCHED_TOP_LEVEL


def _is_real_module(obj: object) -> bool:
    return isinstance(obj, types.ModuleType) and getattr(obj, "__spec__", None) is not None


def _is_stand_in_module(obj: object) -> bool:
    """A mock, or a bare module object that was not loaded from anywhere."""
    if isinstance(obj, NonCallableMock):
        return True
    return isinstance(obj, types.ModuleType) and getattr(obj, "__spec__", None) is None


def _is_test_double(value: object, test_file_stem: str) -> bool:
    if isinstance(value, NonCallableMock) or _is_stand_in_module(value):
        return True
    if isinstance(value, type) and issubclass(value, NonCallableMock):  # the mock classes themselves
        return True
    # Classes, functions and lambdas defined in the test file, and instances of such
    # classes. The file is matched by name because its import may not have completed
    # (collection error, pytest.importorskip) and it is importable as "test_x",
    # "tests.test_x" or "backend.tests.test_x" depending on how pytest is started.
    for owner in (getattr(value, "__module__", None), type(value).__module__):
        if isinstance(owner, str) and (owner == test_file_stem or owner.endswith("." + test_file_stem)):
            return True
    return False


def _set_entry(name: str, value: object) -> None:
    if value is _ABSENT:
        sys.modules.pop(name, None)
    else:
        sys.modules[name] = value


def _set_attribute(module: object, name: str, value: object) -> None:
    if value is _ABSENT:
        module.__dict__.pop(name, None)
    else:
        setattr(module, name, value)


def _set_environ(name: str, value: object) -> None:
    if value is _ABSENT:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


@pytest.hookimpl(hookwrapper=True)
def pytest_make_collect_report(collector):
    if not isinstance(collector, pytest.Module):
        yield
        return

    entries_before = {name: module for name, module in list(sys.modules.items()) if _is_watched(name)}
    attributes_before = {
        name: (module, dict(module.__dict__)) for name, module in entries_before.items() if _is_real_module(module)
    }
    environ_before = dict(os.environ)

    yield  # the test file is imported here; it may also fail or skip partway through

    test_file_stem = collector.path.stem

    # Attributes of real modules that now hold a test double.
    attributes = []
    for module, before in attributes_before.values():
        for name, value in list(module.__dict__.items()):
            original = before.get(name, _ABSENT)
            if value is not original and _is_test_double(value, test_file_stem):
                attributes.append((module, name, value, original))

    # Stand-in modules left in sys.modules (new entries, or over a real module).
    entries = []
    for name, module in list(sys.modules.items()):
        if _is_watched(name) and module is not entries_before.get(name, _ABSENT) and _is_stand_in_module(module):
            entries.append((name, module, entries_before.get(name, _ABSENT)))

    # Environment variables the file set, changed or removed while it was imported,
    # e.g. os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db"). Left in place,
    # such a value outranks backend/.env for every module imported later in the run.
    environ = {
        name: (os.environ.get(name, _ABSENT), environ_before.get(name, _ABSENT))
        for name in set(os.environ) | set(environ_before)
        if os.environ.get(name) != environ_before.get(name)
    }

    for module, name, _fake, original in attributes:
        _set_attribute(module, name, original)
    for name, _fake, original in entries:
        _set_entry(name, original)
    for name, (_value, original) in environ.items():
        _set_environ(name, original)
    if attributes or entries or environ:
        _import_time_fakes[collector.nodeid] = (entries, attributes, environ)


@pytest.fixture(scope="module", autouse=True)
def _import_time_fakes_of_this_file(request):
    """Re-install the fakes this test file set up at import time, for its own tests only."""
    entries, attributes, environ = _import_time_fakes.get(request.node.nodeid, ([], [], {}))

    # Remember what is there NOW (not at collection time): files collected later may
    # have imported real modules since, and those must be what we put back.
    saved_entries = [(name, sys.modules.get(name, _ABSENT)) for name, _fake, _original in entries]
    saved_attributes = [(module, name, module.__dict__.get(name, _ABSENT)) for module, name, _f, _o in attributes]
    saved_environ = {name: os.environ.get(name, _ABSENT) for name in environ}
    for name, (value, _original) in environ.items():
        _set_environ(name, value)
    for name, fake, _original in entries:
        sys.modules[name] = fake
    for module, name, fake, _original in attributes:
        setattr(module, name, fake)

    yield

    for module, name, value in reversed(saved_attributes):
        _set_attribute(module, name, value)
    for name, value in reversed(saved_entries):
        _set_entry(name, value)
    for name, value in saved_environ.items():
        _set_environ(name, value)
