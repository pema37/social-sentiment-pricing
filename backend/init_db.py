"""Set up an empty database: the tables, the views, and the mark of the newest migration.

    python init_db.py        (from backend/, for the database DATABASE_URL names)

start.sh and docker-compose.yml run this before `alembic upgrade head`. The migrations cannot build
a database from nothing: the first tables were made by hand, and a69d3882761a already changes
tables that no migration creates (BUG-995). From the mark on, Alembic goes on as everywhere else.

A database that has a migration mark, or one of the app's tables, is left as it is.

What a migration makes and no model holds is missing here until ONLY_IN_MIGRATIONS names it.
"""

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


def set_up(engine: Engine) -> str:
    """Make all of it in one transaction, if there is nothing yet, and say what was done."""
    with engine.begin() as connection:
        connection.execute(text("SET LOCAL lock_timeout = '60s'"))
        connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LOCK})
        migrations = MigrationContext.configure(connection)
        if migrations.get_current_heads():
            return "The database is set up already."
        found = set(inspect(connection).get_table_names()) & {
            "bandit_state",
            "audit_requests",
            *SQLModel.metadata.tables,
        }
        if found:
            return f"The database has tables but no migration mark, and is left as it is: {', '.join(sorted(found))}."

        SQLModel.metadata.create_all(connection)
        scripts = ScriptDirectory(str(Path(__file__).resolve().with_name("alembic")))
        with Operations.context(migrations):
            for revision in ONLY_IN_MIGRATIONS:
                scripts.get_revision(revision).module.upgrade()
        migrations.stamp(scripts, "heads")
        return f"Set up an empty database, at migration {', '.join(scripts.get_heads())}."


if __name__ == "__main__":
    engine = create_engine(SYNC_DATABASE_URL, poolclass=NullPool, connect_args={"connect_timeout": 10})
    try:
        print(set_up(engine))
    except OperationalError:
        # Its text names the server and the user; the migrations, which come next, say why.
        sys.exit("The database did not answer, so it was not checked whether it is empty.")
