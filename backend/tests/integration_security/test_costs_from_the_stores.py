"""
A product without a cost takes the one its store has noted, after a sync (BUG-1171, 2026-12-31).

The minimum margin counts only for a product with a cost. Shopify has a "Cost per item" for each variant,
WooCommerce a "Cost of goods" once the merchant has switched it on. The services and the database (SQLite)
are real, the stores are stand-ins; the locks are in tests/test_costs_beside_other_changes.py.
"""

import importlib
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from sqlmodel import select

pytestmark = pytest.mark.timeout(300)

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
WOO = "https://woo.example.com"
KEYS = "ck_key:cs_secret"


@pytest.fixture(scope="module")
def modules(real_application_modules):
    return SimpleNamespace(
        costs=importlib.import_module("services.integration.store_costs"),
        Cost=importlib.import_module("services.integration.schemas").ItemCost,
        base=importlib.import_module("services.integration.base").EcommerceService,
        shopify=importlib.import_module("services.integration.shopify_service").ShopifyService,
        woocommerce=importlib.import_module("services.integration.woocommerce_service").WooCommerceService,
        encrypt=importlib.import_module("core.encryption").encrypt_token,
        sync_tasks=importlib.import_module("workers.tasks.sync_tasks"),
    )


# ---------------------------------------------------------------------------
# What the stores are asked, and what of their answers counts
# ---------------------------------------------------------------------------


def woo_answers(network, ids, answer):
    """What the WooCommerce store answers when it is asked for the costs of these products."""
    network.resolve("woo.example.com")
    asked = f"include={'%2C'.join(map(str, ids))}&per_page=100&_fields=id%2Ccost_of_goods_sold"
    network.answer("GET", f"{WOO}/wp-json/wc/v3/products?{asked}", answer)


def variant(number, cost, currency="EUR"):
    unit_cost = None if cost is None else {"amount": cost, "currencyCode": currency}
    return {"id": f"gid://shopify/ProductVariant/{number}", "inventoryItem": {"unitCost": unit_cost}}


async def test_shopify_says_what_each_variant_costs(modules, network):
    noted = [
        variant(11, "4.10"),
        None,
        variant(13, None),
        variant(14, "0.0"),
        {"id": "gid://shopify/ProductVariant/15"},
    ]
    network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"data": {"nodes": noted}}))
    items = [("1", "11"), ("1", "12"), ("2", "13"), ("2", "14"), ("2", "15"), ("3", None)]

    costs = await modules.shopify().fetch_costs(f"https://{SHOP}", "shpat_token", items)

    assert costs == {("1", "11"): modules.Cost(Decimal("4.10"), "EUR")}
    (request,) = network.requests
    assert json.loads(request.content)["variables"] == {
        "ids": [f"gid://shopify/ProductVariant/{number}" for number in (11, 12, 13, 14, 15)]
    }


async def test_shopify_is_asked_for_250_variants_at_a_time(modules, network):
    def answer(request):
        ids = json.loads(request.content)["variables"]["ids"]
        return httpx.Response(200, json={"data": {"nodes": [variant(gid.rsplit("/", 1)[1], "2.00") for gid in ids]}})

    network.answer("POST", GRAPHQL_URL, answer)
    items = [("1", str(number)) for number in range(1, 531)]

    costs = await modules.shopify().fetch_costs(f"https://{SHOP}", "shpat_token", items)

    assert list(costs) == items
    assert [len(json.loads(request.content)["variables"]["ids"]) for request in network.requests] == [250, 250, 30]


async def test_what_shopify_refuses_is_raised(modules, network):
    refusal = {"message": "Access denied for unitCost field.", "extensions": {"code": "ACCESS_DENIED"}}
    network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"errors": [refusal]}))

    with pytest.raises(ValueError) as refused:
        await modules.shopify().fetch_costs(f"https://{SHOP}", "shpat_token", [("1", "11")])

    assert refused.value.codes == ("ACCESS_DENIED",)


async def test_woocommerce_says_what_each_product_costs(modules, network):
    products = [
        {"id": 1, "cost_of_goods_sold": {"values": [{"defined_value": 12.5}], "total_value": 12.5}},
        {"id": 2, "cost_of_goods_sold": {"values": [], "total_value": 0}},
        {"id": 3, "cost_of_goods_sold": None},
        {"id": 9, "cost_of_goods_sold": {"total_value": 3}},  # nobody asked for it
        "not a product",
    ]
    woo_answers(network, [1, 2, 3], httpx.Response(200, json=products))
    items = [("1", None), ("2", None), ("3", None), ("4", "41"), ("a-slug", None)]

    costs = await modules.woocommerce().fetch_costs(WOO, KEYS, items)

    assert costs == {("1", None): modules.Cost(Decimal("12.5"))}
    (request,) = network.requests
    assert request.headers["authorization"].startswith("Basic ")


async def test_a_woocommerce_store_with_the_feature_off_keeps_no_costs(modules, network):
    woo_answers(network, range(1, 101), httpx.Response(200, json=[{"id": 1}, {"id": 2}]))

    assert await modules.woocommerce().fetch_costs(WOO, KEYS, [(str(number), None) for number in range(1, 151)]) is None
    assert len(network.requests) == 1


async def test_a_page_of_products_that_are_gone_says_nothing_about_the_feature(modules, network):
    woo_answers(network, [1], httpx.Response(200, json=[]))

    assert await modules.woocommerce().fetch_costs(WOO, KEYS, [("1", None)]) == {}


async def test_a_platform_without_costs(modules):
    assert await modules.base.fetch_costs(Mock(), WOO, KEYS, [("1", None)]) is None


@pytest.mark.parametrize("amount", [None, "", "n/a", "NaN", "Infinity", "-1", 0, True, {}])
def test_what_is_no_cost(modules, amount):
    assert modules.Cost.noted(amount) is None or amount is True


# ---------------------------------------------------------------------------
# Which products take it
# ---------------------------------------------------------------------------


class Merchant:
    """A merchant's stores and products, and a stand-in for the client of a store."""

    def __init__(self, sessions, tables, modules, user_id):
        self.sessions, self.tables, self.modules, self.id = sessions, tables, modules, user_id
        self.asked: list[list[tuple]] = []
        self.noted: dict[tuple, tuple] = {}  # an item -> its amount, and currency
        self.answers = None  # called with each round, instead of `noted`

    async def add(self, row):
        async with self.sessions() as session:
            session.add(row)
            await session.commit()
        return row.id

    async def store(self, currency="EUR", *, platform="shopify", status="ACTIVE", url=f"https://{SHOP}"):
        return await self.add(
            self.tables.Integration(
                user_id=self.id,
                platform=self.tables.EcommercePlatform(platform),
                store_url=url,
                status=self.tables.IntegrationStatus[status],
                access_token_encrypted=self.modules.encrypt(KEYS),
                settings={"store_currency": currency} if currency else {},
            )
        )

    async def product(self, store, *variants, cost=None, linked=True, item=None):
        """A product with these variants (None: without any), and their items in the store (`item`: its id there)."""
        row = self.tables.Product(user_id=self.id, name="Mug", base_price=10, current_price=10, cost=cost)
        product_id = await self.add(row)
        for number in variants or (None,):
            link = self.tables.ProductIntegrationLink(
                product_id=product_id,
                integration_id=store,
                external_product_id=item or str(product_id),
                external_variant_id=number,
                sync_enabled=linked,
            )
            await self.add(link)
        return product_id

    async def cost_of(self, *product_ids) -> list:
        async with self.sessions() as session:
            rows = await session.execute(select(self.tables.Product.id, self.tables.Product.cost))
            costs = dict(rows.tuples().all())
        return [costs[product_id] for product_id in product_ids]

    async def fill(self, store) -> int:
        async with self.sessions() as session:

            async def fetch_costs(store_url, access_token, items):
                assert not session.in_transaction()  # no connection is held while the store answers
                self.asked.append(items)
                if self.answers is not None:
                    return await self.answers(items)
                return {item: self.modules.Cost(*self.noted[item]) for item in items if item in self.noted}

            integration = await session.get(self.tables.Integration, store)
            client = SimpleNamespace(fetch_costs=fetch_costs)
            return await self.modules.costs.fill_missing_costs(session, integration, "token", client)

    def note(self, product_id, variant, amount, currency="EUR"):
        self.noted[(str(product_id), variant)] = (Decimal(amount), currency)


@pytest.fixture
def merchant(session_factory, tables, modules, user_id):
    return Merchant(session_factory, tables, modules, user_id)


async def test_a_product_without_a_cost_takes_the_stores_and_no_other_does(merchant):
    store = await merchant.store()
    without, free, known = [await merchant.product(store, "1", cost=cost) for cost in (None, 0, 7)]
    off = await merchant.product(store, "1", linked=False)
    for product_id in (without, free, known, off):
        merchant.note(product_id, "1", "4.10")

    assert await merchant.fill(store) == 1

    assert await merchant.cost_of(without, free, known, off) == [Decimal("4.10"), 0, 7, None]
    assert merchant.asked == [[(str(without), "1")]]
    assert await merchant.fill(store) == 0
    assert len(merchant.asked) == 1  # nothing is missing any more: the store is not asked


async def test_the_highest_cost_of_its_variants_counts(merchant):
    store = await merchant.store()
    product = await merchant.product(store, "1", "2", "3")
    merchant.note(product, "1", "4.10")
    merchant.note(product, "2", "6.005")

    await merchant.fill(store)

    assert await merchant.cost_of(product) == [Decimal("6.01")]


@pytest.mark.parametrize("amount", ["0.004", "100000000"])
async def test_a_cost_the_column_cannot_hold_is_left_out(merchant, amount):
    store = await merchant.store()
    product = await merchant.product(store, "1")
    merchant.note(product, "1", amount)

    assert await merchant.fill(store) == 0
    assert await merchant.cost_of(product) == [None]


@pytest.mark.parametrize(
    ("sells_in", "noted_in", "cost"),
    [
        pytest.param("EUR", "EUR", Decimal("4.10"), id="the-same"),
        pytest.param("EUR", None, Decimal("4.10"), id="not-said-so-the-stores"),
        pytest.param("EUR", "USD", None, id="another"),
        pytest.param(None, None, None, id="nothing-known"),
        pytest.param(None, "EUR", None, id="the-prices-not-known"),
    ],
)
async def test_only_a_cost_in_the_currency_of_the_price(merchant, sells_in, noted_in, cost):
    store = await merchant.store(sells_in)
    product = await merchant.product(store, "1")
    merchant.note(product, "1", "4.10", noted_in)

    await merchant.fill(store)

    assert await merchant.cost_of(product) == [cost]


async def test_a_product_in_two_stores_that_sell_in_different_currencies_takes_none(merchant):
    store, other = await merchant.store(), await merchant.store("USD", url="https://another.myshopify.com")
    product = await merchant.product(store, "1")
    link = merchant.tables.ProductIntegrationLink(
        product_id=product, integration_id=other, external_product_id="1", external_variant_id="1"
    )
    await merchant.add(link)
    merchant.note(product, "1", "4.10")

    await merchant.fill(store)

    assert await merchant.cost_of(product) == [None]


async def test_a_round_asks_for_whole_products(merchant, monkeypatch):
    monkeypatch.setattr(merchant.modules.costs, "ITEMS_PER_ROUND", 4)
    store = await merchant.store()
    products = [await merchant.product(store, *map(str, range(size))) for size in (3, 3, 6, 1)]
    for product in products:
        merchant.note(product, "0", "4.10")

    assert await merchant.fill(store) == 4

    assert sorted(item for asked in merchant.asked for item in asked) == sorted(
        (str(product), str(number))
        for product, size in zip(products, (3, 3, 6, 1), strict=True)
        for number in range(size)
    )
    for asked in merchant.asked:
        assert len(asked) <= 4 or len({product for product, _ in asked}) == 1
    in_one_round = [{product for product, _ in asked} for asked in merchant.asked]
    assert sum(map(len, in_one_round)) == 4  # no product in two rounds


async def test_what_was_filled_stays_when_the_store_stops_answering(merchant, monkeypatch):
    monkeypatch.setattr(merchant.modules.costs, "ITEMS_PER_ROUND", 1)
    store = await merchant.store()
    products = [await merchant.product(store, "1") for _ in range(3)]

    async def answers(items):
        if len(merchant.asked) == 2:
            raise httpx.ReadTimeout("no answer")
        return {items[0]: merchant.modules.Cost(Decimal("4.10"), "EUR")}

    merchant.answers = answers
    with pytest.raises(httpx.ReadTimeout):
        await merchant.fill(store)

    assert sorted(await merchant.cost_of(*products), key=str) == [Decimal("4.10"), None, None]


async def test_a_store_that_keeps_no_costs_is_asked_once(merchant, monkeypatch):
    monkeypatch.setattr(merchant.modules.costs, "ITEMS_PER_ROUND", 1)
    store = await merchant.store()
    for _ in range(3):
        await merchant.product(store, "1")

    async def answers(items):
        return None

    merchant.answers = answers

    assert await merchant.fill(store) == 0
    assert len(merchant.asked) == 1


async def test_no_round_begins_after_its_time(merchant, monkeypatch):
    monkeypatch.setattr(merchant.modules.costs, "ITEMS_PER_ROUND", 1)
    clock = iter([0, 60, 120, 121])
    monkeypatch.setattr(merchant.modules.costs, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    store = await merchant.store()
    for _ in range(5):
        await merchant.product(store, "1")

    await merchant.fill(store)

    assert len(merchant.asked) == 2


async def test_a_cost_entered_while_the_store_answers_stays(merchant):
    store = await merchant.store()
    product = await merchant.product(store, "1")

    async def answers(items):
        async with merchant.sessions() as session:
            row = await session.get(merchant.tables.Product, product)
            row.cost = Decimal("9.00")
            await session.commit()
        return {items[0]: merchant.modules.Cost(Decimal("4.10"), "EUR")}

    merchant.answers = answers

    assert await merchant.fill(store) == 0
    assert await merchant.cost_of(product) == [Decimal("9.00")]


# ---------------------------------------------------------------------------
# The job after a sync
# ---------------------------------------------------------------------------


@pytest.fixture
def job(merchant, modules, monkeypatch):
    """Runs the job for a store; the lines it wrote are in `job.lines`."""
    monkeypatch.setattr(modules.sync_tasks, "get_task_session_maker", lambda: merchant.sessions)
    lines = []
    for level in ("info", "warning"):
        monkeypatch.setattr(
            modules.sync_tasks.logger, level, lambda text, _level=level, **more: lines.append((_level, text, more))
        )

    async def run(store):
        await modules.sync_tasks._fill_costs_from_store(str(store))

    run.lines = lines
    return run


async def test_the_job_fills_the_costs_of_a_store(merchant, job, network):
    store = await merchant.store()
    product = await merchant.product(store, "11")
    network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"data": {"nodes": [variant(11, "4.10")]}}))

    await job(store)

    assert await merchant.cost_of(product) == [Decimal("4.10")]
    ((level, _, more),) = job.lines
    assert (level, more["filled"]) == ("info", 1)


@pytest.mark.parametrize("status", ["DISCONNECTED", "PAUSED", "ERROR"])
async def test_the_job_asks_only_a_store_that_is_connected(merchant, job, network, status):
    store = await merchant.store(status=status)
    await merchant.product(store, "11")

    await job(store)

    assert network.requests == [] and job.lines == []


async def test_a_refusal_ends_the_job_and_changes_nothing_of_the_store(merchant, job, network, session_factory, tables):
    store = await merchant.store()
    product = await merchant.product(store, "11")
    refusal = {"message": "Access denied for unitCost field.", "extensions": {"code": "ACCESS_DENIED"}}
    network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"errors": [refusal]}))

    await job(store)

    assert await merchant.cost_of(product) == [None]
    async with session_factory() as session:
        row = await session.get(tables.Integration, store)
        assert (row.status, row.error_message) == (tables.IntegrationStatus.ACTIVE, None)
    ((level, _, more),) = job.lines
    assert (level, more["shopify_codes"]) == ("warning", "ACCESS_DENIED")
    assert "unitCost" not in str(job.lines)  # not the store's own words


async def test_a_store_that_does_not_answer_ends_the_job(merchant, job, network):
    store = await merchant.store(platform="woocommerce", url=WOO)
    await merchant.product(store, item="7")
    woo_answers(network, [7], httpx.ConnectError("refused by 10.0.0.1"))

    await job(store)

    ((level, _, more),) = job.lines
    assert (level, more["error_type"], more["shopify_codes"]) == ("warning", "ConnectError", None)
    assert "10.0.0.1" not in str(job.lines)


@pytest.mark.parametrize(
    ("result", "queued"),
    [
        ({"success": True, "mode": "single_pass"}, True),
        ({"success": False, "mode": "single_pass"}, False),
        ({"success": True, "mode": "parallel"}, False),  # its last step queues them
        ({"success": False}, False),
    ],
)
def test_a_sync_in_one_pass_queues_the_job_when_it_ended_well(modules, monkeypatch, result, queued):
    queue = Mock()
    monkeypatch.setattr(modules.sync_tasks.fill_costs_from_store, "apply_async", queue)
    monkeypatch.setattr(modules.sync_tasks, "_orchestrate_sync", Mock())
    monkeypatch.setattr(modules.sync_tasks, "run_async", lambda _: result)

    assert modules.sync_tasks.sync_integration_products("store", "user") == result

    assert queue.call_args_list == ([((), {"args": ["store"]})] if queued else [])


@pytest.mark.parametrize("success", [True, False])
def test_a_sync_in_chunks_queues_the_job_when_it_ended_well(modules, monkeypatch, success):
    queue = Mock()
    monkeypatch.setattr(modules.sync_tasks.fill_costs_from_store, "apply_async", queue)
    monkeypatch.setattr(modules.sync_tasks, "_mark_sync_complete", Mock())
    monkeypatch.setattr(modules.sync_tasks, "run_async", lambda _: {"success": success})

    modules.sync_tasks.sync_integration_products_complete([], "store", "user", 1)

    assert queue.call_count == success


def test_a_queue_that_is_down_does_not_undo_the_sync(modules, monkeypatch):
    warned = Mock()
    monkeypatch.setattr(modules.sync_tasks.logger, "warning", warned)
    monkeypatch.setattr(
        modules.sync_tasks.fill_costs_from_store, "apply_async", Mock(side_effect=OSError("redis:6379"))
    )
    monkeypatch.setattr(modules.sync_tasks, "_mark_sync_complete", Mock())
    monkeypatch.setattr(modules.sync_tasks, "run_async", lambda _: {"success": True})

    assert modules.sync_tasks.sync_integration_products_complete([], "store", "user", 1) == {"success": True}

    assert warned.call_args.kwargs == {"integration_id": "store", "error_type": "OSError"}
