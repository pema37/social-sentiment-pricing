# backend/tests/integration_security/test_push_to_a_store_in_error.py
"""
A price goes to every store a product is linked to, or to none: a linked store whose connection
is in ERROR cannot take it, so it stops the push (BUG-824, 2026-12-23).

EcommercePushService.push_price loaded the links of ACTIVE stores only. A product linked to a
store in ERROR was "not linked to your store". One linked to a second store too was pushed to
that one, and the recommendation counted as applied while the store in ERROR kept the old price.
PriceSyncService read the live price of such a product from the second store, and stored it as
the product's price.

Everything first-party is real (see conftest.py); the network and the database are the test's.
"""

import importlib
import importlib.util
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlmodel import SQLModel, select

pytestmark = pytest.mark.timeout(300)

ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes"

FIRST = "widgets.myshopify.com"
SECOND = "gadgets.myshopify.com"
OLD, NEW = Decimal("10.00"), Decimal("12.00")

IN_ERROR = "INTEGRATION_NOT_ACTIVE"
NOT_LINKED = "NO_ACTIVE_INTEGRATION_LINK"
TEXT = (
    "The price was not changed, because the connection to a store this product is linked to has a problem. "
    "Settings → Integrations shows what is wrong. ActualPrice checks the connection again every 30 minutes. "
    "If the problem stays, reconnect the store there, or disconnect it if you no longer use it."
)


def routes_file(name: str):
    """One file of api/v1/routes, without its package, which imports every other route."""
    spec = importlib.util.spec_from_file_location("push_to_a_store_in_error_routes", ROUTES / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Store:
    """A Shopify store with one product of one variant: it takes every price, and tells its own."""

    def __init__(self, network, shop: str, price: str = "10.00"):
        self.price = Decimal(price)
        self.asked: list[str] = []
        network.answer("POST", f"https://{shop}/admin/api/2025-10/graphql.json", self)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "productVariantsBulkUpdate" in body["query"]:
            self.asked.append("price")
            [variant] = body["variables"]["variants"]
            self.price = Decimal(variant["price"])
            data = {"productVariantsBulkUpdate": {"productVariants": [variant], "userErrors": []}}
        else:
            self.asked.append("product")
            variant = {"id": "gid://shopify/ProductVariant/2", "price": str(self.price)}
            data = {"product": {"id": "gid://shopify/Product/1", "variants": {"edges": [{"node": variant}]}}}
        return httpx.Response(200, json={"data": data})


@pytest_asyncio.fixture
async def merchant(session_factory, sqlite, network, tables, user_id, monkeypatch):
    """A merchant with one product at 10.00, and what they do with it. Its stores are added with store()."""
    pricing = importlib.import_module("services.integration.shopify_pricing")
    monkeypatch.setattr(pricing, "_VERIFICATION_DELAY_SECONDS", 0)
    monkeypatch.setattr(importlib.import_module("core.websocket"), "broadcast_price_update", AsyncMock())
    recommendations = importlib.import_module("models.price_recommendation")
    more_tables = [
        recommendations.PriceRecommendation,
        importlib.import_module("models.price_history").PriceHistory,
        importlib.import_module("models.pricing_rule").PricingRule,
        importlib.import_module("models.pricing_settings").PricingSettings,
        importlib.import_module("models.recommendation_outcome").RecommendationOutcome,
    ]
    async with sqlite.engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=[model.__table__ for model in more_tables])
    encrypt = importlib.import_module("core.encryption").encrypt_token
    push_service = importlib.import_module("services.pricing.ecommerce_push_service")
    product_id, stores = uuid4(), []
    async with session_factory() as session:
        session.add(tables.User(id=user_id, email="merchant@example.com", username="merchant", hashed_password="x"))
        session.add(
            tables.Product(
                id=product_id,
                user_id=user_id,
                name="Widget",
                sku="W-1",
                base_price=Decimal("10.00"),
                current_price=Decimal("10.00"),
            )
        )
        await session.commit()

    async def store(shop, status="ACTIVE", *, price="10.00", link_enabled=True):
        """A store of the merchant, linked to the product. The product's oldest link is the first one added."""
        fake = Store(network, shop, price)
        stores.append(fake)
        async with session_factory() as session:
            row = tables.Integration(
                user_id=user_id,
                platform=tables.EcommercePlatform.SHOPIFY,
                store_url=shop,
                status=tables.IntegrationStatus[status],
                access_token_encrypted=encrypt("shpat_a_token"),
            )
            session.add(row)
            await session.flush()
            session.add(
                tables.ProductIntegrationLink(
                    product_id=product_id,
                    integration_id=row.id,
                    external_product_id="1",
                    external_variant_id="2",
                    external_price=float(price),
                    sync_enabled=link_enabled,
                    created_at=datetime.now(UTC) + timedelta(minutes=len(stores)),
                )
            )
            await session.commit()
        fake.id = row.id
        return fake

    async def set_state(fake, status):
        async with session_factory() as session:
            (await session.get(tables.Integration, fake.id)).status = tables.IntegrationStatus[status]
            await session.commit()

    async def push():
        async with session_factory() as session:
            product = await session.get(tables.Product, product_id)
            product.current_price = NEW
            return await push_service.EcommercePushService(session).push_price(product)

    async def price():
        async with session_factory() as session:
            return (await session.get(tables.Product, product_id)).current_price

    return SimpleNamespace(
        product_id=product_id,
        store=store,
        set_state=set_state,
        push=push,
        price=price,
        recommendations=recommendations,
    )


NOTHING_PUSHED = {
    "platform": None,
    "success": False,
    "error": TEXT,
    "error_code": IN_ERROR,
    "platforms_pushed": 0,
    "platforms_failed": 0,
}


class TestPush:
    async def test_the_only_store_is_in_error(self, merchant):
        store = await merchant.store(FIRST, "ERROR")

        assert await merchant.push() == NOTHING_PUSHED
        assert store.asked == []

    @pytest.mark.parametrize("in_error", [FIRST, SECOND])
    async def test_the_other_store_does_not_get_the_price_alone(self, merchant, in_error):
        stores = [await merchant.store(shop, "ERROR" if shop == in_error else "ACTIVE") for shop in (FIRST, SECOND)]

        assert await merchant.push() == NOTHING_PUSHED
        assert [(store.asked, store.price) for store in stores] == [([], OLD), ([], OLD)]

    async def test_it_comes_before_prices_that_differ(self, merchant):
        """Which store is right about its price can only be seen once both can be asked."""
        await merchant.store(FIRST, price="10.00")
        await merchant.store(SECOND, "ERROR")
        await merchant.store("outlet.myshopify.com", price="40.00")

        assert await merchant.push() == NOTHING_PUSHED

    async def test_the_state_is_read_again_for_every_product(self, merchant, session_factory, tables):
        """The session keeps a row as long as its caller holds it, as the manual push does with the store's."""
        store = await merchant.store(FIRST)
        service = importlib.import_module("services.pricing.ecommerce_push_service").EcommercePushService
        async with session_factory() as session:
            held = await session.get(tables.Integration, store.id)
            await merchant.set_state(store, "ERROR")
            assert held.status == tables.IntegrationStatus.ACTIVE

            result = await service(session).push_price(await session.get(tables.Product, merchant.product_id))

        assert result == NOTHING_PUSHED
        assert store.asked == []


class TestStoresThatAreLeftOut:
    """As before: the merchant paused or disconnected them, or turned the product's link off."""

    @pytest.mark.parametrize(
        "second",
        [
            {"status": "PAUSED"},
            {"status": "DISCONNECTED"},
            {"status": "ERROR", "link_enabled": False},
        ],
        ids=["paused", "disconnected", "link-turned-off"],
    )
    async def test_the_other_store_gets_the_price(self, merchant, second):
        first = await merchant.store(FIRST)
        left_out = await merchant.store(SECOND, **second)

        result = await merchant.push()

        assert (result["success"], result["platforms_pushed"], result["platforms_failed"]) == (True, 1, 0)
        assert (first.price, left_out.asked) == (NEW, [])

    @pytest.mark.parametrize("status", ["PAUSED", "DISCONNECTED"])
    async def test_without_another_store_the_product_is_not_linked(self, merchant, status):
        await merchant.store(FIRST, status)

        assert (await merchant.push())["error_code"] == NOT_LINKED

    async def test_two_stores_that_work_both_get_the_price(self, merchant):
        stores = [await merchant.store(FIRST), await merchant.store(SECOND)]

        assert (await merchant.push())["success"] is True
        assert [store.price for store in stores] == [NEW, NEW]


async def test_an_approval_waits_until_the_store_is_reconnected(merchant, session_factory, user_id):
    """The merchant is told why; the recommendation stays open, and applies once the store is back."""
    approvals = importlib.import_module("services.pricing.approval_service")
    answers = routes_file("pricing/_helpers.py")
    row, statuses = merchant.recommendations.PriceRecommendation, merchant.recommendations.RecommendationStatus
    works, broken = await merchant.store(FIRST), await merchant.store(SECOND, "ERROR")
    async with session_factory() as session:
        recommendation = row(
            user_id=user_id,
            product_id=merchant.product_id,
            current_price=Decimal("10.00"),
            recommended_price=Decimal("10.90"),
            change_percent=Decimal("9.00"),
            confidence_score=Decimal("0.90"),
            reasoning="Competitors raised their prices.",
            status=statuses.PENDING,
            valid_until=datetime.now(UTC) + timedelta(days=1),
        )
        session.add(recommendation)
        await session.commit()

    async def approve():
        async with session_factory() as session:
            await approvals.ApprovalService(session).auto_approve_and_apply(recommendation.id, user_id, automatic=False)

    async def status():
        async with session_factory() as session:
            return (await session.get(row, recommendation.id)).status

    with pytest.raises(approvals.ApprovalError) as refused:
        await approve()

    answer = answers.approval_error_to_http(refused.value)
    assert (answer.status_code, answer.detail["error_code"], answer.detail["message"]) == (422, IN_ERROR, TEXT)
    assert (await status(), await merchant.price()) == (statuses.PENDING, Decimal("10.00"))
    assert (works.asked, broken.asked) == ([], [])

    await merchant.set_state(broken, "ACTIVE")
    await approve()

    assert (await status(), await merchant.price()) == (statuses.APPLIED, Decimal("10.90"))
    assert [store.price for store in (works, broken)] == [Decimal("10.90"), Decimal("10.90")]


async def test_a_price_the_merchant_pushes_themselves_goes_to_no_store_either(
    merchant, routes, make_app, session_factory, tables, user_id
):
    """POST /integrations/{id}/push-price names the link of a store that works; its product has another."""
    works, broken = await merchant.store(FIRST), await merchant.store(SECOND, "ERROR")
    async with session_factory() as session:
        links = select(tables.ProductIntegrationLink).where(tables.ProductIntegrationLink.integration_id == works.id)
        link = (await session.execute(links)).scalar_one()
    client = make_app(routes.operations, session=session_factory, user=SimpleNamespace(id=user_id))

    answer = await client.post(
        f"/api/v1/integrations/{works.id}/push-price", json={"product_link_id": str(link.id), "new_price": "12.00"}
    )

    assert (answer.status_code, answer.json()["success"], answer.json()["error"]) == (200, False, TEXT)
    assert (works.asked, broken.asked, await merchant.price()) == ([], [], OLD)


class TestLivePrice:
    """The live price a recommendation starts from: that of the store the product's first link is to."""

    @pytest.fixture
    def sync_price(self, merchant, session_factory, tables, user_id):
        service = importlib.import_module("services.pricing.price_sync_service").PriceSyncService

        async def run():
            async with session_factory() as session:
                product = await session.get(tables.Product, merchant.product_id)
                await service(session).sync_product_price(product, user_id)
            return await merchant.price()

        return run

    async def test_it_is_not_read_from_the_next_store(self, merchant, sync_price):
        broken = await merchant.store(FIRST, "ERROR", price="55.00")
        other = await merchant.store(SECOND, price="99.00")

        assert await sync_price() == Decimal("10.00")
        assert (broken.asked, other.asked) == ([], [])

    async def test_a_later_store_in_error_does_not_matter(self, merchant, sync_price):
        await merchant.store(FIRST, price="11.00")
        await merchant.store(SECOND, "ERROR")

        assert await sync_price() == Decimal("11.00")

    async def test_a_paused_store_is_passed_over_as_before(self, merchant, sync_price):
        await merchant.store(FIRST, "PAUSED")
        await merchant.store(SECOND, price="11.00")

        assert await sync_price() == Decimal("11.00")


class TestDiagnostic:
    """What the two pages of the diagnostic say of a push is what the push does."""

    @pytest.fixture
    def diagnostic(self, make_app, session_factory, user_id):
        client = make_app(routes_file("diagnostic.py"), session=session_factory, user=SimpleNamespace(id=user_id))

        async def get(path):
            answer = await client.get(f"/api/v1/integrations/diagnostic/{path}")
            assert answer.status_code == 200
            return answer.json()

        return get

    @pytest.mark.parametrize("first", ["ACTIVE", "ERROR", "PAUSED", "DISCONNECTED"])
    @pytest.mark.parametrize("second", ["ACTIVE", "ERROR", "PAUSED", "DISCONNECTED"])
    async def test_they_agree_with_the_push(self, merchant, diagnostic, first, second):
        stores = [await merchant.store(FIRST, first), await merchant.store(SECOND, second)]

        said = await diagnostic(f"product/{merchant.product_id}/push-status")
        product = (await diagnostic("integration-health"))["products"][str(merchant.product_id)]
        pushed = await merchant.push()

        took_it = len([store for store in stores if store.price == NEW])
        assert (said["would_succeed"], len(said["push_targets"])) == (pushed["success"], took_it)
        assert product["active_push_targets"] == took_it
        assert len([link for link in product["platforms_linked"] if link["would_push"]]) == took_it

    async def test_a_link_that_is_turned_off_does_not_count(self, merchant, diagnostic):
        await merchant.store(FIRST)
        await merchant.store(SECOND, "ERROR", link_enabled=False)

        said = await diagnostic(f"product/{merchant.product_id}/push-status")
        product = (await diagnostic("integration-health"))["products"][str(merchant.product_id)]

        assert (said["would_succeed"], len(said["push_targets"]), product["active_push_targets"]) == (True, 1, 1)

    async def test_they_say_why(self, merchant, diagnostic):
        await merchant.store(FIRST)
        await merchant.store(SECOND, "ERROR")

        said = (await diagnostic(f"product/{merchant.product_id}/push-status"))["diagnosis"]
        issues = (await diagnostic("integration-health"))["issues"]

        assert said["status"] == "ALL_SKIPPED"
        assert sorted(said["skip_reasons"]) == [
            "Integration status is error",
            "The connection of another linked store is in error, and a price goes to every store or to none",
        ]
        [issue] = [issue for issue in issues if issue.get("product_id") == str(merchant.product_id)]
        assert issue["type"] == "NO_ACTIVE_PUSH_TARGET"
        assert issue["suggestion"] == (
            "The connection to a store this product is linked to has a problem, so a new price goes to none of its "
            "stores. Reconnect the store on the Integrations page, or disconnect it if you no longer use it."
        )
