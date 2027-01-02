"""
Every request of shopify_products.py and shopify_orders.py stays within the 1,000 points
Shopify allows one query (R4-A: BUG-483 not reproduced; BUG-484).

Shopify refuses a query whose requested cost is over 1,000 points before it runs it
(shopify.dev/docs/apps/build/apis/graphql-admin/rate-limits, "Single query limit"). A
review read the page's "Connection | Sized by `first` and `last` arguments" as
2 + first x the cost of a node, which gives 12,502 points for fetch_products' page of 100
and 20,152 for the orders query fetch_product_sales_data sent: both would be refused, every
time. Shopify's own figures rule that reading out. The page's calculator lists 9, 90 and
376 points for three example queries, where it gives 52, 5,752 and 76,752; Shopify's cost
calculator (the same page, version 2026-01, asked on 2026-12-11) answered 200 for
fetch_products' page of 100, 244 for its page of 250, and 149 for that orders query. The
products queries have asked for 250 variants a product instead of 100 since 2026-12-23
(BUG-656), and the page list for the products' ids (BUG-655): 218 and 266, and 13 for a page
of 250 ids, asked the same way that day. With the shop's currency (BUG-625): 219 and 267.
Since 2026-12-24 the variants come with their pageInfo (0 points at Shopify, as every
pageInfo), and a query for one product asks for all its variants, up to 2,048: 28 points.
graphql_cost.py prices a request by the rule those figures follow, erring high where the
rules leave room (PageInfo and money objects cost 1 there, 0 at Shopify).

The requests checked are the real ones: the real service sends them through RetryableClient
to the `network` fixture, which records them.
"""

import importlib
import json

import httpx
import pytest

from .graphql_cost import (
    LINEAR_MULTIPLIER,
    SHOPIFY_MULTIPLIER,
    SINGLE_QUERY_MAX_COST,
    check_request,
    requested_cost,
)

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
TOKEN = "shpat_the_merchants_access_token"

# The rate-limits page's calculator ("Rate limit calculator"): its example queries (from the
# page's script) and the requested cost it lists for each.
ORDER_EXPORT = (
    "{ orders(first: 250) { nodes { id name customer { id displayName } "
    "lineItems(first: 100) { nodes { title quantity variant { id sku product { id title } } } } "
    "fulfillments { id status trackingInfo { number } } shippingAddress { city } } } }"
)
DOCS_EXAMPLES = [
    pytest.param("{ orders(first: 50) { nodes { id name } } }", 9, 52, id="50-orders"),
    pytest.param(
        "{ products(first: 250) { nodes { title variants(first: 20) { nodes { title } } } } }",
        90,
        5_752,
        id="250-products-with-variants",
    ),
    pytest.param(ORDER_EXPORT, 376, 76_752, id="order-export"),
]

# What Shopify's cost calculator answered on 2026-12-11 (version 2026-01) for
# products(first: n) { edges { node { id } } }: 2 + m(n), m changing at 55 and 149 as
# max(1, floor(2 ln n)) does.
MEASURED_ID_PAGES = [(2, 3), (3, 4), (12, 6), (13, 7), (54, 9), (55, 10), (148, 11), (149, 12), (245, 13), (246, 13)]

# The orders query fetch_product_sales_data sent before BUG-484: Shopify's calculator priced it
# at 149 (2026-01, 2026-12-11).
OLD_ORDERS_QUERY = (
    "query FetchOrdersForProduct($query: String!, $cursor: String) { orders(first: 50, query: $query, "
    "after: $cursor) { edges { node { id lineItems(first: 100) { edges { node { product { id } quantity "
    "originalTotalSet { shopMoney { amount } } } } } } cursor } pageInfo { hasNextPage } } }"
)


def product_node(*, more_variants: bool = False) -> dict:
    return {
        "id": "gid://shopify/Product/42",
        "title": "Widget",
        "descriptionHtml": "",
        "vendor": "TestCo",
        "productType": "Gadget",
        "tags": [],
        "status": "ACTIVE",
        "createdAt": "2026-01-15T10:30:00Z",
        "updatedAt": "2026-01-16T10:30:00Z",
        "media": {"edges": []},
        "variants": {
            "edges": [{"node": {"id": "gid://shopify/ProductVariant/1", "title": "Default", "price": "1.00"}}],
            "pageInfo": {"hasNextPage": more_variants},
        },
    }


def line_item() -> dict:
    return {
        "quantity": 1,
        "product": {"id": "gid://shopify/Product/42"},
        "originalTotalSet": {"shopMoney": {"amount": "1.00"}},
    }


def connection(nodes: list, end_cursor: str | None = None) -> dict:
    return {
        "edges": [{"node": n} for n in nodes],
        "pageInfo": {"hasNextPage": end_cursor is not None, "endCursor": end_cursor},
    }


def a_shop(request: httpx.Request) -> httpx.Response:
    """Answers every query of the two modules: one product per page, one order with more line items."""
    body = json.loads(request.content)
    query, variables = body["query"], body.get("variables") or {}
    if "productsCount" in query:
        data = {"productsCount": {"count": 0, "precision": "EXACT"}}
    elif "products(" in query and "...ProductFields" in query:
        node = product_node(more_variants=variables.get("after") == "p1")  # more than come with a list
        data = {"products": {"edges": [{"node": node, "cursor": "p1"}], "pageInfo": {"hasNextPage": False}}}
    elif "products(" in query:
        last = variables.get("after") == "p1"
        edge = {"cursor": "p2" if last else "p1", "node": {"id": "gid://shopify/Product/42"}}
        data = {"products": {"edges": [edge], "pageInfo": {"hasNextPage": not last}}}
    elif "product(id:" in query:
        data = {"product": product_node()}
    elif "orders(" in query:
        order = {
            "id": "gid://shopify/Order/1",
            "createdAt": "2026-11-15T10:00:00Z",
            "lineItems": connection([line_item()], "li-100"),
        }
        data = {"orders": connection([order])}
    elif "order(id:" in query:
        data = {"order": {"lineItems": connection([line_item()])}}
    elif "nodes(ids:" in query:
        data = {"nodes": [None for _ in variables["ids"]]}
    else:
        raise AssertionError(f"a query this test does not know: {query}")
    return httpx.Response(200, json={"data": data})


@pytest.fixture
def svc(network):
    network.answer("POST", GRAPHQL_URL, a_shop)
    return importlib.import_module("services.integration.shopify_service").ShopifyService()


def requests_sent(network) -> list[tuple[str, dict | None]]:
    bodies = [json.loads(request.content) for request in network.requests]
    return [(body["query"], body.get("variables")) for body in bodies]


async def every_request(svc, network) -> dict[str, tuple[str, dict | None]]:
    """Each operation of the two modules, at the sizes they use; the requests each sent, by name."""
    sent: dict[str, tuple[str, dict | None]] = {}
    taken: list = []

    def take(name: str) -> None:
        requests = requests_sent(network)[len(taken) :]
        taken.extend(requests)
        for number, request in enumerate(requests, 1):
            sent[f"{name} #{number}"] = request

    for limit in (1, 8, 50, 100, 250, 1000):
        assert (await svc.fetch_products(SHOP, TOKEN, limit=limit)).success
        take(f"fetch_products(limit={limit})")
    assert (await svc.fetch_products(SHOP, TOKEN, cursor="p1", limit=250)).success
    take("fetch_products(limit=250, after a cursor)")
    for page_size in (100, 250, 1000):
        assert await svc.fetch_product_cursors(SHOP, TOKEN, page_size=page_size) == [None, "p1"]
        take(f"fetch_product_cursors(page_size={page_size})")
    assert await svc.fetch_single_product(SHOP, TOKEN, "42") is not None
    take("fetch_single_product")
    sales = await svc.fetch_product_sales_data(SHOP, TOKEN, "42", "2026-11-01T00:00:00Z", "2026-11-30T23:59:59Z")
    assert sales is not None and sales["units"] == 2
    take("fetch_product_sales_data")
    assert await svc.fetch_costs(SHOP, TOKEN, [("42", str(number)) for number in range(250)]) == {}
    take("fetch_costs")
    return sent


class TestTheCostRules:
    """graphql_cost.py against Shopify's own figures."""

    @pytest.mark.parametrize(("query", "listed", "linear"), DOCS_EXAMPLES)
    def test_the_docs_examples_cost_what_the_docs_list(self, query, listed, linear):
        assert requested_cost(query) == listed
        # Not what "2 + first x node" gives: the docs' figures rule that reading out.
        assert requested_cost(query, multiplier=LINEAR_MULTIPLIER) == linear

    @pytest.mark.parametrize(("size", "measured"), MEASURED_ID_PAGES)
    def test_what_shopify_measured_for_a_page_of_ids(self, size, measured):
        query = f"{{ products(first: {size}) {{ edges {{ node {{ id }} }} }} }}"

        assert requested_cost(query) == measured
        assert 2 + SHOPIFY_MULTIPLIER(size) == measured

    def test_the_review_s_figures_are_the_linear_reading(self):
        """12,502 and 20,152, the figures that called these queries refused, are 2 + first x node."""
        products_100 = (
            "query FetchProducts($after: String) { products(first: 100, after: $after) { edges { node { id title "
            "descriptionHtml media(first: 10) { edges { node { ... on MediaImage { image { url } } } } } "
            "variants(first: 100) { edges { node { id title price } } } } cursor } pageInfo { hasNextPage } } }"
        )

        assert requested_cost(products_100, multiplier=LINEAR_MULTIPLIER, page_info_cost=0) == 12_502
        assert requested_cost(OLD_ORDERS_QUERY, multiplier=LINEAR_MULTIPLIER, page_info_cost=0) == 20_152
        # Shopify: 200 and 149. By the rules this helper reads to err high: 201 and 276.
        assert requested_cost(products_100) == 201
        assert requested_cost(OLD_ORDERS_QUERY, {"query": "x"}) == 276

    def test_inline_fragments_add_up(self):
        """Shopify prices an interface by its largest selection; adding them all errs high."""
        query = '{ node(id: "x") { ... on Product { id variants(first: 1) { nodes { id } } } ... on Order { customer { id } } } }'

        assert requested_cost(query) == 1 + 3 + 1


class TestEveryRequestIsWithinTheLimit:
    async def test_every_request_is_valid_and_costs_at_most_1000(self, svc, network):
        sent = await every_request(svc, network)

        assert len(sent) == 18  # each named in test_what_each_request_costs
        costs = {}
        for name, (query, variables) in sent.items():
            check_request(query, variables)  # parses; variables declared, given, used
            costs[name] = requested_cost(query, variables)
        assert max(costs.values()) <= SINGLE_QUERY_MAX_COST, costs

    async def test_what_each_request_costs(self, svc, network):
        """
        By the rules read to err high. Shopify's figures (2026-01, 2026-12-24; the last two
        2026-12-11) in the comments:
        the products queries are priced here as Shopify prices them, plus 1 for each pageInfo,
        the one of a product's variants (2026-12-24) included.
        """
        sent = await every_request(svc, network)

        costs = {name: requested_cost(query, variables) for name, (query, variables) in sent.items()}

        assert costs == {
            "fetch_products(limit=1) #1": 29,  # Shopify: 27
            "fetch_products(limit=8) #1": 104,  # Shopify: 99
            "fetch_products(limit=50) #1": 179,  # Shopify: 171
            "fetch_products(limit=100) #1": 229,  # Shopify: 219
            "fetch_products(limit=250) #1": 279,  # Shopify: 267
            "fetch_products(limit=1000) #1": 279,  # at most 250 a page
            "fetch_products(limit=250, after a cursor) #1": 279,
            "fetch_products(limit=250, after a cursor) #2": 29,  # a product with more than 250 variants
            "fetch_product_cursors(page_size=100) #1": 39,  # Shopify: 38 (2026-12-31)
            "fetch_product_cursors(page_size=100) #2": 39,
            "fetch_product_cursors(page_size=250) #1": 47,  # Shopify: 46 (2026-12-31)
            "fetch_product_cursors(page_size=250) #2": 47,
            "fetch_product_cursors(page_size=1000) #1": 47,
            "fetch_product_cursors(page_size=1000) #2": 47,
            "fetch_single_product #1": 29,  # Shopify: 28
            "fetch_product_sales_data #1": 443,  # Shopify: 233 (the orders, with their first 100 line items)
            "fetch_product_sales_data #2": 48,  # Shopify: 25 (an order's further line items)
            "fetch_costs #1": 3,  # Shopify: 2, for one variant as for 250 (2026-12-31)
        }

    async def test_shopify_s_own_figures_for_these_requests(self, svc, network):
        """
        What Shopify's cost calculator answered for these requests, sent as they are here
        (2026-01; the products queries on 2026-12-24, their listing on 2026-12-31, the orders
        queries on 2026-12-11). Priced
        with PageInfo at 0, as Shopify prices it, this helper gives
        exactly those figures for the products queries, and more for the orders queries (their
        money objects: 0 at Shopify, 1 here).
        """
        measured = {
            "fetch_products(limit=1) #1": 27,
            "fetch_products(limit=8) #1": 99,
            "fetch_products(limit=50) #1": 171,
            "fetch_products(limit=100) #1": 219,
            "fetch_products(limit=250) #1": 267,
            "fetch_products(limit=250, after a cursor) #1": 267,
            "fetch_product_cursors(page_size=100) #1": 38,
            "fetch_product_cursors(page_size=250) #1": 46,
            "fetch_product_cursors(page_size=250) #2": 46,
            "fetch_products(limit=250, after a cursor) #2": 28,
            "fetch_single_product #1": 28,
            "fetch_product_sales_data #1": 233,
            "fetch_product_sales_data #2": 25,
        }
        sent = await every_request(svc, network)

        priced = {name: requested_cost(*sent[name], page_info_cost=0) for name in measured}

        assert {name: cost for name, cost in priced.items() if not name.startswith("fetch_product_sales_data")} == {
            name: cost for name, cost in measured.items() if not name.startswith("fetch_product_sales_data")
        }
        assert priced["fetch_product_sales_data #1"] >= measured["fetch_product_sales_data #1"]
        assert priced["fetch_product_sales_data #2"] >= measured["fetch_product_sales_data #2"]

    async def test_an_empty_first_page_and_its_count(self, svc, network):
        """
        The productsCount query BUG-460 added after an empty first page: 10 points, a cost
        Shopify sets by hand (its calculator, 2026-01, 2026-12-11; graphql_cost.MANUAL_COSTS).
        """
        network.answer(
            "POST",
            GRAPHQL_URL,
            lambda request: httpx.Response(
                200,
                json={
                    "data": {"productsCount": {"count": 0, "precision": "EXACT"}}
                    if "productsCount" in json.loads(request.content)["query"]
                    else {"products": {"edges": [], "pageInfo": {"hasNextPage": False}}}
                },
            ),
        )

        assert (await svc.fetch_products(SHOP, TOKEN, limit=250)).success
        (products_query, products_variables), (count_query, count_variables) = requests_sent(network)

        check_request(count_query, count_variables)
        assert requested_cost(count_query) == 10  # Shopify: 10
        assert requested_cost(products_query, products_variables) == 279  # Shopify: 267

    async def test_the_largest_pages_are_used(self, svc, network):
        """The pages are as large as Shopify allows (250): fewer requests, each far below the limit."""
        sent = await every_request(svc, network)

        squeezed = {name: " ".join(query.split()) for name, (query, _) in sent.items()}
        assert "products(first: 250, after: $after)" in squeezed["fetch_products(limit=1000) #1"]
        assert "products(first: 250, after: $after)" in squeezed["fetch_product_cursors(page_size=1000) #1"]
        assert (
            "orders(first: 250, sortKey: CREATED_AT, query: $query, after: $after)"
            in squeezed["fetch_product_sales_data #1"]
        )
        assert "lineItems(first: 100)" in squeezed["fetch_product_sales_data #1"]
        assert "lineItems(first: 250, after: $after)" in squeezed["fetch_product_sales_data #2"]
