"""
A price the stores took is ActualPrice's price too (BUG-930, BUG-913, 2026-12-24).

push_price() wrote each link's push data (last_price_push_at, external_price) after the stores had
taken the price, in the transaction that holds the price. When that one write failed, the apply put
the old price back, and the merchant read a generic error. Now it has a savepoint of its own:

  * only the push data fails: the apply stands, and the push data is written after its commit,
    since an outcome is measured in the stores whose links have it (_linked_stores);
  * the transaction itself is lost: nothing can be recorded. The merchant is told that the store
    has the price, and the recommendation is as it was, so that trying again works;
  * a push that only some of the stores took still changes nothing in ActualPrice (AP-003), and the
    error names those stores.

And an apply that claims a recommendation while expire_old_recommendations() runs keeps it.

On a real AsyncSession: SQLite, and the PostgreSQL of DATABASE_URL when that is a local one (CI's),
in a schema of its own. A failed statement ends a transaction on PostgreSQL only, and only it has
row locks. The services and the shop are those of tests/test_r3b_guards_cooldown.py.
"""

# ruff: noqa: F811

import asyncio
import importlib
import logging
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import DateTime, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select

import models  # noqa: F401  every table: PostgreSQL checks what a foreign key refers to
from models.integration import IntegrationStatus, ProductIntegrationLink
from models.price_history import PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from tests.test_r3b_cross_automatic_applies import APPLY, APPROVE, EVERY_PATH, apply_through
from tests.test_r3b_cross_outcome_stores import FIRST, SECOND, link_another_store
from tests.test_r3b_guards_cooldown import (  # noqa: F401  fixtures and helpers
    TABLES,
    Shop,
    _mock_core_config,
    _mock_core_logging,
    _TimestampTZ,
    a_shop,
    app,
    no_store_reads,
    price_events,
    pricing_tasks,
)
from workers.tasks import outcome_measurement_tasks

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(180)]

OLD, NEW = Decimal("40.00"), Decimal("39.20")
PENDING, APPROVED = RecommendationStatus.PENDING, RecommendationStatus.APPROVED
AUTO_APPROVED, APPLIED = RecommendationStatus.AUTO_APPROVED, RecommendationStatus.APPLIED
EXPIRED = RecommendationStatus.EXPIRED

NOT_RECORDED = "The store took the new price, but ActualPrice could not record the push. Try again."
PUSH_FAILED = "Failed to update price in your store. Please try again."
RECONNECT = "Your store refused ActualPrice's credentials. Reconnect your store in Settings → Integrations."

DATABASE_URL = os.environ.get("DATABASE_URL", "")


def local_postgres():
    """DATABASE_URL for asyncpg, when it is a PostgreSQL on this machine; else None."""
    if not DATABASE_URL.startswith("postgresql"):
        return None
    url = make_url(DATABASE_URL)
    return url.set(drivername="postgresql+asyncpg") if url.host in ("localhost", "127.0.0.1") else None


@pytest_asyncio.fixture
async def sqlite():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def postgres():
    url = local_postgres()
    if url is None:
        pytest.skip("needs a local PostgreSQL in DATABASE_URL")
    schema = f"kept_{uuid4().hex[:12]}"
    engine = create_async_engine(
        url, connect_args={"server_settings": {"search_path": schema, "application_name": schema}}
    )
    async with engine.begin() as connection:
        await connection.execute(text(f"CREATE SCHEMA {schema}"))
        await connection.run_sync(SQLModel.metadata.create_all)
    yield engine
    async with engine.begin() as connection:
        await connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    await engine.dispose()


@pytest.fixture(params=["sqlite", "postgres"])
def database(request):
    return request.param


@pytest.fixture
def sessions(request, database):
    """Sessions configured like the app's, on each database."""
    return async_sessionmaker(request.getfixturevalue(database), class_=AsyncSession, expire_on_commit=False)


@pytest.fixture
def stores(app):
    """The stores' API clients: .took lists the products whose store took the price; .refuses
    (product id -> result) those whose store does not; .then runs once a store answered."""
    record = SimpleNamespace(took=[], refuses={}, then=None)
    results = app.ecommerce_push.PriceUpdateResult

    async def update_price(*, store_url, access_token, request):
        refusal = record.refuses.get(request.external_product_id)
        if not refusal:
            record.took.append(request.external_product_id)
        if record.then:
            await record.then()
        if refusal:
            return SimpleNamespace(result=results[refusal], old_price=None, error="REMOTE TEXT")
        return SimpleNamespace(result=results.SUCCESS, old_price=40.0, error=None)

    with (
        patch.object(
            app.ecommerce_push.EcommercePushService,
            "_get_service",
            return_value=SimpleNamespace(update_price=update_price),
        ),
        patch.object(app.ecommerce_push, "get_access_token", AsyncMock(return_value="shpua_fake_token")),
    ):
        yield record


async def a_shop_with_two_stores(sessions) -> Shop:
    shop = await a_shop(sessions)
    async with sessions() as db:
        (await db.execute(select(ProductIntegrationLink))).scalars().one().external_price = 40.00
        await db.commit()
    await link_another_store(shop, SECOND, IntegrationStatus.ACTIVE)
    return shop


@pytest.fixture
def push_data_fails(sessions):
    """push_data_fails(times): the database refuses that many writes of the links' push data."""
    engine, left = sessions.kw["bind"].sync_engine, [0]

    def refuse(_connection, _cursor, statement, parameters, _context, _executemany):
        if left[0] and statement.startswith("UPDATE product_integration_links"):
            left[0] -= 1
            return "UPDATE no_such_table SET id = 1", ()
        return statement, parameters

    event.listen(engine, "before_cursor_execute", refuse, retval=True)
    yield lambda times: left.__setitem__(0, times)
    event.remove(engine, "before_cursor_execute", refuse)


@pytest_asyncio.fixture
async def connection_lost(sessions, database):
    """The apply's connection is lost: a function to call once a store has the price."""
    engine = sessions.kw["bind"]
    if database == "postgres":

        async def lose():
            async with engine.connect() as other:
                ended = await other.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid <> pg_backend_pid() "
                        "AND application_name = current_schema() AND state = 'idle in transaction'"
                    )
                )
                assert ended.scalars().all() == [True]

        yield lose
        return

    lost = []

    def refuse(*_):
        if lost:
            raise ConnectionError("connection lost")

    def rolled_back(_connection):
        lost.clear()

    async def lose():
        lost.append(True)

    event.listen(engine.sync_engine, "before_cursor_execute", refuse)
    event.listen(engine.sync_engine, "rollback", rolled_back)
    yield lose
    event.remove(engine.sync_engine, "before_cursor_execute", refuse)
    event.remove(engine.sync_engine, "rollback", rolled_back)


async def links_of(sessions) -> dict:
    async with sessions() as db:
        links = (await db.execute(select(ProductIntegrationLink))).scalars().all()
    return {link.external_product_id: (link.external_price, link.last_price_push_at is not None) for link in links}


async def state(shop: Shop, recommendation_id):
    """(status, claimed or applied, note, the product's price, the number of its price changes)."""
    status, note, price, changes = await shop.stored(recommendation_id)
    async with shop.sessions() as db:
        recommendation = await db.get(PriceRecommendation, recommendation_id)
    return status, recommendation.applied_at is not None, note, price, changes


def problems(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and "services" in r.name]


# ---------------------------------------------------------------------------
# Only the links' push data cannot be written
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", EVERY_PATH)
async def test_the_apply_stands_and_is_measured_in_every_store(
    app, sessions, stores, pricing_tasks, push_data_fails, caplog, path
):
    shop = await a_shop_with_two_stores(sessions)
    push_data_fails(1)

    with caplog.at_level(logging.INFO):
        applied = await apply_through(path, app, pricing_tasks, shop)

    assert stores.took == [FIRST, SECOND]
    assert await state(shop, applied) == (APPLIED, True, None, NEW, 1)
    assert await links_of(sessions) == {FIRST: (39.2, True), SECOND: (39.2, True)}
    async with sessions() as db:
        outcome = (await db.execute(select(RecommendationOutcome))).scalars().one()
        measured_in = await outcome_measurement_tasks._linked_stores(db, outcome)
    assert sorted(store.external_product_id for store in measured_in) == [FIRST, SECOND]
    [warning] = problems(caplog)
    assert str(shop.product_id) in warning and warning.endswith(("OperationalError", "ProgrammingError"))


@pytest.mark.parametrize("path", [APPROVE, APPLY, "process_auto_approvals"])
async def test_the_apply_stands_when_the_push_data_cannot_be_written_later_either(
    app, sessions, stores, pricing_tasks, push_data_fails, path
):
    shop = await a_shop_with_two_stores(sessions)
    push_data_fails(99)

    applied = await apply_through(path, app, pricing_tasks, shop)

    assert await state(shop, applied) == (APPLIED, True, None, NEW, 1)
    assert await links_of(sessions) == {FIRST: (40.0, False), SECOND: (40.0, False)}


async def test_the_merchant_gets_the_applied_recommendation_back(app, sessions, stores, push_data_fails):
    """The route reads it after the late write failed and the session was rolled back."""
    shop = await a_shop_with_two_stores(sessions)
    recommendation_id = await shop.recommendation(PENDING)
    push_data_fails(99)

    async with sessions() as db:
        service = app.approval.ApprovalService(db)
        applied = await service.auto_approve_and_apply(recommendation_id, shop.user_id, automatic=False)
        assert (applied.status, applied.recommended_price, applied.reviewed_by) == (APPLIED, NEW, shop.user_id)


@pytest.mark.parametrize("database", ["postgres"], indirect=True)
@pytest.mark.parametrize("body", ["RAISE EXCEPTION 'REMOTE TEXT'", "PERFORM pg_sleep(20)"], ids=["refused", "too slow"])
async def test_the_apply_stands_when_postgres_itself_ends_the_write(app, sessions, stores, caplog, body):
    """By a trigger that raises, and by the statement timeout."""
    shop = await a_shop_with_two_stores(sessions)
    recommendation_id = await shop.recommendation(PENDING)
    async with sessions() as db:
        schema = (await db.execute(text("SELECT current_schema()"))).scalar_one()
        await db.execute(
            text(
                f"CREATE FUNCTION no_push_data() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {body}; RETURN NEW; END $$"
            )
        )
        await db.execute(
            text(
                "CREATE TRIGGER no_push_data BEFORE UPDATE ON product_integration_links "
                "FOR EACH ROW EXECUTE FUNCTION no_push_data()"
            )
        )
        await db.commit()

    engine = create_async_engine(
        local_postgres(), connect_args={"server_settings": {"search_path": schema, "statement_timeout": "2000"}}
    )
    impatient = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        with caplog.at_level(logging.INFO):
            assert await press(app, impatient, shop, APPROVE, recommendation_id) is None
    finally:
        await engine.dispose()

    assert stores.took == [FIRST, SECOND]
    assert await state(shop, recommendation_id) == (APPLIED, True, None, NEW, 1)
    assert await links_of(sessions) == {FIRST: (40.0, False), SECOND: (40.0, False)}
    assert len(problems(caplog)) == 2  # the write, and the one after the commit
    assert "REMOTE TEXT" not in caplog.text


async def test_the_late_write_keeps_the_data_of_a_newer_push(app, sessions):
    shop = await a_shop_with_two_stores(sessions)
    now = datetime.now(UTC)
    async with sessions() as db:
        links = (await db.execute(select(ProductIntegrationLink))).scalars().all()
        newer = next(link for link in links if link.external_product_id == FIRST)
        newer.external_price, newer.last_price_push_at = 45.0, now
        await db.commit()
        link_ids = [link.id for link in links]
    values = {"last_price_push_at": now - timedelta(seconds=5), "external_price": 39.2}
    push = {"unrecorded_links": {"product_id": shop.product_id, "link_ids": link_ids, "values": values}}

    async with sessions() as db:
        assert await app.ecommerce_push.record_links_after_commit(db, push) is True

    assert await links_of(sessions) == {FIRST: (45.0, True), SECOND: (39.2, True)}


# ---------------------------------------------------------------------------
# The transaction itself is lost
# ---------------------------------------------------------------------------


async def press(app, sessions, shop: Shop, path: str, recommendation_id):
    """The merchant's Approve or Apply: the error it raised, if any."""
    async with sessions() as db:
        service = app.approval.ApprovalService(db)
        try:
            if path == APPROVE:
                await service.auto_approve_and_apply(recommendation_id, shop.user_id, automatic=False)
            else:
                await service.apply_price(recommendation_id, shop.user_id)
        except app.approval.ApprovalError as error:
            return error
    return None


def told(error) -> str:
    """What the pricing routes answer for the error."""
    messages = importlib.import_module("services.pricing.approval_messages")
    return messages.approval_error_message(error.error_code, error.message)


@pytest.mark.parametrize(("path", "before"), [(APPROVE, PENDING), (APPLY, APPROVED)])
async def test_a_lost_connection_leaves_the_recommendation_as_it_was(
    app, sessions, stores, connection_lost, path, before
):
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation(before)
    stores.then = connection_lost

    error = await press(app, sessions, shop, path, recommendation_id)

    assert (error.error_code, told(error)) == ("METADATA_FLUSH_FAILED", NOT_RECORDED)
    assert stores.took == [FIRST]
    assert await state(shop, recommendation_id) == (before, False, None, OLD, 0)

    stores.then = None
    assert await press(app, sessions, shop, path, recommendation_id) is None
    assert stores.took == [FIRST, FIRST]
    assert await state(shop, recommendation_id) == (APPLIED, True, None, NEW, 1)


@pytest.mark.parametrize("database", ["postgres"], indirect=True)
@pytest.mark.parametrize(("path", "before"), [(APPROVE, PENDING), (APPLY, APPROVED)])
async def test_a_connection_lost_right_before_the_commit_does_so_too(
    app, sessions, stores, connection_lost, path, before
):
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation(before)
    service = app.approval.ApprovalService
    mark_applied = service._mark_applied

    async def marked_and_lost(self, *args, **kwargs):
        marked = await mark_applied(self, *args, **kwargs)
        await connection_lost()
        await asyncio.sleep(0.3)
        return marked

    with patch.object(service, "_mark_applied", marked_and_lost):
        error = await press(app, sessions, shop, path, recommendation_id)

    assert (error.error_code, told(error)) == ("METADATA_FLUSH_FAILED", NOT_RECORDED)
    assert await state(shop, recommendation_id) == (before, False, None, OLD, 0)
    assert await press(app, sessions, shop, path, recommendation_id) is None
    assert await state(shop, recommendation_id) == (APPLIED, True, None, NEW, 1)


@pytest.mark.parametrize(("path", "before"), [(APPROVE, PENDING), (APPLY, APPROVED)])
async def test_a_push_that_failed_gives_the_claim_back_on_a_lost_connection_too(
    app, sessions, stores, connection_lost, path, before
):
    """The rollback is the first to meet the lost connection. It raised, and the claim stood for 30 minutes."""
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation(before)
    stores.refuses[FIRST], stores.then = "FAILED", connection_lost

    error = await press(app, sessions, shop, path, recommendation_id)

    assert told(error) == PUSH_FAILED
    assert await state(shop, recommendation_id) == (before, False, None, OLD, 0)
    stores.refuses.clear()
    stores.then = None
    assert await press(app, sessions, shop, path, recommendation_id) is None
    assert await state(shop, recommendation_id) == (APPLIED, True, None, NEW, 1)


async def test_an_automatic_apply_leaves_the_same_text_as_its_note(app, sessions, stores, connection_lost):
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation(PENDING)
    stores.then = connection_lost

    async with sessions() as db:
        service = app.approval.ApprovalService(db)
        assert await service.process_auto_approvals(shop.user_id) == []
        [failure] = service.last_auto_approval_failures

    assert (failure["error_code"], failure["error"]) == ("METADATA_FLUSH_FAILED", NOT_RECORDED)
    note = f"Auto-approval failed: {NOT_RECORDED}"
    assert await state(shop, recommendation_id) == (PENDING, False, note, OLD, 0)


# ---------------------------------------------------------------------------
# Only some of the stores took the price
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("refusal", "code", "message"),
    [
        ("FAILED", "ALL_PLATFORMS_FAILED", PUSH_FAILED),
        ("RATE_LIMITED", "ALL_PLATFORMS_FAILED", PUSH_FAILED),
        ("UNAUTHORIZED", "CREDENTIALS_INVALID_RECONNECT_REQUIRED", RECONNECT),
    ],
)
@pytest.mark.parametrize(("path", "before"), [(APPROVE, PENDING), (APPLY, APPROVED)])
async def test_a_price_some_stores_took_changes_nothing_here_and_the_error_names_them(
    app, sessions, stores, path, before, refusal, code, message
):
    shop = await a_shop_with_two_stores(sessions)
    recommendation_id = await shop.recommendation(before)
    stores.refuses[SECOND] = refusal

    error = await press(app, sessions, shop, path, recommendation_id)

    text = (
        f"{message} Stores that already have the new price: test-store.myshopify.com. ActualPrice kept the old price."
    )
    assert (error.error_code, told(error)) == (code, text)
    assert stores.took == [FIRST]
    assert await state(shop, recommendation_id) == (before, False, None, OLD, 0)
    assert await links_of(sessions) == {FIRST: (40.0, False), SECOND: (40.0, False)}


async def test_the_note_of_an_automatic_apply_names_them_too(app, sessions, stores):
    shop = await a_shop_with_two_stores(sessions)
    recommendation_id = await shop.recommendation(PENDING)
    stores.refuses[SECOND] = "FAILED"

    async with sessions() as db:
        service = app.approval.ApprovalService(db)
        await service.process_auto_approvals(shop.user_id)
        [failure] = service.last_auto_approval_failures

    text = (
        f"{PUSH_FAILED} Stores that already have the new price: test-store.myshopify.com. "
        "ActualPrice kept the old price."
    )
    assert failure["error"] == text
    assert (await state(shop, recommendation_id))[2] == f"Auto-approval failed: {text}"


async def test_a_push_no_store_took_names_none(app, sessions, stores):
    shop = await a_shop_with_two_stores(sessions)
    recommendation_id = await shop.recommendation(PENDING)
    stores.refuses.update({FIRST: "FAILED", SECOND: "FAILED"})

    assert told(await press(app, sessions, shop, APPROVE, recommendation_id)) == PUSH_FAILED


# ---------------------------------------------------------------------------
# PricePushService (POST /integrations/{id}/push-prices)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("times", [1, 99])
async def test_a_pushed_price_is_kept_by_the_price_push_service_too(app, sessions, stores, push_data_fails, times):
    module = importlib.import_module("services.integration.price_push_service")
    shop = await a_shop(sessions)
    async with sessions() as db:
        link = (await db.execute(select(ProductIntegrationLink))).scalars().one()
    push_data_fails(times)

    client = app.ecommerce_push.EcommercePushService(None)._get_service(None)
    with (
        patch.object(module.SyncService, "get_service", return_value=client),
        patch.object(module, "get_access_token", AsyncMock(return_value="shpua_fake_token")),
    ):
        async with sessions() as db:
            pushed = await module.PricePushService(db).push_price_to_platform(
                link.integration_id, shop.product_id, 39.2, shop.user_id
            )

    assert pushed["success"] is True
    async with sessions() as db:
        assert (await db.get(Product, shop.product_id)).current_price == NEW
        assert len((await db.execute(select(PriceHistory))).scalars().all()) == 1
    assert await links_of(sessions) == {FIRST: (39.2, True) if times == 1 else (None, False)}


# ---------------------------------------------------------------------------
# expire_old_recommendations()
# ---------------------------------------------------------------------------


async def expire(app, sessions) -> int:
    async with sessions() as db:
        return await app.recommendations.RecommendationService(db).expire_old_recommendations()


async def test_only_pending_recommendations_past_their_date_expire(app, sessions):
    shop = await a_shop(sessions)
    past, now = {"valid_until": datetime.now(UTC) - timedelta(minutes=1)}, datetime.now(UTC)
    expected = {
        await shop.recommendation(PENDING, **past): EXPIRED,
        await shop.recommendation(PENDING, **past): EXPIRED,
        await shop.recommendation(PENDING): PENDING,
        await shop.recommendation(APPROVED, **past): APPROVED,
        await shop.recommendation(AUTO_APPROVED, applied_at=now, **past): AUTO_APPROVED,
        await shop.recommendation(APPLIED, applied_at=now, **past): APPLIED,
    }

    assert await expire(app, sessions) == 2
    assert {r.id: r.status for r in await shop.recommendations()} == expected
    assert await expire(app, sessions) == 0


@pytest.mark.parametrize("database", ["postgres"], indirect=True)
async def test_an_apply_that_claims_a_recommendation_meanwhile_keeps_it(app, sessions):
    """The claim is made, but not committed, when the recommendations are expired: the claim was
    overwritten, and the merchant was told of a conflict once the store had the price."""
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation(PENDING, valid_until=datetime.now(UTC) - timedelta(minutes=1))
    claimed_at = datetime.now(UTC)

    async with sessions() as db:
        recommendation = await db.get(PriceRecommendation, recommendation_id)
        recommendation.status, recommendation.applied_at = APPROVED, claimed_at  # as ApprovalService._claim writes
        await db.flush()
        expiring = asyncio.create_task(expire(app, sessions))
        await asyncio.sleep(1)
        assert not expiring.done()  # it waits for the row
        await db.commit()

    assert await expiring == 0
    [stored] = await shop.recommendations()
    assert (stored.status, stored.applied_at) == (APPROVED, claimed_at)
