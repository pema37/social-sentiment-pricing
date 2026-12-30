"""
FILE: backend/workers/task_database.py

The database sessions of the Celery tasks.

Each run of a task makes an engine of its own, with NullPool: a connection is opened for each
checkout and closed at checkin, so none is shared between the worker's processes ("Future
attached to a different loop") or outlives the task's coroutine (workers/event_loop.py).
The API has a pool of its own (db/session.py).

Why one function (fixed 2026-12-24): seven task modules had a copy each, which took `sslmode` out
of DATABASE_URL but not `channel_binding`, as db/session.py does. SQLAlchemy hands every
parameter of the address to asyncpg's connect(), which knows neither. With the address that
Neon gives (...?sslmode=require&channel_binding=require) the API worked and every task failed
at its first query.
"""

from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from core.config import settings

# Parameters of a PostgreSQL address that only libpq (psql, psycopg2) understands
LIBPQ_ONLY = ("sslmode", "channel_binding")
# Hosts that are reached over TLS, with the server's certificate checked
_TLS_HOSTS = ("neon.tech", "railway")


def task_database_url(address: str) -> URL:
    """The address of the database as asyncpg takes it."""
    url = make_url(address)
    if url.drivername in ("postgresql", "postgres"):
        url = url.set(drivername="postgresql+asyncpg")
    return url.difference_update_query(LIBPQ_ONLY)


def get_task_session_maker():
    """A new async session maker for one run of a Celery task."""
    url = task_database_url(settings.DATABASE_URL)
    use_ssl = any(name in f"{url.host}/{url.database}" for name in _TLS_HOSTS)
    engine = create_async_engine(
        url,
        echo=False,
        poolclass=NullPool,
        # The error of a failed statement does not repeat the statement's values: Celery keeps the
        # traceback of a failed task in Redis for a day
        hide_parameters=True,
        connect_args={"ssl": True} if use_ssl else {},
    )
    return sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
