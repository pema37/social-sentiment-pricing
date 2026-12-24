"""
GET /products/{id} answers the product's store links, and every link names its store's state
(round 3b, step small-c, 2026-12-23: the rest of BUG-527).

PATCH /products/{id} refuses a new price for a product whose price comes from its store (409,
test_r2b_errors_store_price.py), so the screens that suggest a price offer no Apply for it. They
read that from the product's platforms_linked (frontend/lib/domain/product-store-link.ts).

  * GET /products/{id} returned the product as it is stored, without its links: ProductRead's
    default, an empty list. The product page offered Apply for every linked product, and the
    click got the 409. The route now answers the links as GET /products does.
  * A link said nothing about its store. The refusal counts a link with sync enabled to a store
    that is ACTIVE, ERROR or PAUSED. A store the merchant disconnected keeps its links, sync
    enabled and all, and there the price can be changed; reading sync_enabled alone, the
    screens hid Apply for those products too. A link now has the store's integration_status.

products.py is loaded from its file on the real application modules (conftest.py), the database
is SQLite, the price_update broadcast is a stand-in. Nothing is sent over the network.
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
from sqlmodel import SQLModel

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

# The first test pays for importing the route module and what it imports.
pytestmark = pytest.mark.timeout(300)

PRODUCTS_ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "products.py"

# Every state a store can be in (models.integration.IntegrationStatus), as the enum names it.
STATUSES = ["ACTIVE", "ERROR", "PAUSED", "DISCONNECTED"]

# PRICE_OWNING_STATUSES of frontend/lib/domain/product-store-link.ts, which these tests cannot read.
FRONTEND_PRICE_OWNING_STATUSES = {"active", "error", "paused"}


def price_comes_from_store(links: list[dict]) -> bool:
    """priceComesFromStore of frontend/lib/domain/product-store-link.ts, on an answer of this API."""
    return any(link["sync_enabled"] and link["integration_status"] in FRONTEND_PRICE_OWNING_STATUSES for link in links)


@pytest.fixture(scope="module")
def products_routes(real_application_modules):
    # Registered while the file runs: pydantic looks up the module of PaginatedResponse[ProductRead].
    name = "r3b_small_c_product_links_products_routes"
    spec = importlib.util.spec_from_file_location(name, PRODUCTS_ROUTES)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(name, None)


@pytest_asyncio.fixture
async def shop(sqlite, db, tables):
    """
    A merchant with an active Shopify store and a WooCommerce store they disconnected, and
    another merchant with a store of their own. The merchant's products:
      linked        linked to the Shopify store, sync enabled
      unlinked      no link
      sync_off      linked to the Shopify store, sync off
      disconnected  linked to the disconnected store, sync still enabled
      both          linked to both stores, sync enabled on both
      crossed       linked to the Shopify store and, by a leftover row, to the other merchant's
    `theirs` is the other merchant's product, linked to their store.
    """
    price_history = importlib.import_module("models.price_history").PriceHistory
    async with sqlite.engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=[price_history.__table__])

    merchant = tables.User(email="merchant@example.com", hashed_password="x", is_active=True)
    other = tables.User(email="other@example.com", hashed_password="x", is_active=True)
    db.add(merchant)
    db.add(other)
    await db.flush()

    def product(owner, name, price):
        return tables.Product(user_id=owner.id, name=name, sku=name, base_price=price, current_price=price)

    products = SimpleNamespace(
        linked=product(merchant, "Serum", Decimal("40.00")),
        unlinked=product(merchant, "Toner", Decimal("20.00")),
        sync_off=product(merchant, "Mask", Decimal("30.00")),
        disconnected=product(merchant, "Balm", Decimal("25.00")),
        both=product(merchant, "Cream", Decimal("35.00")),
        crossed=product(merchant, "Scrub", Decimal("15.00")),
        theirs=product(other, "Lotion", Decimal("10.00")),
    )

    def store(owner, platform, url, status):
        return tables.Integration(
            user_id=owner.id, platform=platform, store_url=url, status=status, access_token_encrypted=b"not-used-here"
        )

    platforms, statuses = tables.EcommercePlatform, tables.IntegrationStatus
    shopify = store(merchant, platforms.SHOPIFY, "serum-shop.myshopify.com", statuses.ACTIVE)
    woocommerce = store(merchant, platforms.WOOCOMMERCE, "https://serum-shop.example", statuses.DISCONNECTED)
    their_store = store(other, platforms.SHOPIFY, "their-shop.myshopify.com", statuses.ACTIVE)
    for row in (*vars(products).values(), shopify, woocommerce, their_store):
        db.add(row)
    await db.flush()

    number = iter(range(1, 100))

    def link(product, integration, sync_enabled=True):
        external_id = str(next(number))
        return tables.ProductIntegrationLink(
            product_id=product.id,
            integration_id=integration.id,
            external_product_id=external_id,
            external_variant_id=external_id,
            external_price=float(product.current_price),
            sync_enabled=sync_enabled,
        )

    db.add(link(products.linked, shopify))
    db.add(link(products.sync_off, shopify, sync_enabled=False))
    db.add(link(products.disconnected, woocommerce))
    db.add(link(products.both, shopify))
    db.add(link(products.both, woocommerce))
    db.add(link(products.crossed, shopify))
    db.add(link(products.crossed, their_store))
    db.add(link(products.theirs, their_store))
    await db.commit()
    return SimpleNamespace(
        user=SimpleNamespace(id=merchant.id, email=merchant.email, is_active=True),
        other=SimpleNamespace(id=other.id, email=other.email, is_active=True),
        shopify=shopify.id,
        **{key: value.id for key, value in vars(products).items()},
    )


@pytest_asyncio.fixture
async def sign_in(products_routes, session_factory, shop):
    """sign_in(user) -> a client of an app with the products router, `user` signed in."""
    from fastapi import FastAPI, HTTPException
    from slowapi.errors import RateLimitExceeded

    rate_limit = importlib.import_module("core.rate_limit")
    handlers = importlib.import_module("core.exception_handlers")
    get_session = importlib.import_module("db.session").get_session
    clients = []

    async def _get_session():
        async with session_factory() as session:
            yield session

    def client_of(user):
        app = FastAPI()
        app.state.limiter = rate_limit.limiter
        app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
        app.add_exception_handler(HTTPException, handlers.http_exception_handler)
        app.include_router(products_routes.router, prefix="/api/v1")
        app.dependency_overrides[get_session] = _get_session
        app.dependency_overrides[products_routes.get_current_user] = lambda: user
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        clients.append(_REAL_ASYNC_CLIENT(transport=transport, base_url="https://api.actualprice.test"))
        return clients[-1]

    rate_limit.limiter.reset()
    # What ProductService.update sends after its commit (there is no Redis here).
    with patch.object(importlib.import_module("core.websocket"), "broadcast_price_update", AsyncMock()):
        try:
            yield client_of
        finally:
            for client in clients:
                await client.aclose()
            rate_limit.limiter.reset()


@pytest.fixture
def api(sign_in, shop):
    """The merchant's client."""
    return sign_in(shop.user)


async def one(client, product_id) -> dict:
    response = await client.get(f"/api/v1/products/{product_id}")
    assert response.status_code == 200, response.text
    return response.json()


async def listed(client) -> dict[str, dict]:
    """GET /products: the products by id."""
    response = await client.get("/api/v1/products", params={"page_size": 100})
    assert response.status_code == 200, response.text
    return {item["id"]: item for item in response.json()["items"]}


def by_store(product: dict) -> dict:
    """The product with its links in the order of their stores (the database gives no order)."""
    return {**product, "platforms_linked": sorted(product["platforms_linked"], key=lambda link: link["store_url"])}


# ---------------------------------------------------------------------------
# GET /products/{id} answers the links
# ---------------------------------------------------------------------------


async def test_a_product_read_alone_has_its_store_links(api, shop):
    product = await one(api, shop.linked)

    # All a link tells: nothing else of the integration (its token, its settings) goes out.
    assert product["platforms_linked"] == [
        {
            "platform": "shopify",
            "store_url": "serum-shop.myshopify.com",
            "external_price": 40.0,
            "sync_enabled": True,
            "integration_status": "active",
        }
    ]


async def test_a_product_read_alone_is_the_product_of_the_list(api, shop):
    products = await listed(api)

    assert set(products) == {
        str(id_) for id_ in (shop.linked, shop.unlinked, shop.sync_off, shop.disconnected, shop.both, shop.crossed)
    }
    for product_id, product in products.items():
        assert by_store(await one(api, product_id)) == by_store(product)


async def test_a_product_without_a_link_has_none(api, shop):
    assert (await one(api, shop.unlinked))["platforms_linked"] == []


# ---------------------------------------------------------------------------
# A link names its store's state
# ---------------------------------------------------------------------------


async def set_the_store(session_factory, tables, shop, status, sync_enabled):
    """The Shopify store takes `status`, and the one link of `linked` this sync_enabled."""
    async with session_factory() as session:
        (await session.get(tables.Integration, shop.shopify)).status = getattr(tables.IntegrationStatus, status)
        link = tables.ProductIntegrationLink
        await session.execute(
            link.__table__.update().where(link.product_id == shop.linked).values(sync_enabled=sync_enabled)
        )
        await session.commit()


def test_every_state_of_a_store_is_tried_below(tables):
    assert [status.name for status in tables.IntegrationStatus] == STATUSES


@pytest.mark.parametrize("sync_enabled", [True, False], ids=["sync-on", "sync-off"])
@pytest.mark.parametrize("status", STATUSES)
async def test_the_links_tell_whether_a_new_price_is_refused(api, shop, session_factory, tables, status, sync_enabled):
    """
    What the frontend works out from the links (it offers Apply, or says that the price comes from the
    store) is what PATCH does with the price: 409 for exactly the same links. When this fails because
    ProductService._price_comes_from_a_store changed, PRICE_OWNING_STATUSES of
    frontend/lib/domain/product-store-link.ts has to change with it.
    """
    await set_the_store(session_factory, tables, shop, status, sync_enabled)

    product = await one(api, shop.linked)
    [link] = product["platforms_linked"]
    assert (link["integration_status"], link["sync_enabled"]) == (status.lower(), sync_enabled)
    assert (await listed(api))[str(shop.linked)]["platforms_linked"] == [link]

    response = await api.patch(f"/api/v1/products/{shop.linked}", json={"current_price": 35.5})

    refused = {409: True, 200: False}[response.status_code]
    assert price_comes_from_store(product["platforms_linked"]) is refused


async def test_a_product_of_two_stores_has_both_states(api, shop):
    links = by_store(await one(api, shop.both))["platforms_linked"]

    assert [(link["platform"], link["integration_status"], link["sync_enabled"]) for link in links] == [
        ("woocommerce", "disconnected", True),
        ("shopify", "active", True),
    ]
    assert price_comes_from_store(links) is True
    assert (await api.patch(f"/api/v1/products/{shop.both}", json={"current_price": 30})).status_code == 409


async def test_a_product_of_a_disconnected_store_can_take_a_price(api, shop):
    links = (await one(api, shop.disconnected))["platforms_linked"]

    assert [(link["integration_status"], link["sync_enabled"]) for link in links] == [("disconnected", True)]
    assert price_comes_from_store(links) is False
    assert (await api.patch(f"/api/v1/products/{shop.disconnected}", json={"current_price": 22.5})).status_code == 200


@pytest.mark.parametrize("name", ["linked", "unlinked", "sync_off", "disconnected", "both", "crossed"])
async def test_an_updated_product_has_its_store_links_too(api, shop, name):
    """PATCH answered an empty list whatever the links."""
    product_id = getattr(shop, name)
    before = by_store(await one(api, product_id))["platforms_linked"]

    response = await api.patch(f"/api/v1/products/{product_id}", json={"category": "Skin care"})

    assert response.status_code == 200, response.text
    updated = by_store(response.json())
    assert (updated["category"], updated["platforms_linked"]) == ("Skin care", before)
    assert updated == by_store(await one(api, product_id))


def test_the_state_is_optional_in_the_schema(real_application_modules):
    """A link built without it says "not known" (null), which the frontend counts as before."""
    link = importlib.import_module("schemas.product").PlatformLink(platform="shopify", sync_enabled=True)

    assert link.integration_status is None


# ---------------------------------------------------------------------------
# Only the merchant's own
# ---------------------------------------------------------------------------


async def test_another_merchants_product_is_still_not_found(api, shop):
    response = await api.get(f"/api/v1/products/{shop.theirs}")

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Product not found"
    assert "their-shop" not in response.text


async def test_its_owner_reads_it_with_its_link(sign_in, shop):
    [link] = (await one(sign_in(shop.other), shop.theirs))["platforms_linked"]

    assert (link["store_url"], link["integration_status"]) == ("their-shop.myshopify.com", "active")


async def test_no_link_to_another_merchants_store_shows(api, shop):
    """
    `crossed` has a link row to another merchant's store. Nothing should write one, and the database
    would not stop it: the row's product and store are two foreign keys.
    """
    for product in (await one(api, shop.crossed), (await listed(api))[str(shop.crossed)]):
        assert [link["store_url"] for link in product["platforms_linked"]] == ["serum-shop.myshopify.com"]


async def test_a_merchant_without_a_store_gets_no_links(sign_in, shop, db, tables):
    newcomer = tables.User(email="newcomer@example.com", hashed_password="x", is_active=True)
    db.add(newcomer)
    await db.flush()
    product = tables.Product(user_id=newcomer.id, name="Soap", base_price=5, current_price=5)
    db.add(product)
    await db.commit()

    answer = await one(sign_in(SimpleNamespace(id=newcomer.id, email=newcomer.email, is_active=True)), product.id)

    assert (answer["name"], answer["platforms_linked"]) == ("Soap", [])
