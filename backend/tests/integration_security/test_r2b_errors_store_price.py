"""
PATCH /products/{id} refuses a change of the price of a product whose price comes from a
connected store (2026-12-11, audit-v-1).

"Apply Suggested Price" (PriceSuggestionCard and PriceSuggestionModal, through
useApplyPriceSuggestion) sends PATCH /products/{id} with current_price. ProductService.update
stored the new price and wrote its MANUAL audit row, and the merchant read "Price has been
updated", but nothing went to the store: the store kept charging its price, and the next
hourly sync (PriceSyncService.sync_product_price) put the store's price back with a SYNC row.
The applied price was silently undone, and meanwhile the dashboard and the recommendations
used a price no customer paid.

Decided (owner's conservative default): a change of current_price of a product with an
active, sync-enabled store link (the link's sync_enabled is set, and its store's integration
is not disconnected: ACTIVE, or ERROR or PAUSED, whose links the hourly sync reads again once
the store is active) is refused with 409 and a fixed text. Nothing of the request is applied
(other fields sent with the price included); other fields sent alone still update; the price
the product already has is not a change; a product without such a link (no link, sync off, a
disconnected store) behaves as before (its price changes, with its MANUAL row and its
price_update event).

The second refusal of the route is here, too: a price limit that would cross the other one (BUG-675).

The route module is loaded from its file on the real application modules (conftest.py), the
database is SQLite, the price_update broadcast is a stand-in. Nothing is sent over the network.
"""

import importlib
import importlib.util
import sys
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlmodel import SQLModel, select

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

# The first test pays for importing the route module and what it imports.
pytestmark = pytest.mark.timeout(300)

PRODUCTS_ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "products.py"
BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL

# It used to end "ActualPrice picks it up at the next sync": no sync writes current_price.
STORE_PRICE = "This product's price comes from your store. Change the price in your store."


@pytest.fixture(scope="module")
def products_routes(real_application_modules):
    # Registered while the file runs: pydantic looks up the module of PaginatedResponse[ProductRead].
    name = "r2b_errors_store_price_products_routes"
    spec = importlib.util.spec_from_file_location(name, PRODUCTS_ROUTES)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(name, None)


@pytest.fixture
def broadcast():
    """The price_update event ProductService.update sends after its commit (no Redis here)."""
    with patch.object(importlib.import_module("core.websocket"), "broadcast_price_update", AsyncMock()) as sent:
        yield sent


@pytest_asyncio.fixture
async def shop(sqlite, db, tables):
    """
    A merchant and four products (`store` is the Shopify integration's id):
      linked        $40, linked to an active Shopify store, sync enabled (the hourly sync reads it)
      unlinked      $20, no store link
      sync_off      $30, linked to the active store with sync_enabled off
      disconnected  $25, linked (sync enabled) to a disconnected WooCommerce store
    """
    price_history = importlib.import_module("models.price_history").PriceHistory
    async with sqlite.engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=[price_history.__table__])

    user = tables.User(email="merchant@example.com", hashed_password="x", is_active=True)
    db.add(user)
    await db.flush()

    def product(name, sku, price):
        return tables.Product(user_id=user.id, name=name, sku=sku, base_price=price, current_price=price)

    products = SimpleNamespace(
        linked=product("Serum", "SKU-1", Decimal("40.00")),
        unlinked=product("Toner", "SKU-2", Decimal("20.00")),
        sync_off=product("Mask", "SKU-3", Decimal("30.00")),
        disconnected=product("Balm", "SKU-4", Decimal("25.00")),
    )
    shopify = tables.Integration(
        user_id=user.id,
        platform=tables.EcommercePlatform.SHOPIFY,
        store_url="serum-shop.myshopify.com",
        status=tables.IntegrationStatus.ACTIVE,
        access_token_encrypted=b"not-used-here",
    )
    woocommerce = tables.Integration(
        user_id=user.id,
        platform=tables.EcommercePlatform.WOOCOMMERCE,
        store_url="https://serum-shop.example",
        status=tables.IntegrationStatus.DISCONNECTED,
        access_token_encrypted=b"not-used-here",
    )
    for row in (*vars(products).values(), shopify, woocommerce):
        db.add(row)
    await db.flush()

    def link(product, integration, number, sync_enabled=True):
        return tables.ProductIntegrationLink(
            product_id=product.id,
            integration_id=integration.id,
            external_product_id=f"gid://shopify/Product/{number}",
            external_variant_id=f"gid://shopify/ProductVariant/{number}",
            external_price=float(product.current_price),
            sync_enabled=sync_enabled,
        )

    db.add(link(products.linked, shopify, 1))
    db.add(link(products.sync_off, shopify, 3, sync_enabled=False))
    db.add(link(products.disconnected, woocommerce, 4))
    await db.commit()
    return SimpleNamespace(
        user=SimpleNamespace(id=user.id, email=user.email, is_active=True),
        store=shopify.id,
        **{key: value.id for key, value in vars(products).items()},
    )


@pytest_asyncio.fixture
async def api(products_routes, session_factory, shop):
    """A client of an app with the products router, the production HTTPException handler, the merchant signed in."""
    from fastapi import FastAPI, HTTPException
    from slowapi.errors import RateLimitExceeded

    rate_limit = importlib.import_module("core.rate_limit")
    handlers = importlib.import_module("core.exception_handlers")
    get_session = importlib.import_module("db.session").get_session

    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    app.add_exception_handler(HTTPException, handlers.http_exception_handler)
    app.include_router(products_routes.router, prefix="/api/v1")

    async def _get_session():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[get_session] = _get_session
    app.dependency_overrides[products_routes.get_current_user] = lambda: shop.user
    rate_limit.limiter.reset()
    client = _REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=BACKEND)
    try:
        yield client
    finally:
        await client.aclose()
        rate_limit.limiter.reset()


async def stored(session_factory, tables, product_id):
    async with session_factory() as session:
        return await session.get(tables.Product, product_id)


async def history(session_factory):
    price_history = importlib.import_module("models.price_history").PriceHistory
    async with session_factory() as session:
        return list((await session.execute(select(price_history))).scalars().all())


# ---------------------------------------------------------------------------
# A product whose price comes from its store
# ---------------------------------------------------------------------------


async def test_a_price_change_of_a_store_linked_product_is_refused(api, shop, session_factory, tables, broadcast):
    response = await api.patch(f"/api/v1/products/{shop.linked}", json={"current_price": 35.5})

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == STORE_PRICE
    assert response.json()["error"] == STORE_PRICE
    assert (await stored(session_factory, tables, shop.linked)).current_price == Decimal("40.00")
    assert await history(session_factory) == []
    broadcast.assert_not_awaited()


@pytest.mark.parametrize("status", ["ERROR", "PAUSED"], ids=["store-in-error", "paused-store"])
async def test_a_store_that_is_not_active_now_still_owns_the_price(
    api, shop, session_factory, tables, broadcast, status
):
    """
    An integration in ERROR (the store refused the stored token: Bug 313.01) or PAUSED keeps its
    links. Once it is active again (OAuth reconnects the same integration, SyncService sets ERROR
    back to ACTIVE when a sync starts, the merchant unpauses it) the hourly sync writes the store's
    price back over a price changed here in the meantime. The change is refused as for an
    active store.
    """
    async with session_factory() as session:
        integration = await session.get(tables.Integration, shop.store)
        integration.status = getattr(tables.IntegrationStatus, status)
        await session.commit()

    response = await api.patch(f"/api/v1/products/{shop.linked}", json={"current_price": 35.5})

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == STORE_PRICE
    assert (await stored(session_factory, tables, shop.linked)).current_price == Decimal("40.00")
    assert await history(session_factory) == []
    broadcast.assert_not_awaited()


async def test_nothing_of_a_refused_request_is_applied(api, shop, session_factory, tables, broadcast):
    response = await api.patch(
        f"/api/v1/products/{shop.linked}", json={"name": "Serum 50 ml", "min_price": 30, "current_price": 35.5}
    )

    assert response.status_code == 409, response.text
    product = await stored(session_factory, tables, shop.linked)
    assert (product.name, product.min_price, product.current_price) == ("Serum", None, Decimal("40.00"))
    assert await history(session_factory) == []


async def test_other_fields_of_a_store_linked_product_still_update(api, shop, session_factory, tables, broadcast):
    response = await api.patch(f"/api/v1/products/{shop.linked}", json={"name": "Serum 50 ml", "min_price": 30})

    assert response.status_code == 200, response.text
    product = await stored(session_factory, tables, shop.linked)
    assert (product.name, product.min_price, product.current_price) == (
        "Serum 50 ml",
        Decimal("30.00"),
        Decimal("40.00"),
    )
    assert await history(session_factory) == []


@pytest.mark.parametrize("price", [40, "40.00", 40.0], ids=["int", "text", "float"])
async def test_the_price_the_product_has_is_not_a_change(api, shop, session_factory, tables, broadcast, price):
    response = await api.patch(f"/api/v1/products/{shop.linked}", json={"name": "Serum 50 ml", "current_price": price})

    assert response.status_code == 200, response.text
    product = await stored(session_factory, tables, shop.linked)
    assert (product.name, product.current_price) == ("Serum 50 ml", Decimal("40.00"))
    assert await history(session_factory) == []
    broadcast.assert_not_awaited()


# ---------------------------------------------------------------------------
# Products whose price the store sync does not read: as before
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("product", "old", "new"),
    [("unlinked", "20.00", "18.00"), ("sync_off", "30.00", "27.00"), ("disconnected", "25.00", "22.50")],
    ids=["no-store-link", "link-with-sync-off", "link-to-a-disconnected-store"],
)
async def test_the_price_of_a_product_the_sync_does_not_read_changes_as_before(
    api, shop, session_factory, tables, broadcast, product, old, new
):
    product_id = getattr(shop, product)

    response = await api.patch(f"/api/v1/products/{product_id}", json={"current_price": float(new)})

    assert response.status_code == 200, response.text
    assert Decimal(str(response.json()["current_price"])) == Decimal(new)
    assert (await stored(session_factory, tables, product_id)).current_price == Decimal(new)
    (row,) = await history(session_factory)
    assert (row.product_id, row.user_id, row.old_price, row.new_price, row.change_reason) == (
        product_id,
        shop.user.id,
        Decimal(old),
        Decimal(new),
        "manual",
    )
    broadcast.assert_awaited_once()


async def test_another_merchants_product_is_still_not_found(api, shop, db, tables):
    other = tables.User(email="other@example.com", hashed_password="x", is_active=True)
    db.add(other)
    await db.flush()
    theirs = tables.Product(user_id=other.id, name="Cream", sku="SKU-9", base_price=10, current_price=10)
    db.add(theirs)
    await db.commit()

    response = await api.patch(f"/api/v1/products/{theirs.id}", json={"current_price": 9})

    assert response.status_code == 404, response.text


def test_the_refusal_reads_as_it_is_in_the_frontend():
    """
    parseErrorMessage (frontend/lib/api/client.ts) shows a string detail through
    messageForErrorText, which swaps texts with these words for stock ones (a session expiry,
    a registered email...). The refusal has none of them, so the toast shows it as it is.
    """
    lower = STORE_PRICE.lower()
    assert not any(
        word in lower
        for word in ("already exists", "incorrect email or password", "deactivated", "expired", "could not validate")
    )
    assert not ("invalid" in lower and "token" in lower)


# ---------------------------------------------------------------------------
# The two price limits
# ---------------------------------------------------------------------------


async def limited(session_factory, tables, product_id, lowest, highest):
    async with session_factory() as session:
        product = await session.get(tables.Product, product_id)
        product.min_price, product.max_price = Decimal(lowest), Decimal(highest)
        await session.commit()


@pytest.mark.parametrize(
    ("change", "would_be"),
    [
        ({"max_price": "22"}, "25.00 and 22.00"),
        ({"max_price": "25.004"}, "25.00 and 25.00"),
        ({"min_price": "35", "name": "Toner 50 ml"}, "35.00 and 30.00"),
        ({"min_price": "35", "max_price": "34"}, "35.00 and 34.00"),
    ],
    ids=["max", "the same", "min", "both"],
)
async def test_the_price_limits_do_not_cross(api, shop, session_factory, tables, change, would_be):
    """The form sends the limit that was changed. The other one can be newer than what the form shows (BUG-675)."""
    await limited(session_factory, tables, shop.unlinked, "25", "30")

    response = await api.patch(f"/api/v1/products/{shop.unlinked}", json=change)

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == (
        f"Min price must be less than max price. With this change they would be {would_be}."
    )
    product = await stored(session_factory, tables, shop.unlinked)
    assert (product.name, product.min_price, product.max_price) == ("Toner", Decimal("25.00"), Decimal("30.00"))


@pytest.mark.parametrize(
    ("change", "lowest", "highest"),
    [
        ({"max_price": "26"}, "25.00", "26.00"),
        ({"min_price": "35", "max_price": "40"}, "35.00", "40.00"),
        ({"min_price": None, "max_price": "22"}, None, "22.00"),
    ],
    ids=["one", "both", "one is taken away"],
)
async def test_other_price_limits_are_stored(api, shop, session_factory, tables, change, lowest, highest):
    await limited(session_factory, tables, shop.unlinked, "25", "30")

    response = await api.patch(f"/api/v1/products/{shop.unlinked}", json=change)

    assert response.status_code == 200, response.text
    assert (response.json()["min_price"], response.json()["max_price"]) == (lowest, highest)


async def test_limits_that_are_stored_crossed_stop_no_other_edit(api, shop, session_factory, tables):
    """An API client can send the whole product back. The limits are looked at when one of them changes."""
    await limited(session_factory, tables, shop.unlinked, "30", "20")

    renamed = await api.patch(
        f"/api/v1/products/{shop.unlinked}", json={"name": "Toner 50 ml", "min_price": "30", "max_price": "20"}
    )
    raised = await api.patch(f"/api/v1/products/{shop.unlinked}", json={"max_price": "25"})

    assert (renamed.status_code, renamed.json()["name"]) == (200, "Toner 50 ml")
    assert raised.status_code == 422


@pytest.mark.parametrize(
    ("change", "lock"),
    [
        ({"max_price": "30"}, "FOR NO KEY UPDATE"),
        ({"max_price": "30", "sku": "SKU-20"}, "FOR UPDATE"),
        ({"name": "Toner 50 ml"}, None),
    ],
    ids=["a limit", "with a new SKU", "no limit"],
)
async def test_of_two_edits_at_once_the_second_sees_the_limit_of_the_first(api, shop, sqlite, change, lock):
    """
    SQLite has no row locks: the statements as PostgreSQL gets them. The lock is the one the UPDATE takes: a weaker
    one first, and a sync that has linked the product and is about to change it would wait for the edit, and the
    edit for the sync.
    """
    statements = []

    @event.listens_for(sqlite.engine.sync_engine, "before_execute")
    def _sent(_connection, statement, *_):
        statements.append(" ".join(str(statement.compile(dialect=postgresql.dialect())).split()))

    response = await api.patch(f"/api/v1/products/{shop.unlinked}", json=change)

    assert response.status_code == 200, response.text
    locks = [sql.partition(" FOR ")[2] for sql in statements if " FOR " in sql]
    assert locks == ([lock.removeprefix("FOR ")] if lock else [])
