"""
Pushing a product to a WooCommerce store authenticates with the merchant's API keys.

POST /woocommerce/connect (and PATCH /integrations/{id}) store the keys as
"<consumer_key>:<consumer_secret>", encrypted, and every WooCommerce call reads them that
way. ProductSyncService._push_to_woocommerce looked for "key|secret" instead (no code path
has ever stored that), found no "|", and sent the whole stored value as the user name with
an empty password (or the refresh token column as the password): the push could never
authenticate. Now it uses the same reader as the other calls.

The whole push runs here: the real service, a real AsyncSession on SQLite, and the store
behind an httpx.MockTransport (conftest.py) that records exactly what it receives.
"""

import base64
import importlib
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.exc import OperationalError
from sqlmodel import SQLModel, select

from .conftest import SQLITE_TYPES

STORE = "https://shop.example"
PRODUCTS_URL = f"{STORE}/wp-json/wc/v3/products"
CONSUMER_KEY = "ck_0123456789abcdef0123456789abcdef01234567"
CONSUMER_SECRET = "cs_fedcba9876543210fedcba9876543210fedcba98"


def basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


@pytest_asyncio.fixture
async def shop(network, db, tables):
    """A product and a WooCommerce integration storing `stored` (see `connect`)."""
    encrypt = importlib.import_module("core.encryption").encrypt_token
    network.resolve("shop.example")
    owner = uuid4()
    product = tables.Product(
        user_id=owner, name="Widget", sku="W-1", description="A widget", current_price=Decimal("19.99")
    )
    db.add(product)
    await db.commit()

    async def connect(stored: str, refresh: str | None = None):
        integration = tables.Integration(
            user_id=owner,
            platform=tables.EcommercePlatform.WOOCOMMERCE,
            store_url=STORE,
            status=tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=encrypt(stored),
            refresh_token_encrypted=encrypt(refresh) if refresh else None,
        )
        db.add(integration)
        await db.commit()
        return integration

    service = importlib.import_module("services.integration.product_sync_service").ProductSyncService(db)
    return product, connect, service


def no_secret_in(text: str) -> None:
    for secret in (CONSUMER_KEY, CONSUMER_SECRET, CONSUMER_SECRET[3:], basic(CONSUMER_KEY, CONSUMER_SECRET)[6:]):
        assert secret not in text


class TestWooCommercePush:
    async def test_the_store_receives_the_merchants_keys_as_basic_auth(self, shop, network, db, tables, caplog):
        caplog.set_level(logging.DEBUG)
        product, connect, service = shop
        integration = await connect(f"{CONSUMER_KEY}:{CONSUMER_SECRET}")  # as POST /woocommerce/connect stores it
        network.answer(
            "POST", PRODUCTS_URL, httpx.Response(201, json={"id": 4711, "permalink": f"{STORE}/product/widget"})
        )

        result = await service.push_product_to_store(product, integration)

        assert network.sent == [("POST", PRODUCTS_URL)]
        [request] = network.requests
        assert request.headers["Authorization"] == basic(CONSUMER_KEY, CONSUMER_SECRET)
        assert result["success"] is True, result
        assert (result["external_product_id"], result["external_url"]) == ("4711", f"{STORE}/product/widget")
        [link] = (await db.execute(select(tables.ProductIntegrationLink))).scalars().all()
        assert (link.integration_id, link.external_product_id) == (integration.id, "4711")
        no_secret_in(repr(result))
        no_secret_in(caplog.text)

    async def test_keys_the_store_refuses_are_reported_without_them(self, shop, network, caplog):
        caplog.set_level(logging.DEBUG)
        product, connect, service = shop
        integration = await connect(f"{CONSUMER_KEY}:{CONSUMER_SECRET}")
        network.answer("POST", PRODUCTS_URL, httpx.Response(401, json={"code": "woocommerce_rest_cannot_create"}))

        result = await service.push_product_to_store(product, integration)

        assert network.requests[0].headers["Authorization"] == basic(CONSUMER_KEY, CONSUMER_SECRET)
        assert result == {
            "success": False,
            "error": "Invalid WooCommerce credentials",
            "error_code": "INVALID_CREDENTIALS",
        }
        no_secret_in(caplog.text)

    @pytest.mark.parametrize(
        ("stored", "refresh"),
        [
            pytest.param(f"{CONSUMER_KEY}|{CONSUMER_SECRET}", None, id="key|secret"),
            pytest.param(CONSUMER_KEY, CONSUMER_SECRET, id="secret-in-refresh-token"),
        ],
    )
    async def test_a_form_no_code_path_ever_stored_is_not_sent_anywhere(self, shop, network, caplog, stored, refresh):
        """
        The two forms the push used to read. Nothing ever wrote them (see the docstring of
        woocommerce_service.parse_credentials); a row holding one is an ordinary failure,
        and no guess at the keys is sent to the store.
        """
        caplog.set_level(logging.DEBUG)
        product, connect, service = shop
        integration = await connect(stored, refresh)

        result = await service.push_product_to_store(product, integration)

        assert network.requests == []
        assert result == {
            "success": False,
            "error": "Could not push the product to WooCommerce",
            "error_code": "UNKNOWN_ERROR",
        }
        no_secret_in(caplog.text)
        no_secret_in(repr(result))

    async def test_an_error_that_ends_the_transaction_is_a_failed_push_too(self, shop, db, monkeypatch):
        """It leaves the product and the store unreadable, and the report of the error ended in another one."""
        product, connect, service = shop
        integration = await connect(f"{CONSUMER_KEY}:{CONSUMER_SECRET}")

        async def fail(*args):
            await db.rollback()
            raise RuntimeError

        monkeypatch.setattr(service, "_push_holding_lock", fail)

        result = await service.push_product_to_store(product, integration)

        assert (result["success"], result["error_code"]) == (False, "PUSH_FAILED")

    def test_one_reader_for_the_push_and_every_other_call(self):
        woo = importlib.import_module("services.integration.woocommerce_service")

        assert woo.parse_credentials(f"{CONSUMER_KEY}:{CONSUMER_SECRET}") == (CONSUMER_KEY, CONSUMER_SECRET)
        assert woo.WooCommerceService()._parse_credentials("ck_a:cs_b:c") == woo.parse_credentials("ck_a:cs_b:c")
        with pytest.raises(ValueError) as refused:
            woo.parse_credentials(f"{CONSUMER_KEY}|{CONSUMER_SECRET}")
        no_secret_in(str(refused.value))


async def rows(db, model) -> list:
    return list((await db.execute(select(model).execution_options(populate_existing=True))).scalars())


@pytest_asyncio.fixture
async def every_table(sqlite):
    """A product is deleted from every table that can name it."""
    importlib.import_module("models")
    sqlite.engine.dialect.colspecs = {**sqlite.engine.dialect.colspecs, **SQLITE_TYPES}
    async with sqlite.engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)


@pytest_asyncio.fixture
async def gadget(shop, db, tables):
    """Another product of the merchant."""
    row = tables.Product(user_id=shop[0].user_id, name="Gadget", sku="G-1", current_price=Decimal("5"))
    db.add(row)
    await db.commit()
    return row


class TestOneLinkPerItem:
    """
    BUG-841. The store tells of a new item by webhook, and the webhook makes a new product of an item that has
    no link. When it came before the push had written its own link, the item had two.
    """

    ALREADY_LINKED = {"success": False, "error": "This external product variant is already linked"}

    @pytest.fixture(autouse=True)
    def the_store_has_these(self, network):
        """A link by hand is made only to an item the store has, and takes its prices (look_up_store_item)."""
        for item, price, regular in ((4710, "5.00", "8.00"), (4711, "19.99", "19.99"), (4712, "19.99", "19.99")):
            answer = {
                "id": item,
                "name": "Widget",
                "price": price,
                "regular_price": regular,
                "on_sale": price != regular,
            }
            network.answer("GET", f"{PRODUCTS_URL}/{item}", httpx.Response(200, json=answer))

    @pytest_asyncio.fixture
    async def pushed(self, every_table, shop, network, session_factory, tables, monkeypatch):
        """A push whose webhook is handled first; the item has no SKU that says whose it is."""
        product, connect, service = shop
        product.sku = None
        integration = await connect(f"{CONSUMER_KEY}:{CONSUMER_SECRET}")
        network.answer("POST", PRODUCTS_URL, httpx.Response(201, json={"id": 4711}))
        create = service._create_store_product
        sync = importlib.import_module("services.integration.sync_service").SyncService
        item = importlib.import_module("services.integration.schemas").ExternalProduct("4711", "Widget", 19.99)

        async def create_and_tell(*args):
            result = await create(*args)
            async with session_factory() as webhook:
                store = await webhook.get(tables.Integration, integration.id)
                assert await sync(webhook)._store_single_product(store, item)
                await webhook.commit()
            return result

        monkeypatch.setattr(service, "_create_store_product", create_and_tell)
        return product, integration, service

    async def test_a_pushed_item_is_its_products(self, pushed, network, db, tables):
        product, integration, service = pushed

        result = await service.push_product_to_store(product, integration)

        assert (result["success"], result["action"]) == (True, "created")
        [link] = (await db.execute(select(tables.ProductIntegrationLink))).scalars().all()
        assert (link.product_id, link.external_product_id, str(link.id)) == (product.id, "4711", result["link_id"])
        assert (await service.push_product_to_store(product, integration))["action"] == "already_linked"
        assert network.sent == [("POST", PRODUCTS_URL)]

    async def test_the_product_the_webhook_made_of_it_is_gone(self, pushed, network, db, tables):
        """Without a link it was next in a push of all products, and the shop had the item twice."""
        product, integration, service = pushed
        await service.push_product_to_store(product, integration)

        again = await service.bulk_push_products(product.user_id)

        assert again["message"] == "No products to push"
        assert [row.id for row in await rows(db, tables.Product)] == [product.id]
        assert network.sent == [("POST", PRODUCTS_URL)]

    @pytest.mark.parametrize("sku", ["G-1", "WOOCOMMERCE-4711"])  # the second: made of an item of another store
    async def test_a_product_of_the_merchants_that_got_the_item_stays(
        self, shop, gadget, every_table, network, db, tables, monkeypatch, session_factory, sku
    ):
        product, connect, service = shop
        gadget.sku = sku
        gadget.created_at = datetime.now(UTC) - timedelta(days=1)
        integration = await connect(f"{CONSUMER_KEY}:{CONSUMER_SECRET}")
        network.answer("POST", PRODUCTS_URL, httpx.Response(201, json={"id": 4711}))
        create = service._create_store_product

        async def create_while_it_gets_the_item(*args):
            result = await create(*args)
            async with session_factory() as another:
                assert (await type(service)(another).link_existing_product(gadget.id, integration.id, "4711"))[
                    "success"
                ]
            return result

        monkeypatch.setattr(service, "_create_store_product", create_while_it_gets_the_item)

        assert (await service.push_product_to_store(product, integration))["success"]

        assert [link.product_id for link in await rows(db, tables.ProductIntegrationLink)] == [product.id]
        assert {row.id for row in await rows(db, tables.Product)} == {product.id, gadget.id}

    async def test_a_copy_of_a_shopify_item_goes_too(self, shop, every_table, db, tables):
        """Such an item always has a variant, and a sync makes the SKU of the variant's id."""
        product, connect, service = shop
        integration = await connect(f"{CONSUMER_KEY}:{CONSUMER_SECRET}")
        copy = tables.Product(user_id=product.user_id, name="Widget", sku="SHOPIFY-12", current_price=Decimal("0"))
        its_link = tables.ProductIntegrationLink(
            product_id=copy.id, integration_id=integration.id, external_product_id="11", external_variant_id="12"
        )
        db.add_all([copy, its_link])
        await db.commit()

        link = await service._create_integration_link(product.id, integration.id, "11", "12", external_price=19.99)

        assert (link.id, link.product_id, link.external_price) == (its_link.id, product.id, 19.99)
        assert [row.id for row in await rows(db, tables.Product)] == [product.id]

    async def test_a_copy_that_cannot_be_deleted_does_not_cost_the_link(self, pushed, db, tables, monkeypatch, caplog):
        product, integration, service = pushed
        deletion = importlib.import_module("services.products.cascade_delete")
        refuse = AsyncMock(side_effect=OperationalError("DELETE", {}, Exception("lock timeout")))
        monkeypatch.setattr(deletion, "cascade_delete_product", refuse)

        assert (await service.push_product_to_store(product, integration))["success"]

        assert [link.product_id for link in await rows(db, tables.ProductIntegrationLink)] == [product.id]
        [copy] = [row for row in await rows(db, tables.Product) if row.id != product.id]
        assert f"Product {copy.id} stays, a copy of a pushed product: OperationalError" in caplog.text

    async def test_so_is_one_pushed_in_place_of_an_item_that_is_gone(self, pushed, network, db, tables):
        product, integration, service = pushed
        gone = httpx.Response(404, json={"code": "woocommerce_rest_product_invalid_id"})
        network.answer("GET", f"{PRODUCTS_URL}/4710", gone)
        db.add(
            tables.ProductIntegrationLink(
                product_id=product.id, integration_id=integration.id, external_product_id="4710", sync_enabled=False
            )
        )
        await db.commit()

        result = await service.push_product_to_store(product, integration)

        assert (result["success"], result["action"]) == (True, "replaced")
        links = (await db.execute(select(tables.ProductIntegrationLink))).scalars().all()
        assert {(link.product_id, link.external_product_id, link.sync_enabled) for link in links} == {
            (product.id, "4710", False),
            (product.id, "4711", True),
        }
        assert result["link_id"] in {str(link.id) for link in links if link.sync_enabled}

    @pytest.mark.parametrize("variant", [None, "", "4711"])  # all three say: the item has no variants
    async def test_another_products_item_cannot_be_linked_by_hand(self, shop, gadget, db, tables, variant):
        product, connect, service = shop
        integration = await connect(f"{CONSUMER_KEY}:{CONSUMER_SECRET}")
        assert (await service.link_existing_product(gadget.id, integration.id, "4711", variant))["success"]

        result = await service.link_existing_product(product.id, integration.id, "4711", variant)

        assert result == self.ALREADY_LINKED
        [link] = await rows(db, tables.ProductIntegrationLink)
        assert (link.product_id, link.external_variant_id) == (gadget.id, None)

    async def test_nor_one_whose_link_is_of_the_older_form(self, shop, gadget, db, tables):
        product, connect, service = shop
        integration = await connect(f"{CONSUMER_KEY}:{CONSUMER_SECRET}")
        link = tables.ProductIntegrationLink(
            product_id=gadget.id, integration_id=integration.id, external_product_id="4711", external_variant_id="4711"
        )
        db.add(link)
        await db.commit()

        for variant in (None, "4711"):
            result = await service.link_existing_product(product.id, integration.id, "4711", variant)
            assert result == self.ALREADY_LINKED
        assert (await service.link_existing_product(gadget.id, integration.id, "4711"))["link_id"] == str(link.id)

    @pytest.mark.parametrize("linked_to", [[], ["4710"]], ids=["new link", "another item's link"])
    async def test_nor_one_that_is_linked_at_the_same_moment(
        self, shop, gadget, db, tables, session_factory, monkeypatch, linked_to
    ):
        product, connect, service = shop
        integration = await connect(f"{CONSUMER_KEY}:{CONSUMER_SECRET}")
        for item in linked_to:
            assert (await service.link_existing_product(product.id, integration.id, item))["success"]
        look = service._get_existing_link

        async def look_while_another_links_it(*args, **kwargs):
            found = await look(*args, **kwargs)
            async with session_factory() as another:
                assert (await type(service)(another).link_existing_product(gadget.id, integration.id, "4711"))[
                    "success"
                ]
            return found

        monkeypatch.setattr(service, "_get_existing_link", look_while_another_links_it)

        result = await service.link_existing_product(product.id, integration.id, "4711")

        assert result == self.ALREADY_LINKED
        links = await rows(db, tables.ProductIntegrationLink)
        assert {(link.product_id, link.external_product_id) for link in links} == {
            (gadget.id, "4711"),
            *((product.id, item) for item in linked_to),
        }

    async def test_a_link_that_goes_to_another_item_forgets_the_first_ones_prices(self, shop, db, tables):
        product, connect, service = shop
        integration = await connect(f"{CONSUMER_KEY}:{CONSUMER_SECRET}")
        link = tables.ProductIntegrationLink(
            product_id=product.id,
            integration_id=integration.id,
            external_product_id="4710",
            external_price=5.0,
            external_compare_at_price=8.0,
            last_price_push_at=datetime.now(UTC),
        )
        db.add(link)
        await db.commit()

        second = await service.link_existing_product(product.id, integration.id, "4712", "4712")
        moved = await service.link_existing_product(product.id, integration.id, "4710")
        assert (second["message"], moved["message"]) == ("Created new link", "Updated existing link")
        assert (link.external_price, link.external_compare_at_price) == (5.0, 8.0)

        await db.delete(await db.get(tables.ProductIntegrationLink, UUID(second["link_id"])))
        await db.commit()
        moved = await service.link_existing_product(product.id, integration.id, "4711")

        assert (moved["message"], moved["link_id"]) == ("Updated existing link", str(link.id))
        [link] = await rows(db, tables.ProductIntegrationLink)
        assert (link.external_product_id, link.external_price) == ("4711", 19.99)
        assert (link.external_compare_at_price, link.last_price_push_at) == (None, None)

    async def test_the_products_own_link_to_the_item_is_used_again(self, shop, db, tables):
        product, connect, service = shop
        integration = await connect(f"{CONSUMER_KEY}:{CONSUMER_SECRET}")
        links = [
            tables.ProductIntegrationLink(
                product_id=product.id, integration_id=integration.id, external_product_id=item, sync_enabled=False
            )
            for item in ("4710", "4711", "4712")
        ]
        db.add_all(links)
        await db.commit()

        for link in links:
            result = await service.link_existing_product(product.id, integration.id, link.external_product_id)

            assert (result["success"], result["link_id"]) == (True, str(link.id))
        assert [(link.external_product_id, link.sync_enabled) for link in links] == [
            ("4710", True),
            ("4711", True),
            ("4712", True),
        ]


class TestAnItemWithoutASku:
    """
    BUG-842. A sync calls the product it makes of such an item WOOCOMMERCE-<the item's id>. WooCommerce refuses
    a SKU that it has, but the item has none: a push of a product that was unlinked from it made a second item.
    """

    @pytest_asyncio.fixture
    async def unlinked(self, shop, db):
        product, connect, service = shop
        product.sku = "WOOCOMMERCE-4711"
        await db.commit()
        return product, await connect(f"{CONSUMER_KEY}:{CONSUMER_SECRET}"), service

    async def test_it_is_not_created_again(self, unlinked, network):
        product, integration, service = unlinked
        network.answer("GET", f"{PRODUCTS_URL}/4711", httpx.Response(200, json={"id": 4711, "name": " Widget"}))

        result = await service.push_product_to_store(product, integration)

        assert (result["success"], result["error_code"]) == (False, "DUPLICATE_SKU")
        assert result["error"] == "This product already exists in WooCommerce: Widget"
        assert network.sent == [("GET", f"{PRODUCTS_URL}/4711")]

    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param(
                httpx.Response(404, json={"code": "woocommerce_rest_product_invalid_id"}), id="the store lacks it"
            ),
            pytest.param(httpx.Response(200, json={"id": 4711, "name": "Teapot"}), id="another store's namesake"),
        ],
    )
    async def test_one_the_store_does_not_have_is_created(self, unlinked, network, answer):
        product, integration, service = unlinked
        network.answer("GET", f"{PRODUCTS_URL}/4711", answer)
        network.answer("POST", PRODUCTS_URL, httpx.Response(201, json={"id": 4712}))

        result = await service.push_product_to_store(product, integration)

        assert (result["success"], result["external_product_id"]) == (True, "4712")

    async def test_nothing_is_created_when_the_store_does_not_say(self, unlinked, network):
        product, integration, service = unlinked
        network.answer("GET", f"{PRODUCTS_URL}/4711", httpx.Response(403, json={"code": "forbidden"}))

        result = await service.push_product_to_store(product, integration)

        assert (result["success"], result["error_code"]) == (False, "STORE_CHECK_FAILED")
        assert "POST" not in {method for method, _ in network.sent}
