"""
update_price() reads the product before the update and after it (BUG-911, 2026-12-24).

A read that failed was taken for a product that is gone. Before the update, for a link without a
variant id, the merchant was told that the product was not in the store, whatever had failed. After
it, the update counted as failed, and the apply put the old price back over a price the store had.

The real ShopifyService, its reads included, on the stand-in store of
tests/test_r3b_push_a_throttled_price_push.py, which answers each request from a list.
"""

# ruff: noqa: F811

import logging

import httpx
import pytest

from tests.test_r3b_push_a_throttled_price_push import (  # noqa: F401  fixtures and helpers
    PRICING_LOGGER,
    SHOP,
    THROTTLED_TEXT,
    TOKEN,
    UNREACHABLE_TEXT,
    _Store,
    assert_nothing_secret_logged,
    fresh,
    pricing_records,
    refused_answer,
    throttled_answer,
    updated_answer,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(180)]


@pytest.fixture
def shopify(fresh, monkeypatch):
    """.service, and .store with the answers to its requests; no pause before the check."""
    store = _Store()
    for module in (fresh.shopify_pricing, fresh.shopify_products):
        monkeypatch.setattr(module, "RetryableClient", store.client)
    monkeypatch.setattr(fresh.shopify_pricing, "_VERIFICATION_DELAY_SECONDS", 0)
    pricing_logger = logging.getLogger(PRICING_LOGGER)
    monkeypatch.setattr(pricing_logger, "disabled", False)
    monkeypatch.setattr(pricing_logger, "propagate", True)
    store.service = fresh.shopify_service.ShopifyService()
    store.schemas = fresh.shopify_pricing
    return store


def product_answer(*variants: tuple[str, str]) -> dict:
    """The store's product with these variants: (id, price)."""
    edges = [{"node": {"id": f"gid://shopify/ProductVariant/{number}", "price": price}} for number, price in variants]
    return {"data": {"product": {"id": "gid://shopify/Product/1", "title": "Serum", "variants": {"edges": edges}}}}


GONE = {"data": {"product": None}}


def http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", f"https://{SHOP}/")
    return httpx.HTTPStatusError(f"{TOKEN}", request=request, response=httpx.Response(status, request=request))


def access_denied() -> dict:
    return {"errors": [{"message": "Access denied for product field.", "extensions": {"code": "ACCESS_DENIED"}}]}


def cannot_read() -> list:
    """What a read that fails may get."""
    return [throttled_answer(), http_error(503), httpx.ConnectTimeout(f"no answer {TOKEN}"), access_denied()]


async def update(shopify, *answers, variant_id: str | None = "2"):
    shopify.answers = list(answers)
    request = shopify.schemas.PriceUpdateRequest(
        external_product_id="1", external_variant_id=variant_id, new_price=39.2
    )
    return await shopify.service.update_price(SHOP, TOKEN, request)


def mutations(shopify) -> int:
    return sum("productVariantsBulkUpdate" in payload["query"] for payload in shopify.sent)


@pytest.mark.parametrize(
    ("answer", "result", "error"),
    [
        pytest.param(throttled_answer(), "rate_limited", THROTTLED_TEXT, id="throttled"),
        pytest.param(http_error(429), "rate_limited", "HTTP 429", id="HTTP 429"),
        pytest.param(http_error(401), "unauthorized", "HTTP 401", id="token refused"),
        pytest.param(
            access_denied(),
            "unauthorized",
            "Missing write_products scope — reconnect required: GraphQL error: Access denied for product field.",
            id="missing scope",
        ),
        pytest.param(httpx.ConnectTimeout(f"no answer {TOKEN}"), "failed", UNREACHABLE_TEXT, id="no connection"),
        pytest.param(http_error(503), "failed", "HTTP 503", id="store down"),
        pytest.param(http_error(404), "failed", "HTTP 404", id="no such shop"),
        pytest.param(GONE, "product_not_found", "No variant found", id="no such product"),
        pytest.param(product_answer(), "product_not_found", "No variant found", id="no variant"),
    ],
)
async def test_without_a_variant_id_the_answer_says_what_failed(shopify, caplog, answer, result, error):
    with caplog.at_level(logging.DEBUG):
        response = await update(shopify, answer, variant_id=None)

    assert (response.result.value, response.error, response.old_price) == (result, error, None)
    assert mutations(shopify) == 0
    assert_nothing_secret_logged(caplog)


async def test_without_a_variant_id_the_first_variant_is_updated(shopify):
    after = product_answer(("7", "39.20"), ("8", "50.00"))
    taken = updated_answer("39.20")
    response = await update(shopify, product_answer(("7", "40.00"), ("8", "50.00")), taken, after, variant_id=None)

    assert (response.result.value, response.old_price) == ("success", 40.0)
    assert shopify.sent[1]["variables"]["variants"][0]["id"] == "gid://shopify/ProductVariant/7"


async def test_the_old_price_is_the_updated_variants(shopify):
    before, after = product_answer(("1", "55.00"), ("2", "40.00")), product_answer(("1", "55.00"), ("2", "39.20"))

    response = await update(shopify, before, updated_answer(), after)

    assert (response.result.value, response.old_price, response.new_price) == ("success", 40.0, 39.2)


@pytest.mark.parametrize("failure", range(4))
async def test_with_a_variant_id_a_failed_read_does_not_stop_the_update(shopify, failure):
    response = await update(shopify, cannot_read()[failure], updated_answer(), product_answer(("2", "39.20")))

    assert (response.result.value, response.old_price, response.new_price) == ("success", None, 39.2)


@pytest.mark.parametrize("failure", range(4))
async def test_when_the_check_cannot_read_the_store_the_updates_answer_decides(shopify, caplog, failure):
    with caplog.at_level(logging.INFO):
        response = await update(shopify, product_answer(("2", "40.00")), updated_answer(), cannot_read()[failure])

    assert (response.result.value, response.old_price, response.new_price, response.error) == (
        "success",
        40.0,
        39.2,
        None,
    )
    assert mutations(shopify) == 1
    assert [record.levelno for record in pricing_records(caplog)] == [logging.WARNING, logging.INFO]
    assert_nothing_secret_logged(caplog)


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(updated_answer("40.00"), id="another price"),
        pytest.param(updated_answer("n/a"), id="no price"),
        pytest.param({"data": {"productVariantsBulkUpdate": {"productVariants": [], "userErrors": []}}}, id="nothing"),
    ],
)
async def test_an_answer_without_the_new_price_is_no_success(shopify, answer):
    response = await update(shopify, product_answer(("2", "40.00")), answer, http_error(503))

    assert response.result.value == "failed"
    assert response.error == "Price verification failed: Could not read the store's price after the update"


@pytest.mark.parametrize(
    ("after", "said"),
    [
        pytest.param(product_answer(("2", "40.00")), "Expected 39.20, but Shopify shows 40.00", id="another price"),
        pytest.param(GONE, "Could not fetch product after update", id="product gone"),
    ],
)
async def test_a_check_that_reads_something_else_still_fails(shopify, after, said):
    response = await update(shopify, product_answer(("2", "40.00")), updated_answer("39.20"), after)

    assert (response.result.value, response.error) == ("failed", f"Price verification failed: {said}")


@pytest.mark.parametrize("others", [("1", "39.20"), ("1", "55.00")], ids=["same price", "another price"])
@pytest.mark.parametrize(("answered", "result"), [("39.20", "success"), ("40.00", "failed")])
async def test_a_variant_the_check_does_not_read_is_not_judged_by_another(shopify, others, answered, result):
    """A read gives a product's first 250 variants; this one is not among them."""
    product = product_answer(others)

    response = await update(shopify, product, updated_answer(answered), product)

    assert (response.result.value, response.old_price) == (result, None)


async def test_a_refused_update_is_not_checked(shopify):
    refusal = refused_answer({"field": None, "message": "Product variant does not exist", "code": None})

    response = await update(shopify, http_error(503), refusal)

    assert (response.result.value, response.error) == (
        "failed",
        "Shopify rejected update: Product variant does not exist",
    )
