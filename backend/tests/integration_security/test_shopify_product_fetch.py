"""
ShopifyService.fetch_products: an answer without products is not an empty store (BUG-460).

fetch_products read Shopify's answer with data.get("products", {}).get("edges", []). An
answer without a "products" field read as a store with no products (success, empty list),
and a null "products" raised AttributeError. A full sync that took the store for empty
disabled every product link, until dae210e made the sync refuse to; the fetch itself still
reported success.

Now an answer without a usable product list is a failed fetch with a clear error, and a
first page (no cursor) with no products is checked once against productsCount: a store
that reports products fails the fetch instead of reading as empty. A store that reports
none is still an empty success, and so is one whose count cannot be read: the check is
logged and skipped, and the sync's own guard still keeps the links. Pages after a cursor
are never counted.

fetch_product_cursors read the answer the same way. An answer it cannot use first stopped the
enumeration with a warning and returned the cursors read so far; since BUG-467 it fails the
enumeration with ProductCursorEnumerationError (test_shopify_product_cursors.py has the rest).

Both send the cursor to start after as the GraphQL variable $after (R4, 2026-12-11); it was
written into the query text between quotes (TestTheCursorIsAVariable). A page is still one
request: its requested cost is far below Shopify's limit (test_shopify_query_cost.py).

The real service (conftest.py imports the application from disk). Most tests replace
_graphql with a stand-in that answers by query; the `network` fixture then fails a test
on any request at all. TestOnTheWire keeps the real _graphql and answers through that
fixture, to show the requests that reach the shop.
"""

import importlib
import json
import logging

import httpx
import pytest

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
TOKEN = "shpat_the_merchants_access_token"
LOGGER = "services.integration.shopify_products"

NO_PRODUCT_LIST = "Shopify's answer has no product list (the products field is missing or null)"
MALFORMED_PRODUCT_LIST = "Shopify's answer has a product list this app cannot read"
NO_NEXT_CURSOR = "Shopify reported more products but no cursor to continue from"

_NOT_EXPECTED = object()


def node(product_id: int, title: str = "Widget", price: str = "19.99") -> dict:
    """A product node in the shape of the ProductFields fragment (descriptionHtml and media since BUG-468)."""
    return {
        "id": f"gid://shopify/Product/{product_id}",
        "title": title,
        "descriptionHtml": "<p>Nice</p>",
        "vendor": "TestCo",
        "productType": "Gadget",
        "tags": ["a"],
        "status": "ACTIVE",
        "createdAt": "2026-01-15T10:30:00Z",
        "updatedAt": "2026-01-16T10:30:00Z",
        "media": {"edges": [{"node": {"image": {"url": "https://cdn.example/img.jpg"}}}]},
        "variants": {
            "edges": [
                {
                    "node": {
                        "id": f"gid://shopify/ProductVariant/{product_id}0",
                        "title": "Default",
                        "price": price,
                        "sku": f"SKU-{product_id}",
                        "compareAtPrice": None,
                        "inventoryQuantity": 5,
                    }
                }
            ]
        },
    }


def page(*nodes: dict, has_next_page: bool = False) -> dict:
    """The data of a products query answer."""
    return {
        "products": {
            "edges": [{"node": n, "cursor": f"cursor-{n['id'].rsplit('/', 1)[-1]}"} for n in nodes],
            "pageInfo": {"hasNextPage": has_next_page},
        }
    }


def count(value, precision: str = "EXACT") -> dict:
    """The data of a productsCount answer."""
    return {"productsCount": {"count": value, "precision": precision}}


def squeezed(query: str) -> str:
    return " ".join(query.split())


class FakeGraphQL:
    """
    Stands in for ShopifyService._graphql. A products query gets `products`, a productsCount
    query gets `products_count`: the data of the answer, or an exception to raise. Every
    query is recorded, and its variables.
    """

    def __init__(self, products, products_count=_NOT_EXPECTED):
        self.products = products
        self.products_count = products_count
        self.queries: list[str] = []
        self.variables: list[dict | None] = []

    async def __call__(self, rc, shop_domain, access_token, query, variables=None):
        assert (shop_domain, access_token) == (SHOP, TOKEN)
        self.queries.append(query)
        self.variables.append(variables)
        if "productsCount" in query:
            answer = self.products_count
            assert answer is not _NOT_EXPECTED, "productsCount was queried, and this test did not expect it"
        elif "products(" in query:
            answer = self.products
        else:
            raise AssertionError(f"a query this test does not know: {query}")
        if isinstance(answer, BaseException):
            raise answer
        return answer

    @property
    def count_queries(self) -> list[str]:
        return [q for q in self.queries if "productsCount" in q]

    @property
    def product_queries(self) -> list[str]:
        return [q for q in self.queries if "productsCount" not in q]


@pytest.fixture
def svc(network):
    return importlib.import_module("services.integration.shopify_service").ShopifyService()


@pytest.fixture
def shopify(svc, monkeypatch):
    """shopify(products, products_count): puts a FakeGraphQL in place of the service's _graphql."""

    def install(products, products_count=_NOT_EXPECTED) -> FakeGraphQL:
        fake = FakeGraphQL(products, products_count)
        monkeypatch.setattr(svc, "_graphql", fake)
        return fake

    return install


def logged(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == LOGGER]


# ---------------------------------------------------------------------------
# An answer without a usable product list is a failure, not an empty store
# ---------------------------------------------------------------------------


class TestAnswerWithoutAProductList:
    @pytest.mark.parametrize(
        "data",
        [
            pytest.param({"products": None}, id="products-null"),
            pytest.param({}, id="products-missing"),
            pytest.param(None, id="data-null"),
            pytest.param([], id="data-not-an-object"),
        ],
    )
    async def test_is_a_failed_fetch_with_a_clear_error(self, svc, shopify, data):
        fake = shopify(data)

        result = await svc.fetch_products(SHOP, TOKEN)

        assert (result.success, result.error) == (False, NO_PRODUCT_LIST)
        assert not result.products
        assert fake.count_queries == []  # not an empty page: nothing to count

    @pytest.mark.parametrize(
        "data",
        [
            pytest.param({"products": []}, id="products-not-an-object"),
            pytest.param({"products": {"edges": None, "pageInfo": {"hasNextPage": False}}}, id="edges-null"),
            pytest.param({"products": {"pageInfo": {"hasNextPage": False}}}, id="edges-missing"),
            pytest.param({"products": {"edges": ["x"], "pageInfo": {"hasNextPage": False}}}, id="edge-not-an-object"),
            pytest.param({"products": {"edges": [{"cursor": "c"}], "pageInfo": {"hasNextPage": False}}}, id="no-node"),
            pytest.param({"products": {"edges": []}}, id="page-info-missing"),
            pytest.param({"products": {"edges": [], "pageInfo": None}}, id="page-info-null"),
            pytest.param({"products": {"edges": [], "pageInfo": {}}}, id="has-next-page-missing"),
            pytest.param({"products": {"edges": [], "pageInfo": {"hasNextPage": "false"}}}, id="has-next-page-text"),
        ],
    )
    async def test_a_product_list_that_cannot_be_read_is_a_failed_fetch(self, svc, shopify, data):
        fake = shopify(data)

        result = await svc.fetch_products(SHOP, TOKEN)

        assert (result.success, result.error) == (False, MALFORMED_PRODUCT_LIST)
        assert not result.products
        assert fake.count_queries == []

    @pytest.mark.parametrize(
        "data",
        [
            pytest.param(
                {"products": {"edges": [{"node": node(1)}], "pageInfo": {"hasNextPage": True}}},
                id="last-edge-without-cursor",
            ),
            pytest.param(
                {"products": {"edges": [{"node": node(1), "cursor": None}], "pageInfo": {"hasNextPage": True}}},
                id="last-cursor-null",
            ),
            pytest.param({"products": {"edges": [], "pageInfo": {"hasNextPage": True}}}, id="no-edges-but-more"),
        ],
    )
    async def test_more_pages_without_a_cursor_is_a_failed_fetch(self, svc, shopify, data):
        """It raised KeyError (no cursor key) or said has_more with no cursor: a sync then fetched page 1 forever."""
        fake = shopify(data)

        result = await svc.fetch_products(SHOP, TOKEN)

        assert (result.success, result.error) == (False, NO_NEXT_CURSOR)
        assert not result.products
        assert fake.count_queries == []

    async def test_the_failure_is_logged_with_the_shop_and_without_the_token(self, svc, shopify, caplog):
        caplog.set_level(logging.WARNING, logger=LOGGER)
        shopify({"products": None})

        await svc.fetch_products(SHOP, TOKEN)

        assert len(logged(caplog)) == 1
        assert SHOP in logged(caplog)[0] and NO_PRODUCT_LIST in logged(caplog)[0]
        assert TOKEN not in caplog.text


# ---------------------------------------------------------------------------
# A first page with no products: one productsCount query decides
# ---------------------------------------------------------------------------


class TestEmptyFirstPage:
    @pytest.mark.parametrize(
        ("products_count", "error"),
        [
            pytest.param(count(3), "The store reports 3 products, but the products query returned none", id="three"),
            pytest.param(count(1), "The store reports 1 product, but the products query returned none", id="one"),
            pytest.param(
                count(10000, "AT_LEAST"),
                "The store reports at least 10000 products, but the products query returned none",
                id="at-least",
            ),
        ],
    )
    async def test_a_store_that_reports_products_fails_the_fetch(self, svc, shopify, products_count, error):
        fake = shopify(page(), products_count)

        result = await svc.fetch_products(SHOP, TOKEN)

        assert (result.success, result.error) == (False, error)
        assert not result.products
        assert (len(fake.product_queries), len(fake.count_queries)) == (1, 1)

    async def test_a_store_that_reports_no_products_is_an_empty_success(self, svc, shopify):
        fake = shopify(page(), count(0))

        result = await svc.fetch_products(SHOP, TOKEN)

        assert (result.success, result.products, result.has_more, result.next_cursor) == (True, [], False, None)
        assert result.error is None
        assert (len(fake.product_queries), len(fake.count_queries)) == (1, 1)

    async def test_the_count_selects_what_the_products_query_selects(self, svc, shopify):
        """Neither query has a query argument (no status filter): the two answers describe the same products."""
        fake = shopify(page(), count(0))

        await svc.fetch_products(SHOP, TOKEN)

        products_query, count_query = (squeezed(q) for q in fake.queries)
        # Was "products(first: 50) {": the cursor is the variable $after since R4 (not sent here).
        assert "products(first: 50, after: $after) {" in products_query
        assert fake.variables == [None, None]
        assert "productsCount { count precision }" in count_query

    @pytest.mark.parametrize(
        "failure",
        [
            pytest.param(ValueError("GraphQL error: Throttled"), id="graphql-error"),
            pytest.param(
                httpx.HTTPStatusError("429", request=httpx.Request("POST", GRAPHQL_URL), response=httpx.Response(429)),
                id="http-429",
            ),
            pytest.param(httpx.ConnectError("connection reset"), id="connection-error"),
            pytest.param(None, id="circuit-open"),
        ],
    )
    async def test_a_count_that_fails_leaves_the_empty_success_and_is_logged(self, svc, shopify, caplog, failure):
        if failure is None:
            failure = importlib.import_module("services.integration.circuit_breaker").CircuitOpenError("open")
        caplog.set_level(logging.WARNING, logger=LOGGER)
        fake = shopify(page(), failure)

        result = await svc.fetch_products(SHOP, TOKEN)

        assert (result.success, result.products, result.has_more, result.error) == (True, [], False, None)
        assert len(fake.count_queries) == 1
        assert len(logged(caplog)) == 1
        assert "productsCount" in logged(caplog)[0] and SHOP in logged(caplog)[0]
        assert TOKEN not in caplog.text

    @pytest.mark.parametrize(
        "products_count",
        [
            pytest.param({}, id="field-missing"),
            pytest.param({"productsCount": None}, id="field-null"),
            pytest.param(None, id="data-null"),
            pytest.param({"productsCount": {"precision": "EXACT"}}, id="count-missing"),
            pytest.param(count(None), id="count-null"),
            pytest.param(count("3"), id="count-text"),
            pytest.param(count(True), id="count-bool"),
            pytest.param(count(-1), id="count-negative"),
        ],
    )
    async def test_a_count_that_cannot_be_read_leaves_the_empty_success_and_is_logged(
        self, svc, shopify, caplog, products_count
    ):
        caplog.set_level(logging.WARNING, logger=LOGGER)
        fake = shopify(page(), products_count)

        result = await svc.fetch_products(SHOP, TOKEN)

        assert (result.success, result.products, result.has_more, result.error) == (True, [], False, None)
        assert len(fake.count_queries) == 1
        assert len(logged(caplog)) == 1
        assert "productsCount" in logged(caplog)[0] and SHOP in logged(caplog)[0]


# ---------------------------------------------------------------------------
# Pages that are not counted
# ---------------------------------------------------------------------------


class TestPagesThatAreNotCounted:
    async def test_a_page_of_products(self, svc, shopify):
        fake = shopify(page(node(100, "Widget A", "19.99"), node(200, "Widget B", "5.00"), has_next_page=True))

        result = await svc.fetch_products(SHOP, TOKEN, limit=2)

        assert result.success is True
        assert [(p.id, p.title, p.price, p.variants[0].id) for p in result.products] == [
            ("100", "Widget A", 19.99, "1000"),
            ("200", "Widget B", 5.0, "2000"),
        ]
        assert (result.has_more, result.next_cursor, result.error) == (True, "cursor-200", None)
        assert fake.count_queries == []

    async def test_the_last_page(self, svc, shopify):
        fake = shopify(page(node(300)))

        result = await svc.fetch_products(SHOP, TOKEN, cursor="cursor-200")

        assert [p.id for p in result.products] == ["300"]
        assert (result.success, result.has_more, result.next_cursor) == (True, False, None)
        # Was 'products(first: 50, after: "cursor-200") {': the cursor is a variable since R4.
        assert "products(first: 50, after: $after) {" in squeezed(fake.queries[0])
        assert fake.variables == [{"after": "cursor-200"}]
        assert fake.count_queries == []

    async def test_an_empty_page_after_a_cursor_is_an_empty_success_without_a_count(self, svc, shopify):
        fake = shopify(page())

        result = await svc.fetch_products(SHOP, TOKEN, cursor="cursor-200")

        assert (result.success, result.products, result.has_more, result.next_cursor) == (True, [], False, None)
        assert len(fake.queries) == 1
        assert fake.count_queries == []

    async def test_a_graphql_error_is_still_a_failure_without_a_count(self, svc, shopify):
        fake = shopify(ValueError("GraphQL error: Access denied for products field"))

        result = await svc.fetch_products(SHOP, TOKEN)

        # A fixed text, not Shopify's message (R8-G, 2026-12-16): the sync stores it where the
        # merchant reads it (tests/integration_security/test_sync_error_texts.py).
        assert (result.success, result.error) == (False, "Shopify answered the products query with an error")
        assert fake.count_queries == []


# ---------------------------------------------------------------------------
# fetch_product_cursors reads the answer the same way
# ---------------------------------------------------------------------------


class TestFetchProductCursors:
    @pytest.mark.parametrize(
        "data",
        [
            pytest.param({"products": None}, id="products-null"),
            pytest.param(None, id="data-null"),
            pytest.param({"products": {"edges": None, "pageInfo": {"hasNextPage": True}}}, id="edges-null"),
            pytest.param({"products": {"edges": [{}], "pageInfo": {"hasNextPage": True}}}, id="no-cursor"),
        ],
    )
    async def test_an_answer_it_cannot_use_fails_the_enumeration(self, svc, shopify, caplog, data):
        """
        Was ..._stops_the_enumeration_without_an_exception, asserting [None] and a warning: on
        a later page the same stop returned the cursors read so far, and the sync synced part
        of the store as if it were all of it (BUG-467). Now an error, logged once.
        """
        caplog.set_level(logging.WARNING, logger=LOGGER)
        shopify(data)
        error_class = importlib.import_module("services.integration.shopify_products").ProductCursorEnumerationError

        with pytest.raises(error_class) as raised:
            await svc.fetch_product_cursors(SHOP, TOKEN)

        assert (raised.value.reason, raised.value.pages_read) == (error_class.UNUSABLE_ANSWER, 0)
        assert str(raised.value).startswith("Shopify product pages could not be listed (page 1): Shopify")
        assert len(logged(caplog)) == 1 and SHOP in logged(caplog)[0]
        assert TOKEN not in caplog.text

    async def test_pages_still_give_one_cursor_per_chunk(self, svc, monkeypatch):
        answers = iter(
            [
                {"products": {"edges": [{"cursor": "c1"}], "pageInfo": {"hasNextPage": True}}},
                {"products": {"edges": [{"cursor": "c2"}], "pageInfo": {"hasNextPage": True}}},
                {"products": {"edges": [{"cursor": "c3"}], "pageInfo": {"hasNextPage": False}}},
            ]
        )
        queries = []
        sent_variables = []

        async def graphql(rc, shop_domain, access_token, query, variables=None):
            queries.append(squeezed(query))
            sent_variables.append(variables)
            return next(answers)

        monkeypatch.setattr(svc, "_graphql", graphql)

        assert await svc.fetch_product_cursors(SHOP, TOKEN, page_size=1) == [None, "c1", "c2"]
        # Were "first: 1", 'first: 1, after: "c1"', ...: the cursor is the variable $after since R4.
        assert [q.split("products(", 1)[1].split(")", 1)[0] for q in queries] == ["first: 1, after: $after"] * 3
        assert sent_variables == [None, {"after": "c1"}, {"after": "c2"}]

    async def test_an_empty_store_gives_one_chunk(self, svc, shopify):
        shopify(page())

        assert await svc.fetch_product_cursors(SHOP, TOKEN) == [None]


# ---------------------------------------------------------------------------
# On the wire: the real _graphql and RetryableClient, the shop behind the network fixture
# ---------------------------------------------------------------------------


def shop_answering(products: dict, products_count: dict):
    def answer(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        return httpx.Response(200, json={"data": products_count if "productsCount" in query else products})

    return answer


class TestOnTheWire:
    async def test_an_empty_store_costs_one_count_query_to_the_shop(self, svc, network):
        network.answer("POST", GRAPHQL_URL, shop_answering(page(), count(0)))

        result = await svc.fetch_products(SHOP, TOKEN)

        assert (result.success, result.products) == (True, [])
        assert network.sent == [("POST", GRAPHQL_URL), ("POST", GRAPHQL_URL)]
        products_query, count_query = (json.loads(request.content)["query"] for request in network.requests)
        assert "productsCount" not in products_query and "productsCount" in count_query
        assert [request.headers["X-Shopify-Access-Token"] for request in network.requests] == [TOKEN, TOKEN]

    async def test_a_store_that_reports_products_fails_the_fetch(self, svc, network):
        network.answer("POST", GRAPHQL_URL, shop_answering(page(), count(490)))

        result = await svc.fetch_products(SHOP, TOKEN)

        assert (result.success, result.error) == (
            False,
            "The store reports 490 products, but the products query returned none",
        )
        assert len(network.sent) == 2

    async def test_a_page_of_products_costs_no_count_query(self, svc, network):
        network.answer("POST", GRAPHQL_URL, shop_answering(page(node(42)), count(1)))

        result = await svc.fetch_products(SHOP, TOKEN)

        assert (result.success, [p.id for p in result.products]) == (True, ["42"])
        assert network.sent == [("POST", GRAPHQL_URL)]

    async def test_an_answer_with_null_data_is_a_failed_fetch(self, svc, network):
        """{"data": null} without errors is an answer _graphql cannot read (BUG-471): a failed fetch."""
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"data": None}))

        result = await svc.fetch_products(SHOP, TOKEN)

        assert (result.success, result.error) == (False, "GraphQL answer cannot be read: it has no data and no errors")
        assert network.sent == [("POST", GRAPHQL_URL)]


# ---------------------------------------------------------------------------
# The cursor is a variable, never query text (R4)
# ---------------------------------------------------------------------------

# A cursor that would close the string it was written into and ask for a field of its own.
HOSTILE_CURSOR = 'c") { edges { cursor } } shop { name } #\\'


class TestTheCursorIsAVariable:
    """
    Both functions wrote the cursor into the query text between double quotes, as it came
    (from the caller, or from Shopify's previous answer). It is now the variable $after of a
    query whose text is the same for every page; the first page sends no variables, as in
    Shopify's pagination guide ("If the `$cursor` variable is omitted, then the `after`
    argument is ignored").
    """

    async def test_fetch_products_sends_the_cursor_as_it_is_with_the_same_query(self, svc, network):
        network.answer("POST", GRAPHQL_URL, shop_answering(page(node(42)), count(1)))

        first = await svc.fetch_products(SHOP, TOKEN, limit=10)
        later = await svc.fetch_products(SHOP, TOKEN, cursor=HOSTILE_CURSOR, limit=10)

        assert (first.success, later.success) == (True, True)
        first_body, later_body = (json.loads(request.content) for request in network.requests)
        assert "variables" not in first_body
        assert later_body["variables"] == {"after": HOSTILE_CURSOR}
        assert later_body["query"] == first_body["query"]
        assert "products(first: 10, after: $after) {" in squeezed(later_body["query"])

    async def test_fetch_product_cursors_sends_each_cursor_as_it_came(self, svc, network):
        answers = iter(
            [
                {"products": {"edges": [{"cursor": HOSTILE_CURSOR}], "pageInfo": {"hasNextPage": True}}},
                {"products": {"edges": [{"cursor": "c2"}], "pageInfo": {"hasNextPage": False}}},
            ]
        )
        network.answer("POST", GRAPHQL_URL, lambda request: httpx.Response(200, json={"data": next(answers)}))

        assert await svc.fetch_product_cursors(SHOP, TOKEN, page_size=1) == [None, HOSTILE_CURSOR]
        first_body, second_body = (json.loads(request.content) for request in network.requests)
        assert "variables" not in first_body
        assert second_body["variables"] == {"after": HOSTILE_CURSOR}
        assert second_body["query"] == first_body["query"]
        assert "products(first: 1, after: $after) {" in squeezed(second_body["query"])
