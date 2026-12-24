"""
A price update of a WooCommerce product or variation: what is read before it and after it, and what
decides when the store cannot be read (BUG-1108, 2026-12-24).

A product names its variations by id only. The price before the update and the check after it took the
product's price, so an update of a variation counted as failed, and ActualPrice kept the old price
while the store sold at the new one. The same happened when the store took the price and then could
not be read. Shopify's side: test_shopify_price_read_failures.py (BUG-911).

Nothing leaves the process: see conftest.py in this directory.
"""

import importlib
import json
import logging
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

STORE = "https://shop.example"
KEYS = "ck_0123456789:cs_0123456789"
REMOTE_TEXT = "REMOTE-7f3a-<script>"
PRODUCT = f"{STORE}/wp-json/wc/v3/products/42"
VARIATION = f"{PRODUCT}/variations/7"
NOT_READ = "Price verification failed: Verification error"

WHERE = [pytest.param(None, PRODUCT, id="product"), pytest.param("7", VARIATION, id="variation")]
UNREADABLE = [
    pytest.param(httpx.Response(500, text=REMOTE_TEXT), id="500"),
    pytest.param(httpx.Response(403, text=REMOTE_TEXT), id="403"),
    pytest.param(httpx.ConnectError(REMOTE_TEXT), id="connect-error"),
    pytest.param(httpx.Response(200, text=REMOTE_TEXT), id="not-json"),
    pytest.param(httpx.Response(200, json={"id": 42, "price": REMOTE_TEXT}), id="price-is-no-number"),
]


def item(price, **more):
    """What the store answers for a product, or for a variation, at that price."""
    return httpx.Response(200, json={"id": 42, "price": price, "regular_price": price, "sale_price": "", **more})


class Store:
    """A store whose reads answer `before` until it took an update, and `after` from then on."""

    def __init__(self, network, url, *, before, put, after):
        self.sent = None
        network.answer("PUT", url, lambda request: self._take(request, put))
        network.answer("GET", url, lambda _request: self._raised(after if self.sent else before))

    def _take(self, request, put):
        self.sent = json.loads(request.content)
        return put

    @staticmethod
    def _raised(answer):
        if isinstance(answer, BaseException):
            raise answer
        return answer


@pytest.fixture
def woo(network):
    network.resolve("shop.example")
    schemas = importlib.import_module("services.integration.schemas")
    service = importlib.import_module("services.integration.woocommerce_service").WooCommerceService()

    async def update(variation_id=None, new_price=25.0, **more):
        request = schemas.PriceUpdateRequest(
            external_product_id="42", external_variant_id=variation_id, new_price=new_price, **more
        )
        return await service.update_price(STORE, KEYS, request)

    return SimpleNamespace(network=network, update=update)


@pytest.mark.parametrize(("variation_id", "url"), WHERE)
async def test_the_price_is_read_where_it_is_written(woo, variation_id, url):
    """The product's own address answers nothing here: a request for it would fail the test."""
    store = Store(woo.network, url, before=item("19.99"), put=item("25.00"), after=item("25.00"))

    response = await woo.update(variation_id)

    assert (response.result.value, response.error) == ("success", None)
    assert Decimal(str(response.old_price)) == Decimal("19.99")
    assert store.sent == {"regular_price": "25.0"}
    assert [method for method, _url in woo.network.sent] == ["GET", "PUT", "GET"]
    assert {sent_url for _method, sent_url in woo.network.sent} == {url}


@pytest.mark.parametrize(("variation_id", "url"), WHERE)
async def test_a_price_the_store_did_not_keep_is_a_failure_whatever_its_answer_said(woo, variation_id, url):
    """A plugin that puts its own price back after the update."""
    Store(woo.network, url, before=item("19.99"), put=item("25.00"), after=item("19.99"))

    response = await woo.update(variation_id)

    assert response.result.value == "failed"
    assert response.error == "Price verification failed: Expected $25.0, but WooCommerce shows $19.99"


@pytest.mark.parametrize("unreadable", UNREADABLE)
@pytest.mark.parametrize(("variation_id", "url"), WHERE)
async def test_the_answer_to_the_update_decides_when_the_check_cannot_read_the_store(
    woo, caplog, variation_id, url, unreadable
):
    Store(woo.network, url, before=item("19.99"), put=item("25.00"), after=unreadable)

    with caplog.at_level(logging.DEBUG):
        response = await woo.update(variation_id)

    assert (response.result.value, response.error) == ("success", None)
    [warning] = [record for record in caplog.records if "Could not verify the price update" in record.message]
    assert (warning.levelname, warning.exc_info) == ("WARNING", None)
    assert "Price verification failed" not in caplog.text
    assert REMOTE_TEXT not in caplog.text


async def test_a_sale_price_the_answer_holds_counts_too(woo):
    """With a compare-at price the new price is the sale price, and the store's answer says so."""
    put = httpx.Response(200, json={"id": 42, "price": "25.00", "regular_price": "30.00", "sale_price": "25.00"})
    store = Store(woo.network, PRODUCT, before=item("19.99"), put=put, after=httpx.Response(500))

    response = await woo.update(compare_at_price=30.0)

    assert response.result.value == "success"
    assert store.sent == {"sale_price": "25.0", "regular_price": "30.0"}


@pytest.mark.parametrize(
    "put",
    [
        pytest.param(item("19.99"), id="the-old-price"),
        pytest.param(item(""), id="no-price"),
        pytest.param(item("NaN"), id="not-a-price"),
        pytest.param(httpx.Response(200, json=[]), id="not-a-product"),
        pytest.param(httpx.Response(200, text=REMOTE_TEXT), id="not-json"),
    ],
)
async def test_nothing_that_says_the_new_price_is_a_failure(woo, put):
    Store(woo.network, PRODUCT, before=item("19.99"), put=put, after=httpx.Response(500))

    response = await woo.update()

    assert (response.result.value, response.error) == ("failed", NOT_READ)


@pytest.mark.parametrize(
    "gone",
    [pytest.param(httpx.Response(404), id="404"), pytest.param(item("25.00", status="trash"), id="in-the-trash")],
)
async def test_a_product_that_is_gone_at_the_check_is_a_failure(woo, gone):
    Store(woo.network, PRODUCT, before=item("19.99"), put=item("25.00"), after=gone)

    response = await woo.update()

    assert (response.result.value, response.error) == (
        "failed",
        "Price verification failed: Could not fetch product after update",
    )


async def test_an_old_price_that_cannot_be_read_does_not_stop_the_update(woo):
    Store(woo.network, VARIATION, before=httpx.Response(500), put=item("25.00"), after=item("25.00"))

    response = await woo.update("7")

    assert (response.result.value, response.old_price) == ("success", None)
