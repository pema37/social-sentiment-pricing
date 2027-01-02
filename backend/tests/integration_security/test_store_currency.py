"""
The currency a store sells in, and which competitor prices are compared with its products
(BUG-625, 2026-12-23).

A sync notes the currency in the store's settings: Shopify says it with the products, WooCommerce is
asked for it. The half-hourly check asks a store that has none noted (BUG-1174). The services and the
database (SQLite) are real; the stores are stand-ins.
"""

import importlib
import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlmodel import SQLModel, select

pytestmark = pytest.mark.timeout(300)

ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes"
SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
WOO = "https://woo.example.com"
WOO_CURRENCY_URL = f"{WOO}/wp-json/wc/v3/data/currencies/current"
WOO_HEALTH_URL = f"{WOO}/wp-json/wc/v3/products?per_page=1"
UNLINKED = [["1", "2", "3"]]  # another entry of the settings, which has to stay


@pytest_asyncio.fixture
async def sqlite(sqlite):
    """conftest's database, with SAVEPOINTs that can be rolled back (see test_product_webhooks.py)."""
    names = (
        "price_history.PriceHistory",
        "competitor.Competitor",
        "competitor_price_history.CompetitorPriceHistory",
        "competitor_product.CompetitorProduct",
        "pricing_rule.PricingRule",
        "pricing_settings.PricingSettings",
        "price_recommendation.PriceRecommendation",
        "recommendation_outcome.RecommendationOutcome",
    )
    more = [getattr(importlib.import_module(f"models.{name.split('.')[0]}"), name.split(".")[1]) for name in names]

    def prepare(connection):
        SQLModel.metadata.create_all(connection, tables=[model.__table__ for model in more])
        connection.commit()
        connection.connection.dbapi_connection.isolation_level = None

    async with sqlite.engine.connect() as connection:
        await connection.run_sync(prepare)

    @event.listens_for(sqlite.engine.sync_engine, "begin")
    def _begin(connection):
        connection.exec_driver_sql("BEGIN")

    return sqlite


@pytest.fixture(scope="module")
def modules(real_application_modules):
    return SimpleNamespace(
        currency=importlib.import_module("services.integration.store_currency"),
        handler=importlib.import_module("services.integration.handlers.product_sync_handler"),
        schemas=importlib.import_module("services.integration.schemas"),
        products=importlib.import_module("services.integration.repositories.product_repo").ProductRepository,
        links=importlib.import_module("services.integration.repositories.link_repo").LinkRepository,
        shopify=importlib.import_module("services.integration.shopify_service").ShopifyService,
        woocommerce=importlib.import_module("services.integration.woocommerce_service").WooCommerceService,
        encrypt=importlib.import_module("core.encryption").encrypt_token,
    )


class Merchant:
    """A merchant's stores and products."""

    def __init__(self, *, sessions, tables, modules, user_id):
        self.sessions, self.tables, self.modules, self.id = sessions, tables, modules, user_id

    async def _add(self, row):
        async with self.sessions() as session:
            session.add(row)
            await session.commit()
        return row.id

    async def store(
        self, currency=None, *, platform="shopify", status="ACTIVE", url=f"https://{SHOP}", owner=None, synced=False
    ):
        settings = {"unlinked_items": UNLINKED}
        if currency:
            settings["store_currency"] = currency
        return await self._add(
            self.tables.Integration(
                user_id=owner or self.id,
                platform=self.tables.EcommercePlatform(platform),
                store_url=url,
                status=self.tables.IntegrationStatus[status],
                access_token_encrypted=self.modules.encrypt("ck_key:cs_secret"),
                settings=settings,
                last_sync_at=datetime.now(UTC) if synced else None,
            )
        )

    async def product(self, *stores, owner=None):
        """A product, linked to each of these stores."""
        product = self.tables.Product(user_id=owner or self.id, name="Mug", base_price=10, current_price=10)
        product_id = await self._add(product)
        for store in stores:
            await self._add(
                self.tables.ProductIntegrationLink(
                    product_id=product_id, integration_id=store, external_product_id=str(product_id)
                )
            )
        return product_id

    async def settings_of(self, store) -> dict:
        async with self.sessions() as session:
            row = await session.execute(
                select(self.tables.Integration.settings).where(self.tables.Integration.id == store)
            )
            return row.scalar_one()

    async def currencies(self, *product_ids) -> list:
        """What is known of each product's currency."""
        async with self.sessions() as session:
            known = await self.modules.currency.product_currencies(session, product_ids)
        return [known.get(product_id) for product_id in product_ids]

    async def sync(self, store, *pages, chunk=False):
        """A page of a large store's sync (`chunk`), or a whole sync of the store's stand-in."""
        async with self.sessions() as session:
            handler = self.modules.handler.ProductSyncHandler(
                session, self.modules.products(session), self.modules.links(session)
            )
            integration = await session.get(self.tables.Integration, store)
            if chunk:
                await handler.upsert_products(integration, pages[0])
            else:
                await handler.sync_all_products(integration, "full")
            await session.commit()

    def item(self, currency=None, item_id="7"):
        return self.modules.schemas.ExternalProduct(id=item_id, title="Mug", price=10.0, sku=item_id, currency=currency)


@pytest.fixture
def merchant(sqlite, session_factory, tables, modules, user_id):
    return Merchant(sessions=session_factory, tables=tables, modules=modules, user_id=user_id)


@pytest.mark.parametrize(
    ("value", "code"),
    [
        ("USD", "USD"),
        (" eur ", "EUR"),
        ("", None),
        (None, None),
        ("US", None),
        ("Dollar", None),
        ("€", None),
        (12, None),
    ],
)
def test_a_currency_code(modules, value, code):
    assert modules.currency.currency_code(value) == code


# ---------------------------------------------------------------------------
# Noting it
# ---------------------------------------------------------------------------


async def test_a_page_of_a_sync_notes_the_currency_once(merchant, sqlite):
    store = await merchant.store()

    await merchant.sync(store, [merchant.item("CAD")], chunk=True)

    noted = {"unlinked_items": UNLINKED, "store_currency": "CAD"}
    assert await merchant.settings_of(store) == noted

    sqlite.statements.clear()
    await merchant.sync(store, [merchant.item("CAD")], chunk=True)
    assert not [statement for statement in sqlite.statements if statement.startswith("UPDATE integrations")]

    await merchant.sync(store, [merchant.item("EUR")], chunk=True)
    assert await merchant.settings_of(store) == {**noted, "store_currency": "EUR"}


@pytest.mark.parametrize(
    ("synced_before", "noted", "code", "expected"),
    [
        # A store synced while nobody asked for currencies: "USD" was stored for every price
        (True, None, "CAD", ["", "", "EUR"]),
        # Its own dollars can stay; so can what was read since the currency is noted, or by a new store
        (True, None, "USD", ["USD", "", "EUR"]),
        (True, "EUR", "CAD", ["USD", "", "EUR"]),
        (False, None, "CAD", ["USD", "", "EUR"]),
    ],
)
async def test_the_dollars_that_were_only_assumed_are_not_known_again(
    merchant, competitor_price, sqlite, synced_before, noted, code, expected
):
    store = await merchant.store(noted, synced=synced_before)
    own, foreign = await merchant.product(), await merchant.product(owner=uuid4())
    for product, price, currency in ((own, 1, "USD"), (own, 2, ""), (own, 3, "EUR"), (foreign, 4, "USD")):
        await competitor_price(product, price, currency)

    await merchant.sync(store, [merchant.item(code)], chunk=True)

    row = importlib.import_module("models.competitor_product").CompetitorProduct
    async with merchant.sessions() as session:
        rows = (await session.execute(select(row.currency).order_by(row.current_price))).scalars().all()
    assert rows == [*expected, "USD"]


async def test_a_page_that_does_not_say_it_keeps_what_was_noted(merchant):
    store = await merchant.store("CAD")

    for currency in (None, "$"):
        await merchant.sync(store, [merchant.item(currency)], chunk=True)

    assert (await merchant.settings_of(store))["store_currency"] == "CAD"


async def test_a_woocommerce_sync_asks_for_the_currency(merchant, network, monkeypatch, modules):
    store = await merchant.store(platform="woocommerce", url=WOO)
    client = modules.woocommerce()
    page = modules.schemas.ProductSyncResult(success=True, products=[merchant.item()])
    monkeypatch.setattr(client, "fetch_products", lambda **_: _answer(page))
    monkeypatch.setitem(modules.handler.ProductSyncHandler._services, "woocommerce", client)
    network.resolve("woo.example.com")
    network.answer("GET", WOO_CURRENCY_URL, httpx.Response(200, json={"code": "GBP", "symbol": "&pound;"}))

    await merchant.sync(store)

    assert (await merchant.settings_of(store))["store_currency"] == "GBP"
    [request] = network.requests
    assert request.headers["authorization"].startswith("Basic ")


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(403, json={"code": "woocommerce_rest_cannot_view"}),
        httpx.ConnectError("no"),
        httpx.Response(200, json=[]),
    ],
    ids=["refused", "unreachable", "unreadable"],
)
async def test_a_woocommerce_store_that_does_not_say_it_is_synced_all_the_same(
    merchant, network, monkeypatch, modules, answer
):
    store = await merchant.store("GBP", platform="woocommerce", url=WOO)
    client = modules.woocommerce()
    page = modules.schemas.ProductSyncResult(success=True, products=[merchant.item()])
    monkeypatch.setattr(client, "fetch_products", lambda **_: _answer(page))
    monkeypatch.setitem(modules.handler.ProductSyncHandler._services, "woocommerce", client)
    network.resolve("woo.example.com")
    network.answer("GET", WOO_CURRENCY_URL, answer)

    await merchant.sync(store)

    assert (await merchant.settings_of(store))["store_currency"] == "GBP"
    async with merchant.sessions() as session:
        links = (await session.execute(select(merchant.tables.ProductIntegrationLink))).scalars().all()
    assert [link.external_product_id for link in links] == ["7"]


async def _answer(value):
    return value


async def test_shopify_says_it_with_the_products(network, modules):
    node = {
        "id": "gid://shopify/Product/7",
        "title": "Mug",
        "variants": {
            "edges": [{"node": {"id": "gid://shopify/ProductVariant/70", "title": "Default", "price": "10.00"}}]
        },
    }
    products = {"edges": [{"node": node, "cursor": "c"}], "pageInfo": {"hasNextPage": False}}
    said = []
    for shop in ({"shop": {"currencyCode": "CAD"}}, {"shop": None}, {}):
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"data": {**shop, "products": products}}))
        result = await modules.shopify().fetch_products(SHOP, "shpat_token")
        said += [product.currency for product in result.products]

    assert said == ["CAD", None, None]
    assert b"shop { currencyCode }" in network.requests[0].content


class TestTheHalfHourlyCheck:
    """It asks a healthy store that has no currency noted, as one that was last synced before 2026-12-23."""

    @pytest.fixture
    def check(self, session_factory, monkeypatch):
        jobs = importlib.import_module("workers.tasks.sync_verification_tasks")
        monkeypatch.setattr(jobs, "get_task_session_maker", lambda: session_factory)
        return jobs._check_all_integration_health

    @pytest.fixture
    def asked(self, network):
        """asked(shop): what the Shopify store was asked; it answers with `shop`."""
        questions = []

        def answer_with(shop, name=None):
            def answer(request):
                questions.append(json.loads(request.content)["query"])
                about_the_currency = "currencyCode" in questions[-1]
                return httpx.Response(200, json={"data": {"shop": shop if about_the_currency else name}})

            network.answer("POST", GRAPHQL_URL, answer)
            return questions

        return answer_with

    async def test_notes_it_once(self, merchant, competitor_price, check, asked):
        """The dollars that were only assumed go with it, as with a sync."""
        store = await merchant.store(synced=True)
        for price, currency in ((1, "USD"), (2, "EUR")):
            await competitor_price(await merchant.product(store), price, currency)
        questions = asked({"currencyCode": "CAD"})

        await check()
        await check()

        assert questions == ["{ shop { name } }", "{ shop { currencyCode } }", "{ shop { name } }"]
        assert await merchant.settings_of(store) == {"unlinked_items": UNLINKED, "store_currency": "CAD"}
        row = importlib.import_module("models.competitor_product").CompetitorProduct
        async with merchant.sessions() as session:
            rows = (await session.execute(select(row.currency).order_by(row.current_price))).scalars().all()
        assert rows == ["", "EUR"]

    async def test_asks_a_woocommerce_store_too(self, merchant, network, check):
        store = await merchant.store(platform="woocommerce", url=WOO, synced=True)
        network.resolve("woo.example.com")
        network.answer("GET", WOO_HEALTH_URL, httpx.Response(200, json=[]))
        network.answer("GET", WOO_CURRENCY_URL, httpx.Response(200, json={"code": "GBP"}))

        await check()

        assert (await merchant.settings_of(store))["store_currency"] == "GBP"

    @pytest.mark.parametrize("shop", [None, {}, {"currencyCode": None}, {"currencyCode": "dollars"}, "a shop"])
    async def test_a_store_that_does_not_say_it_is_healthy_all_the_same(self, merchant, check, asked, shop):
        store = await merchant.store(synced=True)
        questions = asked(shop)

        report = await check()
        await check()

        assert (report["healthy"], report["errors"], len(report["details"])) == (1, 0, 1)
        assert await merchant.settings_of(store) == {"unlinked_items": UNLINKED}
        assert len(questions) == 4  # asked again the next time

    async def test_a_refusal_costs_no_other_store_its_check(self, merchant, network, check, asked):
        """Keys whose user cannot manage the shop may not read its currency; the next store is asked all the same."""
        silent = await merchant.store(platform="woocommerce", url=WOO, synced=True)
        store = await merchant.store(synced=True)
        network.resolve("woo.example.com")
        network.answer("GET", WOO_HEALTH_URL, httpx.Response(200, json=[]))
        network.answer("GET", WOO_CURRENCY_URL, httpx.Response(403, json={"code": "woocommerce_rest_cannot_view"}))
        asked({"currencyCode": "CAD"})

        report = await check()

        assert (report["healthy"], report["errors"]) == (2, 0)
        assert await merchant.settings_of(silent) == {"unlinked_items": UNLINKED}
        assert (await merchant.settings_of(store))["store_currency"] == "CAD"

    async def test_a_store_that_is_not_healthy_is_not_asked(self, merchant, network, check):
        store = await merchant.store(synced=True)
        network.answer("POST", GRAPHQL_URL, httpx.Response(401, json={"errors": "[API] Invalid API key"}))

        await check()

        assert len(network.requests) == 1
        assert await merchant.settings_of(store) == {"unlinked_items": UNLINKED}


# ---------------------------------------------------------------------------
# Reading it
# ---------------------------------------------------------------------------


async def test_a_product_has_the_currency_of_its_stores(merchant):
    cad, eur = await merchant.store("CAD"), await merchant.store("EUR", platform="woocommerce", url=WOO)
    unknown = await merchant.store(url="https://new.myshopify.com")

    in_cad, in_eur = await merchant.product(cad), await merchant.product(eur, unknown)
    in_both, nowhere = await merchant.product(cad, eur), await merchant.product()

    assert await merchant.currencies(in_cad, in_eur, in_both, nowhere) == ["CAD", "EUR", None, None]


async def test_a_product_without_a_link_has_the_currency_of_all_the_stores(merchant):
    cad, gone = await merchant.store("CAD"), await merchant.store("EUR", status="DISCONNECTED", url=WOO)
    await merchant.store("CAD", status="PAUSED", url="https://second.myshopify.com")
    other = uuid4()
    await merchant.store("JPY", owner=other, url="https://foreign.myshopify.com")

    products = [await merchant.product(), await merchant.product(cad)]
    products += [await merchant.product(owner=other), await merchant.product(owner=uuid4())]

    assert await merchant.currencies(*products) == ["CAD", "CAD", "JPY", None]
    # The price of a product of the disconnected store is still in that store's currency (2026-12-24)
    assert await merchant.currencies(await merchant.product(gone), await merchant.product(gone, cad)) == ["EUR", "CAD"]


async def test_a_product_of_a_store_that_has_not_said_it_has_no_other_stores_currency(merchant):
    await merchant.store("CAD")
    silent = await merchant.store(url="https://new.myshopify.com")

    assert await merchant.currencies(await merchant.product(silent), await merchant.product()) == [None, "CAD"]


async def test_without_a_noted_currency_nothing_is_known(merchant):
    product = await merchant.product(await merchant.store())

    assert await merchant.currencies(product) == [None]
    assert await merchant.currencies() == []


async def test_only_prices_in_another_currency_are_left_out(merchant, modules):
    in_cad = await merchant.product(await merchant.store("CAD"))
    prices = [
        SimpleNamespace(product_id=in_cad, currency=currency) for currency in ("CAD", "USD", "", "cad", "EUR", None)
    ]

    async with merchant.sessions() as session:
        kept = await modules.currency.comparable_prices(session, prices)
        none = await modules.currency.comparable_prices(session, [])

    assert [price.currency for price in kept] == ["CAD", "", "cad", None]
    assert none == []


# ---------------------------------------------------------------------------
# The comparisons
# ---------------------------------------------------------------------------


def _routes(name):
    spec = importlib.util.spec_from_file_location(
        f"store_currency_{name.replace('/', '_')}_routes", ROUTES / f"{name}.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # pydantic looks up the module of PaginatedResponse[...]
    try:
        spec.loader.exec_module(module)
    finally:
        del sys.modules[spec.name]
    return module


@pytest.fixture(scope="module")
def analysis(real_application_modules):
    return _routes("competitors/analysis")


@pytest.fixture(scope="module")
def competitor_products(real_application_modules):
    return _routes("competitors/products")


@pytest.fixture(scope="module")
def generation(real_application_modules):
    return _routes("pricing/_generation_endpoints")


@pytest.fixture
def competitor_price(merchant):
    async def add(product_id, price, currency):
        competitor = importlib.import_module("models.competitor").Competitor
        link = importlib.import_module("models.competitor_product").CompetitorProduct
        shop = await merchant._add(
            competitor(user_id=merchant.id, name=f"Shop {price}", website="https://shop.example")
        )
        await merchant._add(
            link(
                product_id=product_id,
                competitor_id=shop,
                competitor_product_name="Mug",
                competitor_product_url=f"https://shop.example/{price}",
                current_price=Decimal(price),
                currency=currency,
            )
        )

    return add


async def compared(make_app, analysis, merchant, product) -> tuple:
    client = make_app(analysis, session=merchant.sessions, user=SimpleNamespace(id=merchant.id))
    response = await client.get(f"/api/v1/integrations/compare/{product}")
    assert response.status_code == 200, response.text
    body = response.json()
    prices = [Decimal(price["price"]) for price in body["competitor_prices"]]
    return sorted(prices), body["your_position"], body["recommendation"]


async def test_the_comparison_leaves_out_prices_in_another_currency(make_app, analysis, merchant, competitor_price):
    product = await merchant.product(await merchant.store("CAD"))  # its price is 10
    for price, currency in (("9.00", "EUR"), ("12.00", "CAD"), ("8.00", "USD")):
        await competitor_price(product, price, currency)

    prices, position, text = await compared(make_app, analysis, merchant, product)

    assert (prices, position) == ([12], "lowest")
    assert text.endswith(" 2 of 3 competitor prices left out: they are in another currency than your store (EUR, USD).")


async def test_the_comparison_says_why_there_is_nothing_to_compare(make_app, analysis, merchant, competitor_price):
    product = await merchant.product(await merchant.store("CAD"))
    nothing = await compared(make_app, analysis, merchant, product)
    await competitor_price(product, "9.00", "EUR")

    assert nothing == ([], "no_data", "Add competitor product links to enable price comparison.")
    assert await compared(make_app, analysis, merchant, product) == (
        [],
        "no_data",
        "1 of 1 competitor prices left out: they are in another currency than your store (EUR).",
    )


async def test_without_a_known_currency_all_prices_are_compared(make_app, analysis, merchant, competitor_price):
    product = await merchant.product(await merchant.store())
    for price, currency in (("9.00", "EUR"), ("12.00", "USD")):
        await competitor_price(product, price, currency)

    assert await compared(make_app, analysis, merchant, product) == (
        [9, 12],
        "middle",
        "Competitively positioned. Monitor for competitor changes.",
    )


async def test_the_audit_counts_no_price_in_another_currency(merchant, competitor_price):
    product = await merchant.product(await merchant.store("CAD"))
    await competitor_price(product, "9.00", "EUR")
    now = datetime.now(UTC)

    async with merchant.sessions() as session:
        service = importlib.import_module("services.retrospective_audit_service").RetrospectiveAuditService
        audit = service(session, merchant.id)
        row = await session.get(merchant.tables.Product, product)
        assert await audit._audit_single_product(row, now - timedelta(days=30), now, 1) is None


async def test_the_competitor_products_say_the_stores_currency(
    make_app, competitor_products, merchant, competitor_price
):
    in_cad, unknown = await merchant.product(await merchant.store("CAD")), await merchant.product(owner=uuid4())
    for price, currency in (("8.00", "CAD"), ("9.00", "EUR")):
        await competitor_price(in_cad, price, currency)
    await competitor_price(unknown, "7.00", "EUR")  # another merchant's
    client = make_app(competitor_products, session=merchant.sessions, user=SimpleNamespace(id=merchant.id))

    listed = (await client.get("/api/v1/integrations/products/")).json()["items"]
    details = [(await client.get(f"/api/v1/integrations/products/{item['id']}")).json() for item in listed]

    assert sorted((item["currency"], item["store_currency"]) for item in listed) == [("CAD", "CAD"), ("EUR", "CAD")]
    differences = {item["currency"]: (item["store_currency"], item["price_difference"]) for item in details}
    assert differences == {"CAD": ("CAD", "2.00"), "EUR": ("CAD", None)}


async def test_the_list_says_which_product_each_one_is_linked_to(
    make_app, competitor_products, merchant, competitor_price
):
    """BUG-1157: the page of a competitor shows the list, and could not say which of your products it is about."""
    mug, bowl = await merchant.product(), await merchant.product()
    async with merchant.sessions() as session:
        row = await session.get(merchant.tables.Product, bowl)
        row.name, row.current_price = "Bowl", Decimal("24.50")
        session.add(row)
        await session.commit()
    for product, price in ((mug, "8.00"), (bowl, "20.00")):
        await competitor_price(product, price, "")
    client = make_app(competitor_products, session=merchant.sessions, user=SimpleNamespace(id=merchant.id))

    answer = (await client.get("/api/v1/integrations/products/")).json()

    fields = ("current_price", "your_product_name", "your_current_price")
    assert sorted(tuple(item[field] for field in fields) for item in answer["items"]) == [
        ("20.00", "Bowl", "24.50"),
        ("8.00", "Mug", "10.00"),
    ]
    assert answer["total"] == 2


async def test_a_recommendation_reads_no_price_in_another_currency(merchant, competitor_price):
    product = await merchant.product(await merchant.store("CAD"))
    for price, currency in (("8.00", "CAD"), ("9.00", "EUR")):
        await competitor_price(product, price, currency)

    async with merchant.sessions() as session:
        signals = importlib.import_module("services.pricing.signal_processor").SignalProcessor(session)
        prices = await signals._get_competitor_prices(product)

    assert list(prices.values()) == [Decimal("8.00")]


async def test_a_products_price_suggestion_reads_no_price_in_another_currency(merchant, competitor_price):
    product = await merchant.product(await merchant.store("CAD"))
    for price, currency in (("8.00", "CAD"), ("9.00", "EUR")):
        await competitor_price(product, price, currency)

    async with merchant.sessions() as session:
        service = importlib.import_module("services.products.product_service").ProductService(session)
        prices = await service._fetch_competitor_prices(product)

    assert [found.competitor_price for found in prices] == [Decimal("8.00")]


async def test_the_trend_analysis_gives_the_model_no_price_in_another_currency(merchant, competitor_price):
    product = await merchant.product(await merchant.store("CAD"))
    for price, currency in (("7.00", ""), ("8.00", "CAD"), ("9.00", "EUR")):
        await competitor_price(product, price, currency)

    async with merchant.sessions() as session:
        collector = importlib.import_module("services.ai_trend_analysis.data_collector").DataCollector(session)
        prices = await collector.get_competitor_data(str(merchant.id), [str(product)])

    assert sorted((price["competitor_price"], price["currency"]) for price in prices) == [(7.0, ""), (8.0, "CAD")]


# ---------------------------------------------------------------------------
# A currency that nobody has read (review of 2026-12-24)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def matching(real_application_modules):
    return _routes("competitors/matching")


def search_result(snippet):
    """What Google's search API makes of a page's snippet."""
    google = importlib.import_module("services.competitor_matching.providers.google_custom")
    item = {"title": "Mug", "link": "https://shop.example/mug", "snippet": snippet}
    [found] = google.GoogleCustomSearchProvider(api_key="k", search_engine_id="cx")._parse_results({"items": [item]})
    found.merchant, found.merchant_domain, found.confidence_score = "Shop", "shop.example", 0.95
    return found


@pytest.fixture
def tracked(merchant, matching, monkeypatch):
    """The tracked price of a product after a search that found these snippets, one search each."""
    monkeypatch.setattr(importlib.import_module("db.session"), "async_session", merchant.sessions)
    row = importlib.import_module("models.competitor_product").CompetitorProduct

    async def after(product, *snippets):
        for snippet in snippets:
            await matching._auto_link_competitors(merchant.id, product, [search_result(snippet)], 0.5)
        async with merchant.sessions() as session:
            [price] = (await session.execute(select(row).where(row.product_id == product))).scalars().all()
        return price

    return after


@pytest.mark.parametrize(
    ("own", "snippet"),
    [
        ("CAD", "Our mug, $49.99 with free shipping"),
        ("JPY", "Mug ¥2,980 tax in"),
        ("SEK", "Mugg 299 kr"),
        ("USD", "Mug, 6 Ft $8.99"),
    ],
)
async def test_a_found_price_that_does_not_say_its_currency_is_compared(merchant, modules, tracked, own, snippet):
    product = await merchant.product(await merchant.store(own))

    price = await tracked(product, snippet)

    assert price.currency == ""
    async with merchant.sessions() as session:
        assert len(await modules.currency.comparable_prices(session, [price])) == 1


async def test_a_search_for_a_product_answers_with_its_currency(merchant, matching, monkeypatch):
    product, other = await merchant.product(await merchant.store("CAD")), uuid4()
    foreign = await merchant.product(
        await merchant.store("JPY", owner=other, url="https://foreign.myshopify.com"), owner=other
    )
    service = importlib.import_module("services.competitor_matching.schemas")
    found = service.MatchSearchResponse(status=service.MatchStatus.SUCCESS, products=[search_result("€30.00")])
    search = AsyncMock(return_value=found)
    monkeypatch.setattr(matching.competitor_matching_service, "find_competitors", search)

    async def answer(product_id):
        request = matching.CompetitorSearchRequest(product_name="Mug", product_id=product_id)
        async with merchant.sessions() as session:
            return await matching.search_competitors(request, SimpleNamespace(id=merchant.id), session)

    said = await answer(product)
    assert (said.our_currency, said.products[0].currency) == ("CAD", "EUR")
    # Another merchant's product says nothing, not even that it exists; nor does a search without one
    assert [(await answer(asked)).our_currency for asked in (foreign, uuid4(), None)] == [None, None, None]
    # The providers look where that currency is paid (BUG-685)
    assert [call.kwargs["our_currency"] for call in search.await_args_list] == ["CAD", None, None, None]


async def test_the_searches_for_products_look_where_their_currency_is_paid(merchant, matching, monkeypatch):
    """BUG-685: every search looked in the United States."""
    in_cad, in_gbp = [await merchant.product(await merchant.store(code)) for code in ("CAD", "GBP")]
    service = importlib.import_module("services.competitor_matching.schemas")
    search = AsyncMock(return_value=service.MatchSearchResponse(status=service.MatchStatus.SUCCESS))
    monkeypatch.setattr(matching.competitor_matching_service, "find_competitors", search)
    user, tasks = SimpleNamespace(id=merchant.id), importlib.import_module("fastapi").BackgroundTasks()

    async with merchant.sessions() as session:
        one = await matching.match_product(matching.ProductMatchRequest(product_id=in_cad), tasks, user, session)
    async with merchant.sessions() as session:
        both = matching.BulkMatchRequest(product_ids=[in_cad, in_gbp])
        await matching.bulk_match_products(both, tasks, user, session)

    assert one.our_currency == "CAD"
    first, *rest = [call.kwargs["our_currency"] for call in search.await_args_list]
    assert (first, sorted(rest)) == ("CAD", ["CAD", "GBP"])


async def test_a_search_changes_the_currency_only_when_it_names_one(merchant, tracked):
    product = await merchant.product(await merchant.store("CAD"))

    said = [
        (price.current_price, price.currency)
        for snippets in (["C$49.99"], ["now $45.00"], ["only €30.00"])
        if (price := await tracked(product, *snippets))
    ]

    assert said == [(Decimal("49.99"), "CAD"), (Decimal("45.00"), "CAD"), (Decimal("30.00"), "EUR")]


@pytest.mark.parametrize(("own", "said"), [("CAD", 1), (None, 0)])
async def test_the_diagnosis_names_a_price_in_another_currency(
    make_app, generation, merchant, competitor_price, monkeypatch, own, said
):
    # The diagnosis starts as a generation does: it reads the product's price from its store.
    price_sync = importlib.import_module("services.pricing.price_sync_service").PriceSyncService
    monkeypatch.setattr(price_sync, "get_live_price", AsyncMock(return_value=None))
    product = await merchant.product(await merchant.store(own))
    for price, currency in (("8.00", "CAD"), ("9.00", "EUR")):
        await competitor_price(product, price, currency)
    client = make_app(generation, session=merchant.sessions, user=SimpleNamespace(id=merchant.id))

    diagnosis = (await client.get(f"/api/v1/integrations/recommendations/diagnose/{product}")).json()

    foreign = [issue for issue in diagnosis["issues"] if issue.startswith("COMPETITOR_PRICE_IN_ANOTHER_CURRENCY")]
    assert (
        foreign
        == [
            "COMPETITOR_PRICE_IN_ANOTHER_CURRENCY: Competitor 'Shop 9.00' sells in EUR and your store in CAD, "
            "so this price is not used"
        ][:said]
    )


async def test_the_hourly_check_sees_no_difference_between_two_currencies(merchant, competitor_price, monkeypatch):
    tasks = importlib.import_module("workers.tasks.pricing_tasks")
    queued = MagicMock()
    monkeypatch.setattr(tasks, "get_task_session_maker", lambda: merchant.sessions)
    monkeypatch.setattr(tasks.generate_recommendation_for_product, "delay", queued)
    await merchant._add(merchant.tables.User(id=merchant.id, email="merchant@example.com", hashed_password="x"))
    store = await merchant.store("CAD")
    in_euros, in_dollars = await merchant.product(store), await merchant.product(store)
    await competitor_price(in_euros, "7.00", "EUR")
    await competitor_price(in_dollars, "8.00", "CAD")

    await tasks._check_competitor_prices()

    assert [call.args[0] for call in queued.call_args_list] == [str(in_dollars)]


# ---------------------------------------------------------------------------
# The merchant's own prices name their currency (BUG-687, 2026-12-31)
# ---------------------------------------------------------------------------


@pytest.fixture
def client_of(make_app, merchant):
    def client(name, **replaced):
        routes = _routes(name)
        for attribute, value in replaced.items():
            setattr(routes, attribute, value)
        return make_app(routes, session=merchant.sessions, user=SimpleNamespace(id=merchant.id))

    return client


@pytest_asyncio.fixture
async def in_cad_and_gbp(merchant):
    """A product in Canadian dollars and one in pounds."""
    shops = (("CAD", f"https://{SHOP}"), ("GBP", "https://second.myshopify.com"))
    return [await merchant.product(await merchant.store(code, url=url)) for code, url in shops]


async def test_a_products_answer_names_the_currency_of_its_prices(client_of, merchant, in_cad_and_gbp):
    in_cad, in_gbp = in_cad_and_gbp
    without_a_link = await merchant.product()
    client, url = client_of("products"), "/api/v1/integrations/products"

    listed = (await client.get(url)).json()["items"]
    one = (await client.get(f"{url}/{in_gbp}")).json()
    edited = (await client.patch(f"{url}/{in_cad}", json={"name": "Cup"})).json()

    assert {item["id"]: item["currency"] for item in listed} == {
        str(in_cad): "CAD",
        str(in_gbp): "GBP",
        str(without_a_link): None,
    }
    assert (one["currency"], edited["currency"], edited["name"]) == ("GBP", "CAD", "Cup")


async def test_the_model_explains_a_price_in_the_products_currency(client_of, in_cad_and_gbp, monkeypatch):
    explain = AsyncMock(return_value={"explanation": "Two shops sell it for less.", "ai_generated": True})
    generator = importlib.import_module("services.ai_generator").ai_generator
    monkeypatch.setattr(generator, "is_available", lambda: True)
    monkeypatch.setattr(generator, "generate_pricing_explanation", explain)
    client = client_of("products", grant_ai_calls=lambda _user_id: 1)

    answer = await client.get(f"/api/v1/integrations/products/{in_cad_and_gbp[0]}/price-suggestion?use_ai=true")

    assert answer.json()["reasoning"] == "Two shops sell it for less."
    assert explain.await_args.kwargs["currency"] == "CAD"


@pytest.mark.parametrize("by_rule", [True, False])
async def test_a_recommendation_names_the_currency_of_its_prices(merchant, competitor_price, by_rule):
    product = await merchant.product(await merchant.store("CAD"))
    await competitor_price(product, "8.00", "CAD")
    if by_rule:
        rules = importlib.import_module("models.pricing_rule")
        await merchant._add(
            rules.PricingRule(
                user_id=merchant.id,
                name="Undercut",
                applies_to_all_products=True,
                rule_type=rules.RuleType.COMPETITOR_RELATIVE,
                action=rules.RuleAction.UNDERCUT_COMPETITOR,
                action_value=Decimal("5"),
                max_change_percent=Decimal("50"),
            )
        )
    recommendations = importlib.import_module("services.pricing.recommendation_service").RecommendationService
    answer = importlib.import_module("schemas.pricing").PriceRecommendationResponse

    async with merchant.sessions() as session:
        service = recommendations(session)
        service.price_sync.sync_product_price = AsyncMock(return_value=False)
        service._try_ie_recommendation = AsyncMock(return_value=None)
        row = await session.get(merchant.tables.Product, product)
        made = await service.generate_recommendation(row, merchant.id, apply_automatically=False)
        named = answer.model_validate(made)
        made.factors = {name: value for name, value in made.factors.items() if name != "currency"}
        from_before = answer.model_validate(made)

    assert (made.triggered_rule_id is not None) is by_rule
    assert (named.currency, from_before.currency) == ("CAD", None)
    assert "10.00 CAD" in made.reasoning and "8.00 CAD" in made.reasoning
    assert "$" not in made.reasoning


async def test_an_outcome_names_the_currency_of_its_prices(client_of, merchant, in_cad_and_gbp):
    recommendation = importlib.import_module("models.price_recommendation").PriceRecommendation
    outcome = importlib.import_module("models.recommendation_outcome").RecommendationOutcome
    ids = []
    for product in in_cad_and_gbp:
        made = await merchant._add(
            recommendation(
                user_id=merchant.id,
                product_id=product,
                current_price=Decimal("10"),
                recommended_price=Decimal("9"),
                change_percent=Decimal("-10"),
                confidence_score=Decimal("0.7"),
                reasoning="Two shops sell it for less.",
                valid_until=datetime.now(UTC) + timedelta(days=1),
            )
        )
        ids.append(
            await merchant._add(
                outcome(
                    user_id=merchant.id,
                    recommendation_id=made,
                    product_id=product,
                    price_before=Decimal("10"),
                    price_after=Decimal("9"),
                    price_change_percent=Decimal("-10"),
                    original_confidence=Decimal("0.7"),
                    price_applied_at=datetime.now(UTC),
                )
            )
        )
    client = client_of("pricing/outcomes")

    listed = (await client.get("/api/v1/integrations/")).json()["items"]
    one = (await client.get(f"/api/v1/integrations/{ids[1]}")).json()

    assert {item["id"]: item["currency"] for item in listed} == {str(ids[0]): "CAD", str(ids[1]): "GBP"}
    assert (one["id"], one["currency"]) == (str(ids[1]), "GBP")


async def test_an_audit_adds_up_the_products_of_one_currency(merchant, in_cad_and_gbp, competitor_price):
    module = importlib.import_module("services.retrospective_audit_service")
    request = importlib.import_module("schemas.retrospective_audit").AuditRequest
    in_cad, in_gbp = in_cad_and_gbp
    await competitor_price(in_cad, "8.00", "CAD")
    await competitor_price(in_gbp, "8.00", "GBP")

    class TextId(str):
        """The user's id as the audit's routes give it: SQLite takes no plain text for it."""

        hex = property(lambda text: UUID(text).hex)

    async with merchant.sessions() as session:
        service = module.RetrospectiveAuditService(session, TextId(merchant.id))
        audits = [await service.generate_audit(request(product_ids=ids)) for ids in ([in_gbp], [in_cad, in_gbp])]

    for audit, currency, left_out in zip(audits, ("GBP", "CAD"), (0, 1), strict=True):
        its_own = next(sku for sku in audit.sku_results if sku.currency == currency)
        summary = audit.summary
        assert (summary.currency, summary.products_in_other_currencies) == (currency, left_out)
        assert summary.total_products_analyzed == 1
        assert summary.total_estimated_impact == its_own.total_estimated_impact > 0
    assert {sku.product_id: sku.currency for sku in audits[1].sku_results} == {in_cad: "CAD", in_gbp: "GBP"}


async def test_a_store_names_the_currency_it_sells_in(client_of, merchant):
    ids = [await merchant.store("CAD"), await merchant.store(url="https://new.myshopify.com")]
    client = client_of("integrations/crud")

    listed = (await client.get("/api/v1/integrations/")).json()["integrations"]
    one = (await client.get(f"/api/v1/integrations/{ids[0]}")).json()

    assert {store["id"]: store["currency"] for store in listed} == {str(ids[0]): "CAD", str(ids[1]): None}
    assert one["currency"] == "CAD"


async def test_the_stores_of_a_product_name_their_currency(client_of, in_cad_and_gbp):
    client, url = client_of("product_sync"), "/api/v1/integrations/products"

    linked = [(await client.get(f"{url}/{product}/sync-status")).json()["links"] for product in in_cad_and_gbp]

    assert [[link["currency"] for link in links] for links in linked] == [["CAD"], ["GBP"]]


async def test_the_diagnosis_of_the_stores_names_the_currencies(client_of, merchant, in_cad_and_gbp):
    client = client_of("diagnostic", _get_live_external_price_for_link=AsyncMock(return_value=None))

    answer = (await client.get("/api/v1/integrations/diagnostic/integration-health")).json()

    said = {
        product_id: (product["currency"], [link["currency"] for link in product["platforms_linked"]])
        for product_id, product in answer["products"].items()
    }
    assert said == {str(in_cad_and_gbp[0]): ("CAD", ["CAD"]), str(in_cad_and_gbp[1]): ("GBP", ["GBP"])}
