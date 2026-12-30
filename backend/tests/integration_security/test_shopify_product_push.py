"""
ProductSyncService._push_to_shopify: how a product is created in a merchant's Shopify store
(BUG-469), and the one API version every Shopify request of the service uses.

ShopifyService.API_VERSION is "2025-10". Shopify stopped supporting 2025-10 on 2026-10-16
and answers its requests from the oldest version it supports, 2026-01 today. In 2026-01 and
later productCreate's `input: ProductInput` argument is deprecated, and ProductInput has
neither `variants` nor `bodyHtml`; the push sent both, so Shopify refused every product it
was asked to create. The push now creates the product with productCreate(product:
ProductCreateInput), which gives it one default variant, and sets that variant's price and
SKU with productVariantsBulkUpdate (shopify.dev/docs/api/admin-graphql/2026-01/mutations/...).

Two mutations can stop halfway: the product is created and its price or SKU is refused.
The product is then deleted again (productDelete), so the store keeps nothing half made and
the push can be tried again. When the delete fails as well, the result carries the store
product's ids (error_code PRODUCT_INCOMPLETE), so that the caller still links the product
(test_product_sync_bulk_relink.py, TestShopifyPushThatStopsHalfway) instead of leaving a
product in the store that nothing knows about.

ProductSyncService used to build its Shopify URLs from SHOPIFY_API_VERSION, a copy of
ShopifyService.API_VERSION. Its requests now go through ShopifyService._graphql(): the URL
and the version come from ShopifyService, and so does the warning BUG-463 added for an
answer served by another version.

productCreate is not sent again after an answer that never came (BUG-470): it may have
created the product. Every failure that may have come after Shopify created it (an HTTP
5xx, an answer lost on the way, top-level GraphQL errors, an answer that cannot be read)
tells the merchant to check the store before pushing again; only a timeout did. A request
Shopify throttled (THROTTLED, ShopifyThrottledError since BUG-472) did not run at all: it
is sent once more after the wait the store's cost bucket needs, and a throttled variant
update no longer deletes the product it was about to complete.

Shopify takes a second product with the SKU of another. Since 2026-12-29 (BUG-667) the push asks
for the SKU before it creates anything (TestAnItemWithTheSku).

Everything real but the network (conftest.py). The shop's GraphQL endpoint is a fake that
records every request (`Shop`); no database: _push_to_shopify writes nothing itself.
"""

import asyncio
import importlib
import json
import logging
import re
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
TOKEN = "shpat_the_merchants_access_token"

# The documents the push sends, whitespace collapsed.
CREATE = (
    "mutation ProductCreate($product: ProductCreateInput!) { productCreate(product: $product) { "
    "product { id variants(first: 1) { edges { node { id } } } } userErrors { field message } } }"
)
UPDATE = (
    "mutation ProductVariantsBulkUpdate($productId: ID!, $variants: [ProductVariantsBulkInput!]!) { "
    "productVariantsBulkUpdate(productId: $productId, variants: $variants) { "
    "productVariants { id } userErrors { field message } } }"
)
DELETE = (
    "mutation ProductDelete($input: ProductDeleteInput!) { productDelete(input: $input) { "
    "deletedProductId userErrors { field message } } }"
)

# The input fields shopify.dev documents in 2026-01 and in the latest version (2026-10)
# alike (.../admin-graphql/{2026-01,latest}/input-objects/<name>.md, read 2026-12-11).
PRODUCT_CREATE_INPUT = {
    "category",
    "claimOwnership",
    "collectionsToJoin",
    "combinedListingRole",
    "descriptionHtml",
    "giftCard",
    "giftCardTemplateSuffix",
    "handle",
    "metafields",
    "productOptions",
    "productType",
    "requiresSellingPlan",
    "seo",
    "status",
    "tags",
    "templateSuffix",
    "title",
    "vendor",
}
PRODUCT_VARIANTS_BULK_INPUT = {
    "compareAtPrice",
    "id",
    "inventoryItem",
    "inventoryPolicy",
    "inventoryQuantities",
    "mediaId",
    "mediaSrc",
    "metafields",
    "optionValues",
    "price",
    "quantityAdjustments",
    "requiresComponents",
    "showUnitPrice",
    "taxCode",
    "taxable",
    "unitPriceMeasurement",
}
INVENTORY_ITEM_INPUT = {
    "cost",
    "countryCodeOfOrigin",
    "countryHarmonizedSystemCodes",
    "harmonizedSystemCode",
    "measurement",
    "provinceCodeOfOrigin",
    "requiresShipping",
    "sku",
    "tracked",
}
PRODUCT_DELETE_INPUT = {"id"}

PRODUCT_GID = "gid://shopify/Product/42"
VARIANT_GID = "gid://shopify/ProductVariant/7"
CREATED = {"product": {"id": PRODUCT_GID, "variants": {"edges": [{"node": {"id": VARIANT_GID}}]}}, "userErrors": []}

SUCCESS = {"success": True, "external_product_id": "42", "external_variant_id": "7", "platform": "shopify"}
PRICE_REFUSED = [{"field": ["variants", "0", "price"], "message": "Price must be greater than or equal to 0"}]

# What the merchant is told when productCreate may have created the product without the push
# getting its id, and the results of a create that cannot have created anything.
MAY_EXIST = "The product may have been created anyway: check the store before you push it again."
PUSH_FAILED = {"success": False, "error": "Could not push the product to Shopify", "error_code": "UNKNOWN_ERROR"}
RATE_LIMITED = {
    "success": False,
    "error": "Shopify is rate limiting this app's requests to the store, so the product was not created. "
    "Try again later.",
    "error_code": "RATE_LIMITED",
}

# Shopify's answer for an error inside Shopify: HTTP 200 and a top-level error whose code is
# INTERNAL_SERVER_ERROR, which the GraphQL Admin API gives in place of an HTTP 500 in most
# cases (shopify.dev/docs/api/admin-graphql/2026-01, "Error handling").
INTERNAL_ERROR = {
    "errors": [
        {
            "message": "Internal error.\nRequest ID: 1b355a21-7117-44c5-8d8b-8948082f40a8.",
            "extensions": {"code": "INTERNAL_SERVER_ERROR", "requestId": "1b355a21-7117-44c5-8d8b-8948082f40a8"},
        }
    ]
}


# Top-level errors by which Shopify refuses a request as a whole, before running any of it
# (admin-graphql/2026-01, "Error handling"; apps/build/apis/graphql-admin/rate-limits, "Single
# query limit"; the MAX_COST_EXCEEDED message is the one of the reference's sample).
REFUSED_BEFORE_RUNNING = [
    pytest.param(
        "ACCESS_DENIED",
        "Access denied for productCreate field. Required access: `write_products` access scope.",
        id="access-denied",
    ),
    pytest.param("SHOP_INACTIVE", "Shop is not active.", id="shop-inactive"),
    pytest.param(
        "MAX_COST_EXCEEDED",
        "Query cost is 2003, which exceeds the single query max cost limit (1000).",
        id="max-cost-exceeded",
    ),
]
ACCESS_DENIED_ERROR = {
    "message": "Access denied for productCreate field.",
    "extensions": {"code": "ACCESS_DENIED"},
}
# productDelete's answer for a product the shop does not have (admin-graphql/2026-01/mutations/
# productDelete, its example for gid://shopify/Product/-1).
PRODUCT_DOES_NOT_EXIST = {
    "deletedProductId": None,
    "userErrors": [{"field": ["id"], "message": "Product does not exist"}],
}


def answer(field: str, payload) -> httpx.Response:
    return httpx.Response(200, json={"data": {field: payload}})


def variants_found(*variants: dict, more: str | None = None) -> dict:
    """What the search for a SKU answers: these variants, and the cursor of its next page if there is one."""
    return {"nodes": list(variants), "pageInfo": {"hasNextPage": more is not None, "endCursor": more}}


def variant(sku: str | None, number: int = 11, product: int = 12, title: str = "The store's widget") -> dict:
    return {
        "id": f"gid://shopify/ProductVariant/{number}",
        "sku": sku,
        "product": {"id": f"gid://shopify/Product/{product}", "title": title},
    }


def throttled() -> httpx.Response:
    """
    Shopify's answer to a request the app's cost bucket for the store cannot pay for: HTTP 200
    and a THROTTLED error (shopify.dev/docs/api/usage/response-codes), given before anything
    runs. The bucket holds 0 of the 100 points (5% of 2,000) the next request waits for, and
    gets 10 back each second: the store's next request waits 10 s (BUG-472). Slower than any
    plan restores, so that the wait outlasts any pause of the test's own; use it with `waits`,
    which records that wait instead of sleeping it.
    """
    return httpx.Response(
        200,
        json={
            "errors": [
                {
                    "message": "Throttled",
                    "extensions": {"code": "THROTTLED", "documentation": "https://shopify.dev/api/usage/rate-limits"},
                }
            ],
            "extensions": {
                "cost": {
                    "requestedQueryCost": 10,
                    "actualQueryCost": None,
                    "throttleStatus": {"maximumAvailable": 2000.0, "currentlyAvailable": 0, "restoreRate": 10.0},
                }
            },
        },
    )


class Shop:
    """
    The shop's Admin GraphQL endpoint (every POST to `url`). `sent` lists each request as
    (operation, its document with the whitespace collapsed, its variables). An operation is
    answered with `answers[operation]` when that is set (an httpx.Response, or an exception
    to raise, for every request; a list of them, one per request in turn, and once they are
    used up the shop's own answer), else the way a shop that takes it answers.
    `served_version`, when set, is the X-Shopify-API-Version header of those answers.

    The search for the product's SKU, which comes before all of that, is listed in `searches`
    (its variables) and not in `sent`. It finds nothing unless `answers["productVariants"]` says so.
    """

    OPERATIONS = ("productVariants", "productCreate", "productVariantsBulkUpdate", "productDelete", "product")

    def __init__(self, network, url: str = GRAPHQL_URL):
        self.searches: list[dict] = []
        self.sent: list[tuple[str, str, dict | None]] = []
        self.tokens: list[str | None] = []
        self.answers: dict[str, object] = {}
        self.served_version: str | None = None
        network.answer("POST", url, self)

    @property
    def operations(self) -> list[str]:
        return [operation for operation, _, _ in self.sent]

    def variables(self, operation: str) -> list[dict | None]:
        return [variables for name, _, variables in self.sent if name == operation]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        document = " ".join(body["query"].split())
        [operation] = [name for name in self.OPERATIONS if f"{name}(" in document]
        if operation == "productVariants":
            self.searches.append(body["variables"])
        else:
            self.sent.append((operation, document, body.get("variables")))
        self.tokens.append(request.headers.get("X-Shopify-Access-Token"))
        prepared = self.answers.get(operation)
        if isinstance(prepared, list):
            prepared = prepared.pop(0) if prepared else None
        if isinstance(prepared, BaseException):
            raise prepared
        if prepared is not None:
            return prepared
        payload = {
            "productVariants": variants_found(),
            "productCreate": CREATED,
            "productVariantsBulkUpdate": {"productVariants": [{"id": VARIANT_GID}], "userErrors": []},
            "productDelete": {"deletedProductId": PRODUCT_GID, "userErrors": []},
            "product": {"id": PRODUCT_GID},
        }[operation]
        headers = {"X-Shopify-API-Version": self.served_version} if self.served_version else None
        return httpx.Response(200, json={"data": {operation: payload}}, headers=headers)


@pytest.fixture
def shop(network):
    return Shop(network)


@pytest.fixture
def module():
    return importlib.import_module("services.integration.product_sync_service")


def widget(**changes) -> SimpleNamespace:
    """A product as push_product_to_store hands it on (models.product.Product's fields the push reads)."""
    fields = {
        "id": uuid4(),
        "name": "Widget",
        "description": "<p>A widget</p>",
        "category": "Gadgets",
        "sku": "W-1",
        "current_price": Decimal("19.99"),
        "is_active": True,
    }
    return SimpleNamespace(**{**fields, **changes})


SHOPIFY_SERVICE_LOGGER = "services.integration.shopify_service"


@pytest.fixture
def version_warnings(monkeypatch):
    """
    version_warnings(caplog) -> the API version warnings ShopifyService logged. Every test
    starts with none remembered (each is logged once per shop and served version).
    """
    monkeypatch.setattr(importlib.import_module(SHOPIFY_SERVICE_LOGGER), "_api_version_mismatches", set())

    def logged(caplog) -> list[str]:
        return [
            record.getMessage()
            for record in caplog.records
            if record.name == SHOPIFY_SERVICE_LOGGER and "API version mismatch" in record.getMessage()
        ]

    return logged


@pytest.fixture
def waits(shop, monkeypatch):
    """
    The pauses the rate-limit tracker puts before a request (RateLimitTracker.wait_if_needed),
    recorded instead of slept, as (requests the shop had been sent by then, seconds). After a
    THROTTLED answer ShopifyService._graphql() marks the store as rate limited until its cost
    bucket can pay again, and RetryableClient's next request for the store waits that long.
    The clock does not move on: every later request of the test waits as well.
    """
    rate_limit = importlib.import_module("services.integration.rate_limit")
    recorded: list[tuple[int, float]] = []

    async def sleep(seconds: float) -> None:
        recorded.append((len(shop.sent), seconds))

    monkeypatch.setattr(rate_limit, "asyncio", SimpleNamespace(sleep=sleep, Lock=asyncio.Lock))
    return recorded


@pytest.fixture
def push(module, network, monkeypatch):
    """push(product=None, store_url=SHOP) -> what _push_to_shopify returns for that product."""
    monkeypatch.setattr(module, "decrypt_token", lambda _ciphertext: TOKEN)

    async def run(product=None, store_url=SHOP):
        integration = SimpleNamespace(id=uuid4(), store_url=store_url, access_token_encrypted=b"ciphertext")
        return await module.ProductSyncService(db=AsyncMock())._push_to_shopify(product or widget(), integration)

    return run


# ---------------------------------------------------------------------------
# What the store has already
# ---------------------------------------------------------------------------

NOT_ASKED = "Could not check whether the store already has an item with this SKU. Nothing was created: try again later."


class TestAnItemWithTheSku:
    """Nothing links the product to it: it was unlinked, or the product was imported from a file (BUG-667)."""

    @pytest.mark.parametrize("sku_there", ["W-1", " w-1 "])
    async def test_is_not_created_a_second_time(self, push, shop, sku_there):
        shop.answers["productVariants"] = answer("productVariants", variants_found(variant("W-10"), variant(sku_there)))

        assert await push() == {
            "success": False,
            "error": "An item with SKU 'W-1' already exists in Shopify: The store's widget",
            "error_code": "DUPLICATE_SKU",
        }
        assert shop.sent == []

    async def test_is_none_when_its_sku_only_contains_the_one_asked_for(self, push, shop):
        others = variants_found(variant("W-10"), variant("RED-W-1"), variant(None), variant(""))
        shop.answers["productVariants"] = answer("productVariants", others)

        assert await push() == SUCCESS

    async def test_is_looked_for_on_every_page(self, push, shop):
        pages = [variants_found(variant("W-10"), more="second"), variants_found(variant("W-1"))]
        shop.answers["productVariants"] = [answer("productVariants", page) for page in pages]

        assert (await push())["error_code"] == "DUPLICATE_SKU"
        assert [search["after"] for search in shop.searches] == [None, "second"]
        assert shop.sent == []

    @pytest.mark.parametrize(
        ("found", "is_it"),
        [
            pytest.param(variant(None, number=77), True, id="its-variant"),
            pytest.param(variant("", product=77), True, id="its-product"),
            pytest.param(variant("SHOPIFY-77"), True, id="a-copy-the-push-made"),
            pytest.param(variant(None, number=7, product=770), False, id="another"),
        ],
    )
    async def test_is_the_one_a_sync_named_the_product_after(self, push, shop, found, is_it):
        """An item without a SKU is imported as "SHOPIFY-<its id>". The store's item still has none."""
        shop.answers["productVariants"] = answer("productVariants", variants_found(found))

        result = await push(widget(sku="SHOPIFY-77"))

        assert result.get("error_code") == ("DUPLICATE_SKU" if is_it else None)
        assert shop.searches[0]["query"] == 'sku:"SHOPIFY-77" OR id:77 OR product_id:77'

    @pytest.mark.parametrize(
        ("sku", "asked"),
        [
            (' 5" pipe:A OR sku:* ', 'sku:"5\\" pipe:A OR sku:*"'),
            ("back\\slash", 'sku:"back\\\\slash"'),
            ("SHOPIFY-1 OR id:2", 'sku:"SHOPIFY-1 OR id:2"'),
        ],
    )
    async def test_is_searched_by_the_whole_sku_whatever_is_in_it(self, push, shop, sku, asked):
        await push(widget(sku=sku))

        assert [search["query"] for search in shop.searches] == [asked]

    @pytest.mark.parametrize("sku", [None, "", "  "])
    async def test_is_not_looked_for_without_a_sku(self, push, shop, sku):
        shop.answers["productVariants"] = answer("productVariants", variants_found(variant(None), variant("")))

        assert await push(widget(sku=sku)) == SUCCESS
        assert shop.searches == []

    @pytest.mark.parametrize(
        ("failure", "error", "error_code"),
        [
            pytest.param(httpx.Response(401), "Invalid Shopify credentials", "INVALID_CREDENTIALS", id="401"),
            pytest.param(httpx.Response(429), RATE_LIMITED["error"], "RATE_LIMITED", id="429"),
            pytest.param(httpx.Response(503), NOT_ASKED, "STORE_CHECK_FAILED", id="503"),
            pytest.param(httpx.ReadTimeout("slow"), NOT_ASKED, "STORE_CHECK_FAILED", id="timeout"),
            pytest.param(httpx.Response(200, json=INTERNAL_ERROR), NOT_ASKED, "STORE_CHECK_FAILED", id="its-error"),
            pytest.param(httpx.Response(200, json={"data": {}}), NOT_ASKED, "STORE_CHECK_FAILED", id="no-answer"),
        ],
    )
    async def test_may_be_there_when_shopify_does_not_say(self, push, shop, waits, failure, error, error_code):
        shop.answers["productVariants"] = failure

        assert await push() == {"success": False, "error": error, "error_code": error_code}
        assert shop.sent == []

    async def test_may_be_there_behind_a_thousand_similar_ones(self, push, shop):
        shop.answers["productVariants"] = answer("productVariants", variants_found(variant("W-10"), more="next"))

        result = await push()

        assert result["error_code"] == "STORE_CHECK_FAILED"
        assert "too many items with a similar SKU" in result["error"]  # trying again would not help
        assert len(shop.searches) == 10
        assert shop.sent == []


# ---------------------------------------------------------------------------
# What is sent
# ---------------------------------------------------------------------------


class TestWhatIsSent:
    async def test_the_product_is_created_then_its_default_variant_gets_price_and_sku(self, push, shop, network):
        result = await push()

        assert result == SUCCESS
        assert shop.sent == [
            (
                "productCreate",
                CREATE,
                {
                    "product": {
                        "title": "Widget",
                        "descriptionHtml": "<p>A widget</p>",
                        "productType": "Gadgets",
                        "status": "ACTIVE",
                    }
                },
            ),
            (
                "productVariantsBulkUpdate",
                UPDATE,
                {
                    "productId": PRODUCT_GID,
                    "variants": [{"id": VARIANT_GID, "price": "19.99", "inventoryItem": {"sku": "W-1"}}],
                },
            ),
        ]
        assert shop.searches == [{"query": 'sku:"W-1"', "after": None}]
        assert network.sent == [("POST", GRAPHQL_URL)] * 3
        assert shop.tokens == [TOKEN] * 3

    async def test_only_arguments_and_fields_shopify_documents_for_2026_01_and_later(self, push, shop):
        """What broke the push: productCreate(input: ProductInput) with `bodyHtml` and `variants`."""
        await push()

        [(_, create, created), (_, update, updated)] = shop.sent
        assert "productCreate(product: $product)" in create
        assert "input:" not in create and not re.search(r"\bProductInput\b", create)
        assert set(created) == {"product"}
        assert set(created["product"]) <= PRODUCT_CREATE_INPUT
        assert set(updated) == {"productId", "variants"}
        [variant] = updated["variants"]
        assert set(variant) <= PRODUCT_VARIANTS_BULK_INPUT
        assert set(variant["inventoryItem"]) <= INVENTORY_ITEM_INPUT
        assert "productVariantsBulkUpdate(productId: $productId, variants: $variants)" in update

    @pytest.mark.parametrize(
        ("current_price", "sent"),
        [
            pytest.param(Decimal("19.99"), "19.99", id="decimal"),
            pytest.param(Decimal("1234.50"), "1234.50", id="trailing-zero-kept"),
            pytest.param(Decimal("1E+1"), "10", id="no-exponent"),
            pytest.param(Decimal("0.1") + Decimal("0.2"), "0.3", id="decimal-sum"),
            pytest.param(19.99, "19.99", id="a-float-stays-its-shortest-text"),
            pytest.param(None, "0", id="no-price-as-before"),
        ],
    )
    async def test_the_price_is_a_decimal_string(self, push, shop, current_price, sent):
        await push(widget(current_price=current_price))

        [updated] = shop.variables("productVariantsBulkUpdate")
        assert updated["variants"][0]["price"] == sent
        assert isinstance(updated["variants"][0]["price"], str)

    async def test_an_inactive_product_is_created_as_a_draft(self, push, shop):
        await push(widget(is_active=False))

        [created] = shop.variables("productCreate")
        assert created["product"]["status"] == "DRAFT"

    @pytest.mark.parametrize("sku", [None, ""])
    async def test_a_product_without_a_sku_sets_none(self, push, shop, sku):
        assert await push(widget(sku=sku)) == SUCCESS

        [updated] = shop.variables("productVariantsBulkUpdate")
        assert updated["variants"] == [{"id": VARIANT_GID, "price": "19.99"}]

    async def test_a_product_without_description_or_category(self, push, shop):
        await push(widget(description=None, category=None))

        [created] = shop.variables("productCreate")
        assert (created["product"]["descriptionHtml"], created["product"]["productType"]) == ("", "")

    async def test_no_vendor_is_sent(self, push, shop):
        """
        A product has no vendor (models.product.Product has no such field), and the push sent
        "vendor": "" for every one. ProductCreateInput.vendor is optional (a nullable String in
        admin-graphql/2026-01 and in the latest version, read 2026-12-11): it is left out.
        """
        assert await push() == SUCCESS

        [created] = shop.variables("productCreate")
        assert "vendor" not in created["product"]


# ---------------------------------------------------------------------------
# productCreate fails: nothing was created, nothing else is sent
# ---------------------------------------------------------------------------


class TestTheCreateFails:
    async def test_user_errors(self, push, shop):
        shop.answers["productCreate"] = answer(
            "productCreate",
            {
                "product": None,
                "userErrors": [
                    {"field": ["title"], "message": "Title can't be blank"},
                    {"field": ["handle"], "message": "Handle has already been taken"},
                ],
            },
        )

        result = await push()

        assert result == {
            "success": False,
            "error": "Title can't be blank; Handle has already been taken",
            "error_code": "API_ERROR",
        }
        assert shop.operations == ["productCreate"]

    async def test_graphql_errors(self, push, shop):
        """
        What Shopify answered the old shape with: the request is refused as a whole. Shopify's
        messages are passed on, and so is its advice for a mutation answered with top-level
        errors: check whether the change happened before retrying it (admin-graphql/2026-01,
        "Error handling"). Only an error in validation means that it did not run, and
        ShopifyService._graphql() raises the same ValueError for those as for an error
        inside Shopify (see INTERNAL_ERROR).
        """
        shop.answers["productCreate"] = httpx.Response(
            200,
            json={
                "errors": [
                    {
                        "message": "Variable $input of type ProductInput! was provided invalid value for bodyHtml "
                        "(Field is not defined on ProductInput)"
                    }
                ]
            },
        )

        result = await push()

        assert result["success"] is False
        assert result["error_code"] == "API_ERROR"
        assert result["error"].startswith("Shopify GraphQL error: Variable $input")
        assert result["error"].endswith(f"(Field is not defined on ProductInput). {MAY_EXIST}")
        assert shop.operations == ["productCreate"]

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param({"productCreate": {"product": None, "userErrors": []}}, id="no-product"),
            pytest.param({"productCreate": None}, id="null-payload"),
            pytest.param({}, id="no-payload"),
            pytest.param({"productCreate": {"product": {"variants": {"edges": []}}, "userErrors": []}}, id="no-id"),
            pytest.param(
                {"productCreate": {"product": {"id": "gid://shopify/Product/4 2"}, "userErrors": []}},
                id="not-a-product-id",
            ),
        ],
    )
    async def test_no_product_in_the_answer(self, push, shop, payload):
        shop.answers["productCreate"] = httpx.Response(200, json={"data": payload})

        result = await push()

        assert result == {"success": False, "error": "Shopify returned no product data", "error_code": "API_ERROR"}
        assert shop.operations == ["productCreate"]

    async def test_a_refused_token(self, push, shop):
        """The old check for 401 came after RetryableClient had raised for it: the merchant got UNKNOWN_ERROR."""
        shop.answers["productCreate"] = httpx.Response(401, json={"errors": "[API] Invalid API key or access token"})

        result = await push()

        assert result == {"success": False, "error": "Invalid Shopify credentials", "error_code": "INVALID_CREDENTIALS"}
        assert shop.operations == ["productCreate"]

    @pytest.mark.parametrize(
        ("failure", "error_code"),
        [
            pytest.param(httpx.Response(503, text="Service Unavailable"), "OUTCOME_UNKNOWN", id="server-error"),
            pytest.param(httpx.Response(429, headers={"Retry-After": "0"}), "RATE_LIMITED", id="http-429"),
            pytest.param(httpx.ReadTimeout("no answer"), "TIMEOUT", id="read-timeout"),
            pytest.param(httpx.ConnectError("connection refused"), "UNKNOWN_ERROR", id="unreachable"),
        ],
    )
    async def test_the_create_is_sent_once(self, push, shop, failure, error_code):
        """
        A productCreate sent again after an answer that never came can put a second copy of
        the product in the store, with nothing linked to the first (the WooCommerce push is
        not retried either). RetryableClient retried it up to three times.
        """
        shop.answers["productCreate"] = failure

        result = await push()

        assert result["success"] is False
        assert result["error_code"] == error_code
        assert shop.operations == ["productCreate"]

    async def test_a_timeout_says_the_product_may_exist(self, push, shop):
        shop.answers["productCreate"] = httpx.ReadTimeout("no answer")

        result = await push()

        assert result["error_code"] == "TIMEOUT"
        assert "may have been created" in result["error"]

    @pytest.mark.parametrize(
        ("failure", "error_code", "reason"),
        [
            pytest.param(
                httpx.Response(500, text="Internal Server Error"),
                "OUTCOME_UNKNOWN",
                "Shopify answered HTTP 500",
                id="500",
            ),
            pytest.param(
                httpx.Response(502, text="Bad Gateway"), "OUTCOME_UNKNOWN", "Shopify answered HTTP 502", id="502"
            ),
            pytest.param(
                httpx.Response(503, text="Service Unavailable"),
                "OUTCOME_UNKNOWN",
                "Shopify answered HTTP 503",
                id="503",
            ),
            pytest.param(
                httpx.Response(504, text="Gateway Timeout"), "OUTCOME_UNKNOWN", "Shopify answered HTTP 504", id="504"
            ),
            pytest.param(
                httpx.ReadTimeout("no answer"), "TIMEOUT", "Shopify did not answer in time", id="read-timeout"
            ),
            pytest.param(
                httpx.WriteTimeout("not all sent in time"),
                "TIMEOUT",
                "Shopify did not answer in time",
                id="write-timeout",
            ),
            pytest.param(
                httpx.ReadError("connection reset"),
                "OUTCOME_UNKNOWN",
                "Shopify's answer did not come through",
                id="read-error",
            ),
            pytest.param(
                httpx.RemoteProtocolError("Server disconnected without sending a response."),
                "OUTCOME_UNKNOWN",
                "Shopify's answer did not come through",
                id="disconnected",
            ),
            pytest.param(
                httpx.Response(200, json=INTERNAL_ERROR),
                "API_ERROR",
                "Shopify GraphQL error: Internal error.\nRequest ID: 1b355a21-7117-44c5-8d8b-8948082f40a8",
                id="internal-server-error",
            ),
            pytest.param(
                httpx.Response(200, text="<html>maintenance</html>"),
                "OUTCOME_UNKNOWN",
                "Shopify's answer could not be read",
                id="not-json",
            ),
            pytest.param(
                httpx.Response(200, json=[]),
                "API_ERROR",
                "Shopify GraphQL answer cannot be read: it is not a JSON object",
                id="not-an-object",
            ),
            # Neither data nor errors (ShopifyService._graphql(), GRAPHQL_NO_DATA).
            pytest.param(
                httpx.Response(200, json={"data": None}),
                "API_ERROR",
                "Shopify GraphQL answer cannot be read: it has no data and no errors",
                id="null-data",
            ),
            pytest.param(
                httpx.Response(200, json={}),
                "API_ERROR",
                "Shopify GraphQL answer cannot be read: it has no data and no errors",
                id="no-data",
            ),
        ],
    )
    async def test_a_create_whose_answer_may_have_come_after_the_product_says_so(
        self, push, shop, failure, error_code, reason
    ):
        """
        BUG-470: an answer lost after the request was sent, or one that does not say how it
        went, may come after Shopify created the product. The push has no id to link, and
        a second push would put a second copy in the store: the merchant is told to look
        first. Only a timeout said so; a 5xx (Shopify could not complete a valid request; a
        504 comes after it waited 10 seconds: shopify.dev/docs/api/usage/response-codes), a
        broken connection, Shopify's own internal error and an answer that cannot be read
        gave "Could not push the product to Shopify", or Shopify's message alone.
        """
        shop.answers["productCreate"] = failure

        result = await push()

        assert result == {"success": False, "error": f"{reason}. {MAY_EXIST}", "error_code": error_code}
        assert shop.operations == ["productCreate"]

    @pytest.mark.parametrize(
        ("failure", "expected"),
        [
            pytest.param(httpx.ConnectError("connection refused"), PUSH_FAILED, id="unreachable"),
            pytest.param(httpx.ConnectTimeout("no connection in time"), PUSH_FAILED, id="connect-timeout"),
            pytest.param(
                httpx.Response(401, json={"errors": "[API] Invalid API key or access token"}),
                {"success": False, "error": "Invalid Shopify credentials", "error_code": "INVALID_CREDENTIALS"},
                id="401",
            ),
            pytest.param(httpx.Response(402, text="Payment Required"), PUSH_FAILED, id="shop-frozen"),
            pytest.param(httpx.Response(403, text="Forbidden"), PUSH_FAILED, id="403"),
            pytest.param(httpx.Response(404, text="Not Found"), PUSH_FAILED, id="404"),
            pytest.param(httpx.Response(423, text="Locked"), PUSH_FAILED, id="shop-locked"),
            pytest.param(httpx.Response(302, headers={"Location": "/elsewhere"}), PUSH_FAILED, id="redirect"),
            pytest.param(httpx.Response(429, headers={"Retry-After": "0"}), RATE_LIMITED, id="http-429"),
        ],
    )
    async def test_a_create_shopify_did_not_run_does_not_say_the_product_may_exist(self, push, shop, failure, expected):
        """
        Never sent (no connection), or refused before it ran (an HTTP status below 500, a
        redirect): nothing was created, and pushing again is safe. A 429 is Shopify's limit
        on creating variants in a day (shopify.dev/docs/api/usage/response-codes: the GraphQL
        Admin API reports its other rate limit as THROTTLED).
        """
        shop.answers["productCreate"] = failure

        assert await push() == expected
        assert shop.operations == ["productCreate"]

    @pytest.mark.parametrize(("code", "message"), REFUSED_BEFORE_RUNNING)
    async def test_top_level_errors_that_refused_the_create_do_not_say_the_product_may_exist(
        self, push, shop, code, message
    ):
        """
        BUG-470 follow-up. Shopify gives these codes for a request it refuses as a whole, before
        running any of it: no access (ACCESS_DENIED, "Similar to 401 Unauthorized"), a shop that
        is not active (SHOP_INACTIVE), a query over the single query limit (MAX_COST_EXCEEDED,
        "enforced before a query is executed"; THROTTLED is sent again, see below). Nothing was
        created and pushing again is safe, yet _graphql's plain ValueError hid the code and the
        merchant was told to check the store for a product that cannot be there. Shopify's
        message is passed on as before, without that warning.
        """
        shop.answers["productCreate"] = httpx.Response(
            200, json={"errors": [{"message": message, "extensions": {"code": code}}]}
        )

        result = await push()

        assert result == {"success": False, "error": f"Shopify GraphQL error: {message}", "error_code": "API_ERROR"}
        assert shop.operations == ["productCreate"]

    @pytest.mark.parametrize(
        "errors",
        [
            pytest.param([ACCESS_DENIED_ERROR, {"message": "Internal error"}], id="another-without-a-code"),
            pytest.param([ACCESS_DENIED_ERROR, *INTERNAL_ERROR["errors"]], id="another-internal-server-error"),
            pytest.param(
                [{"message": "Something new", "extensions": {"code": "SOMETHING_NEW"}}], id="undocumented-code"
            ),
            pytest.param([ACCESS_DENIED_ERROR, "not an error object"], id="errors-not-all-objects"),
        ],
    )
    async def test_errors_that_do_not_all_say_the_create_was_refused_still_say_the_product_may_exist(
        self, push, shop, errors
    ):
        """Only an answer each of whose errors is one of those codes says that nothing ran."""
        shop.answers["productCreate"] = httpx.Response(200, json={"errors": errors})

        result = await push()

        assert result["error_code"] == "API_ERROR"
        assert result["error"].startswith("Shopify GraphQL error: ")
        assert result["error"].endswith(MAY_EXIST)
        assert shop.operations == ["productCreate"]


# ---------------------------------------------------------------------------
# The product is created, its price or SKU is not: it is deleted again
# ---------------------------------------------------------------------------

UPDATE_FAILURES = [
    pytest.param(
        answer("productVariantsBulkUpdate", {"productVariants": None, "userErrors": PRICE_REFUSED}), id="user-errors"
    ),
    pytest.param(httpx.Response(200, json={"errors": [{"message": "Internal error"}]}), id="graphql-errors"),
    pytest.param(answer("productVariantsBulkUpdate", None), id="null-payload"),
    pytest.param(httpx.Response(500, text="Internal Server Error"), id="server-error"),
    pytest.param(httpx.ReadTimeout("no answer"), id="timeout"),
]


class TestTheVariantUpdateFails:
    @pytest.mark.parametrize("failure", UPDATE_FAILURES)
    async def test_the_product_just_created_is_deleted_again(self, push, shop, failure):
        shop.answers["productVariantsBulkUpdate"] = failure

        result = await push()

        assert result["success"] is False
        assert result["error_code"] == "VARIANT_UPDATE_FAILED"
        assert "external_product_id" not in result and "external_variant_id" not in result
        assert "removed from the store again" in result["error"]
        assert shop.operations[0] == "productCreate"
        assert set(shop.operations[1:-1]) == {"productVariantsBulkUpdate"}  # idempotent: retried as any update
        assert shop.sent[-1] == ("productDelete", DELETE, {"input": {"id": PRODUCT_GID}})

    async def test_shopifys_reason_is_passed_on(self, push, shop):
        shop.answers["productVariantsBulkUpdate"] = answer(
            "productVariantsBulkUpdate", {"productVariants": None, "userErrors": PRICE_REFUSED}
        )

        result = await push()

        assert result["error"].endswith("Price must be greater than or equal to 0")

    async def test_shopifys_top_level_errors_are_passed_on(self, push, shop):
        """As they were: ShopifyGraphQLError is no plain ValueError, and still reads "Shopify GraphQL error: ..."."""
        shop.answers["productVariantsBulkUpdate"] = httpx.Response(
            200, json={"errors": [{**ACCESS_DENIED_ERROR, "message": "Access denied for productVariantsBulkUpdate."}]}
        )

        result = await push()

        assert result["error_code"] == "VARIANT_UPDATE_FAILED"
        assert result["error"].endswith(
            "removed from the store again: Shopify GraphQL error: Access denied for productVariantsBulkUpdate."
        )

    async def test_a_product_created_without_a_variant_is_deleted_again(self, push, shop):
        shop.answers["productCreate"] = answer(
            "productCreate", {"product": {"id": PRODUCT_GID, "variants": {"edges": []}}, "userErrors": []}
        )

        result = await push()

        assert result["error_code"] == "VARIANT_UPDATE_FAILED"
        assert shop.operations == ["productCreate", "productDelete"]

    async def test_user_errors_next_to_a_created_product_delete_it_again(self, push, shop):
        """productCreate made the product and still reported a problem: it is not completed, it is taken back."""
        shop.answers["productCreate"] = answer(
            "productCreate",
            {**CREATED, "userErrors": [{"field": ["productType"], "message": "Product type is invalid"}]},
        )

        result = await push()

        assert result["error_code"] == "VARIANT_UPDATE_FAILED"
        assert result["error"].endswith("removed from the store again: Product type is invalid")
        assert shop.operations == ["productCreate", "productDelete"]
        assert shop.variables("productDelete") == [{"input": {"id": PRODUCT_GID}}]

    @pytest.mark.parametrize(
        "delete_failure",
        [
            pytest.param(
                answer("productDelete", {"deletedProductId": None, "userErrors": [{"message": "Product is locked"}]}),
                id="user-errors",
            ),
            pytest.param(answer("productDelete", {"deletedProductId": None, "userErrors": []}), id="nothing-deleted"),
            pytest.param(
                answer("productDelete", {"deletedProductId": "gid://shopify/Product/41", "userErrors": []}),
                id="another-product",
            ),
            pytest.param(httpx.Response(200, json={"errors": [{"message": "Throttled"}]}), id="graphql-errors"),
            pytest.param(httpx.Response(500, text="Internal Server Error"), id="server-error"),
            pytest.param(httpx.ConnectError("connection refused"), id="unreachable"),
        ],
    )
    async def test_when_the_delete_fails_too_the_store_products_ids_come_back(self, push, shop, delete_failure):
        """The shop still has the product (its own answer to the question after the failed delete)."""
        shop.answers["productVariantsBulkUpdate"] = answer(
            "productVariantsBulkUpdate", {"productVariants": None, "userErrors": PRICE_REFUSED}
        )
        shop.answers["productDelete"] = delete_failure

        result = await push()

        assert result == {
            "success": False,
            "error": result["error"],
            "error_code": "PRODUCT_INCOMPLETE",
            "external_product_id": "42",
            "external_variant_id": "7",
            "platform": "shopify",
        }
        assert "could not be removed" in result["error"]
        assert shop.operations[0] == "productCreate" and "productDelete" in shop.operations
        assert shop.operations[-1] == "product"  # asked after the failed delete (BUG-470 follow-up)

    async def test_a_delete_whose_answer_was_lost_and_whose_retry_found_nothing_removed_the_product(self, push, shop):
        """
        BUG-470 follow-up. productDelete is retried like every request after productCreate
        (RetryableClient). When the first one deleted the product and its answer was lost (a
        502 here), the retry answers "Product does not exist", which reads as a failed delete:
        the push returned the ids of the product it had deleted (PRODUCT_INCOMPLETE), and the
        caller linked a product the store no longer has. Now Shopify is asked about the
        product after a failed delete, and a product it answers null for was deleted.
        """
        shop.answers["productVariantsBulkUpdate"] = answer(
            "productVariantsBulkUpdate", {"productVariants": None, "userErrors": PRICE_REFUSED}
        )
        shop.answers["productDelete"] = [
            httpx.Response(502, text="Bad Gateway"),
            answer("productDelete", PRODUCT_DOES_NOT_EXIST),
        ]
        shop.answers["product"] = answer("product", None)

        result = await push()

        assert result == {
            "success": False,
            "error": "Shopify created the product but did not take its price and SKU, so it was removed from the "
            "store again: Price must be greater than or equal to 0",
            "error_code": "VARIANT_UPDATE_FAILED",
        }
        assert shop.operations == [
            "productCreate",
            "productVariantsBulkUpdate",
            "productDelete",
            "productDelete",
            "product",
        ]
        assert shop.variables("product") == [{"id": PRODUCT_GID}]
        assert shop.tokens == [TOKEN] * 6  # with the search for the SKU

    @pytest.mark.parametrize(
        "check",
        [
            pytest.param(answer("product", {"id": PRODUCT_GID}), id="still-there"),
            pytest.param(httpx.Response(200, json={"data": {}}), id="no-product-field"),
            pytest.param(httpx.Response(200, json=INTERNAL_ERROR), id="graphql-errors"),
            pytest.param(
                httpx.Response(200, json={"data": {"product": None}, "errors": [ACCESS_DENIED_ERROR]}),
                id="null-next-to-errors",
            ),
            pytest.param(httpx.Response(500, text="Internal Server Error"), id="server-error"),
            pytest.param(httpx.ConnectError("connection refused"), id="unreachable"),
            pytest.param(httpx.Response(200, text="<html>maintenance</html>"), id="not-json"),
        ],
    )
    async def test_only_shopifys_null_product_counts_as_deleted(self, push, shop, check):
        """
        Anything but Shopify's own null product leaves the product linked as one the store may
        still have (PRODUCT_INCOMPLETE): "Product does not exist" from productDelete alone does
        not say that the product just created is gone.
        """
        shop.answers["productVariantsBulkUpdate"] = answer(
            "productVariantsBulkUpdate", {"productVariants": None, "userErrors": PRICE_REFUSED}
        )
        shop.answers["productDelete"] = answer("productDelete", PRODUCT_DOES_NOT_EXIST)
        shop.answers["product"] = check

        result = await push()

        assert result["error_code"] == "PRODUCT_INCOMPLETE"
        assert (result["external_product_id"], result["external_variant_id"]) == ("42", "7")
        assert shop.operations[:3] == ["productCreate", "productVariantsBulkUpdate", "productDelete"]
        assert set(shop.operations[3:]) == {"product"}

    async def test_user_errors_next_to_a_created_product_it_cannot_delete_leave_it_linked(self, push, shop):
        """productCreate's userErrors next to a product, and Shopify keeps the product: linked, and the reason given."""
        shop.answers["productCreate"] = answer(
            "productCreate",
            {**CREATED, "userErrors": [{"field": ["productType"], "message": "Product type is invalid"}]},
        )
        shop.answers["productDelete"] = answer(
            "productDelete", {"deletedProductId": None, "userErrors": [{"message": "Product is locked"}]}
        )

        result = await push()

        assert result["error_code"] == "PRODUCT_INCOMPLETE"
        assert (result["external_product_id"], result["external_variant_id"]) == ("42", "7")
        assert "(Product type is invalid)" in result["error"]
        assert shop.operations == ["productCreate", "productDelete", "product"]

    async def test_nothing_is_deleted_but_the_product_just_created(self, push, shop):
        shop.answers["productCreate"] = answer(
            "productCreate",
            {
                "product": {
                    "id": "gid://shopify/Product/9001",
                    "variants": {"edges": [{"node": {"id": "gid://shopify/ProductVariant/9002"}}]},
                },
                "userErrors": [],
            },
        )
        shop.answers["productVariantsBulkUpdate"] = answer(
            "productVariantsBulkUpdate", {"productVariants": None, "userErrors": PRICE_REFUSED}
        )
        shop.answers["productDelete"] = answer(
            "productDelete", {"deletedProductId": "gid://shopify/Product/9001", "userErrors": []}
        )

        result = await push()

        assert result["error_code"] == "VARIANT_UPDATE_FAILED"
        assert shop.variables("productVariantsBulkUpdate")[0]["productId"] == "gid://shopify/Product/9001"
        assert shop.variables("productDelete") == [{"input": {"id": "gid://shopify/Product/9001"}}]

    async def test_no_log_line_carries_the_access_token(self, push, shop, caplog):
        caplog.set_level(logging.DEBUG)
        shop.answers["productVariantsBulkUpdate"] = httpx.Response(500, text="Internal Server Error")
        shop.answers["productDelete"] = httpx.Response(500, text="Internal Server Error")

        result = await push()

        assert result["error_code"] == "PRODUCT_INCOMPLETE"
        logged = "\n".join(f"{record.getMessage()} {record.exc_text or ''}" for record in caplog.records)
        assert "42" in logged  # the product left in the store is named in the log
        assert TOKEN not in logged


# ---------------------------------------------------------------------------
# Shopify throttles a request: nothing ran, it is sent once more after the wait
# ---------------------------------------------------------------------------


class TestShopifyThrottlesARequest:
    """
    Shopify refuses a request its cost bucket for the store cannot pay for, before running
    any of it: the bucket has to hold a query's requested cost before its execution begins
    (shopify.dev/docs/apps/build/apis/graphql-admin/rate-limits, "Requested and actual cost").
    ShopifyService._graphql() raises ShopifyThrottledError for that answer (BUG-472), a
    ValueError the push did not recognise: a throttled productCreate ended in "Could not push
    the product to Shopify", and a throttled variant update deleted the product just created,
    "Shopify could not be reached". The bucket of one store is shared by everything that
    calls Shopify for it, a sync in a Celery worker too, whose use this process never sees.

    Nothing ran, so the request is sent once more, productCreate as well: no second copy can
    come of it. It waits first for as long as the bucket needs (`waits`).
    """

    async def test_a_throttled_create_is_sent_again_after_the_wait(self, push, shop, waits):
        shop.answers["productCreate"] = [throttled()]

        assert await push() == SUCCESS
        assert shop.operations == ["productCreate", "productCreate", "productVariantsBulkUpdate"]
        first, second = shop.variables("productCreate")
        assert first == second
        sent_before, seconds = waits[0]
        assert sent_before == 1 and 0 < seconds <= 10.0  # the bucket's wait, before the second

    async def test_a_create_throttled_twice_creates_nothing_and_says_why(self, push, shop, waits):
        shop.answers["productCreate"] = throttled()

        assert await push() == RATE_LIMITED
        assert shop.operations == ["productCreate", "productCreate"]  # once more, no more

    async def test_a_throttled_variant_update_is_sent_again_and_nothing_is_deleted(self, push, shop, waits):
        shop.answers["productVariantsBulkUpdate"] = [throttled()]

        assert await push() == SUCCESS
        assert shop.operations == ["productCreate", "productVariantsBulkUpdate", "productVariantsBulkUpdate"]
        first, second = shop.variables("productVariantsBulkUpdate")
        assert first == second
        assert waits[0][0] == 2

    async def test_an_update_throttled_twice_gives_the_real_reason_for_the_delete(self, push, shop, waits):
        shop.answers["productVariantsBulkUpdate"] = throttled()

        result = await push()

        assert result["error_code"] == "VARIANT_UPDATE_FAILED"
        assert result["error"].endswith(
            "removed from the store again: Shopify is rate limiting this app's requests to the store"
        )
        assert shop.operations == [
            "productCreate",
            "productVariantsBulkUpdate",
            "productVariantsBulkUpdate",
            "productDelete",
        ]

    async def test_a_throttled_delete_is_sent_again(self, push, shop, waits):
        shop.answers["productVariantsBulkUpdate"] = answer(
            "productVariantsBulkUpdate", {"productVariants": None, "userErrors": PRICE_REFUSED}
        )
        shop.answers["productDelete"] = [throttled()]

        result = await push()

        assert result["error_code"] == "VARIANT_UPDATE_FAILED"
        assert shop.operations == ["productCreate", "productVariantsBulkUpdate", "productDelete", "productDelete"]

    async def test_a_delete_throttled_twice_leaves_the_product_to_be_linked(self, push, shop, waits):
        shop.answers["productVariantsBulkUpdate"] = answer(
            "productVariantsBulkUpdate", {"productVariants": None, "userErrors": PRICE_REFUSED}
        )
        shop.answers["productDelete"] = throttled()

        result = await push()

        assert result["error_code"] == "PRODUCT_INCOMPLETE"
        assert (result["external_product_id"], result["external_variant_id"]) == ("42", "7")
        assert shop.operations == [
            "productCreate",
            "productVariantsBulkUpdate",
            "productDelete",
            "productDelete",
            "product",  # the shop still has it (BUG-470 follow-up)
        ]

    async def test_no_log_line_carries_the_access_token(self, push, shop, waits, caplog):
        caplog.set_level(logging.DEBUG)
        shop.answers["productCreate"] = throttled()

        await push()

        logged = "\n".join(f"{record.getMessage()} {record.exc_text or ''}" for record in caplog.records)
        assert "throttled" in logged.lower()
        assert TOKEN not in logged


# ---------------------------------------------------------------------------
# One API version: ShopifyService's
# ---------------------------------------------------------------------------


class TestOneApiVersion:
    def test_the_service_keeps_no_copy_of_it(self, module):
        assert not hasattr(module.ProductSyncService, "SHOPIFY_API_VERSION")

    async def test_the_push_asks_the_version_shopify_service_asks(self, push, network, monkeypatch):
        shopify_service = importlib.import_module("services.integration.shopify_service").ShopifyService
        monkeypatch.setattr(shopify_service, "API_VERSION", "2026-01")
        newer = GRAPHQL_URL.replace("/2025-10/", "/2026-01/")
        shop = Shop(network, url=newer)

        assert await push() == SUCCESS
        assert network.sent == [("POST", newer)] * 3
        assert shop.operations == ["productCreate", "productVariantsBulkUpdate"]

    async def test_a_push_served_by_another_version_is_reported(self, push, shop, caplog, version_warnings):
        """BUG-463's warning, which only requests sent through ShopifyService._graphql() get."""
        shop.served_version = "2026-01"

        with caplog.at_level(logging.WARNING, logger=SHOPIFY_SERVICE_LOGGER):
            assert await push() == SUCCESS

        [warning] = version_warnings(caplog)  # once per shop and served version, for both requests
        assert f"for shop {SHOP}: requested 2025-10, served '2026-01'" in warning

    async def test_the_store_check_goes_through_shopify_service_too(self, module, shop, caplog, version_warnings):
        """_shopify_says_product_is_gone, the second question before a stale link is replaced (BUG-461)."""
        shop.answers["product"] = httpx.Response(
            200, json={"data": {"product": None}}, headers={"X-Shopify-API-Version": "2026-01"}
        )
        integration = SimpleNamespace(id=uuid4(), store_url=SHOP, platform=None)

        with caplog.at_level(logging.WARNING, logger=SHOPIFY_SERVICE_LOGGER):
            service = module.ProductSyncService(db=AsyncMock())
            gone = await service._shopify_says_product_is_gone(integration, TOKEN, "42")

        assert gone is True
        assert shop.sent == [
            ("product", "query ProductStillInStore($id: ID!) { product(id: $id) { id } }", {"id": PRODUCT_GID})
        ]
        assert shop.tokens == [TOKEN]
        [warning] = version_warnings(caplog)
        assert f"for shop {SHOP}: requested 2025-10, served '2026-01'" in warning
