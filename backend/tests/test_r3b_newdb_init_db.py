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
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psycopg2
import pytest
from alembic.script import ScriptDirectory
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


def upgrade_of(migration: Path) -> list[ast.AST]:
    """All that its upgrade() is made of."""
    code = ast.parse(migration.read_text(encoding="utf-8")).body
    [upgrade] = [node for node in code if isinstance(node, ast.FunctionDef) and node.name == "upgrade"]
    return list(ast.walk(upgrade))


def names_given() -> dict[str, bool]:
    """The constraints and indexes the migrations name and leave behind, and which of them are unique indexes."""
    names = {}
    for script in reversed(list(ScriptDirectory(str(BACKEND_DIR / "alembic")).walk_revisions())):
        calls = [node for node in upgrade_of(Path(script.path)) if isinstance(node, ast.Call) and node.args]
        for call in sorted(calls, key=lambda call: (call.lineno, call.col_offset)):
            does, name = getattr(call.func, "attr", ""), call.args[0]
            if isinstance(name, ast.Call) and name.args:  # op.f("...")
                name = name.args[0]
            if not (isinstance(name, ast.Constant) and isinstance(name.value, str)):
                continue  # none given, so PostgreSQL names it, or one that is put together
            if does in ("drop_constraint", "drop_index"):
                names.pop(name.value, None)
            elif does in ("create_unique_constraint", "create_foreign_key", "create_check_constraint", "create_index"):
                names[name.value] = any(option.arg == "unique" and option.value.value for option in call.keywords)
    return names


def test_a_constraint_has_the_name_its_migration_gave_it(database):
    """A later migration that changes it by name has to find it in this database as well."""
    given = names_given()
    assert {"uq_payments_txid", "fk_price_history_user_id", "uq_products_user_id_sku"} <= set(given)  # it finds them

    returned, output = database.run("init_db.py")

    assert returned == 0, output
    constraints = {name for (name,) in database.sql("SELECT conname FROM pg_constraint")}
    indexes = dict(database.sql("SELECT indexname, indexdef LIKE 'CREATE UNIQUE INDEX%' FROM pg_indexes"))
    assert set(given) - constraints - set(indexes) == set()
    others = {name: unique for name, unique in given.items() if name not in constraints}
    assert {name: indexes[name] for name in others} == others


@pytest.mark.parametrize("made_before", [False, True])
def test_the_mark_has_room_for_the_name_of_every_migration(database, made_before):
    """Alembic makes room for 32 characters, and one has 34 already: a longer one would be refused here only."""
    longest = max(len(script.revision) for script in ScriptDirectory(str(BACKEND_DIR / "alembic")).walk_revisions())
    assert longest > 32
    if made_before:  # by Alembic, without a mark in it
        database.sql("CREATE TABLE alembic_version (version_num varchar(32) PRIMARY KEY)")

    returned, output = database.run("init_db.py")

    assert returned == 0, output
    assert {name for (name,) in database.holds()[2]} == newest_migrations()
    [(room,)] = database.sql(
        "SELECT character_maximum_length FROM information_schema.columns WHERE table_name = 'alembic_version'"
    )
    assert room >= longest


def dropped_by(migration: Path) -> set[str]:
    """The tables that its upgrade() drops."""
    nodes = upgrade_of(migration)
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
    assert "alembic stamp" in output  # what to do now
    assert database.holds() == ({"products"}, set(), [])


def test_a_mark_without_any_table_is_not_taken_for_a_database(database):
    """The migrations find nothing to do then either, and the app would start without its tables."""
    database.sql("CREATE TABLE alembic_version (version_num varchar(32) PRIMARY KEY)")
    database.sql("INSERT INTO alembic_version VALUES ('batch24_001')")

    returned, output = database.run("init_db.py")

    assert returned == 1, output
    assert "none of the app's tables" in output
    assert database.holds() == ({"alembic_version"}, set(), [("batch24_001",)])

    # What it says to do
    database.sql("DROP TABLE alembic_version")
    returned, output = database.run("init_db.py")

    assert returned == 0, output
    assert "products" in database.holds()[0]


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


# Runs init_db.py with shorter limits, as the arguments say
SHORTER = """
import sys

import init_db

init_db.LOCK_WAIT, init_db.CONNECT_SECONDS = sys.argv[1], int(sys.argv[2])
init_db.main()
"""


@pytest.fixture
def shorter(tmp_path):
    script = tmp_path / "shorter.py"
    script.write_text(SHORTER, encoding="utf-8")
    return str(script)


def ends(process: subprocess.Popen) -> tuple[int, str]:
    """Within a minute, and not after the limits the script has of its own."""
    try:
        output, _ = process.communicate(timeout=60)
    finally:
        process.kill()
    return process.returncode, output


def test_another_container_that_never_ends_is_not_waited_for(database, shorter):
    key = re.search(r"^LOCK = (\d+)", INIT_DB.read_text(encoding="utf-8"), re.MULTILINE)[1]
    holder = database.connect()
    holder.cursor().execute(f"SELECT pg_advisory_lock({key})")
    try:
        returned, output = ends(database.start(shorter, "200ms", "10"))
    finally:
        holder.close()

    assert returned == 1, output
    assert "something else has been setting it up" in output
    assert database.holds() == (set(), set(), [])


def test_a_server_that_takes_the_connection_and_says_nothing_is_not_waited_for(shorter):
    with tempfile.TemporaryDirectory(prefix="pg") as folder, socket.socket(socket.AF_UNIX) as silent:
        silent.bind(f"{folder}/.s.PGSQL.5432")
        silent.listen()

        returned, output = ends(Database(folder, "nobody").start(shorter, "200ms", "2"))

    assert returned == 1, output
    assert "it did not answer" in output


def test_a_database_that_does_not_answer_is_named_without_its_address(tmp_path):
    returned, output = Database(str(tmp_path), "nobody").run("init_db.py")

    assert returned == 1
    assert len(output.splitlines()) == 1, output  # the migrations say the rest
    assert "it did not answer" in output
    assert "s3cret" not in output
    assert str(tmp_path) not in output


def test_a_refusal_says_what_was_wrong_and_no_name(server):
    missing = Database(server, "not_there")
    stranger = Database(server, "postgres")
    stranger.environment["DATABASE_URL"] = stranger.environment["DATABASE_URL"].replace("tester", "stranger")

    for database, said in ((missing, "has no database"), (stranger, "refused the user or the password")):
        returned, output = database.run("init_db.py")

        assert returned == 1
        assert said in output
        assert len(output.splitlines()) == 1, output
        assert not re.search("not_there|stranger|s3cret", output)


# As libpq says it. The server of these tests asks for no password.
REFUSED = 'connection to server at "db.example" (192.0.2.1), port 5432 failed: FATAL:  '


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (f'{REFUSED}password authentication failed for user "owner"', "refused the user or the password"),
        ('connection to server at "db.example" failed: fe_sendauth: no password supplied', "refused the user"),
        (f"{REFUSED}sorry, too many clients already", "it refused the connection"),
        ('could not translate host name "db.example" to address: nodename nor servname known', "did not answer"),
    ],
)
def test_the_kind_of_a_failure(error, said, tmp_path):
    script = tmp_path / "say.py"
    script.write_text(
        "import sys, init_db, sqlalchemy.exc as exc\n"
        "print(init_db.what_failed(exc.OperationalError('', {}, Exception(sys.argv[1]))))\n",
        encoding="utf-8",
    )

    returned, output = Database(str(tmp_path), "nobody").run(str(script), error)

    assert returned == 0, output
    assert said in output
    assert not re.search("example|owner|192", output)
