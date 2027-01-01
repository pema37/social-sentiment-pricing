"""
A price update of a WooCommerce product or variation: what is read before it and after it, and what
decides when the store cannot be read (BUG-1108, 2026-12-24).

A product names its variations by id only. The price before the update and the check after it took the
product's price, so an update of a variation counted as failed, and ActualPrice kept the old price
while the store sold at the new one. The same happened when the store took the price and then could
not be read. Shopify's side: test_shopify_price_read_failures.py (BUG-911).

And which price is written: the sale price of an item on sale, which is what the shop charges (BUG-1155).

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
UNEXPECTED = "The store returned an unexpected answer"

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


PLANNED = {"date_on_sale_from": "2099-02-01T00:00:00", "date_on_sale_to": None}
ENDED = {"date_on_sale_from": None, "date_on_sale_to": "2020-02-01T00:00:00"}


class SaleShop:
    """
    An item with a sale price, kept as WooCommerce keeps it (WC_Product_Data_Store_CPT::handle_updated_props):
    a sale price that is not below the regular one is dropped, and the shop charges the sale price while the
    sale is on. `dates`: of a sale that is not on now (PLANNED, ENDED); "" clears one, null leaves it as it is.
    """

    def __init__(self, network, url, *, sale="15.00", dates=None):
        self.regular, self.sale, self.sent = "20.00", sale, None
        self.dates = dates or {"date_on_sale_from": None, "date_on_sale_to": None}
        network.answer("PUT", url, self._take)
        network.answer("GET", url, lambda _request: self._as_it_is())

    @property
    def on_sale(self):
        return self.sale != "" and not any(self.dates.values())

    @property
    def price(self):
        return self.sale if self.on_sale else self.regular

    def _take(self, request):
        self.sent = json.loads(request.content)
        self.regular = self.sent.get("regular_price", self.regular)
        self.sale = self.sent.get("sale_price", self.sale)
        self.dates = {
            name: date if self.sent.get(name) is None else self.sent[name] for name, date in self.dates.items()
        }
        if self.sale and Decimal(self.sale) >= Decimal(self.regular):
            self.sale = ""
        return self._as_it_is()

    def _as_it_is(self):
        # WooCommerce answers a sale price of "0" with an empty one: PHP takes "0" for false.
        sale = "" if self.sale == "0" else self.sale
        prices = {"price": self.price, "regular_price": self.regular, "sale_price": sale}
        return httpx.Response(200, json={"id": 42, "on_sale": self.on_sale, **self.dates, **prices})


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


@pytest.mark.parametrize("new_price", [16.0, 14.0], ids=["above-the-sale-price", "below-the-sale-price"])
@pytest.mark.parametrize(("variation_id", "url"), WHERE)
async def test_a_new_price_of_an_item_on_sale_is_its_sale_price(woo, variation_id, url, new_price):
    """The regular price is the merchant's: the shop comes back to it after the sale (BUG-1155)."""
    shop = SaleShop(woo.network, url)

    response = await woo.update(variation_id, new_price)

    assert (response.result.value, response.error, response.old_price) == ("success", None, 15.0)
    assert shop.sent == {"sale_price": str(new_price)}
    assert (float(shop.price), shop.regular, shop.on_sale) == (new_price, "20.00", True)


@pytest.mark.parametrize("new_price", [20.0, 22.0], ids=["the-regular-price", "above-the-regular-price"])
async def test_a_new_price_that_leaves_nothing_to_cross_out_ends_the_sale(woo, new_price):
    shop = SaleShop(woo.network, PRODUCT)

    response = await woo.update(new_price=new_price)

    assert (response.result.value, response.error) == ("success", None)
    assert (float(shop.price), float(shop.regular), shop.on_sale) == (new_price, new_price, False)


async def test_a_new_price_of_a_product_given_away_is_its_sale_price(woo):
    shop = SaleShop(woo.network, PRODUCT, sale="0")

    response = await woo.update(new_price=16.0)

    assert (response.result.value, response.error, response.old_price) == ("success", None, 0.0)
    assert (shop.price, shop.regular, shop.on_sale) == ("16.0", "20.00", True)


NOT_ON_NOW = [pytest.param(PLANNED, id="planned"), pytest.param(ENDED, id="ended")]


@pytest.mark.parametrize("dates", NOT_ON_NOW)
async def test_a_sale_that_is_not_on_now_is_left_as_it_is(woo, dates):
    """Its sale price was read as the price, before the update and at the check after it."""
    shop = SaleShop(woo.network, PRODUCT, dates=dates)

    response = await woo.update(new_price=22.0)

    assert (response.result.value, response.error, response.old_price) == ("success", None, 20.0)
    assert shop.sent == {"regular_price": "22.0"}
    assert (shop.price, shop.sale, shop.dates) == ("22.0", "15.00", dates)


@pytest.mark.parametrize("dates", NOT_ON_NOW)
async def test_a_compare_at_price_is_crossed_out_from_now_on(woo, dates):
    """The dates of the other sale held it back, and the shop charged the compare-at price."""
    shop = SaleShop(woo.network, PRODUCT, dates=dates)

    response = await woo.update(new_price=25.0, compare_at_price=30.0)

    assert (response.result.value, response.error) == ("success", None)
    assert (shop.price, shop.regular, shop.on_sale) == ("25.0", "30.0", True)


async def test_the_dates_of_a_sale_that_is_on_stay(woo):
    """It ends when the merchant planned it to end."""
    until = httpx.Response(
        200,
        json={
            "id": 42,
            "on_sale": True,
            "price": "15.00",
            "regular_price": "20.00",
            "sale_price": "15.00",
            "date_on_sale_from": None,
            "date_on_sale_to": "2099-02-01T00:00:00",
        },
    )
    store = Store(woo.network, PRODUCT, before=until, put=item("16.00"), after=item("16.00"))

    await woo.update(new_price=16.0, compare_at_price=20.0)

    assert store.sent == {"sale_price": "16.0", "regular_price": "20.0"}


async def test_a_compare_at_price_that_is_not_above_the_new_price_is_not_sent(woo):
    """WooCommerce would drop the sale price and charge the lower compare-at price."""
    shop = SaleShop(woo.network, PRODUCT)

    response = await woo.update(new_price=22.0, compare_at_price=21.0)

    assert (response.result.value, shop.price, shop.on_sale) == ("success", "22.0", False)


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


@pytest.mark.parametrize(
    ("before", "answer"),
    [
        pytest.param(httpx.Response(500, text=REMOTE_TEXT), ("failed", "The store returned an error"), id="500"),
        pytest.param(httpx.Response(401, text=REMOTE_TEXT), ("unauthorized", "Unauthorized"), id="401"),
        pytest.param(httpx.Response(404, text=REMOTE_TEXT), ("product_not_found", "Product not found"), id="404"),
        pytest.param(httpx.Response(200, text=REMOTE_TEXT), ("failed", UNEXPECTED), id="not-json"),
        pytest.param(httpx.Response(200, json=[]), ("failed", UNEXPECTED), id="not-a-product"),
        pytest.param(httpx.Response(200, json={"message": REMOTE_TEXT}), ("failed", UNEXPECTED), id="a-message"),
        pytest.param(httpx.ConnectError(REMOTE_TEXT), ("failed", "Could not reach the store"), id="connect-error"),
    ],
)
@pytest.mark.parametrize(("variation_id", "url"), WHERE)
async def test_nothing_is_written_to_an_item_that_cannot_be_read(woo, variation_id, url, before, answer):
    """It may be on sale: a new regular price would leave the shop at the sale price, and lose the old one."""
    store = Store(woo.network, url, before=before, put=item("25.00"), after=item("25.00"))

    response = await woo.update(variation_id)

    assert (response.result.value, response.error, response.old_price) == (*answer, None)
    assert store.sent is None
    assert {method for method, _url in woo.network.sent} == {"GET"}
