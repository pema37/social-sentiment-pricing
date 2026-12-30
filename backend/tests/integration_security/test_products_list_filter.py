"""
GET /products filters by store and orders the merchant's whole list (BUG-966, 2026-12-23).

The products page filtered (Shopify, WooCommerce, Unlinked) and ordered in the browser, over the
20 products of the page the API had sent. With more products the merchant saw the matches of that
page only, sometimes none, beside the page count of all products; "sorted by name" ordered the 20
newest. The API does both now: `platform`, `sort_by` and `sort_order`.

"Unlinked" is what the list's rows call it (linkedStores of
frontend/lib/domain/product-store-link.ts): a store the merchant disconnected keeps its links, so a
product with links to such stores only is unlinked.

products.py is loaded from its file on the real application modules (conftest.py), the database is
SQLite. Nothing is sent over the network.
"""

import importlib
import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

# The first test pays for importing the route module and what it imports.
pytestmark = pytest.mark.timeout(300)

PRODUCTS_ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes" / "products.py"

START = datetime(2026, 12, 1, tzinfo=UTC)

# name: (category, base price, current price, active, the states of its Shopify and WooCommerce links)
PRODUCTS = {
    "Serum": ("Skin", "40.00", "44.00", True, {"shopify": "ACTIVE"}),
    "balm": ("Lips", "9.50", "9.50", False, {}),
    "Toner": (None, "20.00", "18.00", True, {"woocommerce": "ERROR"}),
    "Mask": ("skin", "30.00", "30.00", True, {"shopify": "PAUSED"}),
    "Cream": ("Skin", "100.00", "8.00", False, {"woocommerce": "DISCONNECTED"}),
    "Scrub": ("Body", "20.00", "20.00", True, {"shopify": "ACTIVE", "woocommerce": "DISCONNECTED"}),
}
NEWEST_FIRST = ["Scrub", "Cream", "Mask", "Toner", "balm", "Serum"]


@pytest.fixture(scope="module")
def products_routes(real_application_modules):
    # Registered while the file runs: pydantic looks up the module of PaginatedResponse[ProductRead].
    name = "products_list_filter_products_routes"
    spec = importlib.util.spec_from_file_location(name, PRODUCTS_ROUTES)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(name, None)


@pytest_asyncio.fixture
async def merchant(db, tables):
    """
    The merchant of PRODUCTS, each made a day after the one before; one store per platform and
    state. Another merchant has a product linked to a store of their own, and "Serum" has a
    leftover link row to that store.
    """
    owner = tables.User(email="merchant@example.com", hashed_password="x", is_active=True)
    other = tables.User(email="other@example.com", hashed_password="x", is_active=True)
    db.add_all([owner, other])
    await db.flush()

    def store(user, platform, status):
        return tables.Integration(
            user_id=user.id,
            platform=tables.EcommercePlatform(platform),
            store_url=f"{platform}-{status.lower()}.example",
            status=getattr(tables.IntegrationStatus, status),
            access_token_encrypted=b"not-used-here",
        )

    states = {(platform, status) for *_, links in PRODUCTS.values() for platform, status in links.items()}
    stores = {state: store(owner, *state) for state in sorted(states)}
    theirs = store(other, "woocommerce", "ACTIVE")
    products = {
        name: tables.Product(
            user_id=owner.id,
            name=name,
            sku=f"SKU-{name}",
            category=category,
            base_price=Decimal(base),
            current_price=Decimal(current),
            is_active=active,
            created_at=START + timedelta(days=day),
        )
        for day, (name, (category, base, current, active, _links)) in enumerate(PRODUCTS.items())
    }
    lotion = tables.Product(user_id=other.id, name="Lotion", sku="L", base_price=10, current_price=10)
    db.add_all([*stores.values(), theirs, *products.values(), lotion])
    await db.flush()

    def link(product, integration, number, sync_enabled=True):
        return tables.ProductIntegrationLink(
            product_id=product.id,
            integration_id=integration.id,
            external_product_id=str(number),
            external_variant_id=str(number),
            sync_enabled=sync_enabled,
        )

    number = 0
    for name, (*_, links) in PRODUCTS.items():
        for state in links.items():
            # Two links per store, as for two variants: a product is listed once all the same.
            db.add(link(products[name], stores[state], number := number + 1))
            db.add(link(products[name], stores[state], number := number + 1, sync_enabled=False))
    db.add(link(products["Serum"], theirs, 100))
    db.add(link(lotion, theirs, 101))
    await db.commit()
    return SimpleNamespace(id=owner.id, email=owner.email, is_active=True)


@pytest_asyncio.fixture
async def api(products_routes, session_factory, merchant):
    from fastapi import FastAPI

    get_session = importlib.import_module("db.session").get_session

    async def _get_session():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    app.include_router(products_routes.router, prefix="/api/v1")
    app.dependency_overrides[get_session] = _get_session
    app.dependency_overrides[products_routes.get_current_user] = lambda: merchant
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url="https://api.actualprice.test") as client:
        yield client


async def listed(api, **params) -> dict:
    response = await api.get("/api/v1/products", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def names(answer: dict) -> list[str]:
    return [item["name"] for item in answer["items"]]


# ---------------------------------------------------------------------------
# The store filter
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        ("shopify", ["Scrub", "Mask", "Serum"]),
        # The link of "Serum" to another merchant's WooCommerce store does not count.
        ("woocommerce", ["Scrub", "Cream", "Toner"]),
        # "Cream" is linked to a disconnected store only, "Scrub" to a connected one too.
        ("unlinked", ["Cream", "balm"]),
    ],
)
async def test_the_filter_covers_the_whole_list(api, platform, expected):
    answer = await listed(api, platform=platform)

    assert names(answer) == expected
    assert (answer["total"], answer["total_pages"]) == (len(expected), 1)


async def test_the_pages_are_those_of_the_filtered_list(api):
    pages = [await listed(api, platform="shopify", page=page, page_size=2) for page in (1, 2)]

    assert [names(page) for page in pages] == [["Scrub", "Mask"], ["Serum"]]
    assert [(page["total"], page["total_pages"]) for page in pages] == [(3, 2), (3, 2)]


async def test_unlinked_is_what_the_answered_links_say(api):
    """linkedStores of frontend/lib/domain/product-store-link.ts: a store is connected unless its state is this one."""
    without_a_connected_store = [
        item["name"]
        for item in (await listed(api))["items"]
        if all(link["integration_status"] == "disconnected" for link in item["platforms_linked"])
    ]

    assert names(await listed(api, platform="unlinked")) == without_a_connected_store


async def test_the_filters_narrow_each_other(api):
    assert names(await listed(api, platform="shopify", search="S")) == ["Scrub", "Mask", "Serum"]
    assert names(await listed(api, platform="shopify", search="ser")) == ["Serum"]
    assert names(await listed(api, platform="unlinked", search="ser")) == []
    assert names(await listed(api, platform="unlinked", is_active="true")) == []
    assert names(await listed(api, platform="unlinked", is_active="false")) == ["Cream", "balm"]


async def test_without_a_filter_every_product_is_listed_the_newest_first(api):
    answer = await listed(api)

    assert names(answer) == NEWEST_FIRST
    assert answer["total"] == len(PRODUCTS)


# ---------------------------------------------------------------------------
# The order
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sort_by", "ascending"),
    [
        # Upper and lower case alike.
        ("name", ["balm", "Cream", "Mask", "Scrub", "Serum", "Toner"]),
        # As numbers: as texts, 100.00 comes before 20.00.
        ("current_price", ["Cream", "balm", "Toner", "Scrub", "Mask", "Serum"]),
    ],
)
async def test_the_order_holds_for_the_whole_list(api, sort_by, ascending):
    up = [await listed(api, sort_by=sort_by, page=page, page_size=4) for page in (1, 2)]
    down = [await listed(api, sort_by=sort_by, sort_order="desc", page=page, page_size=4) for page in (1, 2)]

    assert [name for page in up for name in names(page)] == ascending
    assert [name for page in down for name in names(page)] == ascending[::-1]


@pytest.mark.parametrize(
    ("sort_by", "groups"),
    [
        # No category comes first; "Skin" and "skin" are one.
        ("category", [{"Toner"}, {"Scrub"}, {"balm"}, {"Serum", "Mask", "Cream"}]),
        ("base_price", [{"balm"}, {"Toner", "Scrub"}, {"Mask"}, {"Serum"}, {"Cream"}]),
        # The active ones first.
        ("status", [{"Serum", "Toner", "Mask", "Scrub"}, {"balm", "Cream"}]),
    ],
)
@pytest.mark.parametrize("sort_order", ["asc", "desc"])
async def test_products_alike_are_each_on_one_page(api, sort_by, groups, sort_order):
    pages = [await listed(api, sort_by=sort_by, sort_order=sort_order, page=page, page_size=1) for page in range(1, 7)]
    order = [name for page in pages for name in names(page)]

    left = list(order)
    for group in groups if sort_order == "asc" else groups[::-1]:
        assert {left.pop(0) for _ in group} == group
    assert left == []


async def test_products_made_at_one_moment_are_each_on_one_page(api, db, tables, merchant):
    """An import can write many products in the same moment."""
    for number in range(8):
        db.add(
            tables.Product(
                user_id=merchant.id, name=f"Import {number}", base_price=1, current_price=1, created_at=START
            )
        )
    await db.commit()

    pages = [await listed(api, search="Import", page=page, page_size=3) for page in (1, 2, 3)]
    ids = [item["id"] for page in pages for item in page["items"]]

    assert len(ids) == len(set(ids)) == 8
    assert ids == sorted(ids)


# ---------------------------------------------------------------------------
# What it does not know
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "params", [{"platform": "all"}, {"platform": "etsy"}, {"sort_by": "cost"}, {"sort_by": "name", "sort_order": "up"}]
)
async def test_an_unknown_filter_or_order_is_refused(api, params):
    """A list that ignored them would look filtered."""
    response = await api.get("/api/v1/products", params=params)

    assert response.status_code == 422, response.text


# ---------------------------------------------------------------------------
# A product it could not answer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field", ["keywords", "name", "sentiment_multiplier"])
async def test_a_null_for_what_every_product_has_is_refused_and_the_list_stays(api, field):
    """
    BUG-1122: PATCH /products/{id} stored a null for the keywords, and the whole list answered 500 from then
    on. For the others the database refused it: a 503 that did not name the field.
    """
    before = await listed(api)
    serum = next(item for item in before["items"] if item["name"] == "Serum")

    response = await api.patch(f"/api/v1/products/{serum['id']}", json={"category": "Face", field: None})

    assert response.status_code == 422, response.text
    assert [error["loc"] for error in response.json()["detail"]] == [["body", field]]
    assert await listed(api) == before
