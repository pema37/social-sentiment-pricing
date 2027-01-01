"""
What a store's product webhook changes here (2026-12-23: BUG-912, BUG-640, BUG-642, BUG-643).

POST /api/v1/webhooks/shopify/{id} and /woocommerce/{id} hand the product to
SyncService.sync_single_product, which stored it with a copy of the full sync's code from before
2026-02-21. By that copy:

  * BUG-912: every variant's link got the first variant's price. The guard that refuses to push one
    price over variants sold at different ones compares these prices, and saw equal ones.
  * BUG-642: the link of a variant deleted in the store stayed on until a full sync. A price push
    goes to every link that is on and is reported as failed when one of them fails.
  * a store product whose SKU another product of the merchant has ended in a 500 (the database
    refuses the second one), and the merchant's own SKU was overwritten by the store's.
  * a Shopify product that could not be fetched was taken for one that is gone, answered 200, and
    its change was lost, although Shopify sends an event again that is answered 503.

It now stores the product by the full sync's rules (ProductSyncHandler). WooCommerce deliveries, all
of them refused until BUG-640 was fixed the same day, bring the product with them; a variation's
comes under an id of its own, as if it were a product.

The routes, the services and the database (SQLite) are real; the store is the network's stand-in
(conftest.py).
"""

import base64
import hashlib
import hmac
import importlib
import json
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from slowapi.errors import RateLimitExceeded
from sqlalchemy import event
from sqlalchemy.exc import DataError, DBAPIError, IntegrityError, OperationalError
from sqlmodel import SQLModel, select

from .conftest import BACKEND_URL

pytestmark = pytest.mark.timeout(300)

SHOP = "widgets.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
WOO = "https://shop.example"
WOO_PRODUCTS = f"{WOO}/wp-json/wc/v3/products"
WOO_SECRET = "the-secret-of-its-webhooks"
SHIRT = "632910392"
SIZES = {"1": "10.00", "2": "15.00", "3": "20.00"}  # variant id -> price
SHOPIFY_TOLD_TO_RETRY = (503, "Service temporarily unavailable, please retry")
REMOTE_TEXT = "remote-text-9f2c"  # what a store or a database can say, and no log may repeat

# The class itself, kept before `network` replaces httpx.AsyncClient (as conftest.py does).
_REAL_ASYNC_CLIENT = httpx.AsyncClient


def shopify_product(prices, *, title="Shirt", skus=None, says_whether_there_are_more=True) -> dict:
    """The answer to the product query for a product with a variant per item of `prices`, and no other."""
    variants = [
        {
            "id": f"gid://shopify/ProductVariant/{variant}",
            "title": f"Size {variant}",
            "price": price,
            "sku": (skus or {}).get(variant, f"SHIRT-{variant}"),
            "compareAtPrice": None,
            "inventoryQuantity": 5,
        }
        for variant, price in prices.items()
    ]
    product = {
        "id": f"gid://shopify/Product/{SHIRT}",
        "title": title,
        "descriptionHtml": "",
        "vendor": "",
        "productType": "",
        "tags": [],
        "status": "ACTIVE",
        "createdAt": "2026-12-01T10:00:00Z",
        "updatedAt": "2026-12-23T10:00:00Z",
        "media": {"edges": []},
        "variants": {"edges": [{"node": variant} for variant in variants]},
    }
    if says_whether_there_are_more:
        product["variants"]["pageInfo"] = {"hasNextPage": False, "endCursor": None}
    return {"data": {"product": product}}


def woo_product(product_id=77, **fields) -> dict:
    """What GET /wc/v3/products/<id> answers, and a delivery about the product carries."""
    return {
        "id": product_id,
        "name": "Mug",
        "type": "simple",
        "status": "publish",
        "sku": "MUG",
        "price": "12.50",
        "regular_price": "12.50",
        "sale_price": "",
        "description": "",
        "stock_quantity": None,
        "date_created": "2026-12-01T10:00:00",
        "date_modified": "2026-12-23T10:00:00",
        "images": [],
        "tags": [],
        "variations": [],
        **fields,
    }


@pytest_asyncio.fixture
async def sqlite(sqlite):
    """
    conftest's database with price_history, and with SAVEPOINTs that can be rolled back: left to
    itself, Python's SQLite driver begins a transaction only before a write (SQLAlchemy's pysqlite
    dialect, "Serializable isolation / Savepoints / Transactional DDL").
    """
    history = importlib.import_module("models.price_history").PriceHistory.__table__

    def prepare(connection):
        SQLModel.metadata.create_all(connection, tables=[history])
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
    """The application's modules, by the names used below."""
    return SimpleNamespace(
        route=importlib.import_module("api.v1.routes.webhooks"),
        sync=importlib.import_module("services.integration.sync_service"),
        shopify_products=importlib.import_module("services.integration.shopify_products"),
        products=importlib.import_module("services.integration.repositories.product_repo").ProductRepository,
        links=importlib.import_module("services.integration.repositories.link_repo").LinkRepository,
        history=importlib.import_module("models.price_history").PriceHistory,
        exceptions=importlib.import_module("services.integration.exceptions"),
        tokens=importlib.import_module("services.integration.token_manager"),
        encrypt=importlib.import_module("core.encryption").encrypt_token,
    )


class Store:
    """A merchant's connected store: what it sends, and what is stored here for it."""

    def __init__(self, *, platform, secret, integration_id, merchant_id, client, session_factory, tables, modules):
        self.platform = platform
        self.secret = secret
        self.integration_id = integration_id
        self.merchant_id = merchant_id
        self._client = client
        self._sessions = session_factory
        self._tables = tables
        self._modules = modules

    async def send(self, topic: str, payload) -> httpx.Response:
        """A signed delivery."""
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        signature = base64.b64encode(hmac.new(self.secret.encode(), body, hashlib.sha256).digest()).decode()
        names = {"shopify": ("X-Shopify-Topic", "X-Shopify-Hmac-Sha256")}.get(
            self.platform, ("X-WC-Webhook-Topic", "X-WC-Webhook-Signature")
        )
        return await self._client.post(
            f"/api/v1/webhooks/{self.platform}/{self.integration_id}",
            content=body,
            headers={"Content-Type": "application/json", names[0]: topic, names[1]: signature},
        )

    async def has(self, external_id: str, prices: dict, **product) -> None:
        """A product here, linked to the store's `external_id`: a link per item of `prices` (variant -> price)."""
        first = next(iter(prices.values()))
        values = {"name": "Shirt", "sku": "MY-SHIRT", "base_price": first, "current_price": first, **product}
        async with self._sessions() as session:
            row = self._tables.Product(user_id=self.merchant_id, **values)
            session.add(row)
            await session.flush()
            for variant, price in prices.items():
                session.add(
                    self._tables.ProductIntegrationLink(
                        product_id=row.id,
                        integration_id=self.integration_id,
                        external_product_id=external_id,
                        external_variant_id=variant,
                        external_price=float(price),
                    )
                )
                await session.flush()
            await session.commit()

    async def turn_off(self, variant) -> None:
        async with self._sessions() as session:
            for link in (await session.execute(select(self._tables.ProductIntegrationLink))).scalars().all():
                if link.external_variant_id == variant:
                    link.sync_enabled = False
            await session.commit()

    async def becomes(self, status: str) -> None:
        """What the health poll or the merchant makes of the integration: "ERROR", "PAUSED"."""
        async with self._sessions() as session:
            integration = await session.get(self._tables.Integration, self.integration_id)
            integration.status = self._tables.IntegrationStatus[status]
            await session.commit()

    async def status(self) -> str:
        [integration] = await self._rows(self._tables.Integration)
        return integration.status.name

    async def _rows(self, table) -> list:
        async with self._sessions() as session:
            return (await session.execute(select(table))).scalars().all()

    async def links(self, *, on: bool = True) -> dict:
        """The links that are on (or off): (store product, variant) -> price."""
        rows = await self._rows(self._tables.ProductIntegrationLink)
        return {
            (row.external_product_id, row.external_variant_id): row.external_price
            for row in rows
            if row.sync_enabled is on
        }

    async def products(self) -> dict:
        """The merchant's products: SKU -> (name, base price, current price)."""
        rows = await self._rows(self._tables.Product)
        return {row.sku: (row.name, float(row.base_price), float(row.current_price)) for row in rows}

    async def price_changes(self) -> list:
        rows = await self._rows(self._modules.history)
        return [(float(row.old_price), float(row.new_price), row.change_reason) for row in rows]


@pytest_asyncio.fixture
async def connect(network, modules, session_factory, tables, settings):
    """connect("shopify" | "woocommerce") -> the Store, connected and active."""
    rate_limit = importlib.import_module("core.rate_limit")
    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    app.include_router(modules.route.router, prefix="/api/v1")

    async def _get_session():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[modules.route.get_session] = _get_session
    network.resolve("shop.example")
    rate_limit.limiter.reset()
    client = _REAL_ASYNC_CLIENT(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=BACKEND_URL
    )

    async def make(platform: str) -> Store:
        shopify = platform == "shopify"
        async with session_factory() as session:
            merchant = tables.User(email="merchant@example.test", hashed_password="x", is_active=True)
            session.add(merchant)
            await session.flush()
            integration = tables.Integration(
                user_id=merchant.id,
                platform=tables.EcommercePlatform.SHOPIFY if shopify else tables.EcommercePlatform.WOOCOMMERCE,
                store_url=SHOP if shopify else WOO,
                status=tables.IntegrationStatus.ACTIVE,
                access_token_encrypted=modules.encrypt("shpat_token" if shopify else "ck_1:cs_1"),
                webhook_secret_encrypted=None if shopify else modules.encrypt(WOO_SECRET),
            )
            session.add(integration)
            await session.commit()
            ids = {"integration_id": integration.id, "merchant_id": merchant.id}
        return Store(
            platform=platform,
            secret=settings.SHOPIFY_CLIENT_SECRET if shopify else WOO_SECRET,
            client=client,
            session_factory=session_factory,
            tables=tables,
            modules=modules,
            **ids,
        )

    yield make
    await client.aclose()
    rate_limit.limiter.reset()


@pytest_asyncio.fixture
async def shopify(connect):
    return await connect("shopify")


@pytest_asyncio.fixture
async def woo(connect):
    return await connect("woocommerce")


def assert_processed(response) -> None:
    assert (response.status_code, response.json()["status"]) == (200, "success"), response.text


def of_the_shirt(prices) -> dict:
    return {(SHIRT, variant): float(price) for variant, price in prices.items()}


class TestAShopifyProduct:
    async def test_each_variant_keeps_a_price_of_its_own(self, shopify, network):
        """BUG-912: all three links said 11.00."""
        await shopify.has(SHIRT, SIZES)
        now = {"1": "11.00", "2": "16.00", "3": "21.00"}
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json=shopify_product(now)))

        assert_processed(await shopify.send("products/update", {"id": int(SHIRT)}))

        assert await shopify.links() == of_the_shirt(now)

    async def test_a_variant_that_is_gone_loses_its_link(self, shopify, network):
        """BUG-642. The others stay on, and the product is still one product."""
        await shopify.has(SHIRT, SIZES)
        left = {"1": "10.00", "3": "20.00"}
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json=shopify_product(left)))

        assert_processed(await shopify.send("products/update", {"id": int(SHIRT)}))

        assert await shopify.links() == of_the_shirt(left)
        assert await shopify.links(on=False) == {(SHIRT, "2"): 15.0}

    async def test_a_variant_that_is_back_has_its_link_again(self, shopify, network):
        await shopify.has(SHIRT, SIZES)
        await shopify.turn_off("2")
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json=shopify_product(SIZES)))

        assert_processed(await shopify.send("products/update", {"id": int(SHIRT)}))

        assert await shopify.links() == of_the_shirt(SIZES)

    async def test_a_new_variant_is_linked_to_the_same_product(self, shopify, network):
        await shopify.has(SHIRT, {"1": "10.00"})
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json=shopify_product(SIZES)))

        assert_processed(await shopify.send("products/update", {"id": int(SHIRT)}))

        assert await shopify.links() == of_the_shirt(SIZES)
        assert list(await shopify.products()) == ["MY-SHIRT"]

    async def test_an_answer_that_may_lack_variants_turns_no_link_off(self, shopify, network, modules):
        """As many as come with the products of a list, and no word on whether there are more."""
        limit = modules.shopify_products.VARIANTS_PER_PRODUCT
        await shopify.has(SHIRT, {"1": "10.00", "9999": "20.00"})
        answered = {str(number): "10.00" for number in range(1, limit + 1)}
        answer = shopify_product(answered, says_whether_there_are_more=False)
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json=answer))

        assert_processed(await shopify.send("products/update", {"id": int(SHIRT)}))

        links = await shopify.links()
        assert (len(links), links[(SHIRT, "9999")]) == (limit + 1, 20.0)

    @pytest.mark.parametrize("number_of_variants", [249, 250, 260])
    async def test_every_variant_is_linked_and_one_that_is_gone_is_not(self, shopify, network, number_of_variants):
        """
        BUG-656: with 250, no link was ever turned off, and those after the first 250 got none. Shopify gives
        them all to a query for one product, and says that there are no more.
        """
        await shopify.has(SHIRT, {"1": "10.00", "9999": "20.00"})
        answered = {str(number): "10.00" for number in range(1, number_of_variants + 1)}
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json=shopify_product(answered)))

        assert_processed(await shopify.send("products/update", {"id": int(SHIRT)}))

        assert len(await shopify.links()) == number_of_variants
        assert await shopify.links(on=False) == {(SHIRT, "9999"): 20.0}

    async def test_an_answer_without_variants_turns_no_link_off(self, shopify, network):
        """Every Shopify product has one: such an answer is not the whole product."""
        await shopify.has(SHIRT, SIZES)
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json=shopify_product({})))

        await shopify.send("products/update", {"id": int(SHIRT)})

        assert {variant for _shirt, variant in await shopify.links()} >= set(SIZES)

    async def test_what_the_merchant_and_the_app_set_stays(self, shopify, network):
        """
        The SKU was overwritten with the store's. The base price stays too: the store sends this
        event after a price push of the app's own, whose price would become the base price.
        """
        await shopify.has(SHIRT, {"1": "10.00"}, name="Old name", base_price="10.00", current_price="12.00")
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json=shopify_product({"1": "12.00"}, title="New name")))

        assert_processed(await shopify.send("products/update", {"id": int(SHIRT)}))

        assert await shopify.products() == {"MY-SHIRT": ("New name", 10.0, 12.0)}
        assert await shopify.links() == {(SHIRT, "1"): 12.0}
        assert await shopify.price_changes() == []

    async def test_a_new_product_is_stored(self, shopify, network):
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json=shopify_product(SIZES)))

        assert_processed(await shopify.send("products/create", {"id": int(SHIRT)}))

        assert await shopify.products() == {"SHIRT-1": ("Shirt", 10.0, 10.0)}
        assert await shopify.links() == of_the_shirt(SIZES)

    async def test_one_whose_sku_the_merchant_has_is_skipped(self, shopify, network, caplog):
        """As by a full sync (BUG-324): linking it is the merchant's decision. It was a 500."""
        await shopify.has("1", {"11": "99.00"}, name="Another", sku="SHIRT-1")
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json=shopify_product({"1": "10.00"})))

        with caplog.at_level("WARNING"):
            response = await shopify.send("products/create", {"id": int(SHIRT)})

        assert (response.status_code, response.json()["link_id"]) == (200, None)
        assert await shopify.products() == {"SHIRT-1": ("Another", 99.0, 99.0)}
        assert await shopify.links() == {("1", "11"): 99.0}
        assert f"Store product {SHIRT} of integration {shopify.integration_id} skipped" in caplog.text

    async def test_one_whose_sku_the_merchant_has_in_other_letters_is_skipped_too(self, shopify, network):
        """BUG-676: it was stored as a second product. The merchant's has no item in the store any more."""
        await shopify.has("1", {"11": "99.00"}, name="Another", sku=" shirt-1")
        await shopify.turn_off("11")
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json=shopify_product(SIZES)))

        response = await shopify.send("products/create", {"id": int(SHIRT)})

        assert (response.status_code, response.json()["link_id"]) == (200, None)
        assert await shopify.products() == {" shirt-1": ("Another", 99.0, 99.0)}
        assert await shopify.links() == {}

    async def test_one_the_store_does_not_have_changes_nothing(self, shopify, network):
        await shopify.has(SHIRT, SIZES)
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"data": {"product": None}}))

        response = await shopify.send("products/update", {"id": int(SHIRT)})

        assert (response.status_code, response.json()["link_id"]) == (200, None)
        assert await shopify.links() == of_the_shirt(SIZES)

    async def test_a_deleted_one_loses_every_link_and_the_store_is_not_asked(
        self, shopify, network, monkeypatch, modules
    ):
        """Not even the token is needed: it was read first, and one that cannot be read made it a 500."""
        await shopify.has(SHIRT, SIZES)

        async def unreadable(*_args, **_kwargs):
            raise ValueError("the token cannot be read")

        monkeypatch.setattr(modules.sync, "get_access_token", unreadable)

        assert_processed(await shopify.send("products/delete", {"id": int(SHIRT)}))

        assert (await shopify.links(), await shopify.links(on=False)) == ({}, of_the_shirt(SIZES))
        assert network.sent == []


def graphql_error(code) -> httpx.Response:
    return httpx.Response(200, json={"errors": [{"message": REMOTE_TEXT, "extensions": {"code": code}}]})


class TestAShopThatCannotBeAsked:
    @pytest.mark.parametrize(
        "failure",
        [
            httpx.ConnectError(REMOTE_TEXT),
            httpx.ReadTimeout(REMOTE_TEXT),
            *(httpx.Response(status, text=REMOTE_TEXT) for status in (408, 429, 500, 502, 503, 504, 520)),
            graphql_error("THROTTLED"),
            graphql_error("INTERNAL_SERVER_ERROR"),
        ],
        ids=["connect", "timeout", "408", "429", "500", "502", "503", "504", "520", "throttled", "shopify-failed"],
    )
    async def test_for_now_is_told_to_send_the_event_again(self, shopify, network, failure, caplog):
        """It got 200, "success", and the change was lost."""
        await shopify.has(SHIRT, SIZES)
        network.answer("POST", GRAPHQL_URL, failure)

        with caplog.at_level("DEBUG"):
            response = await shopify.send("products/update", {"id": int(SHIRT)})

        assert (response.status_code, response.json()["detail"]) == SHOPIFY_TOLD_TO_RETRY
        assert await shopify.links() == of_the_shirt(SIZES)
        assert REMOTE_TEXT not in response.text

    @pytest.mark.parametrize(
        "failure",
        [
            *(httpx.Response(status, text=REMOTE_TEXT) for status in (401, 402, 403, 404, 423)),
            graphql_error("ACCESS_DENIED"),
            httpx.Response(200, text=REMOTE_TEXT),
            httpx.Response(200, json=shopify_product({"1": "ten"})),
        ],
        ids=["401", "402", "403", "404", "423", "access-denied", "not-json", "price-not-a-number"],
    )
    async def test_for_a_reason_that_stays_is_not(self, shopify, network, failure, caplog):
        """Eight failed deliveries in a row end the subscription: a second try would fail the same way."""
        await shopify.has(SHIRT, SIZES)
        network.answer("POST", GRAPHQL_URL, failure)

        with caplog.at_level("ERROR", logger="services.integration.sync_service"):
            response = await shopify.send("products/update", {"id": int(SHIRT)})

        assert (response.status_code, response.json()["link_id"]) == (200, None)
        assert await shopify.links() == of_the_shirt(SIZES)
        assert f"Product {SHIRT} of integration {shopify.integration_id} could not be fetched" in caplog.text
        assert REMOTE_TEXT not in caplog.text

    @pytest.mark.parametrize(
        ("name", "expected"),
        [("TokenRefreshUnavailableError", 503), ("CredentialsInvalidError", 200), ("ValueError", 200)],
    )
    async def test_because_of_its_token(self, shopify, network, modules, monkeypatch, name, expected):
        """Not refreshed just now, refused for good (the store is in error then), or not readable."""
        await shopify.has(SHIRT, SIZES)
        error = {
            "TokenRefreshUnavailableError": modules.tokens.TokenRefreshUnavailableError(store_url=SHOP),
            "CredentialsInvalidError": modules.exceptions.CredentialsInvalidError(store_url=SHOP),
            "ValueError": ValueError("cannot be decrypted"),
        }[name]

        async def no_token(*_args, **_kwargs):
            raise error

        monkeypatch.setattr(modules.sync, "get_access_token", no_token)

        response = await shopify.send("products/update", {"id": int(SHIRT)})

        assert response.status_code == expected
        assert await shopify.links() == of_the_shirt(SIZES)
        assert network.sent == []


class TestAWooCommerceProduct:
    """No test here but those that say so lets the app ask the store: `network` fails them if it does."""

    async def test_a_new_one_is_stored_from_the_delivery(self, woo):
        assert_processed(await woo.send("product.created", woo_product()))

        assert await woo.products() == {"MUG": ("Mug", 12.5, 12.5)}
        assert await woo.links() == {("77", None): 12.5}

    async def test_a_changed_one_updates_its_link_and_its_name(self, woo):
        await woo.has("77", {None: "12.50"}, name="Mug", sku="MY-MUG")

        assert_processed(await woo.send("product.updated", woo_product(name="Big mug", price="14.00")))

        assert await woo.products() == {"MY-MUG": ("Big mug", 12.5, 12.5)}
        assert await woo.links() == {("77", None): 14.0}
        assert await woo.price_changes() == []

    async def test_a_draft_gets_its_price_later(self, woo):
        """BUG-643: WooCommerce announces a draft when it is first saved. Its price stayed 0 here for good."""
        assert_processed(await woo.send("product.created", woo_product(status="draft", sku="", price="")))
        [sku] = await woo.products()
        assert await woo.products() == {sku: ("Mug", 0.0, 0.0)}

        assert_processed(await woo.send("product.updated", woo_product(sku="MUG")))

        assert await woo.products() == {sku: ("Mug", 12.5, 12.5)}
        assert await woo.price_changes() == [(0.0, 12.5, "sync")]

    async def test_a_deleted_one_loses_its_link(self, woo):
        await woo.has("77", {None: "12.50"})

        assert_processed(await woo.send("product.deleted", {"id": 77}))

        assert (await woo.links(), await woo.links(on=False)) == ({}, {("77", None): 12.5})

    async def test_a_restored_one_has_its_link_again(self, woo):
        await woo.has("77", {None: "12.50"})
        await woo.turn_off(None)

        assert_processed(await woo.send("product.restored", woo_product()))

        assert await woo.links() == {("77", None): 12.5}

    async def test_a_delivery_with_the_id_alone_asks_the_store(self, woo, network):
        network.answer("GET", f"{WOO_PRODUCTS}/77", httpx.Response(200, json=woo_product()))

        assert_processed(await woo.send("product.updated", {"id": 77}))

        assert await woo.links() == {("77", None): 12.5}

    async def test_a_delivery_that_cannot_be_read_asks_the_store(self, woo, network):
        network.answer("GET", f"{WOO_PRODUCTS}/77", httpx.Response(200, json=woo_product(price="13.00")))

        assert_processed(await woo.send("product.updated", woo_product(price="thirteen")))

        assert await woo.links() == {("77", None): 13.0}

    async def test_a_link_in_the_old_form_is_replaced(self, woo):
        """Migration cbc9741ade41 gave it the product's id as its variant. Two links would get every push."""
        await woo.has("77", {"77": "12.50"})

        assert_processed(await woo.send("product.updated", woo_product(price="13.00")))

        assert (await woo.links(), await woo.links(on=False)) == ({("77", None): 13.0}, {("77", "77"): 12.5})
        assert len(await woo.products()) == 1

    async def test_one_whose_sku_the_merchant_has_is_skipped(self, woo):
        """A 500 for each delivery about it, and after six of them WooCommerce had disabled the webhook."""
        await woo.has("5", {None: "99.00"}, name="Another", sku="MUG")

        response = await woo.send("product.updated", woo_product())

        assert (response.status_code, response.json()["link_id"]) == (200, None)
        assert await woo.products() == {"MUG": ("Another", 99.0, 99.0)}
        assert await woo.links() == {("5", None): 99.0}

    async def test_one_whose_sku_the_merchant_has_in_other_letters_is_skipped_too(self, woo):
        await woo.has("5", {None: "99.00"}, name="Another", sku="mug")
        await woo.turn_off(None)

        response = await woo.send("product.created", woo_product())

        assert (response.status_code, response.json()["link_id"]) == (200, None)
        assert await woo.products() == {"mug": ("Another", 99.0, 99.0)}
        assert await woo.links() == {}

    @pytest.mark.parametrize("topic", ["order.created", "customer.deleted", "coupon.updated", "action.x", "product"])
    async def test_a_topic_about_something_else_changes_nothing(self, woo, topic):
        """An order's "created" was a product's, by the order's number."""
        await woo.has("77", {None: "12.50"})

        response = await woo.send(topic, {"id": 77})

        assert (response.status_code, response.json()) == (200, {"status": "ignored", "reason": "Not a product topic"})
        assert await woo.links() == {("77", None): 12.5}


class TestAVariationOfAWooCommerceProduct:
    """WooCommerce sends product.created/updated for it, under its own id, as a product of type "variation"."""

    VARIATION = woo_product(78, name="Mug - Red", type="variation", parent_id=77, sku="MUG-RED", price="9.00")

    @pytest.mark.parametrize("topic", ["product.created", "product.updated"])
    async def test_updates_its_product_and_makes_no_other(self, woo, network, topic):
        await woo.has("77", {None: "12.50"}, name="Mug", sku="MUG")
        parent = woo_product(77, type="variable", price="9.00", variations=[78])
        network.answer("GET", f"{WOO_PRODUCTS}/77", httpx.Response(200, json=parent))

        response = await woo.send(topic, self.VARIATION)

        assert_processed(response)
        assert response.json()["product_id"] == "77"
        assert await woo.products() == {"MUG": ("Mug", 12.5, 12.5)}
        assert await woo.links() == {("77", None): 9.0}

    async def test_whose_product_is_gone_changes_nothing(self, woo, network, caplog):
        """The store's 404 is an answer, not a failure."""
        await woo.has("77", {None: "12.50"})
        network.answer(
            "GET", f"{WOO_PRODUCTS}/77", httpx.Response(404, json={"code": "woocommerce_rest_product_invalid_id"})
        )

        with caplog.at_level("WARNING", logger="services.integration.sync_service"):
            response = await woo.send("product.updated", self.VARIATION)

        assert (response.status_code, response.json()["link_id"]) == (200, None)
        assert await woo.links() == {("77", None): 12.5}
        assert "Product 77 not found on" in caplog.text
        assert "could not be fetched" not in caplog.text

    async def test_without_its_product_changes_nothing(self, woo):
        response = await woo.send("product.updated", {**self.VARIATION, "parent_id": 0})

        assert (response.status_code, response.json()) == (200, {"status": "ignored", "reason": "No product ID"})
        assert await woo.products() == {}

    @pytest.mark.parametrize(
        "failure",
        [httpx.ConnectError(REMOTE_TEXT), httpx.Response(503, text=REMOTE_TEXT)],
        ids=["no-answer", "503"],
    )
    async def test_is_no_error_when_the_store_does_not_answer(self, woo, network, failure, caplog):
        """WooCommerce sends nothing twice, and disables a webhook after more than five errors in a row."""
        await woo.has("77", {None: "12.50"})
        network.answer("GET", f"{WOO_PRODUCTS}/77", failure)

        with caplog.at_level("WARNING", logger="api.v1.routes.webhooks"):
            response = await woo.send("product.updated", self.VARIATION)

        assert (response.status_code, response.json()["status"]) == (200, "ignored")
        assert await woo.links() == {("77", None): 12.5}
        assert "could not be asked for product 77" in caplog.text
        assert REMOTE_TEXT not in caplog.text


class TestAWooCommerceProductInTheTrash:
    """
    The store's product list leaves it out, so a full sync turns its link off. WooCommerce still
    announces it, under product.updated, when it is saved there, and the delivery says "trash".
    """

    async def test_its_link_stays_off(self, woo):
        """The next price push went to a product that is not for sale."""
        await woo.has("77", {None: "12.50"}, name="Mug", sku="MUG")
        assert_processed(await woo.send("product.deleted", {"id": 77}))

        assert_processed(await woo.send("product.updated", woo_product(status="trash", price="13.00")))

        assert (await woo.links(), await woo.links(on=False)) == ({}, {("77", None): 12.5})

    @pytest.mark.parametrize("topic", ["product.created", "product.updated"])
    async def test_its_link_is_turned_off(self, woo, topic):
        """WooCommerce fills in a delivery when it sends it: the product can be in the trash by then."""
        await woo.has("77", {None: "12.50"})

        response = await woo.send(topic, woo_product(status="trash"))

        assert_processed(response)
        assert response.json()["action"] == "delete"
        assert (await woo.links(), await woo.links(on=False)) == ({}, {("77", None): 12.5})

    async def test_an_unknown_one_is_not_stored(self, woo):
        response = await woo.send("product.updated", woo_product(status="trash"))

        assert (response.status_code, response.json()["link_id"]) == (200, None)
        assert (await woo.products(), await woo.links()) == ({}, {})

    @pytest.mark.parametrize(
        "delivery",
        [{"id": 77}, woo_product(78, type="variation", parent_id=77, price="9.00")],
        ids=["id-alone", "its-variation"],
    )
    async def test_one_the_store_is_asked_for_keeps_its_link_off(self, woo, network, delivery):
        await woo.has("77", {None: "12.50"})
        await woo.turn_off(None)
        network.answer("GET", f"{WOO_PRODUCTS}/77", httpx.Response(200, json=woo_product(status="trash")))

        response = await woo.send("product.updated", delivery)

        assert (response.status_code, response.json()["link_id"]) == (200, None)
        assert (await woo.links(), await woo.links(on=False)) == ({}, {("77", None): 12.5})

    async def test_back_from_it_it_has_its_link_again(self, woo):
        await woo.has("77", {None: "12.50"})
        assert_processed(await woo.send("product.updated", woo_product(status="trash")))

        assert_processed(await woo.send("product.updated", woo_product(price="13.00")))

        assert await woo.links() == {("77", None): 13.0}

    async def test_other_callers_still_read_it(self, woo, network, modules):
        """A price push and the price check ask for a product they have a link to, trashed or not."""
        network.answer("GET", f"{WOO_PRODUCTS}/77", httpx.Response(200, json=woo_product(status="trash")))

        product = await modules.sync.WooCommerceService().fetch_single_product(WOO, "ck_1:cs_1", "77")

        assert (product.id, product.price) == ("77", 12.5)


class TestAStoreInError:
    """
    Often for one half hour: the health poll sets it for a single throttled or lost answer, and
    ends it with the next good one, without a sync. Its deliveries were answered 200 and dropped,
    so what changed in that time was never known here.
    """

    async def test_a_shopify_change_is_stored(self, shopify, network):
        await shopify.has(SHIRT, SIZES)
        await shopify.becomes("ERROR")
        now = {"1": "11.00", "2": "16.00", "3": "21.00"}
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json=shopify_product(now)))

        assert_processed(await shopify.send("products/update", {"id": int(SHIRT)}))

        assert await shopify.links() == of_the_shirt(now)
        assert await shopify.status() == "ERROR"  # the health poll's to end, not an event's

    async def test_a_shop_that_still_cannot_be_asked_is_told_to_send_it_again(self, shopify, network):
        await shopify.has(SHIRT, SIZES)
        await shopify.becomes("ERROR")
        network.answer("POST", GRAPHQL_URL, graphql_error("THROTTLED"))

        response = await shopify.send("products/update", {"id": int(SHIRT)})

        assert (response.status_code, response.json()["detail"]) == SHOPIFY_TOLD_TO_RETRY
        assert await shopify.links() == of_the_shirt(SIZES)
        assert await shopify.status() == "ERROR"

    async def test_a_shop_that_refuses_the_token_is_not(self, shopify, network):
        """The same event would be refused again, and eight failures end the subscription."""
        await shopify.has(SHIRT, SIZES)
        await shopify.becomes("ERROR")
        network.answer("POST", GRAPHQL_URL, httpx.Response(401, text=REMOTE_TEXT))

        response = await shopify.send("products/update", {"id": int(SHIRT)})

        assert (response.status_code, response.json()["link_id"]) == (200, None)
        assert await shopify.links() == of_the_shirt(SIZES)
        assert await shopify.status() == "ERROR"

    async def test_a_woocommerce_change_is_stored_from_the_delivery(self, woo, network):
        await woo.has("77", {None: "12.50"}, name="Mug", sku="MUG")
        await woo.becomes("ERROR")

        assert_processed(await woo.send("product.updated", woo_product(price="14.00")))

        assert await woo.links() == {("77", None): 14.0}
        assert await woo.status() == "ERROR"
        assert network.sent == []

    @pytest.mark.parametrize(
        ("platform", "topic", "external_id"),
        [("shopify", "products/delete", SHIRT), ("woocommerce", "product.deleted", "77")],
    )
    async def test_a_deleted_product_loses_its_link(self, connect, network, platform, topic, external_id):
        store = await connect(platform)
        await store.has(external_id, {None: "12.50"})
        await store.becomes("ERROR")

        assert_processed(await store.send(topic, {"id": int(external_id)}))

        assert (await store.links(), await store.status()) == ({}, "ERROR")
        assert network.sent == []


@pytest.mark.parametrize(
    ("platform", "topics", "external_id"),
    [
        ("shopify", ["products/update", "products/delete"], SHIRT),
        ("woocommerce", ["product.updated", "product.deleted"], "77"),
    ],
)
async def test_a_paused_store_changes_nothing(connect, network, platform, topics, external_id):
    """Its merchant stopped it. Not an error: repeated ones would end the store's webhook."""
    store = await connect(platform)
    await store.has(external_id, {None: "12.50"})
    await store.becomes("PAUSED")

    for topic in topics:
        response = await store.send(topic, woo_product(int(external_id), price="14.00"))

        assert (response.status_code, response.json()) == (
            200,
            {"status": "ignored", "reason": "Integration is not active"},
        )
    assert await store.links() == {(external_id, None): 12.5}
    assert await store.status() == "PAUSED"
    assert network.sent == []


class TestADatabaseThatRefuses:
    @pytest.mark.parametrize("found_by_its_sku", [False, True])
    async def test_a_product_another_delivery_has_just_stored_is_updated(
        self, woo, modules, monkeypatch, found_by_its_sku
    ):
        """
        A store sends "created" and "updated" of a new product together. This one looks for the
        product before the other one's is there (simulated), and the database refuses a second one.
        It ended in a 500. Or the other one's is there when this one looks for the SKU: its message
        was left out then, and the older price stayed (BUG-680).
        """
        assert_processed(await woo.send("product.created", woo_product()))
        looked = 0

        def blind_the_first_time(repository, name, *, counts=False):
            find = getattr(repository, name)

            async def look(self, *args, **kwargs):
                nonlocal looked
                looked += counts
                return None if looked == 1 else await find(self, *args, **kwargs)

            monkeypatch.setattr(repository, name, look)

        blind_the_first_time(modules.links, "find_by_external_id", counts=True)
        blind_the_first_time(modules.links, "find_any_by_external_product")
        if not found_by_its_sku:
            blind_the_first_time(modules.products, "find_by_sku")

        assert_processed(await woo.send("product.updated", woo_product(price="13.00")))

        assert looked == 2
        assert await woo.products() == {"MUG": ("Mug", 12.5, 12.5)}
        assert await woo.links() == {("77", None): 13.0}

    @staticmethod
    def database_error(kind, sqlstate):
        original = Exception(REMOTE_TEXT)
        original.sqlstate = sqlstate
        return kind("INSERT INTO products", {}, original)

    @pytest.mark.parametrize(
        ("kind", "sqlstate"),
        [(DataError, "22001"), (DataError, "22003"), (IntegrityError, "23514"), (DBAPIError, "22001")],
    )
    async def test_a_product_as_it_is_gets_no_error(self, woo, modules, monkeypatch, caplog, kind, sqlstate):
        """
        A name longer than the column, a price it cannot hold: the next delivery would end the same
        way, and a few errors in a row end the webhook. (asyncpg's error, as SQLAlchemy wraps it;
        the last is an older version's, see sync_service._database_refused_the_data.)
        """
        tries = []

        async def refused(self, **values):
            tries.append(values)
            raise TestADatabaseThatRefuses.database_error(kind, sqlstate)

        monkeypatch.setattr(modules.products, "create", refused)

        with caplog.at_level("WARNING"):
            response = await woo.send("product.created", woo_product())

        assert (response.status_code, response.json()["link_id"]) == (200, None)
        assert (len(tries), await woo.products(), await woo.links()) == (2, {}, {})
        said = f"Store product 77 of integration {woo.integration_id} could not be saved ({kind.__name__})"
        assert said in caplog.text
        assert REMOTE_TEXT not in caplog.text

    async def test_for_another_reason_is_an_error(self, woo, modules, monkeypatch, caplog):
        """The database's own trouble: nothing is stored, and the answer says so."""

        async def no_database(self, **_values):
            raise TestADatabaseThatRefuses.database_error(OperationalError, "57P01")

        monkeypatch.setattr(modules.products, "create", no_database)

        with caplog.at_level("WARNING"):
            response = await woo.send("product.created", woo_product())

        assert (response.status_code, response.json()["detail"]) == (500, "Failed to process the webhook.")
        assert (await woo.products(), await woo.links()) == ({}, {})
        assert REMOTE_TEXT not in caplog.text


@pytest.mark.parametrize("platform", ["shopify", "woocommerce"])
@pytest.mark.parametrize("payload", [[], [{"id": 77}], "77", 77, None, True], ids=repr)
async def test_a_payload_that_is_not_an_object_is_refused(connect, platform, payload):
    """It was a 500: 'list' object has no attribute 'get'."""
    store = await connect(platform)

    response = await store.send("products/update" if platform == "shopify" else "product.updated", payload)

    assert (response.status_code, response.json()["detail"]) == (400, "Invalid JSON payload")


@pytest.mark.parametrize("platform", ["shopify", "woocommerce"])
@pytest.mark.parametrize("payload", [{}, {"id": None}, {"id": ""}, {"id": 0}], ids=repr)
async def test_a_payload_without_a_product_changes_nothing(connect, platform, payload):
    """An id of null was the product "None"."""
    store = await connect(platform)

    response = await store.send("products/update" if platform == "shopify" else "product.updated", payload)

    assert (response.status_code, response.json()) == (200, {"status": "ignored", "reason": "No product ID"})
