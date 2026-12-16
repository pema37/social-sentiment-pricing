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
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlmodel import select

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

    def test_one_reader_for_the_push_and_every_other_call(self):
        woo = importlib.import_module("services.integration.woocommerce_service")

        assert woo.parse_credentials(f"{CONSUMER_KEY}:{CONSUMER_SECRET}") == (CONSUMER_KEY, CONSUMER_SECRET)
        assert woo.WooCommerceService()._parse_credentials("ck_a:cs_b:c") == woo.parse_credentials("ck_a:cs_b:c")
        with pytest.raises(ValueError) as refused:
            woo.parse_credentials(f"{CONSUMER_KEY}|{CONSUMER_SECRET}")
        no_secret_in(str(refused.value))
