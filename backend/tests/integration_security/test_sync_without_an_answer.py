"""
A sync that gets no answer from the store (2026-12-24).

After five failed calls in one worker process a store's circuit breaker is open for 30 s, and nothing
is sent. A sync that started meanwhile could not check the store's token, and ended with "The sync
stopped because of an unexpected error". That also went over the text that asks for a reconnect: beside
its reconnect button the store's card named an unexpected error, no longer that the store had refused
its credentials.

It now says what the one-pass sync says of a failed fetch, and the text that asks for a reconnect
stays, after either: nothing was learned about the credentials. It stays after any other failure too,
the time limit included.

Not in a store that has taken its credentials in this sync (2026-12-29): the first answer to them takes
back a reconnect that was asked for before. One that is asked for after the last answer stays, also when
the sync succeeds, and keys that the merchant saves while a sync runs are not judged by what the store
answers to the ones the sync began with (2026-12-30).

Real: the sync task's coroutine, the store clients with their breaker, get_access_token and an
AsyncSession (SQLite). The network is conftest.py's.
"""

import asyncio
import contextlib
import importlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
WOO = "https://shop.example.com"
WOO_CURRENCY = f"{WOO}/wp-json/wc/v3/data/currencies/current"
WOO_PAGE = f"{WOO}/wp-json/wc/v3/products?per_page=100&page="

FETCH_FAILED = "Could not fetch products from your store. Try again in a few minutes."
NOT_RENEWED = "The store's access could not be renewed just now. Try again in a few minutes."
NOT_LISTED = (
    "The store's product list could not be read in full, so nothing was synced and nothing was unlinked. "
    "Try again later."
)
UNREACHABLE = "Could not reach the store. Check the store URL."
UNEXPECTED = "The sync stopped because of an unexpected error. Try again; if it keeps failing, contact support."
CANCELLED = "Cancelled (soft time limit)"
THROTTLED = {"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}]}
RECONNECT = "CREDENTIALS_INVALID_RECONNECT_REQUIRED"
RECONNECT_TEXTS = [
    RECONNECT,
    "Shopify access token was revoked. Reconnect your store.",
    "Stored credentials are invalid. Please reconnect.",
]


@pytest.fixture
def add_store(db, tables):
    """add_store("SHOPIFY" or "WOOCOMMERCE", text) -> a store, ACTIVE without an error text and in ERROR with one."""

    async def add(platform, text, **columns):
        encrypt = importlib.import_module("core.encryption").encrypt_token
        store = tables.Integration(
            user_id=uuid4(),
            platform=tables.EcommercePlatform[platform],
            store_url=SHOP if platform == "SHOPIFY" else WOO,
            status=tables.IntegrationStatus.ERROR if text else tables.IntegrationStatus.ACTIVE,
            error_message=text,
            access_token_encrypted=encrypt("shpat_token" if platform == "SHOPIFY" else "ck_key:cs_secret"),
            sync_status="syncing",
            **columns,
        )
        db.add(store)
        await db.commit()
        return store

    return add


@pytest.fixture
def sync(db, tables, session_factory, monkeypatch):
    """sync(store) runs the sync task's coroutine and returns ((status, error_message, sync_status), the sync's log)."""
    tasks = importlib.import_module("workers.tasks.sync_tasks")
    monkeypatch.setattr(tasks, "get_task_session_maker", lambda: session_factory)

    async def run(store):
        log = tables.IntegrationSyncLog(integration_id=store.id, sync_type="full", started_at=datetime.now(UTC))
        db.add(log)
        await db.commit()
        # What it records is looked at; the task may fail as well, or be cancelled
        with contextlib.suppress(Exception, asyncio.CancelledError):
            await tasks._orchestrate_sync(SimpleNamespace(), str(store.id), str(store.user_id), str(log.id))
        await db.refresh(store)
        await db.refresh(log)
        return (store.status.name, store.error_message, store.sync_status), log

    return run


@pytest.mark.parametrize("text", [None, UNREACHABLE, *RECONNECT_TEXTS])
@pytest.mark.parametrize("platform", ["SHOPIFY", "WOOCOMMERCE"])
async def test_a_sync_that_starts_while_the_breaker_is_open(network, add_store, sync, platform, text):
    store = await add_store(platform, text)
    registry = importlib.import_module("services.integration.circuit_breaker").circuit_breaker_registry
    for _ in range(5):
        await (await registry.get(store.store_url)).record_failure()

    state, log = await sync(store)

    assert network.requests == []
    says = text if text in RECONNECT_TEXTS else FETCH_FAILED
    assert state == ("ERROR" if text else "ACTIVE", says, "error")
    assert log.success is False
    assert FETCH_FAILED in log.error_details


@pytest.mark.parametrize("text", [None, RECONNECT])
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(httpx.ConnectTimeout("no answer"), id="no-answer"),
        pytest.param(httpx.Response(408), id="timed-out"),
        pytest.param(httpx.Response(429), id="busy"),
        pytest.param(httpx.Response(200, json=THROTTLED), id="throttled"),
        pytest.param(httpx.Response(500), id="broken"),
        pytest.param(httpx.Response(503), id="not-available"),
    ],
)
async def test_a_token_check_the_shop_does_not_answer_ends_the_sync_the_same_way(
    network, add_store, sync, answer, text
):
    network.answer("POST", GRAPHQL_URL, answer)

    state, log = await sync(await add_store("SHOPIFY", text))

    assert state == ("ERROR" if text else "ACTIVE", text or FETCH_FAILED, "error")
    assert FETCH_FAILED in log.error_details


@pytest.mark.parametrize("text", [None, RECONNECT])
@pytest.mark.parametrize("status", [402, 403, 404, 423, 430])
async def test_waiting_is_not_advised_when_the_shop_refuses_the_token_check(network, add_store, sync, status, text):
    """A frozen or locked shop, one that is gone: in a few minutes it answers the same."""
    network.answer("POST", GRAPHQL_URL, httpx.Response(status))

    state, log = await sync(await add_store("SHOPIFY", text))

    assert state == ("ERROR" if text else "ACTIVE", text or UNEXPECTED, "error")
    assert UNEXPECTED in log.error_details


@pytest.mark.parametrize("text", [None, RECONNECT])
async def test_a_reconnect_still_holds_when_the_token_check_fails_unexpectedly(network, add_store, sync, text):
    network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"errors": [{"message": "Internal error"}]}))

    state, log = await sync(await add_store("SHOPIFY", text))

    assert state == ("ERROR" if text else "ACTIVE", text or UNEXPECTED, "error")
    assert UNEXPECTED in log.error_details


async def test_a_reconnect_still_holds_when_the_expired_token_cannot_be_refreshed_just_now(network, add_store, sync):
    network.answer("POST", f"https://{SHOP}/admin/oauth/access_token", httpx.Response(503))
    refresh_token = importlib.import_module("core.encryption").encrypt_token("shprt_refresh")
    store = await add_store(
        "SHOPIFY",
        RECONNECT,
        refresh_token_encrypted=refresh_token,
        token_expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )

    state, log = await sync(store)

    assert state == ("ERROR", RECONNECT, "error")
    assert NOT_RENEWED in log.error_details


async def test_a_store_address_that_is_no_shop_asks_for_no_reconnect(db, network, add_store, sync):
    """The saved token can be read; its renewal has no shop to go to (BUG-012, 2026-12-29)."""
    store = await add_store(
        "SHOPIFY",
        None,
        refresh_token_encrypted=importlib.import_module("core.encryption").encrypt_token("shprt_refresh"),
        token_expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    store.store_url = "https://www.widgets.example"
    await db.commit()

    state, log = await sync(store)

    assert network.requests == []
    assert state == ("ACTIVE", UNEXPECTED, "error")
    assert UNEXPECTED in log.error_details


# ---------------------------------------------------------------------------
# After the store has taken its credentials
# ---------------------------------------------------------------------------

# How a request can fail, and what the merchant reads of it
FAILURES = [
    pytest.param(httpx.Response(503), FETCH_FAILED, id="broken"),
    pytest.param(httpx.ReadTimeout("no answer"), FETCH_FAILED, id="no-answer"),
    pytest.param(RuntimeError("a bug"), UNEXPECTED, id="unexpected"),
    pytest.param(asyncio.CancelledError(), CANCELLED, id="time-limit"),
]


def a_page(*ids, of=1):
    """A page with these products of a WooCommerce store that has `of` pages."""
    products = [{"id": number, "name": "Mug", "sku": f"MUG-{number}", "price": "10.00"} for number in ids]
    return httpx.Response(200, json=products, headers={"X-WP-TotalPages": str(of)})


@pytest.fixture
def woocommerce(network):
    """woocommerce(currency, page, ...): what the store answers when it is asked for its currency and for each page."""

    def answers(currency, *pages):
        network.resolve("shop.example.com")
        network.answer("GET", WOO_CURRENCY, currency)
        for number, page in enumerate(pages, start=1):
            network.answer("GET", f"{WOO_PAGE}{number}", page)

    return answers


NO_CURRENCY = httpx.Response(403)  # the keys' user may not manage the shop
AN_ERROR = httpx.Response(200, json={"code": "woocommerce_rest_cannot_view"})  # as WordPress names one
EUROS = httpx.Response(200, json={"code": "EUR"})


@pytest.mark.parametrize(("failure", "says"), FAILURES)
@pytest.mark.parametrize(
    ("answers", "status"),
    [
        pytest.param([NO_CURRENCY], "ERROR", id="nothing"),
        pytest.param([AN_ERROR], "ERROR", id="an-error"),
        pytest.param([EUROS], "ACTIVE", id="currency"),
        pytest.param([NO_CURRENCY, a_page(1, of=2)], "ACTIVE", id="page"),
    ],
)
async def test_a_woocommerce_store_that_took_its_keys_needs_no_reconnect(
    woocommerce, add_store, sync, answers, status, failure, says
):
    woocommerce(*answers, failure)

    state, log = await sync(await add_store("WOOCOMMERCE", RECONNECT))

    assert state == (status, RECONNECT if status == "ERROR" else says, "error")
    assert says in log.error_details


@pytest.mark.parametrize(("failure", "says"), FAILURES)
async def test_nor_does_one_that_cannot_be_asked_about_a_product_missing_from_its_pages(
    network, woocommerce, add_store, sync, db, tables, failure, says
):
    store = await add_store("WOOCOMMERCE", RECONNECT)
    product = tables.Product(user_id=store.user_id, name="Cup", current_price=10)
    db.add(product)
    await db.flush()
    db.add(tables.ProductIntegrationLink(product_id=product.id, integration_id=store.id, external_product_id="7"))
    await db.commit()
    woocommerce(NO_CURRENCY, a_page(1))
    network.answer("GET", f"{WOO_PAGE}1&include=7", failure)

    state, _ = await sync(store)

    assert state == ("ACTIVE", says, "error")


@pytest.mark.parametrize(
    ("fails", "failure", "says"),
    [
        pytest.param("ProductCursors", httpx.Response(502), NOT_LISTED, id="not-listed"),
        pytest.param("ProductCursors", RuntimeError("a bug"), UNEXPECTED, id="listing-unexpected"),
        pytest.param("ProductCursors", asyncio.CancelledError(), CANCELLED, id="listing-time-limit"),
        pytest.param("FetchProducts", httpx.Response(502), FETCH_FAILED, id="not-fetched"),
        pytest.param("FetchProducts", asyncio.CancelledError(), CANCELLED, id="fetch-time-limit"),
    ],
)
async def test_a_shop_that_takes_its_token_needs_no_reconnect_although_its_products_cannot_be_read(
    network, add_store, sync, fails, failure, says
):
    """A shop of one page: its one-pass sync comes after the token check and the listing of its pages."""

    def answer(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        if fails in query:
            if isinstance(failure, BaseException):
                raise failure
            return failure
        if "ProductCursors" in query:
            page = {"edges": [{"cursor": "c1", "node": {"id": "gid://shopify/Product/1"}}]}
            return httpx.Response(200, json={"data": {"products": {**page, "pageInfo": {"hasNextPage": False}}}})
        return httpx.Response(200, json={"data": {"shop": {"id": "gid://shopify/Shop/1", "currencyCode": "USD"}}})

    network.answer("POST", GRAPHQL_URL, answer)

    state, _ = await sync(await add_store("SHOPIFY", RECONNECT))

    assert state == ("ACTIVE", says, "error")


@pytest.fixture
def asks_for_a_reconnect_now(session_factory, tables):
    """What a health check that is refused writes, here while a sync of the store waits for an answer."""

    async def write(store):
        async with session_factory() as other:
            row = await other.get(tables.Integration, store.id)
            row.status, row.error_message = tables.IntegrationStatus.ERROR, RECONNECT_TEXTS[2]
            await other.commit()

    return write


@pytest.fixture
def gets_new_keys(session_factory, tables):
    """What a reconnect saves, here while a sync of the store waits for an answer."""

    async def write(store):
        async with session_factory() as other:
            row = await other.get(tables.Integration, store.id)
            row.access_token_encrypted = importlib.import_module("core.encryption").encrypt_token("ck_new:cs_new")
            row.status, row.error_message = tables.IntegrationStatus.ACTIVE, None
            await other.commit()

    return write


@pytest.mark.parametrize("before", [None, RECONNECT])
@pytest.mark.parametrize("pages", [1, 2])
async def test_a_reconnect_asked_for_during_the_sync_stays_until_the_stores_next_answer(
    add_store, sync, asks_for_a_reconnect_now, monkeypatch, pages, before
):
    """It is asked for after the first page. Also when nobody had asked for one before the sync."""
    schemas = importlib.import_module("services.integration.schemas")
    store = await add_store("WOOCOMMERCE", before)

    async def fetch(*_, cursor, **__):
        page = int(cursor or 1)
        if page == 2:
            await asks_for_a_reconnect_now(store)
        if page > pages:
            return schemas.ProductSyncResult(success=False, error="Could not reach the store")
        return schemas.ProductSyncResult(success=True, products=[], has_more=True, next_cursor=str(page + 1))

    service = "services.integration.woocommerce_service.WooCommerceService"
    monkeypatch.setattr(f"{service}.fetch_products", fetch)
    monkeypatch.setattr(f"{service}.fetch_currency", AsyncMock(return_value=None))

    state, log = await sync(store)

    assert state == (("ERROR", RECONNECT_TEXTS[2], "error") if pages == 1 else ("ACTIVE", FETCH_FAILED, "error"))
    assert FETCH_FAILED in log.error_details


async def test_the_answer_about_the_missing_products_is_one_too(
    add_store, sync, asks_for_a_reconnect_now, monkeypatch, db, tables
):
    """It says that eleven of twelve linked products are gone, and the sync refuses to unlink so many."""
    schemas = importlib.import_module("services.integration.schemas")
    store = await add_store("WOOCOMMERCE", None)
    for number in range(12):
        product = tables.Product(user_id=store.user_id, name="Mug", sku=f"MUG-{number}", current_price=10)
        db.add(product)
        await db.flush()
        db.add(
            tables.ProductIntegrationLink(
                product_id=product.id, integration_id=store.id, external_product_id=str(number)
            )
        )
    await db.commit()

    async def by_id(*_, **__):
        await asks_for_a_reconnect_now(store)
        return schemas.ProductSyncResult(success=True, products=[])

    service = "services.integration.woocommerce_service.WooCommerceService"
    page = schemas.ProductSyncResult(success=True, products=[schemas.ExternalProduct(id="0", title="Mug", price=10.0)])
    monkeypatch.setattr(f"{service}.fetch_products", AsyncMock(return_value=page))
    monkeypatch.setattr(f"{service}.fetch_products_by_id", by_id)
    monkeypatch.setattr(f"{service}.fetch_currency", AsyncMock(return_value=None))

    (status, says, _), _ = await sync(store)

    assert (status, says.partition(".")[0]) == (
        "ACTIVE",
        "11 of the 12 linked store items (each variant of a product is one) were not in what the store returned",
    )


async def test_a_reconnect_asked_for_while_a_shops_pages_were_listed_stays(
    network, add_store, sync, asks_for_a_reconnect_now, monkeypatch
):
    network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"data": {"shop": {"id": "gid://shopify/Shop/1"}}}))
    products = importlib.import_module("services.integration.shopify_products")
    store = await add_store("SHOPIFY", None)

    async def not_listed(*_, **__):
        await asks_for_a_reconnect_now(store)
        raise products.ProductCursorEnumerationError("no answer", reason="http_error", pages_read=1)

    monkeypatch.setattr("services.integration.shopify_service.ShopifyService.fetch_product_cursors", not_listed)

    state, log = await sync(store)

    assert state == ("ERROR", RECONNECT_TEXTS[2], "error")
    assert NOT_LISTED in log.error_details


async def test_keys_replaced_while_the_shop_refused_the_old_ones_need_no_reconnect(
    network, add_store, sync, db, monkeypatch
):
    """The refusal was the old keys', and the text asked for the new ones, which the store has now."""
    encrypt = importlib.import_module("core.encryption").encrypt_token
    schemas = importlib.import_module("services.integration.schemas")
    store = await add_store("WOOCOMMERCE", RECONNECT)

    async def refused(*_, **__):
        store.access_token_encrypted = encrypt("ck_new:cs_new")
        await db.commit()
        return schemas.ProductSyncResult(success=False, error="Unauthorized")  # the client's word for HTTP 401

    monkeypatch.setattr("services.integration.woocommerce_service.WooCommerceService.fetch_products", refused)

    state, _ = await sync(store)

    assert state == ("ERROR", FETCH_FAILED, "error")


@pytest.mark.parametrize("saved", ["with the currency", "with the first page"])
@pytest.mark.parametrize("refused", ["the second page", "the missing products"])
async def test_new_keys_are_not_refused_with_the_ones_the_sync_began_with(
    add_store, sync, gets_new_keys, monkeypatch, db, tables, saved, refused
):
    """Storing the first page notes the store's currency, for which the store is read again, new keys included."""
    schemas = importlib.import_module("services.integration.schemas")
    store = await add_store("WOOCOMMERCE", None)
    cup = tables.Product(user_id=store.user_id, name="Cup", current_price=10)
    db.add(cup)
    await db.flush()
    db.add(tables.ProductIntegrationLink(product_id=cup.id, integration_id=store.id, external_product_id="7"))
    await db.commit()
    refusal = schemas.ProductSyncResult(success=False, error="Unauthorized")  # the client's word for HTTP 401

    async def currency(*_):
        if saved == "with the currency":
            await gets_new_keys(store)
        return "EUR"

    async def page(*_, cursor, **__):
        if cursor:
            return refusal
        if saved == "with the first page":
            await gets_new_keys(store)
        mug = schemas.ExternalProduct(id="1", title="Mug", price=10.0)
        more = refused == "the second page"
        return schemas.ProductSyncResult(success=True, products=[mug], has_more=more, next_cursor="2" if more else None)

    service = "services.integration.woocommerce_service.WooCommerceService"
    monkeypatch.setattr(f"{service}.fetch_currency", currency)
    monkeypatch.setattr(f"{service}.fetch_products", page)
    monkeypatch.setattr(f"{service}.fetch_products_by_id", AsyncMock(return_value=refusal))

    state, log = await sync(store)

    assert state == ("ACTIVE", FETCH_FAILED, "error")
    assert log.error_details == FETCH_FAILED


async def test_an_answer_to_the_old_keys_takes_back_no_reconnect_asked_for_with_the_new_ones(
    add_store, sync, gets_new_keys, asks_for_a_reconnect_now, monkeypatch
):
    """The new keys are wrong: a health check says so while the store still takes the old ones."""
    schemas = importlib.import_module("services.integration.schemas")
    store = await add_store("WOOCOMMERCE", None)

    async def page(*_, cursor, **__):
        await (asks_for_a_reconnect_now if cursor else gets_new_keys)(store)
        product = schemas.ExternalProduct(id=cursor or "1", title="Mug", price=10.0)
        return schemas.ProductSyncResult(
            success=True, products=[product], has_more=not cursor, next_cursor=None if cursor else "2"
        )

    service = "services.integration.woocommerce_service.WooCommerceService"
    monkeypatch.setattr(f"{service}.fetch_currency", AsyncMock(return_value="EUR"))
    monkeypatch.setattr(f"{service}.fetch_products", page)

    state, log = await sync(store)

    assert state == ("ERROR", RECONNECT_TEXTS[2], "idle")
    assert log.success is True


async def test_a_reconnect_asked_for_after_the_last_answer_outlives_a_sync_that_succeeds(
    woocommerce, add_store, sync, asks_for_a_reconnect_now, monkeypatch
):
    """A health check was refused while the only page was being stored."""
    handler = importlib.import_module("services.integration.handlers.product_sync_handler").ProductSyncHandler
    store_fetched = handler._store_fetched
    store = await add_store("WOOCOMMERCE", None)

    async def and_a_health_check(self, *page):
        counts = await store_fetched(self, *page)
        await self.db.commit()  # one connection: see session_factory
        await asks_for_a_reconnect_now(store)
        return counts

    monkeypatch.setattr(handler, "_store_fetched", and_a_health_check)
    woocommerce(NO_CURRENCY, a_page(1))

    state, log = await sync(store)

    assert state == ("ERROR", RECONNECT_TEXTS[2], "idle")
    assert log.success is True
