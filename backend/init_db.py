"""Set up an empty database: the tables, the views, and the mark of the newest migration.

    python init_db.py        (from backend/, for the database DATABASE_URL names)

start.sh and docker-compose.yml run this before `alembic upgrade head`. The migrations cannot build
a database from nothing: the first tables were made by hand, and a69d3882761a already changes
tables that no migration creates (BUG-995). From the mark on, Alembic goes on as everywhere else.

A database that has a migration mark, or one of the app's tables, is left as it is.

What a migration makes and no model holds is missing here until ONLY_IN_MIGRATIONS names it. And a
constraint that a migration names has the same name in its model: a later migration has to find it.
"""

import re
import sys
from pathlib import Path

from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, NullPool, create_engine, inspect, text
from sqlalchemy.exc import OperationalError
from sqlmodel import SQLModel

import models  # noqa: F401  (every table of the app)
from db.session import SYNC_DATABASE_URL

# The tables that only raw SQL uses, and the views of the category benchmarks
ONLY_IN_MIGRATIONS = ("restore_tables_001", "ie002_materialized_benchmark_views")
LOCK = 995  # of this script: two containers may start at once
LOCK_WAIT = "60s"
CONNECT_SECONDS = 10


def set_up(engine: Engine) -> str:
    """Make all of it in one transaction, if there is nothing yet, and say what was done."""
    with engine.begin() as connection:
        connection.execute(text(f"SET LOCAL lock_timeout = '{LOCK_WAIT}'"))
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK})
        migrations = MigrationContext.configure(connection)
        marked = migrations.get_current_heads()
        found = set(inspect(connection).get_table_names()) & {
            "bandit_state",
            "audit_requests",
            *SQLModel.metadata.tables,
        }
        if marked and found:
            return "The database is set up already."
        if marked:
            sys.exit(
                "The database has a migration mark but none of the app's tables, and is left as it is. "
                "Drop its table alembic_version and start again."
            )
        if found:
            return (
                f"The database has tables but no migration mark, and is left as it is: {', '.join(sorted(found))}. "
                "Drop a local one and make it again; for any other, `alembic stamp` marks the migration it has."
            )

        SQLModel.metadata.create_all(connection)
        # Alembic's own table, but wider than its 32 characters: a revision may have more (ie002's has 34)
        connection.execute(
            text(
                "CREATE TABLE IF NOT EXISTS alembic_version "
                "(version_num varchar(255) CONSTRAINT alembic_version_pkc PRIMARY KEY)"
            )
        )
        connection.execute(text("ALTER TABLE alembic_version ALTER COLUMN version_num TYPE varchar(255)"))
        scripts = ScriptDirectory(str(Path(__file__).resolve().with_name("alembic")))
        with Operations.context(migrations):
            for revision in ONLY_IN_MIGRATIONS:
                scripts.get_revision(revision).module.upgrade()
        migrations.stamp(scripts, "heads")
        return f"Set up an empty database, at migration {', '.join(scripts.get_heads())}."


def what_failed(error: OperationalError) -> str:
    """In our words: the error's own text names the server and the user."""
    said = str(error.orig)
    if getattr(error.orig, "pgcode", None) == "55P03":  # lock_timeout
        return f"something else has been setting it up, or has held a lock in it, for {LOCK_WAIT}"
    if "password" in said or re.search(r'role ".*" does not exist', said):
        return "it refused the user or the password of DATABASE_URL"
    if re.search(r'database ".*" does not exist', said):
        return "the server has no database of the name in DATABASE_URL"
    return "it refused the connection" if "FATAL" in said else "it did not answer"


def main() -> None:
    engine = create_engine(SYNC_DATABASE_URL, poolclass=NullPool, connect_args={"connect_timeout": CONNECT_SECONDS})
    try:
        print(set_up(engine))
    except OperationalError as error:
        sys.exit(f"The database was not checked or set up: {what_failed(error)}.")


if __name__ == "__main__":
    main()
