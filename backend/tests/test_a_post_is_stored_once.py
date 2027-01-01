"""A post is stored once for a product (BUG-546): the migration, and two fetches at once, on a real PostgreSQL.

SQLite, on which the other tests of the ingestion run, has neither the partial index nor two writers that
wait for each other. The server is the one of tests/test_r3b_newdb_init_db.py: a PostgreSQL that only these
tests use, and without its programs (initdb, pg_ctl) they are skipped.
"""

# ruff: noqa: F811

import asyncio
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import psycopg2
import pytest
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel import Session

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.product import Product
from models.social_mention import SocialMention
from models.user import User
from tests.test_r2b_ingestion_fetch_mentions import (  # noqa: F401  fixtures
    credentials,
    reddit,
    reddit_service,
)
from tests.test_r3b_newdb_init_db import database, server  # noqa: F401  fixtures
from workers.tasks import ingestion_tasks

pytestmark = [pytest.mark.slow, pytest.mark.timeout(600)]

DAY = datetime(2026, 12, 1, tzinfo=UTC)
INDEX = "SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_social_mentions_product_source_post'"


def set_up(database, last: str = "mentions_once_001") -> None:
    """A new database that no migration after `last` has touched, as far as Alembic knows."""
    returned, output = database.run("init_db.py")
    assert returned == 0, output
    assert database.sql(INDEX), "the model has no unique index"
    database.sql(f"UPDATE alembic_version SET version_num = '{last}'")


def alembic(database, *command: str) -> None:
    returned, output = database.run("alembic", *command)
    assert returned == 0, output


def store(database, *rows) -> None:
    engine = create_engine(database.environment["DATABASE_URL"], poolclass=NullPool)
    with Session(engine, expire_on_commit=False) as session:
        for row in rows:  # each before the next, which may point at it
            session.add(row)
            session.flush()
        session.commit()


@pytest.fixture
def merchant() -> User:
    return User(email="merchant@example.com", hashed_password="not-a-hash")


@pytest.fixture
def product(merchant) -> Product:
    return Product(user_id=merchant.id, name="Blue Widget", keywords=["blue widget"])


def test_the_migration_keeps_one_copy_of_a_post(database, merchant, product):
    another = Product(user_id=merchant.id, name="Red Widget")

    def mention(content: str, source_id: str, hour: int = 0, of=product, source="reddit", processed=False):
        return SocialMention(
            user_id=merchant.id,
            product_id=of.id if of else None,
            source=source,
            source_id=source_id,
            content=content,
            author="someone",
            processed=processed,
            collected_at=DAY + timedelta(hours=hour),
        )

    set_up(database)
    of_the_model = database.sql(INDEX)
    alembic(database, "downgrade", "sentiment_analysis_001")
    assert database.sql(INDEX) == []
    store(
        database,
        merchant,
        product,
        another,
        mention("a: the first, not scored", "a", hour=0),
        mention("a: scored later", "a", hour=6, processed=True),
        mention("a: scored first", "a", hour=5, processed=True),
        mention("a: the other product's", "a", of=another),
        mention("a: on another platform", "a", source="twitter"),
        mention("b: the second", "b", hour=2),
        mention("b: the first", "b", hour=1),
        mention("c: a deleted product's", "c", of=None),
        mention("c: a deleted product's", "c", of=None),
        mention("made up", "mock_widget_0"),
        mention("made up", "mock_widget_0"),
    )

    alembic(database, "upgrade", "mentions_once_001")

    assert [content for (content,) in database.sql("SELECT content FROM social_mentions ORDER BY content")] == [
        "a: on another platform",
        "a: scored first",
        "a: the other product's",
        "b: the first",
        "c: a deleted product's",
        "c: a deleted product's",
        "made up",
        "made up",
    ]
    assert database.sql(INDEX) == of_the_model
    copy = """
        INSERT INTO social_mentions (id, user_id, product_id, source, source_id, content, author, engagement_count,
                                     processed, collected_at)
        SELECT gen_random_uuid(), user_id, product_id, source, source_id, content, author, 0, false, now()
        FROM social_mentions WHERE content = '{}'
    """
    with pytest.raises(psycopg2.errors.UniqueViolation):
        database.sql(copy.format("b: the first"))


def test_what_came_before_stays_when_the_index_cannot_be_made(database):
    """start.sh starts the new version after a failed migration too, and that reads the columns made before."""
    set_up(database)
    alembic(database, "downgrade", "sentiment_analysis_001-1")
    columns = """
        SELECT column_name FROM information_schema.columns
        WHERE table_name = 'sentiments' AND column_name IN ('sentiment_label', 'confidence', 'analyzer')
    """
    assert database.sql(columns) == []
    database.sql("CREATE TABLE uq_social_mentions_product_source_post (id integer)")  # its name is taken

    returned, output = database.run("alembic", "upgrade", "mentions_once_001")

    assert returned != 0
    assert "already exists" in output
    assert len(database.sql(columns)) == 3
    assert database.holds()[2] == [("sentiment_analysis_001",)]


def test_no_migration_waits_with_the_table_of_another_one_locked(database):
    """The running version uses the tables in an order of its own. In one transaction, the upgrade and the hourly
    pricing job waited for each other. PostgreSQL ended the upgrade, and the new version started without the
    column it reads at every sign-in."""
    # As the migrations come to them
    tables = ["users", "recommendation_outcomes", "sentiments", "social_mentions", "product_integration_links"]
    set_up(database, "links_once_001")
    alembic(database, "downgrade", "restore_tables_001")
    jobs = [database.connect() for _ in tables]  # each has written to one of the tables, and is not at its end
    for table, job in zip(tables, jobs, strict=True):
        job.autocommit = False
        job.cursor().execute(f"LOCK TABLE {table} IN ROW EXCLUSIVE MODE")

    migration = database.start("alembic", "upgrade", "links_once_001")
    for number, table in enumerate(tables):
        waits = f"SELECT 1 FROM pg_locks WHERE NOT granted AND relation = '{table}'::regclass"
        while migration.poll() is None and not database.sql(waits):
            time.sleep(0.1)
        for done in tables[:number]:
            jobs[number].cursor().execute(f"SET LOCAL lock_timeout = '20s'; SELECT 1 FROM {done}")
        jobs[number].close()
    output, _ = migration.communicate(timeout=300)

    assert migration.returncode == 0, output
    assert database.holds()[2] == [("links_once_001",)]


@pytest.mark.parametrize("ends", ["at its own time limit", "from outside"])
def test_a_busy_table_does_not_stop_later_migrations(database, ends):
    """The application works without the index. A step that failed at every deploy would end the chain here."""
    set_up(database)
    alembic(database, "downgrade", "sentiment_analysis_001")
    writer = database.connect()
    writer.autocommit = False
    writer.cursor().execute("LOCK TABLE social_mentions IN ROW EXCLUSIVE MODE")  # as one who stores a post

    migration = database.start("alembic", "upgrade", "mentions_once_001")
    cancel = "SELECT pg_cancel_backend(pid) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
    while ends == "from outside" and migration.poll() is None and not database.sql(cancel):
        time.sleep(0.5)  # the answer to that is the one of statement_timeout, which takes 40 seconds
    output, _ = migration.communicate(timeout=300)
    writer.close()

    assert migration.returncode == 0, output
    assert "ERROR [alembic.mentions_once_001] social_mentions has no unique index" in output
    assert database.sql(INDEX) == []
    assert database.holds()[2] == [("mentions_once_001",)]
    alembic(database, "downgrade", "sentiment_analysis_001")


async def test_two_fetches_at_once_store_each_post_once(database, merchant, product, reddit, credentials, monkeypatch):
    """Each finds the same two posts, in another order, and one of its own."""

    def post(source_id: str):
        return SimpleNamespace(
            source=SimpleNamespace(value="reddit"),
            source_id=source_id,
            content=f"About {source_id}",
            author="someone",
            author_followers=None,
            engagement_count=3,
            url=None,
            published_at=DAY,
            language="en",
            raw_data={"subreddit": "widgets"},
        )

    returned, output = database.run("init_db.py")
    assert returned == 0, output
    store(database, merchant, product)
    # Slow rows: each fetch has stored its first post before the other comes to that one.
    database.sql("""
        CREATE FUNCTION wait() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN PERFORM pg_sleep(0.5); RETURN NEW; END';
        CREATE TRIGGER wait BEFORE INSERT ON social_mentions FOR EACH ROW EXECUTE FUNCTION wait();
    """)
    found = [[post("x"), post("y"), post("first's own")], [post("y"), post("x"), post("second's own")]]
    monkeypatch.setattr(ingestion_tasks, "_search_reddit", AsyncMock(side_effect=found))
    told = AsyncMock()
    monkeypatch.setattr(ingestion_tasks, "_broadcast_new_mentions", told)
    both_have_looked, look = asyncio.Barrier(2), ingestion_tasks._new_mentions

    async def look_and_wait_for_the_other(*args):
        new = await look(*args)
        await both_have_looked.wait()
        return new

    monkeypatch.setattr(ingestion_tasks, "_new_mentions", look_and_wait_for_the_other)
    url = database.environment["DATABASE_URL"].replace("postgresql://", "postgresql+asyncpg://")
    engine = create_async_engine(url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(ingestion_tasks, "get_task_session_maker", lambda: sessions)

    results = await asyncio.gather(
        *(ingestion_tasks._fetch_for_product(MagicMock(), str(product.id)) for _ in range(2)), return_exceptions=True
    )

    every_post = ["first's own", "second's own", "x", "y"]
    stored = database.sql('SELECT source_id FROM social_mentions ORDER BY source_id COLLATE "C"')
    assert [source_id for (source_id,) in stored] == every_post, results
    assert sorted((result["mentions_saved"], result["mentions_skipped"]) for result in results) == [(1, 2), (3, 0)]
    assert sorted(mention.source_id for call in told.await_args_list for mention in call.args[1]) == every_post
