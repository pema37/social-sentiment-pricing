"""
The price-sync verification task (Celery beat, every 6 hours) counts what it finds.

_verify_all_price_syncs wrote link.last_sync_verified_at for every price that matched.
ProductIntegrationLink has no such field (no migration creates the column), so SQLModel
raised ValueError there: each matching price was counted as matched AND as an error
carrying that exception's text. The task now records the read in the fields the sync code
keeps for it (external_price, last_price_pull_at).

The real task, the real model classes on SQLite, the real WooCommerce service; the store
behind an httpx.MockTransport (conftest.py).

Below, a run that does not get through all links (BUG-828, 2026-12-24): what it found was lost,
and the next one began with the same links. There an object answers in place of the stores.
"""

import asyncio
import importlib
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlmodel import delete, select, update

STORE = "https://shop.example"
KEYS = "ck_0123456789:cs_0123456789"


def store_product(product_id: int, price: str) -> httpx.Response:
    return httpx.Response(200, json={"id": product_id, "name": f"Product {product_id}", "price": price})


@pytest_asyncio.fixture
async def catalogue(network, session_factory, db, tables, monkeypatch):
    """
    One WooCommerce store and three linked products: the store's price matches ours (20.02
    against 19.99, within the 0.05 the task allows), the store's price differs, and the
    store cannot give a price (404).
    """
    tasks = importlib.import_module("workers.tasks.sync_verification_tasks")
    monkeypatch.setattr(tasks, "get_task_session_maker", lambda: session_factory)
    encrypt = importlib.import_module("core.encryption").encrypt_token
    network.resolve("shop.example")
    network.answer("GET", f"{STORE}/wp-json/wc/v3/products/101", store_product(101, "20.02"))
    network.answer("GET", f"{STORE}/wp-json/wc/v3/products/102", store_product(102, "12.00"))
    network.answer("GET", f"{STORE}/wp-json/wc/v3/products/103", httpx.Response(404, json={"code": "not_found"}))

    owner = uuid4()
    integration = tables.Integration(
        user_id=owner,
        platform=tables.EcommercePlatform.WOOCOMMERCE,
        store_url=STORE,
        status=tables.IntegrationStatus.ACTIVE,
        access_token_encrypted=encrypt(KEYS),
    )
    products = {
        name: tables.Product(user_id=owner, name=name, current_price=Decimal(price))
        for name, price in (("matching", "19.99"), ("mismatching", "10.00"), ("unreadable", "5.00"))
    }
    db.add_all([integration, *products.values()])
    await db.commit()
    links = {
        name: tables.ProductIntegrationLink(
            product_id=products[name].id, integration_id=integration.id, external_product_id=external_id
        )
        for name, external_id in (("matching", "101"), ("mismatching", "102"), ("unreadable", "103"))
    }
    db.add_all(links.values())
    await db.commit()
    return (
        tasks,
        {name: product.id for name, product in products.items()},
        {name: link.id for name, link in links.items()},
    )


async def test_a_matching_a_mismatching_and_an_unreadable_price(catalogue, db, tables):
    tasks, product_ids, link_ids = catalogue
    started = datetime.now(UTC)

    results = await tasks._verify_all_price_syncs()

    assert {key: results[key] for key in ("checked", "matched", "mismatched", "errors")} == {
        "checked": 3,
        "matched": 1,
        "mismatched": 1,
        "errors": 1,
    }
    assert results["error_details"] == [
        {
            "product_id": str(product_ids["unreadable"]),
            "product_name": "unreadable",
            "error": "Could not fetch price from platform",
        }
    ]
    [mismatch] = results["mismatches"]
    assert (mismatch["product_id"], mismatch["our_price"], mismatch["platform_price"]) == (
        str(product_ids["mismatching"]),
        10.0,
        12.0,
    )

    db.expire_all()
    links = {row.id: row for row in (await db.execute(select(tables.ProductIntegrationLink))).scalars().all()}
    matching = links[link_ids["matching"]]
    assert matching.external_price == 20.02  # the store's price, not ours
    assert started - timedelta(seconds=1) <= matching.last_price_pull_at <= datetime.now(UTC) + timedelta(seconds=1)
    for name in ("mismatching", "unreadable"):
        assert (links[link_ids[name]].external_price, links[link_ids[name]].last_price_pull_at) == (None, None)


async def test_a_store_whose_keys_cannot_be_read_has_to_be_reconnected(catalogue, network, db, tables):
    """
    BUG-012: it stayed ACTIVE, and only a store in ERROR can be reconnected. It is asked for nothing,
    and its other products are left out from then on, as in the next run.
    """
    tasks, _product_ids, _link_ids = catalogue
    store = (await db.execute(select(tables.Integration))).scalars().one()
    store.access_token_encrypted = b"encrypted-under-another-key"
    await db.commit()

    results = await tasks._verify_all_price_syncs()

    assert (results["checked"], results["errors"], results["mismatches"]) == (1, 1, [])
    assert results["error_details"][0]["error"] == "Store token could not be had: CredentialsInvalidError"
    assert network.requests == []
    await db.refresh(store)
    assert (store.status, store.error_message) == (
        tables.IntegrationStatus.ERROR,
        "CREDENTIALS_INVALID_RECONNECT_REQUIRED",
    )


async def test_no_query_names_more_than_one_product_or_link(catalogue, sqlite, db, tables):
    """BUG-953: Postgres takes at most 32,767 parameters in one query, and there can be more links."""
    tasks, product_ids, link_ids = catalogue
    (await db.get(tables.ProductIntegrationLink, link_ids["mismatching"])).external_price = 12.0
    await db.commit()
    sent = []

    def executed(_connection, _cursor, _statement, parameters, _context, _executemany):
        sent.append(str(parameters).replace("-", ""))

    engine = sqlite.engine.sync_engine
    event.listen(engine, "before_cursor_execute", executed)
    try:
        results = await tasks._verify_all_price_syncs()
        report = await tasks._get_sync_status_report()
    finally:
        event.remove(engine, "before_cursor_execute", executed)

    assert (results["checked"], report["total_synced_products"], report["known_mismatches"]) == (3, 3, 1)
    ids = [row_id.hex for row_id in (*product_ids.values(), *link_ids.values())]
    assert max(sum(row_id in parameters for row_id in ids) for parameters in sent) == 1


# ---------------------------------------------------------------------------
# A run that does not get through all links (BUG-828)
# ---------------------------------------------------------------------------

STORE_A, STORE_B = "https://store-a.example", "https://store-b.example"


class Stores:
    """WooCommerce stores, in place of the service that asks them: every product costs 10.00, as it does here."""

    def __init__(self, db, tables):
        self._db, self._tables = db, tables
        self.owner = uuid4()
        self.integrations = {}
        self.asked = []  # (store, its product id)
        self.costs = {}  # of these: the price there, if it is not 10.00
        self.missing = set()  # of these: the product cannot be had
        self.meanwhile = {}  # product id: what happens while the store is asked for it, an async function
        self.now = 1000.0  # the job's clock
        self.order = {}  # our product's id: its number in the order of the linking

    async def link(self, store, product_id, *variants, product=None):
        """A product of ours, a new one or `product`, linked to `product_id` of the store: one link per variant."""
        if store not in self.integrations:
            integration = self._tables.Integration(
                user_id=self.owner,
                platform=self._tables.EcommercePlatform.WOOCOMMERCE,
                store_url=store,
                status=self._tables.IntegrationStatus.ACTIVE,
                access_token_encrypted=importlib.import_module("core.encryption").encrypt_token(KEYS),
            )
            self._db.add(integration)
            await self._db.commit()
            self.integrations[store] = integration.id
        if product is None:
            product = self._tables.Product(
                user_id=self.owner, name=f"Product {product_id}", current_price=Decimal("10.00")
            )
            self._db.add(product)
            await self._db.commit()
            self.order[product.id] = len(self.order)
        self.last_product = product
        links = [
            self._tables.ProductIntegrationLink(
                product_id=product.id,
                integration_id=self.integrations[store],
                external_product_id=product_id,
                external_variant_id=variant,
            )
            for variant in variants or [None]
        ]
        self._db.add_all(links)
        await self._db.commit()
        return [link.id for link in links]

    async def fetch_single_product(self, *, store_url, access_token, external_product_id):
        assert access_token == KEYS
        self.asked.append((store_url, external_product_id))
        if external_product_id in self.meanwhile:
            await self.meanwhile[external_product_id]()
        if (store_url, external_product_id) in self.missing:
            return None
        price = self.costs.get((store_url, external_product_id), 10.0)
        return SimpleNamespace(
            price=price, variants=[SimpleNamespace(id=variant, price=price) for variant in ("11", "12", "13")]
        )

    async def prices(self) -> dict:
        """The store price each link has now, by link id."""
        link = self._tables.ProductIntegrationLink
        return dict((await self._db.execute(select(link.id, link.external_price))).all())

    async def write(self, statement):
        """What another job or the merchant writes."""
        await self._db.execute(statement)
        await self._db.commit()


@pytest.fixture
def tasks(session_factory, monkeypatch):
    tasks = importlib.import_module("workers.tasks.sync_verification_tasks")
    monkeypatch.setattr(tasks, "get_task_session_maker", lambda: session_factory)
    return tasks


@pytest.fixture
def stores(tasks, db, tables, monkeypatch):
    stores = Stores(db, tables)
    monkeypatch.setattr(tasks, "WooCommerceService", lambda: stores)
    monkeypatch.setattr(tasks, "monotonic", lambda: stores.now)
    monkeypatch.setattr(tasks.random, "shuffle", lambda product_ids: product_ids.sort(key=stores.order.get))
    return stores


async def test_what_was_found_stays_when_the_time_limit_ends_the_run(tasks, stores):
    [first], [second], [third] = [await stores.link(STORE_A, product_id) for product_id in ("101", "102", "103")]

    async def time_is_up():
        raise asyncio.CancelledError  # what run_async makes of the limit

    stores.meanwhile["103"] = time_is_up

    with pytest.raises(asyncio.CancelledError):
        await tasks._verify_all_price_syncs()

    assert await stores.prices() == {first: 10.0, second: 10.0, third: None}


async def test_a_run_ends_by_itself_before_the_time_limit(tasks, stores, tables, monkeypatch):
    async def slow_answer():
        stores.now += 100

    for product_id in ("101", "102", "103", "104", "105"):
        await stores.link(STORE_A, product_id)
        stores.meanwhile[product_id] = slow_answer
    await stores.link(STORE_B, "201")  # a store in error is not asked, so its links are not in the count
    store = tables.Integration
    in_error = update(store).where(store.id == stores.integrations[STORE_B])
    await stores.write(in_error.values(status=tables.IntegrationStatus.ERROR))
    monkeypatch.setattr(tasks, "VERIFICATION_RUN_SECONDS", 240)
    logger = MagicMock()
    monkeypatch.setattr(tasks, "logger", logger)  # structlog's: caplog does not see it

    results = await tasks._verify_all_price_syncs()

    assert (results["checked"], results["matched"]) == (3, 3)
    [(message,)] = [call.args for call in logger.warning.call_args_list]
    assert "2 of 5 product-integration links not checked in this run" in message


async def test_the_last_answer_is_not_waited_for_until_the_time_limit(tasks, stores, monkeypatch):
    """A store that does not answer takes up to 70 s: the limit would end the run, and its result were lost."""
    assert tasks.VERIFICATION_RUN_SECONDS + tasks.LAST_ANSWER_SECONDS <= tasks.settings.CELERY_TASK_SOFT_TIME_LIMIT - 10
    monkeypatch.setattr(tasks, "LAST_ANSWER_SECONDS", 0.05)
    [kept], _ = [await stores.link(STORE_A, product_id) for product_id in ("101", "102")]

    async def just_in_time():
        stores.now += tasks.VERIFICATION_RUN_SECONDS

    async def no_answer():
        await asyncio.sleep(30)

    stores.meanwhile = {"101": just_in_time, "102": no_answer}

    results = await asyncio.wait_for(tasks._verify_all_price_syncs(), 20)

    assert (results["checked"], results["matched"], results["errors"]) == (2, 1, 1)
    assert (await stores.prices())[kept] == 10.0


@pytest.mark.parametrize(("seconds", "differ"), [(0, [False, False]), (300, [True])], ids=["both read", "one read"])
async def test_a_price_the_run_did_not_get_to_counts_as_another(tasks, stores, tables, seconds, differ):
    """BUG-556: as one that cannot be read does, or the auto-fix would write its price over it."""

    async def answer():
        stores.now += seconds

    await stores.link(STORE_A, "101")
    await stores.link(STORE_B, "202", product=stores.last_product)
    await stores.write(update(tables.Product).values(current_price=Decimal("12.50")))
    stores.meanwhile["101"] = answer

    results = await tasks._verify_all_price_syncs()

    assert [mismatch["variants_differ"] for mismatch in results["mismatches"]] == differ


async def test_the_products_come_in_the_order_the_run_draws(tasks, stores, monkeypatch):
    for product_id in ("101", "102", "103"):
        await stores.link(STORE_A, product_id)

    def reverse(product_ids):
        product_ids.sort(key=stores.order.get, reverse=True)

    monkeypatch.setattr(tasks.random, "shuffle", reverse)

    await tasks._verify_all_price_syncs()

    assert [product_id for _, product_id in stores.asked] == ["103", "102", "101"]


async def test_a_product_is_asked_for_once_for_all_its_variants(tasks, stores):
    links = await stores.link(STORE_A, "101", "11", "12", "13")

    results = await tasks._verify_all_price_syncs()

    assert (results["checked"], results["matched"]) == (3, 3)
    assert stores.asked == [(STORE_A, "101")]
    assert await stores.prices() == dict.fromkeys(links, 10.0)


async def test_each_store_product_is_asked_for_once(tasks, stores):
    """Also when one of ours is linked to two of them in turn, and when two stores use the same id."""
    stores.costs = {(STORE_A, "102"): 10.01, (STORE_B, "101"): 10.02}
    linked = {}
    product = None
    for store, product_id, variant in (
        (STORE_A, "101", "11"),
        (STORE_A, "102", "11"),
        (STORE_B, "101", "11"),
        (STORE_A, "101", "12"),
        (STORE_A, "102", "12"),
    ):
        [link_id] = await stores.link(store, product_id, variant, product=product)
        product = stores.last_product
        linked[link_id] = stores.costs.get((store, product_id), 10.0)

    results = await tasks._verify_all_price_syncs()

    assert Counter(stores.asked) == {(STORE_A, "101"): 1, (STORE_A, "102"): 1, (STORE_B, "101"): 1}
    assert results["matched"] == 5
    assert await stores.prices() == linked


async def test_a_variant_that_the_store_does_not_name_has_no_price(tasks, stores):
    """BUG-830: it took the product's. A variant id that is the product's own stands for no variant."""
    named, not_named, no_variant = await stores.link(STORE_A, "101", "11", "99", "101")

    results = await tasks._verify_all_price_syncs()

    assert (results["checked"], results["matched"], results["errors"]) == (3, 2, 1)
    assert await stores.prices() == {named: 10.0, not_named: None, no_variant: 10.0}


async def test_a_link_that_was_turned_off_is_not_asked_for(tasks, stores, tables):
    """Before the run, or while it is under way."""
    for product_id in ("101", "102", "103"):
        await stores.link(STORE_A, product_id)
    link = tables.ProductIntegrationLink

    async def turn_off(product_id):
        await stores.write(update(link).where(link.external_product_id == product_id).values(sync_enabled=False))

    await turn_off("101")
    stores.meanwhile["102"] = lambda: turn_off("103")

    results = await tasks._verify_all_price_syncs()

    assert stores.asked == [(STORE_A, "102")]
    assert results["checked"] == 1


@pytest.mark.parametrize(
    ("seconds", "times_asked", "given_up"),
    [(70, 2, 4), (30, 2, 4), (10.5, 2, 4), (7, 3, 3), (4.5, 5, 0)],
    ids=["no answer", "requests limited", "an error at once", "an error at once (Shopify)", "gone, or refused"],
)
async def test_a_store_that_does_not_answer_is_given_up(tasks, stores, seconds, times_asked, given_up):
    """Each of its products would take the run as long: the seconds are those of all four tries."""

    async def tries():
        stores.now += seconds

    for product_id in ("101", "102", "103", "104", "105"):
        await stores.link(STORE_A, product_id)
        stores.missing.add((STORE_A, product_id))
        stores.meanwhile[product_id] = tries
    await stores.link(STORE_B, "201")

    results = await tasks._verify_all_price_syncs()

    assert Counter(store for store, _ in stores.asked) == {STORE_A: times_asked, STORE_B: 1}
    assert (results["checked"], results["matched"], results["errors"]) == (6, 1, 5)
    errors = [detail["error"] for detail in results["error_details"]]
    assert (
        errors
        == ["Could not fetch price from platform"] * (5 - given_up)
        + ["The store did not answer in this run"] * given_up
    )


async def test_a_product_that_always_fails_does_not_cost_the_others_of_its_store(tasks, stores):
    """An error of the product's own page in the store, slow each time: the store answers for the others."""

    async def tries():
        stores.now += 25

    for product_id in ("101", "102", "103", "104", "105", "106"):
        await stores.link(STORE_A, product_id)
    for product_id in ("101", "103", "105"):
        stores.missing.add((STORE_A, product_id))
        stores.meanwhile[product_id] = tries

    results = await tasks._verify_all_price_syncs()

    assert len(stores.asked) == 6
    assert (results["matched"], results["errors"]) == (3, 3)


@pytest.mark.parametrize("status", ["PAUSED", "DISCONNECTED"])
async def test_a_store_that_goes_offline_meanwhile_is_not_asked_any_more(tasks, stores, tables, status):
    for product_id in ("101", "102"):
        await stores.link(STORE_A, product_id)

    async def go_offline():
        await stores.write(update(tables.Integration).values(status=tables.IntegrationStatus[status]))

    stores.meanwhile["101"] = go_offline

    results = await tasks._verify_all_price_syncs()

    assert stores.asked == [(STORE_A, "101")]
    assert results["checked"] == 1


async def test_a_price_that_a_push_stores_meanwhile_is_kept(tasks, stores, tables):
    links = await stores.link(STORE_A, "101", "11", "12")

    async def push():
        await stores.write(update(tables.ProductIntegrationLink).values(external_price=12.5))

    stores.meanwhile["101"] = push

    results = await tasks._verify_all_price_syncs()

    assert results["matched"] == 2  # as the store had answered before the push
    assert await stores.prices() == dict.fromkeys(links, 12.5)


async def test_each_product_is_compared_with_its_price_of_that_moment(tasks, stores, tables):
    """Not with the one it had when the run began, or when its other store was asked."""
    await stores.link(STORE_A, "101")
    await stores.link(STORE_B, "201", product=stores.last_product)
    await stores.link(STORE_A, "102")

    async def change_our_prices():
        await stores.write(update(tables.Product).values(current_price=Decimal("12.50")))

    stores.meanwhile["101"] = stores.meanwhile["201"] = change_our_prices

    results = await tasks._verify_all_price_syncs()

    assert results["matched"] == 1
    assert len(results["mismatches"]) == 2
    assert results["mismatches"][-1]["external_product_id"] == "102"


async def test_two_products_linked_to_one_store_product_keep_their_own_price(tasks, stores, tables):
    await stores.link(STORE_A, "101", "11")
    await stores.link(STORE_A, "101", "12")
    product = tables.Product
    other = update(product).where(product.id == stores.last_product.id)
    await stores.write(other.values(current_price=Decimal("12.50")))

    results = await tasks._verify_all_price_syncs()

    assert (results["checked"], results["matched"]) == (2, 1)
    assert [mismatch["product_id"] for mismatch in results["mismatches"]] == [str(stores.last_product.id)]


async def test_a_failed_write_costs_only_its_products_result(tasks, stores, db, monkeypatch):
    """After a statement that failed, Postgres refuses every other one until the rollback; SQLite does not."""
    failed, [kept] = await stores.link(STORE_A, "101", "11", "12"), await stores.link(STORE_A, "102")
    session = type(db)
    execute, rollback = session.execute, session.rollback
    updates, aborted = [], []

    async def execute_as_postgres(self, statement, *args, **kwargs):
        if statement.is_update:
            updates.append(statement)
            aborted.extend(updates if len(updates) == 1 else [])
        if aborted:
            raise RuntimeError("deadlock detected")
        return await execute(self, statement, *args, **kwargs)

    async def rollback_as_postgres(self):
        aborted.clear()
        await rollback(self)

    monkeypatch.setattr(session, "execute", execute_as_postgres)
    monkeypatch.setattr(session, "rollback", rollback_as_postgres)

    results = await tasks._verify_all_price_syncs()

    assert (results["checked"], results["matched"], results["errors"]) == (3, 1, 2)
    assert await stores.prices() == {**dict.fromkeys(failed), kept: 10.0}


async def test_a_product_unlinked_meanwhile_costs_no_other_its_result(tasks, stores, tables):
    await stores.link(STORE_A, "101")
    [kept] = await stores.link(STORE_A, "102")

    async def unlink():
        link = tables.ProductIntegrationLink
        await stores.write(delete(link).where(link.external_product_id == "101"))

    stores.meanwhile["101"] = unlink

    results = await tasks._verify_all_price_syncs()

    assert (results["checked"], results["errors"]) == (2, 0)
    assert await stores.prices() == {kept: 10.0}


async def test_the_status_report_counts_links_and_known_mismatches(tasks, stores, tables):
    [pushed] = await stores.link(STORE_A, "101")
    [differing] = await stores.link(STORE_A, "102")
    await stores.link(STORE_B, "103")
    link = tables.ProductIntegrationLink
    now = datetime.now(UTC)
    await stores.write(update(link).where(link.id == pushed).values(external_price=10.0, last_price_push_at=now))
    await stores.write(update(link).where(link.id == differing).values(external_price=12.5))

    report = await tasks._get_sync_status_report()

    del report["checked_at"]
    assert report == {
        "total_synced_products": 3,
        "recently_synced": 1,
        "stale_syncs": 2,
        "known_mismatches": 1,
        "sync_health_percent": 66.7,
    }
