"""
ShopifyService.fetch_product_cursors: every chunk's cursor, or an error (BUG-467).

The sync orchestrator (workers/tasks/sync_tasks.py) lists one cursor per page of products
and syncs each page as a chunk of its own. fetch_product_cursors stopped at the first page
it could not read (a GraphQL error, an HTTP error status, no answer, an open circuit
breaker, an answer it could not use) and returned the cursors it had collected so far. The
sync then fetched only those pages and reported success: the products of the pages it never
read were neither imported nor updated.

Now it returns the complete list or raises ProductCursorEnumerationError, which names the
case (`reason`), the page and the pages read before it. It also stops on a cursor an earlier
page already returned (the pages would repeat without end) and on a store with more than
MAX_CURSOR_PAGES pages. Each failure is logged once, with the shop; neither the log nor the
error's message carries the access token. An answer Shopify sent that cannot be read is
unusable_answer, whatever reads it (_products_page, or ShopifyService._graphql since
BUG-471); request_failed is for a request that was not sent, or failed otherwise. The cursor
of each page is sent as the GraphQL variable $after since R4 (after_of reads it there).

The real service (conftest.py imports the application from disk). Most tests replace
_graphql with a stand-in that answers page by page, and the `network` fixture fails a test on
any request. TestOnTheWire keeps the real _graphql and RetryableClient and answers through
that fixture.
"""

import importlib
import json
import logging
import pickle
import re

import httpx
import pytest

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
TOKEN = "shpat_the_merchants_access_token"
# Shopify's own words, or an exception's: in no message and no log line (2026-12-23).
REMOTE_WORDS = "words-of-the-remote-answer"
LOGGER = "services.integration.shopify_products"

NO_PRODUCT_LIST = "Shopify's answer has no product list (the products field is missing or null)"
MALFORMED_PRODUCT_LIST = "Shopify's answer has a product list this app cannot read"
NO_NEXT_CURSOR = "Shopify reported more products but no cursor to continue from"


def cursor_page(*cursors: str, has_next_page: bool) -> dict:
    """The data of an answer to the cursor query: one edge per cursor."""
    return {"products": {"edges": [{"cursor": c} for c in cursors], "pageInfo": {"hasNextPage": has_next_page}}}


def after_of(query: str, variables: dict | None) -> str | None:
    """
    The cursor a products query starts after; None for the first page. Since R4 the cursor
    is the variable $after (no variables for the first page), never query text: was a
    regex for products(first: n, after: "<cursor>") in the query.
    """
    assert re.search(r"products\(first: \d+, after: \$after\)", " ".join(query.split())), query
    assert variables is None or set(variables) == {"after"}, variables
    return (variables or {}).get("after")


def http_status_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", GRAPHQL_URL)
    return httpx.HTTPStatusError(f"{status}", request=request, response=httpx.Response(status, request=request))


class PagedShop:
    """
    Stands in for ShopifyService._graphql: answers the cursor queries in turn from `answers`,
    each the data of an answer or an exception to raise. A query beyond the last answer fails
    the test (an enumeration that should have stopped did not). Every query is recorded.
    """

    def __init__(self, *answers):
        self.answers = list(answers)
        self.queries: list[str] = []
        self.variables: list[dict | None] = []

    async def __call__(self, rc, shop_domain, access_token, query, variables=None):
        assert (shop_domain, access_token) == (SHOP, TOKEN)
        self.queries.append(query)
        self.variables.append(variables)
        assert self.answers, "a page was asked for after the last answer this test prepared"
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    @property
    def afters(self) -> list[str | None]:
        return [after_of(query, variables) for query, variables in zip(self.queries, self.variables, strict=True)]


@pytest.fixture
def products():
    return importlib.import_module("services.integration.shopify_products")


@pytest.fixture
def error_class(products):
    return products.ProductCursorEnumerationError


@pytest.fixture
def svc(network):
    return importlib.import_module("services.integration.shopify_service").ShopifyService()


@pytest.fixture
def shop(svc, monkeypatch):
    """shop(*answers): puts a PagedShop in place of the service's _graphql."""

    def install(*answers) -> PagedShop:
        fake = PagedShop(*answers)
        monkeypatch.setattr(svc, "_graphql", fake)
        return fake

    return install


def logged(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if record.name == LOGGER]


async def enumeration_error(svc, error_class, **kwargs):
    with pytest.raises(error_class) as raised:
        await svc.fetch_product_cursors(SHOP, TOKEN, **kwargs)
    return raised.value


# ---------------------------------------------------------------------------
# A store that answers every page: one cursor per page, as before
# ---------------------------------------------------------------------------


class TestTheCompleteList:
    async def test_one_cursor_per_page_the_first_being_none(self, svc, shop):
        fake = shop(
            cursor_page("a1", "a2", has_next_page=True),
            cursor_page("b1", "b2", has_next_page=True),
            cursor_page("c1", has_next_page=False),
        )

        assert await svc.fetch_product_cursors(SHOP, TOKEN, page_size=2) == [None, "a2", "b2"]
        assert fake.afters == [None, "a2", "b2"]
        assert all("products(first: 2" in " ".join(query.split()) for query in fake.queries)

    async def test_a_store_of_one_page_is_one_chunk(self, svc, shop):
        fake = shop(cursor_page("a1", has_next_page=False))

        assert await svc.fetch_product_cursors(SHOP, TOKEN) == [None]
        assert len(fake.queries) == 1

    async def test_an_empty_store_is_one_chunk(self, svc, shop):
        shop(cursor_page(has_next_page=False))

        assert await svc.fetch_product_cursors(SHOP, TOKEN) == [None]

    async def test_pages_are_at_most_250_products(self, svc, shop):
        fake = shop(cursor_page("a1", has_next_page=False))

        await svc.fetch_product_cursors(SHOP, TOKEN, page_size=1000)

        # Was "products(first: 250)": the cursor is the variable $after since R4.
        assert "products(first: 250, after: $after)" in " ".join(fake.queries[0].split())

    async def test_nothing_is_logged(self, svc, shop, caplog):
        caplog.set_level(logging.DEBUG, logger=LOGGER)
        shop(cursor_page("a1", has_next_page=True), cursor_page("b1", has_next_page=False))

        await svc.fetch_product_cursors(SHOP, TOKEN)

        assert logged(caplog) == []


# ---------------------------------------------------------------------------
# The products' ids: which linked products the store no longer has (BUG-655)
# ---------------------------------------------------------------------------


def page_of(*products, has_next_page: bool) -> dict:
    """The data of an answer with these (cursor, node) edges."""
    edges = [{"cursor": cursor, "node": node} for cursor, node in products]
    return {"products": {"edges": edges, "pageInfo": {"hasNextPage": has_next_page}}}


def a_product(number: int) -> dict:
    return {"id": f"gid://shopify/Product/{number}"}


class TestTheIdsOfTheProducts:
    async def test_every_page_s_products_as_links_name_them(self, svc, shop):
        """The number alone, as fetch_products gives it and external_product_id holds it."""
        fake = shop(
            page_of(("a1", a_product(1)), ("a2", a_product(2)), has_next_page=True),
            page_of(("b1", a_product(3)), has_next_page=False),
        )
        ids: set[str] = set()

        assert await svc.fetch_product_cursors(SHOP, TOKEN, product_ids=ids) == [None, "a2"]

        assert ids == {"1", "2", "3"}
        assert all("edges { cursor node { id variants" in " ".join(query.split()) for query in fake.queries)

    async def test_an_empty_store_has_none(self, svc, shop):
        shop(page_of(has_next_page=False))
        ids: set[str] = set()

        await svc.fetch_product_cursors(SHOP, TOKEN, product_ids=ids)

        assert ids == set()

    @pytest.mark.parametrize("node", [None, {}, {"id": None}, {"id": ""}, {"id": 7}, "7"], ids=repr)
    async def test_a_product_without_an_id_leaves_a_gap_so_none_is_given(self, svc, shop, node):
        """The pages are listed all the same: only the unlinking needs the ids."""
        shop(
            page_of(("a1", a_product(1)), ("a2", node), has_next_page=True),
            page_of(("b1", a_product(3)), has_next_page=False),
        )
        ids: set[str] = set()

        assert await svc.fetch_product_cursors(SHOP, TOKEN, product_ids=ids) == [None, "a2"]

        assert ids == set()

    async def test_a_page_that_cannot_be_read_leaves_none(self, svc, shop, error_class):
        """Not the ids of the pages before it: the products of the others would look deleted."""
        shop(page_of(("a1", a_product(1)), has_next_page=True), http_status_error(503))
        ids: set[str] = set()

        await enumeration_error(svc, error_class, product_ids=ids)

        assert ids == set()


# ---------------------------------------------------------------------------
# The SKU of each one's first variant: which are written in two ways (BUG-676)
# ---------------------------------------------------------------------------


def with_sku(number: int, *skus) -> dict:
    return a_product(number) | {"variants": {"nodes": [{"sku": sku} for sku in skus]}}


class TestTheSkusOfTheProducts:
    async def test_every_page_s_as_the_store_has_them(self, svc, shop):
        fake = shop(
            page_of(("a1", with_sku(1, "MUG-1")), ("a2", with_sku(2, " mug-1")), has_next_page=True),
            page_of(("b1", with_sku(3, "CUP")), ("b2", with_sku(4, "CUP")), has_next_page=False),
        )
        skus: set[str] = set()

        assert await svc.fetch_product_cursors(SHOP, TOKEN, skus=skus) == [None, "a2"]

        assert skus == {"MUG-1", " mug-1", "CUP"}
        assert all("node { id variants(first: 1) { nodes { sku } } }" in " ".join(q.split()) for q in fake.queries)

    @pytest.mark.parametrize(
        "node",
        [
            None,
            a_product(1),
            *(a_product(1) | {"variants": variants} for variants in (None, {"nodes": None}, {"nodes": [None]})),
            *(with_sku(1, *skus) for skus in ((), (None,), ("",), (7,))),
        ],
        ids=repr,
    )
    async def test_a_product_without_one_is_left_out(self, svc, shop, node):
        shop(page_of(("a1", node), ("a2", with_sku(2, "CUP")), has_next_page=False))
        skus: set[str] = set()

        assert await svc.fetch_product_cursors(SHOP, TOKEN, skus=skus) == [None]

        assert skus == {"CUP"}

    async def test_a_page_that_cannot_be_read_leaves_none(self, svc, shop, error_class):
        shop(page_of(("a1", with_sku(1, "CUP")), has_next_page=True), http_status_error(503))
        skus: set[str] = set()

        await enumeration_error(svc, error_class, skus=skus)

        assert skus == set()


# ---------------------------------------------------------------------------
# A page that cannot be read: an error, never the cursors read so far
# ---------------------------------------------------------------------------


def failure(name: str, products):
    """
    The exception for a failure case, built when it is asked for (some classes exist only once
    the application is imported). The BUG-471/472 cases are what ShopifyService._graphql raises.
    """
    http_client = importlib.import_module("services.integration.http_client")
    circuit_breaker = importlib.import_module("services.integration.circuit_breaker")
    service = importlib.import_module("services.integration.shopify_service")
    return {
        "graphql-error": lambda: ValueError(f"GraphQL error: {REMOTE_WORDS}"),
        "access-denied": lambda: service.ShopifyGraphQLError(
            f"GraphQL error: {REMOTE_WORDS}", codes=("ACCESS_DENIED", REMOTE_WORDS), has_codeless_error=True
        ),
        "throttled": lambda: service.ShopifyThrottledError(store_url=SHOP, retry_after=3),
        "errors-unreadable": lambda: ValueError(service.GRAPHQL_ERRORS_UNREADABLE),
        "http-503": lambda: http_status_error(503),
        "http-401": lambda: http_status_error(401),
        "connection-error": lambda: httpx.ConnectError("connection reset"),
        "timeout": lambda: httpx.ReadTimeout("timed out"),
        "answer-refused": lambda: http_client.StoreAnswerRefusedError(),
        "circuit-open": lambda: circuit_breaker.CircuitOpenError(f"Circuit {SHOP} is OPEN. Try again in 30.0s."),
        "request-refused": lambda: http_client.StoreUrlNotAllowedError(),
        "other-value-error": lambda: ValueError(f"an error no store call is known to raise: {REMOTE_WORDS}"),
        "not-json": lambda: json.JSONDecodeError(REMOTE_WORDS, "<html>maintenance</html>", 0),
        "answer-not-an-object": lambda: ValueError(service.GRAPHQL_ANSWER_NOT_AN_OBJECT),
        "data-not-an-object": lambda: ValueError(service.GRAPHQL_DATA_NOT_AN_OBJECT),
    }[name]()


# ShopifyService._graphql's messages for an answer it cannot read (BUG-471).
ANSWER_NOT_AN_OBJECT = "GraphQL answer cannot be read: it is not a JSON object"
DATA_NOT_AN_OBJECT = "GraphQL answer cannot be read: its data is not a JSON object"
# This app's own words for an answer with errors (ERROR_SHOPIFY_REFUSED, ERROR_THROTTLED).
REFUSED = "Shopify answered the products query with an error"
THROTTLED = "Shopify is limiting the app's requests to the store for now; try again in a few minutes"
NO_DATA = "GraphQL answer cannot be read: it has no data and no errors"

FAILURES = [
    pytest.param("graphql-error", "GRAPHQL_ERROR", REFUSED, id="graphql-error"),
    # The codes Shopify documents are named; another code is Shopify's text, and is not.
    pytest.param(
        "access-denied",
        "GRAPHQL_ERROR",
        f"{REFUSED} (ACCESS_DENIED, an undocumented code, an error without a code)",
        id="access-denied",
    ),
    pytest.param("throttled", "GRAPHQL_ERROR", f"{THROTTLED} (THROTTLED)", id="throttled"),
    pytest.param("errors-unreadable", "GRAPHQL_ERROR", REFUSED, id="errors-unreadable"),
    pytest.param("http-503", "HTTP_ERROR", "Shopify answered HTTP 503", id="http-503"),
    pytest.param("http-401", "HTTP_ERROR", "Shopify answered HTTP 401", id="http-401"),
    pytest.param("connection-error", "CONNECTION_ERROR", "(ConnectError)", id="connection-error"),
    pytest.param("timeout", "CONNECTION_ERROR", "(ReadTimeout)", id="timeout"),
    pytest.param("answer-refused", "CONNECTION_ERROR", "(StoreAnswerRefusedError)", id="answer-refused"),
    pytest.param(
        "circuit-open",
        "CIRCUIT_OPEN",
        "Service temporarily unavailable (the store's circuit breaker is open); nothing was sent",
        id="circuit-open",
    ),
    pytest.param("request-refused", "REQUEST_FAILED", "Store URL is not allowed", id="request-refused"),
    pytest.param(
        "other-value-error", "REQUEST_FAILED", "the request to Shopify failed (ValueError)", id="other-value-error"
    ),
    pytest.param("not-json", "UNUSABLE_ANSWER", "Shopify's answer is not JSON", id="not-json"),
    # Sent and answered, but _graphql could not read the answer: not request_failed (a request never sent).
    pytest.param("answer-not-an-object", "UNUSABLE_ANSWER", ANSWER_NOT_AN_OBJECT, id="answer-not-an-object"),
    pytest.param("data-not-an-object", "UNUSABLE_ANSWER", DATA_NOT_AN_OBJECT, id="data-not-an-object"),
]

UNUSABLE_ANSWERS = [
    pytest.param({"products": None}, NO_PRODUCT_LIST, id="products-null"),
    pytest.param({}, NO_PRODUCT_LIST, id="products-missing"),
    pytest.param(None, NO_PRODUCT_LIST, id="data-null"),
    pytest.param({"products": []}, MALFORMED_PRODUCT_LIST, id="products-not-an-object"),
    pytest.param(
        {"products": {"edges": None, "pageInfo": {"hasNextPage": True}}}, MALFORMED_PRODUCT_LIST, id="edges-null"
    ),
    pytest.param(
        {"products": {"edges": ["c"], "pageInfo": {"hasNextPage": True}}}, MALFORMED_PRODUCT_LIST, id="edge-text"
    ),
    pytest.param({"products": {"edges": [{"cursor": "c"}]}}, MALFORMED_PRODUCT_LIST, id="page-info-missing"),
    pytest.param({"products": {"edges": [{}], "pageInfo": {"hasNextPage": True}}}, NO_NEXT_CURSOR, id="no-cursor"),
    pytest.param(
        {"products": {"edges": [], "pageInfo": {"hasNextPage": True}}}, NO_NEXT_CURSOR, id="no-edges-but-more"
    ),
]


class TestAPageThatCannotBeRead:
    @pytest.mark.parametrize(("name", "reason", "detail"), FAILURES)
    async def test_on_the_first_page(self, svc, shop, products, error_class, caplog, name, reason, detail):
        caplog.set_level(logging.WARNING, logger=LOGGER)
        cause = failure(name, products)
        fake = shop(cause)

        error = await enumeration_error(svc, error_class)

        assert (error.reason, error.pages_read) == (getattr(error_class, reason), 0)
        assert str(error).startswith("Shopify product pages could not be listed (page 1): ")
        assert detail in str(error)
        assert error.__cause__ is cause
        assert len(fake.queries) == 1
        assert str(error).endswith(detail)  # and nothing after it: no text of the exception's
        assert logged(caplog) == [f"fetch_product_cursors for shop={SHOP}: {error}"]
        assert TOKEN not in caplog.text and TOKEN not in str(error)
        assert REMOTE_WORDS not in caplog.text and REMOTE_WORDS not in str(error)

    @pytest.mark.parametrize(("name", "reason", "detail"), FAILURES)
    async def test_on_a_later_page_the_pages_read_are_not_returned(
        self, svc, shop, products, error_class, name, reason, detail
    ):
        """The defect: [None, "a1", "b1"] came back here, and the sync synced 3 of the store's pages."""
        fake = shop(
            cursor_page("a1", has_next_page=True), cursor_page("b1", has_next_page=True), failure(name, products)
        )

        error = await enumeration_error(svc, error_class)

        assert (error.reason, error.pages_read) == (getattr(error_class, reason), 2)
        assert str(error).startswith("Shopify product pages could not be listed (page 3): ")
        assert detail in str(error)
        assert fake.afters == [None, "a1", "b1"]  # and nothing after the failure

    @pytest.mark.parametrize(("data", "detail"), UNUSABLE_ANSWERS)
    @pytest.mark.parametrize("page", [1, 2])
    async def test_an_answer_without_a_usable_product_list(self, svc, shop, error_class, caplog, data, detail, page):
        caplog.set_level(logging.WARNING, logger=LOGGER)
        answers = [cursor_page("a1", has_next_page=True)] * (page - 1) + [data]
        shop(*answers)

        error = await enumeration_error(svc, error_class)

        assert (error.reason, error.pages_read) == (error_class.UNUSABLE_ANSWER, page - 1)
        assert str(error) == f"Shopify product pages could not be listed (page {page}): {detail}"
        assert len(logged(caplog)) == 1 and SHOP in logged(caplog)[0]

    async def test_an_unexpected_exception_is_not_swallowed(self, svc, shop, error_class):
        """Only the failures above become ProductCursorEnumerationError; anything else propagates as it is."""
        shop(cursor_page("a1", has_next_page=True), KeyError("not a store failure"))

        with pytest.raises(KeyError):
            await svc.fetch_product_cursors(SHOP, TOKEN)

    async def test_no_fixed_message_of_graphql_reads_as_a_request_never_sent(self, svc, shop, error_class):
        """
        ShopifyService._graphql raises its fixed GRAPHQL_* messages for an answer, so each has
        the reason of an answer: graphql_error or unusable_answer. A new one that this module
        does not know would read as request_failed, the reason of a request never sent.
        """
        service = importlib.import_module("services.integration.shopify_service")
        messages = {
            name: text for name, text in vars(service).items() if name.startswith("GRAPHQL_") and isinstance(text, str)
        }

        reasons = {}
        for name, text in messages.items():
            shop(ValueError(text))
            reasons[name] = (await enumeration_error(svc, error_class)).reason

        assert error_class.REQUEST_FAILED not in reasons.values(), reasons
        assert reasons["GRAPHQL_ANSWER_NOT_AN_OBJECT"] == error_class.UNUSABLE_ANSWER
        assert reasons["GRAPHQL_DATA_NOT_AN_OBJECT"] == error_class.UNUSABLE_ANSWER
        assert reasons["GRAPHQL_ERRORS_UNREADABLE"] == error_class.GRAPHQL_ERROR
        assert reasons["GRAPHQL_ERROR_PREFIX"] == error_class.GRAPHQL_ERROR


# ---------------------------------------------------------------------------
# Pages that would never end
# ---------------------------------------------------------------------------


class TestPagesThatWouldNeverEnd:
    async def test_a_cursor_an_earlier_page_returned(self, svc, shop, error_class, caplog):
        caplog.set_level(logging.WARNING, logger=LOGGER)
        fake = shop(
            cursor_page("a1", has_next_page=True),
            cursor_page("b1", has_next_page=True),
            cursor_page("a1", has_next_page=True),
        )

        error = await enumeration_error(svc, error_class)

        assert (error.reason, error.pages_read) == (error_class.CURSOR_LOOP, 2)
        assert str(error) == (
            "Shopify product pages could not be listed (page 3): Shopify returned a cursor that page 1 "
            "had already returned, so the pages would repeat without end"
        )
        assert fake.afters == [None, "a1", "b1"]
        assert len(logged(caplog)) == 1

    async def test_a_page_that_returns_the_cursor_it_started_after(self, svc, shop, error_class):
        fake = shop(cursor_page("a1", has_next_page=True), cursor_page("a1", has_next_page=True))

        error = await enumeration_error(svc, error_class)

        assert (error.reason, error.pages_read) == (error_class.CURSOR_LOOP, 1)
        assert "(page 2)" in str(error) and "page 1 had already returned" in str(error)
        assert fake.afters == [None, "a1"]

    async def test_a_store_with_more_pages_than_the_bound(self, svc, shop, error_class, monkeypatch, caplog):
        caplog.set_level(logging.WARNING, logger=LOGGER)
        monkeypatch.setattr(svc, "MAX_CURSOR_PAGES", 3)
        fake = shop(*(cursor_page(f"p{n}", has_next_page=True) for n in range(1, 4)))

        error = await enumeration_error(svc, error_class, page_size=50)

        assert (error.reason, error.pages_read) == (error_class.TOO_MANY_PAGES, 3)
        assert str(error) == (
            "Shopify product pages could not be listed (page 3): the store has more than 3 pages of 50 products"
        )
        assert len(fake.queries) == 3  # the bound is not read past
        assert len(logged(caplog)) == 1

    async def test_a_store_with_as_many_pages_as_the_bound(self, svc, shop, monkeypatch):
        monkeypatch.setattr(svc, "MAX_CURSOR_PAGES", 3)
        shop(
            cursor_page("p1", has_next_page=True),
            cursor_page("p2", has_next_page=True),
            cursor_page("p3", has_next_page=False),
        )

        assert await svc.fetch_product_cursors(SHOP, TOKEN) == [None, "p1", "p2"]

    def test_the_bound_is_generous(self, svc, products):
        """At the orchestrator's 100 products per page (CHUNK_SIZE), a million products and more."""
        assert svc.MAX_CURSOR_PAGES == products.ShopifyProductsMixin.MAX_CURSOR_PAGES
        assert svc.MAX_CURSOR_PAGES * 100 >= 1_000_000


# ---------------------------------------------------------------------------
# The error itself
# ---------------------------------------------------------------------------


class TestTheError:
    async def test_shopifys_words_are_in_neither_the_message_nor_the_log(self, svc, shop, error_class, caplog):
        """A GraphQL error's messages, even when they repeat the token or run over many lines (2026-12-23;
        until then they were quoted, with the token replaced, on one line of at most 300 characters)."""
        caplog.set_level(logging.DEBUG)
        shop(ValueError(f"GraphQL error: Invalid access token {TOKEN} for this shop\nsecond\x1b[31m line" + "x" * 5000))

        error = await enumeration_error(svc, error_class)

        assert str(error) == f"Shopify product pages could not be listed (page 1): {REFUSED}"
        assert logged(caplog) == [f"fetch_product_cursors for shop={SHOP}: {error}"]
        assert TOKEN not in caplog.text and "Invalid access token" not in caplog.text

    def test_a_runtime_error_that_can_be_raised_with_a_message_only(self, error_class):
        """As the orchestrator's own tests raise it."""
        error = error_class("Shopify product pages could not be listed")

        assert isinstance(error, RuntimeError)
        assert (str(error), error.reason, error.pages_read) == ("Shopify product pages could not be listed", "", 0)

    def test_it_survives_pickling_with_its_details(self, error_class):
        """Celery's result backend may pickle a task's exception."""
        error = error_class("message", reason=error_class.CURSOR_LOOP, pages_read=7)

        copy = pickle.loads(pickle.dumps(error))

        assert (type(copy), str(copy), copy.reason, copy.pages_read) == (error_class, "message", "cursor_loop", 7)

    def test_the_reasons(self, error_class):
        assert {
            error_class.GRAPHQL_ERROR,
            error_class.HTTP_ERROR,
            error_class.CONNECTION_ERROR,
            error_class.CIRCUIT_OPEN,
            error_class.REQUEST_FAILED,
            error_class.UNUSABLE_ANSWER,
            error_class.CURSOR_LOOP,
            error_class.TOO_MANY_PAGES,
        } == {
            "graphql_error",
            "http_error",
            "connection_error",
            "circuit_open",
            "request_failed",
            "unusable_answer",
            "cursor_loop",
            "too_many_pages",
        }


# ---------------------------------------------------------------------------
# On the wire: the real _graphql and RetryableClient, the shop behind the network fixture
# ---------------------------------------------------------------------------


def paged_shop(pages: dict, failing: dict | None = None):
    """
    An Admin GraphQL endpoint that answers the cursor query by the cursor it starts after:
    `pages` maps that cursor (None for the first page) to the data of the answer, `failing`
    to an httpx.Response to send instead.
    """

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        after = after_of(body["query"], body.get("variables"))
        if failing and after in failing:
            return failing[after]
        return httpx.Response(200, json={"data": pages[after]})

    return answer


def json_text(text: str) -> httpx.Response:
    """An answer whose body is this JSON text, as it is (httpx's json= cannot send a bare null)."""
    return httpx.Response(200, content=text.encode(), headers={"content-type": "application/json"})


class TestOnTheWire:
    PAGES = {
        None: cursor_page("a1", has_next_page=True),
        "a1": cursor_page("b1", has_next_page=True),
        "b1": cursor_page("c1", has_next_page=False),
    }

    async def test_every_page_is_read_from_the_shop(self, svc, network):
        network.answer("POST", GRAPHQL_URL, paged_shop(self.PAGES))

        assert await svc.fetch_product_cursors(SHOP, TOKEN) == [None, "a1", "b1"]
        assert network.sent == [("POST", GRAPHQL_URL)] * 3
        assert [request.headers["X-Shopify-Access-Token"] for request in network.requests] == [TOKEN] * 3

    async def test_an_http_error_on_a_later_page_after_the_retries(self, svc, network, error_class):
        network.answer("POST", GRAPHQL_URL, paged_shop(self.PAGES, {"a1": httpx.Response(503)}))

        error = await enumeration_error(svc, error_class)

        assert (error.reason, error.pages_read) == (error_class.HTTP_ERROR, 1)
        assert str(error) == "Shopify product pages could not be listed (page 2): Shopify answered HTTP 503"
        assert len(network.sent) == 1 + 4  # page 1, then page 2 tried 1 + max_retries times

    async def test_graphql_errors_on_a_later_page(self, svc, network, error_class):
        throttled = httpx.Response(
            200, json={"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}]}
        )
        network.answer("POST", GRAPHQL_URL, paged_shop(self.PAGES, {"b1": throttled}))

        error = await enumeration_error(svc, error_class)

        assert (error.reason, error.pages_read) == (error_class.GRAPHQL_ERROR, 2)
        assert str(error) == f"Shopify product pages could not be listed (page 3): {THROTTLED} (THROTTLED)"
        assert len(network.sent) == 3

    async def test_no_answer(self, svc, network, error_class):
        network.answer("POST", GRAPHQL_URL, httpx.ConnectError("connection refused"))

        error = await enumeration_error(svc, error_class)

        assert (error.reason, error.pages_read) == (error_class.CONNECTION_ERROR, 0)
        assert (
            str(error)
            == "Shopify product pages could not be listed (page 1): the request to Shopify failed (ConnectError)"
        )
        assert len(network.sent) == 4  # retried as before

    async def test_an_answer_that_is_not_json(self, svc, network, error_class):
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, text="<html>Down for maintenance</html>"))

        error = await enumeration_error(svc, error_class)

        assert error.reason == error_class.UNUSABLE_ANSWER
        assert str(error) == "Shopify product pages could not be listed (page 1): Shopify's answer is not JSON"

    async def test_an_answer_with_null_data(self, svc, network, error_class):
        network.answer("POST", GRAPHQL_URL, paged_shop({**self.PAGES, "a1": None}))

        error = await enumeration_error(svc, error_class)

        assert (error.reason, error.pages_read) == (error_class.UNUSABLE_ANSWER, 1)
        assert str(error) == f"Shopify product pages could not be listed (page 2): {NO_DATA}"

    @pytest.mark.parametrize(
        "body", ['[{"data": {}}]', '"maintenance"', "null", "42"], ids=["list", "text", "null", "number"]
    )
    async def test_an_answer_that_is_not_a_json_object(self, svc, network, error_class, body):
        """Sent and answered, then refused by _graphql (BUG-471): unusable_answer, not request_failed."""
        network.answer("POST", GRAPHQL_URL, paged_shop(self.PAGES, {"a1": json_text(body)}))

        error = await enumeration_error(svc, error_class)

        assert (error.reason, error.pages_read) == (error_class.UNUSABLE_ANSWER, 1)
        assert str(error) == f"Shopify product pages could not be listed (page 2): {ANSWER_NOT_AN_OBJECT}"
        assert len(network.sent) == 2  # page 2 was sent once and answered: not retried

    @pytest.mark.parametrize("data", ['["x"]', '"x"', "42", "true"], ids=["list", "text", "number", "boolean"])
    async def test_an_answer_whose_data_is_not_an_object(self, svc, network, error_class, data):
        network.answer("POST", GRAPHQL_URL, json_text(f'{{"data": {data}}}'))

        error = await enumeration_error(svc, error_class)

        assert (error.reason, error.pages_read) == (error_class.UNUSABLE_ANSWER, 0)
        assert str(error) == f"Shopify product pages could not be listed (page 1): {DATA_NOT_AN_OBJECT}"
        assert len(network.sent) == 1

    async def test_an_answer_whose_errors_cannot_be_read(self, svc, network, error_class):
        """Still errors: _graphql keeps the "GraphQL error" prefix for them."""
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"errors": "Not Found"}))

        error = await enumeration_error(svc, error_class)

        assert (error.reason, error.pages_read) == (error_class.GRAPHQL_ERROR, 0)
        assert str(error) == (
            f"Shopify product pages could not be listed (page 1): {REFUSED} (an error without a code)"
        )

    async def test_a_refused_address_is_a_request_never_sent(self, svc, network, error_class):
        """request_failed: the shop's host gave an address that is not public, so nothing went out."""
        network.resolve(SHOP, "127.0.0.1")

        error = await enumeration_error(svc, error_class)

        assert (error.reason, error.pages_read) == (error_class.REQUEST_FAILED, 0)
        assert str(error) == "Shopify product pages could not be listed (page 1): Store URL is not allowed"
        assert network.sent == []

    async def test_an_open_circuit_breaker_sends_nothing(self, svc, network, error_class):
        registry = importlib.import_module("services.integration.circuit_breaker").circuit_breaker_registry
        breaker = await registry.get(SHOP)
        for _ in range(breaker.config.failure_threshold):
            await breaker.record_failure()

        error = await enumeration_error(svc, error_class)

        assert (error.reason, error.pages_read) == (error_class.CIRCUIT_OPEN, 0)
        assert str(error) == (
            "Shopify product pages could not be listed (page 1): Service temporarily unavailable "
            "(the store's circuit breaker is open); nothing was sent"
        )
        assert network.sent == []
