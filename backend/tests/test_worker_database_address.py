"""
FILE: backend/tests/test_worker_database_address.py

BUG-1090: the database address of the Celery tasks. Each of seven task modules had a copy of
get_task_session_maker that took `sslmode` out of DATABASE_URL but not `channel_binding`, as
db/session.py does. With the address Neon gives (...?sslmode=require&channel_binding=require)
the API worked, and every task asked for a database called "neondb&channel_binding=require".

The tests look at what asyncpg.connect() is called with. Nothing is connected to.

The last ones are about the engine itself: the error of a failed statement does not repeat the
statement's values.
"""

import importlib
import inspect
import re
from pathlib import Path

import asyncpg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from core.config import settings

TASKS = Path(__file__).resolve().parent.parent / "workers" / "tasks"
SOURCES = {path.stem: path.read_text(encoding="utf-8") for path in sorted(TASKS.glob("*.py"))}
# The modules that define or import the maker of the tasks' sessions. Loaded here, with the real
# settings: during a test conftest.py puts a stand-in in the place of core.config.
MODULES = {
    name: importlib.import_module(f"workers.tasks.{name}")
    for name, source in SOURCES.items()
    if re.search(r"^(def|from .* import) .*\b_?get_task_session_maker\b", source, re.M)
}

NEON = "ep-quiet-sky-123456-pooler.us-east-2.aws.neon.tech"
# The characters @, / and & of the password are written as %40, %2F and %26
NEON_ADDRESS = f"postgresql://shop_user:p%40ss%2Fw%26rd@{NEON}/neondb"
BOTH = "?sslmode=require&channel_binding=require"
QUERIES = ["", "?sslmode=require", "?channel_binding=require", BOTH, "?channel_binding=require&sslmode=require"]


class _Asked(Exception):
    """Raised in place of a connection."""


@pytest.fixture
def asked(monkeypatch):
    """What asyncpg.connect() is called with. An argument it does not have raises TypeError, as it would there."""
    calls, connect_signature = [], inspect.signature(asyncpg.connect)

    async def connect(*args, **kwargs):
        calls.append(connect_signature.bind(*args, **kwargs).arguments)
        raise _Asked

    monkeypatch.setattr(asyncpg, "connect", connect)
    return calls


def _sessions(module_name: str):
    """The sessions of one run of a task of this module."""
    module = MODULES[module_name]
    maker = getattr(module, "get_task_session_maker", None) or module._get_task_session_maker
    return maker()


async def _first_query(module_name: str) -> None:
    with pytest.raises(_Asked):
        async with _sessions(module_name)() as db:
            await db.execute(text("SELECT 1"))


@pytest.mark.parametrize("module_name", MODULES)
async def test_every_task_module_connects_with_neons_address(module_name, asked, monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", NEON_ADDRESS + BOTH)
    await _first_query(module_name)
    assert asked == [
        {"host": NEON, "user": "shop_user", "password": "p@ss/w&rd", "database": "neondb", "ssl": True},
    ]


@pytest.mark.parametrize("query", QUERIES)
@pytest.mark.parametrize("scheme", ["postgresql", "postgres", "postgresql+asyncpg"])
async def test_each_form_of_the_address_asks_for_the_same_database(scheme, query, asked, monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", NEON_ADDRESS.replace("postgresql", scheme, 1) + query)
    await _first_query("pricing_tasks")
    assert asked == [
        {"host": NEON, "user": "shop_user", "password": "p@ss/w&rd", "database": "neondb", "ssl": True},
    ]


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        (
            "postgresql://postgres:pw@localhost:5432/shop?sslmode=disable",
            {"host": "localhost", "port": 5432, "user": "postgres", "password": "pw", "database": "shop"},
        ),
        (
            "postgresql://postgres:pw@containers-us-west-1.railway.app:6543/railway?sslmode=require",
            {
                "host": "containers-us-west-1.railway.app",
                "port": 6543,
                "user": "postgres",
                "password": "pw",
                "database": "railway",
                "ssl": True,
            },
        ),
    ],
)
async def test_tls_is_for_the_hosted_databases_only(address, expected, asked, monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", address)
    await _first_query("pricing_tasks")
    assert asked == [expected]


@pytest.mark.parametrize("module_name", MODULES)
async def test_a_failed_statement_does_not_repeat_its_values(module_name, monkeypatch):
    """Celery keeps the traceback of a failed task in Redis for a day, whatever the task itself logs."""
    monkeypatch.setattr(settings, "DATABASE_URL", "sqlite+aiosqlite:///:memory:")
    async with _sessions(module_name)() as db:
        with pytest.raises(DBAPIError) as failed:
            await db.execute(text("INSERT INTO no_such_table VALUES (:email)"), {"email": "merchant@shop.example"})
    assert "no_such_table" in str(failed.value)
    assert "merchant@shop.example" not in str(failed.value)


def test_no_task_module_makes_an_engine_of_its_own():
    """
    The copies are how the workers missed what db/session.py had learned about the address. Nor does
    one use the API's engines (db/session.py), whose errors carry the values.
    """
    assert len(MODULES) >= 9
    own = re.compile(r"\bcreate_(async_)?engine\b|^\s*(from|import) db\b", re.M)
    assert [name for name, source in SOURCES.items() if own.search(source)] == []
