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

And PricePushService beside an apply (BUG-1005): it pushes what a product's price is once it has the
product locked, so the store and ActualPrice end up with one price, whichever of the two comes first.
So does a generation that reads the store's price just then (BUG-1065): it waits for the apply.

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
from sqlalchemy.dialects import postgresql
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select

import models  # noqa: F401  every table: PostgreSQL checks what a foreign key refers to
from models.integration import Integration, IntegrationStatus, ProductIntegrationLink
from models.price_history import PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from tests.test_r3b_cross_automatic_applies import APPLY, APPROVE, EVERY_PATH, another_product, apply_through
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
RECONNECT = "ActualPrice can't use the saved credentials of your store. Reconnect your store under Integrations."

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
    """The stores' API clients: .took lists the products whose store took the price, .sent these
    prices too; .refuses (product id -> result) those whose store does not; .then runs once a store
    answered."""
    record = SimpleNamespace(took=[], sent=[], refuses={}, then=None)
    results = app.ecommerce_push.PriceUpdateResult

    async def update_price(*, store_url, access_token, request):
        refusal = record.refuses.get(request.external_product_id)
        if not refusal:
            record.took.append(request.external_product_id)
            record.sent.append((request.external_product_id, request.new_price))
        if record.then:
            await record.then()
        if refusal:
            return SimpleNamespace(result=results[refusal], old_price=None, error="REMOTE TEXT", logged_as="")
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
def write_fails(sessions):
    """write_fails(table, times): the database refuses that many updates of the table."""
    engine, left = sessions.kw["bind"].sync_engine, {}

    def refuse(_connection, _cursor, statement, parameters, _context, _executemany):
        table = statement.split()[1] if statement.startswith("UPDATE ") else None
        if left.get(table):
            left[table] -= 1
            return "UPDATE no_such_table SET id = 1", ()
        return statement, parameters

    event.listen(engine, "before_cursor_execute", refuse, retval=True)
    yield left.__setitem__
    event.remove(engine, "before_cursor_execute", refuse)


@pytest.fixture
def push_data_fails(write_fails):
    """push_data_fails(times): the database refuses that many writes of the links' push data."""
    return lambda times: write_fails("product_integration_links", times)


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
# PricePushService beside an apply (BUG-1005)
# ---------------------------------------------------------------------------

THIRD, FOURTH, FIFTH = (f"gid://shopify/Product/{number}" for number in (3, 4, 5))


@pytest.fixture
def price_push(app, stores):
    """PricePushService, with the stand-ins of `stores`."""
    module = importlib.import_module("services.integration.price_push_service")
    client = app.ecommerce_push.EcommercePushService(None)._get_service(None)
    with (
        patch.object(module.SyncService, "get_service", return_value=client),
        patch.object(module, "get_access_token", AsyncMock(return_value="shpua_fake_token")),
    ):
        yield module.PricePushService


async def the_store(shop: Shop):
    async with shop.sessions() as db:
        return (await db.execute(select(Integration.id))).scalars().one()


async def another_product_sold_as(shop: Shop, *items: str):
    """A product at 40.00 that the shop's store sells as these items, for 41.00 each: its id."""
    product_id, integration_id = await another_product(shop), await the_store(shop)
    await shop.add(
        *(
            ProductIntegrationLink(
                product_id=product_id, integration_id=integration_id, external_product_id=item, external_price=41.0
            )
            for item in items
        )
    )
    return product_id


async def push_all(price_push, shop: Shop, integration_id=None):
    """A bulk push to a store, by default the shop's only one: ((pushed, failed, skipped), the error codes)."""
    integration_id = integration_id or await the_store(shop)
    async with shop.sessions() as db:
        answer = await price_push(db).push_all_pending_prices(integration_id, shop.user_id)
        assert not db.in_transaction()
    counts = answer["pushed"], answer["failed"], answer["skipped"]
    assert sum(counts) == answer["total"]
    return counts, [error["error_code"] for error in answer["errors"]]


async def push_one(price_push, shop: Shop, price: float) -> dict:
    """A push of this price of the shop's first product."""
    integration_id = await the_store(shop)
    async with shop.sessions() as db:
        answer = await price_push(db).push_price_to_platform(integration_id, shop.product_id, price, shop.user_id)
        assert not db.in_transaction()
    return answer


async def prices_of(shop: Shop) -> dict:
    async with shop.sessions() as db:
        return dict((await db.execute(select(Product.id, Product.current_price))).all())


@pytest.mark.parametrize("meanwhile", ["a recommendation is applied", "the merchant changes the price"])
async def test_a_bulk_push_sends_the_price_a_product_has_when_it_comes_to_it(
    app, sessions, stores, price_push, meanwhile
):
    """It sent the prices of its start: the store got the one from before the apply once more, and the
    answer counted it as pushed."""
    shop = await a_shop(sessions)
    products = {FIRST: shop.product_id, SECOND: await another_product_sold_as(shop, SECOND)}
    recommendations = {item: await shop.recommendation(product_id=id_) for item, id_ in products.items()}
    applied = meanwhile == "a recommendation is applied"

    async def change_the_other():
        stores.then = None
        [other] = products.keys() - stores.took
        if applied:
            async with asyncio.timeout(30):  # that product is free
                await press(app, sessions, shop, APPROVE, recommendations[other])
        else:
            async with sessions() as db:
                (await db.get(Product, products[other])).current_price = Decimal("45.00")
                await db.commit()

    stores.then = change_the_other
    counts, errors = await push_all(price_push, shop)

    first, other, price = stores.took[0], stores.took[-1], 39.2 if applied else 45.0
    assert stores.sent == [(first, 40.0), (other, price)]
    assert (counts, errors) == ((1, 0, 1) if applied else (2, 0, 0), [])
    assert await links_of(sessions) == {first: (40.0, True), other: (price, True)}
    assert await prices_of(shop) == {products[first]: OLD, products[other]: Decimal(str(price))}


async def test_nothing_more_is_pushed_to_a_store_paused_meanwhile(sessions, stores, price_push):
    shop = await a_shop(sessions)
    await another_product_sold_as(shop, SECOND)

    async def pause():
        async with sessions() as db:
            (await db.execute(select(Integration))).scalars().one().status = IntegrationStatus.PAUSED
            await db.commit()

    stores.then = pause

    assert await push_all(price_push, shop) == ((1, 1, 0), ["INTEGRATION_INACTIVE"])
    assert len(stores.took) == 1


@pytest.mark.parametrize(
    ("meanwhile", "code"), [("removed", "MISSING_INTEGRATION_LINK"), ("switched off", "SYNC_DISABLED")]
)
async def test_nothing_is_pushed_to_an_item_whose_link_is_gone_by_then(sessions, stores, price_push, meanwhile, code):
    shop = await a_shop(sessions)
    await another_product_sold_as(shop, SECOND)

    async def end_the_other_link():
        async with sessions() as db:
            links = (await db.execute(select(ProductIntegrationLink))).scalars().all()
            [other] = [link for link in links if link.external_product_id not in stores.took]
            if meanwhile == "removed":
                await db.delete(other)
            else:
                other.sync_enabled = False
            await db.commit()

    stores.then = end_the_other_link

    assert await push_all(price_push, shop) == ((1, 1, 0), [code])
    assert len(stores.took) == 1


@pytest.mark.parametrize(("read", "code"), [(50.0, "VARIANT_PRICES_DIFFER"), (None, "VARIANT_PRICE_UNKNOWN")])
async def test_a_product_whose_items_have_two_prices_by_then_is_not_pushed(sessions, stores, price_push, read, code):
    """The merchant changed one of them in the store, and a sync read it: the push would overwrite it."""
    shop = await a_shop(sessions)
    products = [(SECOND, THIRD), (FOURTH, FIFTH)]
    for items in products:
        await another_product_sold_as(shop, *items)

    async def a_sync_reads(prices: dict):
        async with sessions() as db:
            for link in (await db.execute(select(ProductIntegrationLink))).scalars():
                link.external_price = prices.get(link.external_product_id, link.external_price)
            await db.commit()

    async def one_item_of_the_other_product_changes():
        stores.then = None
        [other] = [items for items in products if stores.took[0] not in items]
        await a_sync_reads({other[1]: read})

    await a_sync_reads({FIRST: 40.0})  # nothing to push there
    stores.then = one_item_of_the_other_product_changes

    assert await push_all(price_push, shop) == ((2, 2, 1), [code] * 2)
    assert tuple(sorted(stores.took)) in products


async def test_each_item_of_a_product_is_pushed_and_counted_by_itself(sessions, stores, price_push):
    """Items without a variant id: the first of them was pushed once for each. When one of them does not
    take the price, none is recorded: with two store prices, every later push of the product was refused
    (VARIANT_PRICES_DIFFER) until the merchant changed one in the store."""
    shop = await a_shop(sessions)
    await another_product_sold_as(shop, SECOND, THIRD, FOURTH)
    stores.refuses[THIRD] = "FAILED"

    assert await push_all(price_push, shop) == ((3, 1, 0), ["UPDATE_FAILED"])
    assert sorted(stores.sent) == [(FIRST, 40.0), (SECOND, 40.0), (FOURTH, 40.0)]
    taken, as_before = (40.0, True), (41.0, False)
    assert await links_of(sessions) == {FIRST: taken, SECOND: as_before, THIRD: as_before, FOURTH: as_before}

    stores.refuses.clear()
    assert await push_all(price_push, shop) == ((3, 0, 1), [])
    assert await links_of(sessions) == dict.fromkeys((FIRST, SECOND, THIRD, FOURTH), taken)


async def test_two_stores_get_a_new_price_one_after_the_other(app, sessions, stores, price_push):
    """The first store had the new price, the second still the old one: the push to the second was refused
    (VARIANT_PRICES_DIFFER), and so was every apply, until the merchant set the price there (BUG-837)."""
    shop = await a_shop_with_two_stores(sessions)
    async with sessions() as db:
        (await db.get(Product, shop.product_id)).current_price = Decimal("45.00")
        links = (await db.execute(select(ProductIntegrationLink))).scalars().all()
        store_of = {link.external_product_id: link.integration_id for link in links}
        await db.commit()

    assert await push_all(price_push, shop, store_of[FIRST]) == ((1, 0, 0), [])
    assert await links_of(sessions) == {FIRST: (45.0, True), SECOND: (40.0, False)}
    assert await push_all(price_push, shop, store_of[SECOND]) == ((1, 0, 0), [])
    assert stores.sent == [(FIRST, 45.0), (SECOND, 45.0)]

    recommendation_id = await shop.recommendation()
    assert await press(app, sessions, shop, APPROVE, recommendation_id) is None
    assert await links_of(sessions) == {FIRST: (39.2, True), SECOND: (39.2, True)}


async def test_a_price_one_cent_from_the_stores_is_pushed(sessions, stores, price_push):
    """As floats, 40.00 - 39.99 is less than 0.01: the push counted it as the store's price."""
    shop = await a_shop(sessions)
    async with sessions() as db:
        (await db.execute(select(ProductIntegrationLink))).scalars().one().external_price = 39.99
        await db.commit()

    assert await push_all(price_push, shop) == ((1, 0, 0), [])
    assert stores.sent == [(FIRST, 40.0)]
    assert await links_of(sessions) == {FIRST: (40.0, True)}


async def test_a_product_without_a_price_is_not_pushed(sessions, stores, price_push):
    """The store had a price, and got 0.00."""
    shop = await a_shop(sessions)
    async with sessions() as db:
        (await db.get(Product, shop.product_id)).current_price = 0
        (await db.execute(select(ProductIntegrationLink))).scalars().one().external_price = 40.0
        await db.commit()

    assert await push_all(price_push, shop) == ((0, 1, 0), ["NO_PRICE"])
    assert stores.sent == []
    assert await links_of(sessions) == {FIRST: (40.0, False)}


@pytest.fixture
def steps(sessions, stores):
    """What the database, as PostgreSQL gets it, and the stores are asked, in order: "lock" (a product's
    row, as an apply locks it), "store", "end" (of the transaction)."""
    asked, engine = [], sessions.kw["bind"].sync_engine

    def executed(_connection, statement, *_):
        sql = " ".join(str(statement.compile(dialect=postgresql.dialect())).split())
        if "FROM products" in sql and sql.endswith("FOR NO KEY UPDATE"):
            asked.append("lock")

    def ended(_connection):
        asked.append("end")

    async def answered():
        asked.append("store")

    stores.then = answered
    listeners = {"before_execute": executed, "commit": ended, "rollback": ended}
    for name, listener in listeners.items():
        event.listen(engine, name, listener)
    yield asked
    for name, listener in listeners.items():
        event.remove(engine, name, listener)


@pytest.mark.parametrize("refusal", [None, "FAILED"], ids=["taken", "refused"])
async def test_a_push_has_its_product_locked_from_before_the_store_is_asked(
    sessions, stores, price_push, steps, refusal
):
    """SQLite has no row locks: this pins what PostgreSQL is asked."""
    shop = await a_shop(sessions)
    stores.refuses[FIRST] = refusal

    answer = await push_one(price_push, shop, 45.0)

    assert steps[-3:] == ["lock", "store", "end"]
    assert answer["success"] is (refusal is None)
    assert await prices_of(shop) == {shop.product_id: OLD if refusal else Decimal("45.00")}


async def test_a_bulk_push_has_one_product_locked_at_a_time(sessions, stores, price_push, steps, write_fails):
    """Whether the store takes the price (the first and the last), refuses it (the second), or the
    database does not take it (the third), which ended the whole run. One in step is not locked at all."""
    shop = await a_shop(sessions)
    for item in (SECOND, THIRD, FOURTH):
        await another_product_sold_as(shop, item)
    in_step = await another_product_sold_as(shop, FIFTH)
    async with sessions() as db:
        (await db.get(Product, in_step)).current_price = Decimal("41.00")
        await db.commit()
    note = stores.then

    async def answered():
        await note()
        asked = steps.count("store")
        stores.refuses.update(dict.fromkeys((FIRST, SECOND, THIRD, FOURTH), "FAILED" if asked == 1 else None))
        write_fails("products", int(asked == 3))

    stores.then = answered
    counts, errors = await push_all(price_push, shop)

    assert (steps[-12:], steps.count("lock")) == (["lock", "store", "end"] * 4, 4)
    assert (counts, sorted(errors)) == ((2, 2, 1), ["UNKNOWN_ERROR", "UPDATE_FAILED"])
    assert len(stores.took) == 3


async def waits(sessions, task) -> bool:
    """True once a transaction waits for a row that another one has locked; False when the task ends first."""
    waiting = text(
        "SELECT count(*) FROM pg_stat_activity WHERE application_name = current_schema() AND wait_event_type = 'Lock'"
    )
    while not task.done():
        async with sessions() as db:
            if (await db.execute(waiting)).scalar_one():
                return True
        await asyncio.sleep(0.02)
    return False


async def locked_products(sessions) -> set:
    async with sessions() as db:
        every = set((await db.execute(select(Product.id))).scalars())
        free = await db.execute(select(Product.id).with_for_update(key_share=True, skip_locked=True))
        return every - set(free.scalars())


@pytest.mark.parametrize("database", ["postgres"], indirect=True)
async def test_an_apply_waits_for_the_bulk_push_of_its_product_and_goes_through(app, sessions, stores, price_push):
    """The product is two items in the store, which one lock covers: an apply that came between them
    would find two prices there, and refuse (VARIANT_PRICES_DIFFER). The other product stays free."""
    shop = await a_shop(sessions)
    product_id = await another_product_sold_as(shop, SECOND, THIRD)
    products = {FIRST: shop.product_id, SECOND: product_id, THIRD: product_id}
    recommendation_id = await shop.recommendation(product_id=product_id)
    applies, waited, locked = [], [], []

    async def the_merchant_approves():
        locked.append(await locked_products(sessions) == {products[stores.took[-1]]})
        if not applies and stores.took[-1] != FIRST:
            applies.append(asyncio.create_task(press(app, sessions, shop, APPROVE, recommendation_id)))
            waited.append(await waits(sessions, applies[0]))

    stores.then = the_merchant_approves
    pushed = await push_all(price_push, shop)
    [apply] = applies

    assert (waited, await apply) == ([True], None)
    assert pushed == ((3, 0, 0), [])
    assert dict(stores.sent) == {FIRST: 40.0, SECOND: 39.2, THIRD: 39.2}  # the last price of each
    assert await links_of(sessions) == {FIRST: (40.0, True), SECOND: (39.2, True), THIRD: (39.2, True)}
    assert await prices_of(shop) == {shop.product_id: OLD, product_id: NEW}
    assert locked == [True] * 5


@pytest.mark.parametrize("database", ["postgres"], indirect=True)
async def test_a_bulk_push_that_waited_for_an_apply_has_nothing_left_to_push(app, sessions, stores, price_push):
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation()
    pushes, waited = [], []

    async def the_bulk_push_comes():
        if not pushes:
            pushes.append(asyncio.create_task(push_all(price_push, shop)))
            waited.append(await waits(sessions, pushes[0]))

    stores.then = the_bulk_push_comes
    assert await press(app, sessions, shop, APPROVE, recommendation_id) is None
    [push] = pushes

    assert await push == ((0, 0, 1), [])
    assert (waited, stores.sent) == ([True], [(FIRST, 39.2)])
    assert await links_of(sessions) == {FIRST: (39.2, True)}
    assert await prices_of(shop) == {shop.product_id: NEW}


@pytest.mark.parametrize("database", ["postgres"], indirect=True)
@pytest.mark.parametrize("first", ["the push", "the apply"])
async def test_a_push_and_an_apply_of_one_product_follow_each_other(app, sessions, stores, price_push, first):
    """The last of them has its price in the store and in ActualPrice, and its history row names the
    price it replaced."""
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation()
    actions = {
        "the push": (lambda: push_one(price_push, shop, 45.0), 45.0),
        "the apply": (lambda: press(app, sessions, shop, APPROVE, recommendation_id), 39.2),
    }
    act, price = actions.pop(first)
    [(act_too, last_price)] = actions.values()
    others, waited = [], []

    async def the_other_comes():
        if not others:
            others.append(asyncio.create_task(act_too()))
            waited.append(await waits(sessions, others[0]))

    stores.then = the_other_comes
    await act()
    await others[0]

    assert (waited, stores.sent) == ([True], [(FIRST, price), (FIRST, last_price)])
    assert await links_of(sessions) == {FIRST: (last_price, True)}
    assert await prices_of(shop) == {shop.product_id: Decimal(str(last_price))}
    async with sessions() as db:
        rows = (await db.execute(select(PriceHistory).order_by(PriceHistory.created_at))).scalars().all()
    first_price = Decimal(str(price))
    assert [(row.old_price, row.new_price) for row in rows] == [
        (OLD, first_price),
        (first_price, Decimal(str(last_price))),
    ]


@pytest.mark.parametrize("database", ["postgres"], indirect=True)
async def test_an_applied_price_read_from_the_store_is_no_change_of_the_stores(app, sessions, stores):
    """The store has the new price while the apply's transaction is still open: whoever reads the store
    just then waits for it, and writes no second history row (BUG-1065)."""
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation()
    reads, waited = [], []

    async def read_the_store():
        async with sessions() as db:
            service = app.price_sync.PriceSyncService(db)
            service.get_live_price = AsyncMock(return_value=NEW)
            product = await db.get(Product, shop.product_id)
            await db.commit()
            return await service.sync_product_price(product, shop.user_id), product.current_price

    async def a_generation_begins():
        reads.append(asyncio.create_task(read_the_store()))
        waited.append(await waits(sessions, reads[0]))

    stores.then = a_generation_begins
    assert await press(app, sessions, shop, APPROVE, recommendation_id) is None

    assert (waited, await reads[0]) == ([True], (False, NEW))
    async with sessions() as db:
        rows = (await db.execute(select(PriceHistory))).scalars().all()
    assert [(row.old_price, row.new_price, row.change_reason) for row in rows] == [(OLD, NEW, "recommendation_applied")]


@pytest.mark.parametrize("database", ["postgres"], indirect=True)
async def test_an_apply_stands_when_the_product_is_deleted_right_after_it(app, sessions, stores, price_events):
    """The deletion waited for the apply, and took the recommendation along before the apply had recorded
    its outcome: the merchant read "A database error occurred" for a price the store has."""
    shop = await a_shop(sessions)
    recommendation_id = await shop.recommendation()
    products = importlib.import_module("services.products.product_service")

    async def the_deletion_goes_on(*_args, **_kwargs):
        async with sessions() as db:
            assert await products.ProductService(db).delete(shop.product_id, shop.user_id)

    price_events.side_effect = the_deletion_goes_on
    async with sessions() as db:
        service = app.approval.ApprovalService(db)
        applied = await service.auto_approve_and_apply(recommendation_id, shop.user_id, automatic=False)

        assert (applied.status, applied.reviewed_by) == (APPLIED, shop.user_id)
        assert await db.get(PriceRecommendation, recommendation_id, populate_existing=True) is None
    assert await prices_of(shop) == {}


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
