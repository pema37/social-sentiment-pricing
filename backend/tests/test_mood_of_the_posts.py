"""
The mood and the votes of a product's posts, as the pricing rules read them (services/pricing/signal_processor.py),
on a real database: SQLite in memory, and once a PostgreSQL that only these tests use.

A post can be months old when it is scored: a new product's first fetch takes the newest posts there are. They all
counted as today's mood (BUG-736), here and on the pages (BUG-739). The mood of a viral post was the score of
whichever post of the product was scored last, and a post kept the few votes it had when it was stored (BUG-735).
Also here: the migration that gives a score the time of its post.
"""

# ruff: noqa: F811

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import NullPool, StaticPool
from sqlmodel import SQLModel

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.product import Product
from models.sentiment import Sentiment
from models.social_mention import SocialMention
from models.user import User
from services.pricing.confidence_calculator import ConfidenceCalculator
from services.pricing.signal_processor import SignalProcessor
from tests.test_a_post_is_stored_once import alembic, store
from tests.test_r3b_newdb_init_db import database, server  # noqa: F401  fixtures
from workers.tasks import ingestion_tasks

PRODUCT, ANOTHER, MERCHANT = uuid4(), uuid4(), uuid4()
MIGRATION, THE_ONE_BEFORE = "sentiments_published_001", "competitor_checks_001"
COLUMN = """
    SELECT data_type, is_nullable FROM information_schema.columns
    WHERE table_name = 'sentiments' AND column_name = 'published_at'
"""


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    """Uuids in a text column (a column declared UUID has NUMERIC affinity in SQLite)."""
    return "CHAR(32)"


def ago(hours: float) -> datetime:
    return datetime.now(UTC) - timedelta(hours=hours)


def post(name: str, *, written: float, votes: int = 1, product: UUID = PRODUCT, user: UUID = MERCHANT) -> SocialMention:
    """A stored post, written that many hours ago."""
    return SocialMention(
        user_id=user,
        product_id=product,
        source="reddit",
        source_id=name,
        url=f"https://reddit.com/{name}",
        content=name,
        author="someone",
        engagement_count=votes,
        published_at=ago(written),
    )


def score(
    name: str | None, value: str, *, made: float = 0.1, written: float | None = None, product: UUID = PRODUCT
) -> Sentiment:
    """The score of the post of that name (None: of a text without one), made and written that many hours ago."""
    return Sentiment(
        product_id=product,
        source="reddit",
        raw_text="text",
        url=name and f"https://reddit.com/{name}",
        compound_score=Decimal(value),
        positive_score=0,
        negative_score=0,
        neutral_score=0,
        analyzed_at=ago(made),
        published_at=None if written is None else ago(written),
    )


def found(name: str, votes: int) -> SimpleNamespace:
    """What a search finds, as far as _update_engagement() reads it."""
    return SimpleNamespace(source=SimpleNamespace(value="reddit"), source_id=name, engagement_count=votes)


@pytest_asyncio.fixture
async def db():
    pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=[SocialMention.__table__, Sentiment.__table__])
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as session:
        yield session
    await engine.dispose()


async def mood(db) -> tuple:
    return await SignalProcessor(db)._get_sentiment_signals(PRODUCT)


async def viral(db) -> tuple:
    return await SignalProcessor(db)._get_viral_signals(PRODUCT)


class TestTheMoodOfADay:
    async def test_an_old_post_scored_today_is_not_todays_mood(self, db):
        db.add(score("old", "0.900", written=60 * 24))
        await db.commit()

        assert await mood(db) == (None, None)
        assert await SignalProcessor(db)._get_daily_sentiment(PRODUCT) == [None] * 7

    async def test_a_post_counts_for_the_day_it_was_written(self, db):
        """All four are scored in one go, as the first fetch of a new product is."""
        db.add_all([score("today", "-0.500", written=2), score("today too", "-0.800", written=5)])
        db.add_all([score("yesterday", "0.300", written=30), score("old", "0.900", written=60 * 24)])
        await db.commit()

        assert await mood(db) == (Decimal("-0.650"), Decimal("-0.950"))
        days = await SignalProcessor(db)._get_daily_sentiment(PRODUCT)
        assert days == [None, None, None, None, None, Decimal("0.300"), Decimal("-0.650")]

    async def test_a_post_scored_after_midnight_stays_with_its_day(self, db):
        """Written 26 hours ago, scored 20 hours ago."""
        db.add_all([score("late", "0.400", written=26, made=20), score("now", "0.600", written=1)])
        await db.commit()

        assert await mood(db) == (Decimal("0.600"), Decimal("0.200"))

    async def test_a_text_without_a_post_counts_from_the_time_it_was_scored(self, db):
        """One that the merchant had analysed (POST /api/v1/sentiment/analyze), and a score from before the column."""
        db.add_all([score(None, "0.200", made=3), score("before", "0.400", made=3), score(None, "0.100", made=40)])
        await db.commit()

        assert await mood(db) == (Decimal("0.300"), Decimal("0.200"))

    async def test_another_products_posts_and_scores_do_not_count(self, db):
        """Two products can have the same post, each with a copy and a score of its own."""
        db.add(score("same", "-0.900", written=3, product=ANOTHER))
        db.add_all([score("same", "0.500", written=3), score("own", "-0.100", written=3)])
        await db.commit()

        assert await mood(db) == (Decimal("0.200"), None)


class TestHowFarTheScoresAreApart:
    async def test_the_scores_of_old_posts_do_not_count(self, db):
        """Half the deviation of six scores of 1 and -1 is 0.5: a change would wait for the merchant's review."""
        for number in range(6):
            db.add(score(f"old {number}", "1" if number % 2 else "-1", written=60 * 24))
        await db.commit()
        assert await ConfidenceCalculator(db)._calculate_sentiment_volatility(PRODUCT) is None

        for number in range(6):
            db.add(score(f"new {number}", "0.5" if number % 2 else "0.3", written=48))
        await db.commit()
        assert await ConfidenceCalculator(db)._calculate_sentiment_volatility(PRODUCT) == Decimal("0.05")

    async def test_another_products_copy_of_a_post_does_not_count(self, db):
        db.add_all([score("same", "1", written=3, product=ANOTHER), score("same", "1", written=3)])
        for number in range(4):
            db.add(score(f"own {number}", "0", written=3))
        await db.commit()

        # Half the deviation of 1, 0, 0, 0, 0; with both copies of "same" it would be 0.24.
        assert await ConfidenceCalculator(db)._calculate_sentiment_volatility(PRODUCT) == Decimal("0.20")


class TestTheMoodOfViralPosts:
    async def test_is_theirs_and_not_that_of_the_post_scored_last(self, db):
        db.add_all([post("hot", written=3, votes=9000), post("warm", written=4, votes=1000)])
        db.add_all([score("hot", "-0.800", made=2), score("warm", "0.200", made=2)])
        db.add_all([post("old", written=48, votes=50000), score("old", "0.950", made=0.1)])
        await db.commit()

        # The more votes and comments, the more it counts: (-0.8 x 9000 + 0.2 x 1000) / 10000
        assert await viral(db) == (True, 0, 10000, Decimal("-0.700"))

    async def test_is_told_for_fewer_votes_too(self, db):
        """A rule can ask for less than the 1,000 that count as viral for every product."""
        db.add_all([post("small", written=3, votes=300), score("small", "0.600")])
        await db.commit()

        assert await viral(db) == (False, 0, 300, Decimal("0.600"))

    async def test_a_post_that_no_one_voted_on_counts_once(self, db):
        db.add_all([post("a", written=3, votes=0), score("a", "0.600"), post("b", written=3, votes=0)])
        db.add(score("b", "0.200"))
        await db.commit()

        assert await viral(db) == (False, 0, 0, Decimal("0.400"))

    async def test_is_unknown_until_one_is_scored(self, db):
        db.add_all([post("hot", written=3, votes=9000), score("another", "0.900")])
        await db.commit()

        assert await viral(db) == (True, 0, 9000, None)


@pytest.mark.slow
@pytest.mark.timeout(600)
async def test_on_the_database_of_the_deployed_app(database):
    """Two fetches at once note the votes of the same posts, each found in another order; then the rules read them."""
    returned, output = database.run("init_db.py")
    assert returned == 0, output
    # Slow rows: each fetch has changed one post before the other comes to its next.
    database.sql("""
        CREATE FUNCTION wait() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN PERFORM pg_sleep(0.5); RETURN NEW; END';
        CREATE TRIGGER wait BEFORE UPDATE ON social_mentions FOR EACH ROW EXECUTE FUNCTION wait();
    """)
    url = database.environment["DATABASE_URL"].replace("postgresql://", "postgresql+asyncpg://")
    engine = create_async_engine(url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with sessions() as db:
        merchant = User(email="merchant@example.com", hashed_password="not-a-hash")
        product = Product(user_id=merchant.id, name="Blue Widget")
        for row in (merchant, product):  # each before the next, which points at it
            db.add(row)
            await db.flush()
        own = {"product": product.id, "user": merchant.id}
        db.add_all([post("hot", written=3, votes=2, **own), post("warm", written=26, votes=2, **own)])
        db.add(score("hot", "-0.800", written=3, product=product.id))
        db.add(score("warm", "0.200", written=26, product=product.id))
        await db.commit()

    async def note(*items) -> bool:
        async with sessions() as db:
            changed = await ingestion_tasks._update_engagement(db, product.id, list(items))
            await db.commit()
            return changed

    both = [found("hot", 4000), found("warm", 50), found("not stored", 7)]
    assert await asyncio.gather(note(*both), note(*reversed(both))) == [True, True]
    assert await note(*both) is False  # as they are stored now

    posts = "SELECT source_id, engagement_count, content, author FROM social_mentions ORDER BY source_id"
    assert database.sql(posts) == [("hot", 4000, "hot", "someone"), ("warm", 50, "warm", "someone")]
    async with sessions() as db:
        signals = SignalProcessor(db)
        assert await signals._get_viral_signals(product.id) == (True, 0, 4000, Decimal("-0.800"))
        assert await signals._get_sentiment_signals(product.id) == (Decimal("-0.800"), Decimal("-1.000"))
        assert (await signals._get_daily_sentiment(product.id))[-2:] == [Decimal("0.200"), Decimal("-0.800")]
    await engine.dispose()


def before_the_migration(database, *rows) -> list[tuple]:
    """A new database with these rows as the version before had them; the column as the model makes it."""
    returned, output = database.run("init_db.py")
    assert returned == 0, output
    merchant = User(email="merchant@example.com", hashed_password="not-a-hash")
    products = [Product(id=key, user_id=merchant.id, name="Blue Widget") for key in (PRODUCT, ANOTHER)]
    for row in rows:
        if isinstance(row, SocialMention):
            row.user_id = merchant.id
    store(database, merchant, *products, *rows)
    of_the_model = database.sql(COLUMN)
    database.sql(f"UPDATE alembic_version SET version_num = '{MIGRATION}'")  # whatever came after it
    alembic(database, "downgrade", THE_ONE_BEFORE)
    assert database.sql(COLUMN) == []
    return of_the_model


@pytest.mark.slow
@pytest.mark.timeout(600)
def test_the_scores_there_are_get_the_time_of_their_post(database):
    made_up = "mock_blue widget_0"
    of_the_model = before_the_migration(
        database,
        *(post("old", written=60 * 24), score("old", "0.900")),
        *(post("another's", written=48, product=ANOTHER), score("another's", "0.800")),
        *(post(made_up, written=48), score(made_up, "0.700")),
        *(score("not stored", "0.600"), score(None, "0.500")),
    )

    alembic(database, "upgrade", MIGRATION)

    assert database.sql(COLUMN) == of_the_model == [("timestamp with time zone", "YES")]
    [(url, is_the_posts)] = database.sql("""
        SELECT url, published_at = (SELECT published_at FROM social_mentions AS post WHERE post.url = score.url)
        FROM sentiments AS score WHERE published_at IS NOT NULL
    """)
    assert (url, is_the_posts) == ("https://reddit.com/old", True)


@pytest.mark.slow
@pytest.mark.timeout(600)
def test_a_busy_table_of_posts_does_not_stop_later_migrations(database):
    """The application works without the time of an old score: it counts from the time it was made, as before."""
    before_the_migration(database, post("old", written=60 * 24), score("old", "0.900"))
    busy = database.connect()
    busy.autocommit = False
    busy.cursor().execute("LOCK TABLE social_mentions IN ACCESS EXCLUSIVE MODE")

    returned, output = database.run("alembic", "upgrade", MIGRATION)
    busy.close()

    assert returned == 0, output
    assert "ERROR [alembic.sentiments_published_001] The stored scores have no published_at" in output
    assert database.sql("SELECT published_at FROM sentiments") == [(None,)]
    assert database.holds()[2] == [(MIGRATION,)]
