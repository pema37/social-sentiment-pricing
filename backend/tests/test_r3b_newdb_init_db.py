"""A new database can be set up (BUG-995).

The migrations change tables that none of them creates, so `alembic upgrade head` stops on an
empty database: a new production database, docker-compose with a new volume, and the setup in
DEVELOPER_SETUP.md ended without tables. init_db.py builds such a database from the models and
the migrations that make what no model holds, and marks the newest migration as done.

Everything here runs on a PostgreSQL of its own, on a socket in a temporary folder. Neither the
database that DATABASE_URL names nor the one in a developer's backend/.env is ever used: the
child processes get the address from here and do not read the env file. Without PostgreSQL's own
programs (initdb, pg_ctl) these tests are skipped.
"""

import ast
import importlib
import os
import pkgutil
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psycopg2
import pytest
from cryptography.fernet import Fernet
from sqlmodel import SQLModel

pytestmark = [pytest.mark.slow, pytest.mark.timeout(600)]

BACKEND_DIR = Path(__file__).resolve().parents[1]
INIT_DB = BACKEND_DIR / "init_db.py"
VERSIONS = BACKEND_DIR / "alembic" / "versions"
VIEWS = {"mv_category_benchmarks", "mv_category_data_gaps", "mv_available_categories"}
# Tables of old migrations that no code reads any more
GONE = {"user", "playing_with_neon", "experiment_assignments", "competitor_prices"}

# Runs a script or a module as `python` would, without the env file core/config.py names.
CHILD = """
import runpy
import sys

import pydantic_settings

load_settings = pydantic_settings.BaseSettings.__init__


def without_env_file(self, *args, **kwargs):
    kwargs.setdefault("_env_file", None)
    load_settings(self, *args, **kwargs)


pydantic_settings.BaseSettings.__init__ = without_env_file
sys.argv = sys.argv[1:]
if sys.argv[0].endswith(".py"):
    runpy.run_path(sys.argv[0], run_name="__main__")
else:
    runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=True)
"""


def program(name: str) -> str | None:
    """PostgreSQL's own programs are often not on the PATH: Debian and Homebrew keep them by version."""
    kept = [
        *Path("/usr/lib/postgresql").glob(f"*/bin/{name}"),
        *Path("/usr/local/opt").glob(f"postgresql@*/bin/{name}"),
    ]
    kept += Path("/opt/homebrew/opt").glob(f"postgresql@*/bin/{name}")
    return shutil.which(name) or next((str(path) for path in sorted(kept, reverse=True)), None)


@pytest.fixture(scope="module")
def server():
    """The folder with the socket of a PostgreSQL that only these tests use."""
    initdb, pg_ctl = program("initdb"), program("pg_ctl")
    if not (initdb and pg_ctl) or os.geteuid() == 0:
        pytest.skip("needs PostgreSQL's initdb and pg_ctl, which do not run as root")
    quiet = {"check": True, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL, "timeout": 300}
    with tempfile.TemporaryDirectory(prefix="pg") as folder:
        data, options = f"{folder}/data", f"-c listen_addresses= -k {folder} -c fsync=off -c shared_buffers=16MB"
        subprocess.run([initdb, "-D", data, "-U", "tester", "-A", "trust", "-E", "UTF8", "--locale=C"], **quiet)
        subprocess.run([pg_ctl, "-D", data, "-l", f"{folder}/log", "-w", "-t", "240", "-o", options, "start"], **quiet)
        yield folder
        subprocess.run([pg_ctl, "-D", data, "-m", "immediate", "stop"], **quiet)


class Database:
    def __init__(self, folder: str, name: str):
        self.folder, self.name = folder, name
        self.environment = {
            "PATH": os.environ["PATH"],
            "DATABASE_URL": f"postgresql://tester:s3cret@/{name}?host={folder}",
            "ENVIRONMENT": "test",
            "JWT_SECRET_KEY": "test-jwt-secret-key-minimum-32-chars",
            "ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def connect(self):
        connection = psycopg2.connect(host=self.folder, user="tester", dbname=self.name)
        connection.autocommit = True
        return connection

    def sql(self, statement: str) -> list[tuple]:
        connection = self.connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(statement)
                return cursor.fetchall() if cursor.description else []
        finally:
            connection.close()

    def start(self, *command: str) -> subprocess.Popen:
        return subprocess.Popen(
            [sys.executable, "-c", CHILD, *command],
            cwd=BACKEND_DIR,
            env=self.environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def run(self, *command: str) -> tuple[int, str]:
        process = self.start(*command)
        output, _ = process.communicate(timeout=300)
        return process.returncode, output

    def holds(self) -> tuple[set[str], set[str], list[tuple]]:
        """Its tables, its materialized views and the migration it is marked with."""
        tables = {name for (name,) in self.sql("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")}
        views = {name for (name,) in self.sql("SELECT matviewname FROM pg_matviews WHERE schemaname = 'public'")}
        return tables, views, self.sql("SELECT version_num FROM alembic_version") if "alembic_version" in tables else []


@pytest.fixture
def database(server, request):
    name = re.sub(r"\W", "_", request.node.name)[:60]
    Database(server, "postgres").sql(f'CREATE DATABASE "{name}"')
    return Database(server, name)


def tables_of_the_models() -> set[str]:
    """Of every file in models/, also of one that models/__init__.py forgot."""
    modules = [
        importlib.import_module(f"models.{found.name}") for found in pkgutil.iter_modules([BACKEND_DIR / "models"])
    ]
    classes = {value for module in modules for value in vars(module).values() if isinstance(value, type)}
    return {cls.__tablename__ for cls in classes if issubclass(cls, SQLModel) and hasattr(cls, "__table__")}


def newest_migrations() -> set[str]:
    """The revisions that no other one names as the one before it."""
    texts = [path.read_text(encoding="utf-8") for path in VERSIONS.glob("*.py")]
    revisions = {re.search(r"^revision\b[^=]*=\s*[\"']([^\"']+)", text, re.MULTILINE)[1] for text in texts}
    before = {
        name
        for text in texts
        for name in re.findall(r"[\"']([^\"']+)[\"']", re.search(r"^down_revision\b.*$", text, re.MULTILINE)[0])
    }
    return revisions - before


def test_an_empty_database_gets_all_that_the_app_uses(database):
    returned, output = database.run("init_db.py")

    assert returned == 0, output
    tables, views, marked = database.holds()
    assert tables == tables_of_the_models() | {"bandit_state", "audit_requests", "alembic_version"}
    assert views == VIEWS
    assert {name for (name,) in marked} == newest_migrations()
    unique = "SELECT tablename FROM pg_indexes WHERE indexdef LIKE 'CREATE UNIQUE INDEX%'"
    assert VIEWS | {"bandit_state"} <= {name for (name,) in database.sql(unique)}  # REFRESH ... CONCURRENTLY needs one
    assert "s3cret" not in output

    # The step that follows it in start.sh finds nothing to do
    returned, output = database.run("alembic", "upgrade", "head")

    assert returned == 0, output
    assert "Running upgrade" not in output
    assert database.holds() == (tables, views, marked)


def test_every_table_and_view_a_migration_makes_is_there(database):
    """One that a later migration makes and no model holds has to be named in init_db.py."""
    texts = "".join(path.read_text(encoding="utf-8").split("def downgrade", 1)[0] for path in VERSIONS.glob("*.py"))
    made = set(re.findall(r"create_table\(\s*[\"'](\w+)", texts))
    made |= set(re.findall(r"CREATE (?:TABLE|VIEW|MATERIALIZED VIEW)(?: IF NOT EXISTS)? (\w+)", texts))
    assert len(made) > 20  # the search finds them

    returned, output = database.run("init_db.py")

    assert returned == 0, output
    tables, views, _ = database.holds()
    assert made - GONE - tables - views == set()


def dropped_by(migration: Path) -> set[str]:
    """The tables that its upgrade() drops."""
    code = ast.parse(migration.read_text(encoding="utf-8")).body
    [upgrade] = [node for node in code if isinstance(node, ast.FunctionDef) and node.name == "upgrade"]
    nodes = list(ast.walk(upgrade))
    calls = [node for node in nodes if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "drop_table"]
    sql = [node.value for node in nodes if isinstance(node, ast.Constant) and isinstance(node.value, str)]
    names = re.findall(r"DROP TABLE (?:IF EXISTS )?(\w+)", " ".join(sql), re.IGNORECASE)
    return {call.args[0].value for call in calls} | set(names)


def test_no_migration_drops_a_table_in_use():
    """BUG-320: `alembic revision --autogenerate` drops every table that no model holds, and once that was applied."""
    in_use = tables_of_the_models() | {"bandit_state", "audit_requests"}
    found = {path.name.split("_")[0]: dropped_by(path) & in_use for path in VERSIONS.glob("*.py")}

    # restore_tables_001 makes these again
    known = {"eb1b1cb111ad": {"prospect_audit_events", "bandit_state", "audit_requests"}}
    assert {revision: names for revision, names in found.items() if names} == known


def test_a_second_run_changes_nothing(database):
    assert database.run("init_db.py")[0] == 0
    database.sql("INSERT INTO audit_requests (email, store_url) VALUES ('lead@example.com', 'https://shop.example')")
    before = database.holds()

    returned, output = database.run("init_db.py")

    assert returned == 0, output
    assert database.holds() == before
    assert database.sql("SELECT email FROM audit_requests") == [("lead@example.com",)]


def test_a_database_with_tables_but_no_mark_is_left_alone(database):
    """Whatever made them, only a person can say which migrations it has."""
    database.sql("CREATE TABLE products (id integer)")

    returned, output = database.run("init_db.py")

    assert returned == 0, output
    assert "products" in output
    assert database.holds() == ({"products"}, set(), [])


def test_the_sample_table_of_a_new_neon_database_is_not_in_the_way(database):
    database.sql("CREATE TABLE playing_with_neon (id integer)")

    returned, output = database.run("init_db.py")

    assert returned == 0, output
    assert {"products", "playing_with_neon"} <= database.holds()[0]


def test_a_failure_in_the_middle_leaves_nothing_behind(database):
    """The next start can try again from the beginning."""
    database.sql("CREATE TABLE mv_category_benchmarks (id integer)")  # where a view belongs

    returned, output = database.run("init_db.py")

    assert returned != 0
    assert "s3cret" not in output
    assert database.holds() == ({"mv_category_benchmarks"}, set(), [])


def test_two_containers_that_start_at_once_do_not_get_in_each_others_way(database):
    key = re.search(r"^LOCK = (\d+)", INIT_DB.read_text(encoding="utf-8"), re.MULTILINE)[1]
    holder = database.connect()
    holder.cursor().execute(f"SELECT pg_advisory_lock({key})")
    both = [database.start("init_db.py"), database.start("init_db.py")]
    try:
        waiting = "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted"
        until = time.monotonic() + 240
        while database.sql(waiting) != [(2,)] and time.monotonic() < until:
            time.sleep(0.2)
        assert database.sql(waiting) == [(2,)]
    finally:
        holder.close()
        outputs = [process.communicate(timeout=300)[0] for process in both]

    assert [process.returncode for process in both] == [0, 0], outputs
    assert len(database.holds()[0]) > 20


def test_a_database_that_does_not_answer_is_named_without_its_address(tmp_path):
    returned, output = Database(str(tmp_path), "nobody").run("init_db.py")

    assert returned == 1
    assert len(output.splitlines()) == 1, output  # the migrations say the rest
    assert "s3cret" not in output
    assert str(tmp_path) not in output
