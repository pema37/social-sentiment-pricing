"""
GET /api/v1/diagnostic/integration-health: what it advises for products without a store link
(BUG-502, R8-G, 2026-12-16).

The products PRODUCT_NOT_LINKED and BULK_PRODUCTS_UNLINKED count have no link to any of the
merchant's stores. A routine sync ("Sync Now", POST /integrations/{id}/sync) never links an
existing product by SKU (ProductSyncHandler._refuse_adoption, round 2b); the relink does: the
Integration Diagnostic's "Fix Now" (POST /product-sync/sync/bulk with adopt_by_sku). The
advice said "Try re-syncing from Integrations > Sync Products" (no such button; and that sync
links none of them) and "use POST /api/v1/product-sync/sync/bulk" (an API path). Now each text
names what the merchant sees: reconnect first when the store is not connected, then Fix Now in
the Integration Diagnostic, which links each store item to the product with the same SKU; a
product the store does not have is added to the store with its SKU first (no page of the app
creates a product in a store: the card on the product's page leaves that out). Since BUG-573 the
relink also links a Shopify item without a SKU to the product an earlier sync made for it
(tests/test_r3b_sync_a_handler.py), and the advice says so. It does not conclude from a product
that stays unlinked that the store does not have it (2026-12-23): a merchant who then added it
would have the item twice in a live store.

The issue codes, the 10-product threshold of BULK_PRODUCTS_UNLINKED and every key of the
answer stay as they were: the panel offers the relink below 10 products on the first
PRODUCT_NOT_LINKED issue instead (diagnostic-panel.tsx).

The route module loaded from its file, on an AsyncSession over SQLite (conftest.py).
"""

import importlib
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

BACKEND_DIR = Path(__file__).resolve().parents[2]
ROUTE_FILE = BACKEND_DIR / "api" / "v1" / "routes" / "diagnostic.py"
HEALTH = "/api/v1/diagnostic/integration-health"

_REAL_ASYNC_CLIENT = httpx.AsyncClient

# Words the advice must not use any more: a button that does not exist, an API path.
NOT_SEEN_BY_THE_MERCHANT = ("Sync Products", "/api/", "POST ", "re-sync", "re-import", "manually link")


@pytest.fixture(scope="module")
def diagnostic_routes(real_application_modules):
    spec = importlib.util.spec_from_file_location("integration_security_diagnostic_routes", ROUTE_FILE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest_asyncio.fixture
async def api(diagnostic_routes, session_factory, user_id):
    session_module = importlib.import_module("db.session")
    app = FastAPI()
    app.include_router(diagnostic_routes.router, prefix="/api/v1")

    async def request_session():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[session_module.get_session] = request_session
    app.dependency_overrides[diagnostic_routes.get_current_user] = lambda: SimpleNamespace(id=user_id)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url="https://api.actualprice.test") as client:
        yield client


@pytest_asyncio.fixture
async def merchant(db, tables, user_id):
    async def add(row):
        db.add(row)
        await db.commit()
        return row

    async def store(status="ACTIVE"):
        return await add(
            tables.Integration(
                user_id=user_id,
                platform=tables.EcommercePlatform.SHOPIFY,
                store_url=f"store-{uuid4().hex[:6]}.myshopify.com",
                status=getattr(tables.IntegrationStatus, status),
                access_token_encrypted=importlib.import_module("core.encryption").encrypt_token("not-used-here"),
            )
        )

    async def products(count):
        return [
            await add(tables.Product(user_id=user_id, name=f"Widget {n}", sku=f"W-{n}", current_price=10))
            for n in range(count)
        ]

    return SimpleNamespace(store=store, products=products)


async def issues_of(api) -> list[dict]:
    response = await api.get(HEALTH)
    assert response.status_code == 200, response.text
    return response.json()["issues"]


def of_type(issues, issue_type) -> list[dict]:
    return [issue for issue in issues if issue["type"] == issue_type]


def assert_names_what_the_merchant_sees(suggestion: str) -> None:
    for words in NOT_SEEN_BY_THE_MERCHANT:
        assert words not in suggestion
    assert "Fix Now" in suggestion
    assert "same SKU" in suggestion
    assert "a Shopify item without a SKU to the product an earlier sync made for it" in suggestion


class TestAProductWithoutALink:
    async def test_with_an_active_store_the_advice_is_fix_now(self, api, merchant):
        await merchant.store()
        await merchant.products(3)

        issues = await issues_of(api)

        assert of_type(issues, "BULK_PRODUCTS_UNLINKED") == []  # still from 10 products
        not_linked = of_type(issues, "PRODUCT_NOT_LINKED")
        assert len(not_linked) == 3
        for issue in not_linked:
            assert set(issue) == {"type", "severity", "message", "product_id", "suggestion", "unlinked_count"}
            assert (issue["severity"], issue["unlinked_count"]) == ("MEDIUM", 3)
            assert_names_what_the_merchant_sees(issue["suggestion"])
            assert "Integration Diagnostic" in issue["suggestion"]
            # Not only when the store's item has the same SKU: a sync may have made this product
            # from a Shopify item without one (BUG-573).
            assert "If it is in your store, use Fix Now" in issue["suggestion"]
            assert "add it to your store" in issue["suggestion"]
            assert "reconnect" not in issue["suggestion"].lower()

    @pytest.mark.parametrize("status", ["ERROR", "DISCONNECTED"])
    async def test_with_no_store_connected_the_advice_is_reconnect_then_fix_now(self, api, merchant, status):
        await merchant.store(status)
        await merchant.products(1)

        [issue] = of_type(await issues_of(api), "PRODUCT_NOT_LINKED")

        assert_names_what_the_merchant_sees(issue["suggestion"])
        assert issue["suggestion"].startswith("Your store is not connected")
        assert "reconnect it first" in issue["suggestion"]

    async def test_without_a_store_the_advice_is_to_connect_one(self, api, merchant):
        await merchant.products(1)

        [issue] = of_type(await issues_of(api), "PRODUCT_NOT_LINKED")

        assert issue["suggestion"].startswith("No store connected yet.")
        assert "Fix Now" not in issue["suggestion"]

    async def test_its_push_status_names_fix_now_too(self, api, merchant):
        """It said to "sync your products from your store", which links no existing product."""
        [product] = await merchant.products(1)

        answer = await api.get(f"/api/v1/diagnostic/product/{product.id}/push-status")

        diagnosis = answer.json()["diagnosis"]
        assert diagnosis["status"] == "NO_LINKS"
        assert_names_what_the_merchant_sees(diagnosis["action"])


class TestManyProductsWithoutALink:
    async def test_with_active_stores_the_advice_is_fix_now(self, api, merchant):
        await merchant.store()
        await merchant.products(10)

        issues = await issues_of(api)

        bulk = issues[0]
        assert set(bulk) == {"type", "severity", "message", "unlinked_count", "suggestion"}
        assert (bulk["type"], bulk["severity"], bulk["unlinked_count"]) == ("BULK_PRODUCTS_UNLINKED", "HIGH", 10)
        assert_names_what_the_merchant_sees(bulk["suggestion"])
        assert "reconnect" not in bulk["suggestion"].lower()
        assert "Products you unlinked are linked again too." in bulk["suggestion"]

    async def test_a_product_that_stays_unlinked_is_not_called_missing_from_the_store(self, api, merchant):
        """It may be there: without a SKU, as a further variant, or in the store not relinked yet."""
        await merchant.store()
        await merchant.store()
        await merchant.products(10)

        advice = (await issues_of(api))[0]["suggestion"]

        assert "your store has no item with their SKU" not in advice
        steps = [
            "With several stores, use Fix Now for each of them.",
            "If products stay unlinked when the sync has finished, look for them in your stores before you add anything",
            "when its item has no SKU",
            "when its SKU is on another variant of an item that is already linked",
            "Only a product that is in none of your stores has to be added",
        ]
        places = [advice.find(step) for step in steps]
        assert -1 not in places, steps[places.index(-1)]
        assert places == sorted(places)  # adding an item to the store comes last

    async def test_with_a_store_not_connected_the_advice_is_reconnect_then_fix_now(self, api, merchant):
        await merchant.store()
        await merchant.store("ERROR")
        await merchant.products(10)

        bulk = (await issues_of(api))[0]

        assert bulk["type"] == "BULK_PRODUCTS_UNLINKED"
        assert_names_what_the_merchant_sees(bulk["suggestion"])
        assert "Reconnect it first" in bulk["suggestion"]


class TestItemsLeftOutOfSyncs:
    """
    BUG-657: syncs leave out what the merchant unlinked, or deleted here. That is no issue, but the panel
    says how much it is and offers the relink: no page shows a deleted product any more.
    """

    async def test_are_counted_for_each_active_store(self, api, merchant, db, tables, diagnostic_routes, monkeypatch):
        # The stores are asked for the prices of what is linked
        answer = AsyncMock(return_value=None)
        monkeypatch.setattr(diagnostic_routes.ShopifyService, "fetch_single_product", answer)
        other = await merchant.store()  # nothing left out of this one
        store, inactive = await merchant.store(), await merchant.store("ERROR")
        [widget] = await merchant.products(1)
        for integration in (store, inactive):
            integration.settings = {"unlinked_items": [["1", None, "gone"], ["2", "S", "gone"], ["3", "S", "gone"]]}
        for shop, item_id, variant_id in (
            (store, "3", "S"),  # linked again since
            (other, "1", None),  # another item: each WooCommerce store numbers its own
        ):
            db.add(
                tables.ProductIntegrationLink(
                    product_id=widget.id,
                    integration_id=shop.id,
                    external_product_id=item_id,
                    external_variant_id=variant_id,
                )
            )
        await db.commit()

        health = (await api.get(HEALTH)).json()

        assert health["left_out"] == [{"integration_id": str(store.id), "store_url": store.store_url, "count": 2}]
        assert {issue["type"] for issue in health["issues"]}.isdisjoint({"PRODUCT_NOT_LINKED"})

    async def test_nothing_is_said_without_any(self, api, merchant):
        await merchant.store()

        health = (await api.get(HEALTH)).json()

        assert (health["issues"], health["left_out"]) == ([], [])
