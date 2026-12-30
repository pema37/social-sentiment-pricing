"""
An applied price is measured in the stores it was pushed to, whichever path applied it (step
cross, 2026-12-23).

The outcome names the stores that measure it (price_applied_in; BUG-1003:
workers/tasks/outcome_measurement_tasks._linked_stores). tests/test_r3b_outcomes_follow_the_push.py
writes them itself. Here the code that applies a price does: EcommercePushService says which stores
took it, and ApprovalService hands them to OutcomeService.

The services, the database and the shop are those of tests/test_r3b_guards_cooldown.py; only the
stores' API clients are stand-ins. Imported from there, so the tests' parameters of the same
names are no redefinition.
"""

# ruff: noqa: F811

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlmodel import select

from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_recommendation import RecommendationStatus
from models.recommendation_outcome import RecommendationOutcome
from tests.test_r3b_cross_automatic_applies import APPLY, EVERY_PATH, apply_through
from tests.test_r3b_guards_cooldown import (  # noqa: F401  fixtures and helpers
    Shop,
    _mock_core_config,
    _mock_core_logging,
    a_shop,
    app,
    no_store_reads,
    price_events,
    pricing_tasks,
    sessions,
)
from workers.tasks import outcome_measurement_tasks

pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(180)]

FIRST, SECOND, PAUSED = (f"gid://shopify/Product/{number}" for number in (1, 2, 3))


@pytest.fixture
def pushed(app):
    """The stores' API clients take every price: the external product ids they were sent, in order."""
    sent = []

    async def update_price(*, store_url, access_token, request):
        sent.append(request.external_product_id)
        return SimpleNamespace(result=app.ecommerce_push.PriceUpdateResult.SUCCESS, old_price=40.0, error=None)

    client = SimpleNamespace(update_price=update_price)
    with (
        patch.object(app.ecommerce_push.EcommercePushService, "_get_service", return_value=client),
        patch.object(app.ecommerce_push, "get_access_token", AsyncMock(return_value="shpua_fake_token")),
    ):
        yield sent


async def link_another_store(shop: Shop, external_product_id: str, status: IntegrationStatus) -> UUID:
    now = datetime.now(UTC)
    integration_id = uuid4()
    await shop.add(
        Integration(
            id=integration_id,
            user_id=shop.user_id,
            platform=EcommercePlatform.SHOPIFY,
            store_url=f"{integration_id.hex}.myshopify.com",
            status=status,
            access_token_encrypted=b"fake-encrypted-token",
            created_at=now,
            updated_at=now,
        ),
        ProductIntegrationLink(
            product_id=shop.product_id,
            integration_id=integration_id,
            external_product_id=external_product_id,
            external_price=40.00,
            created_at=now,
            updated_at=now,
        ),
    )
    return integration_id


@pytest_asyncio.fixture
async def shop(sessions) -> Shop:
    """Its product is linked to two connected stores, to two variants of it in the second, and to a paused store."""
    shop = await a_shop(sessions)
    async with sessions() as db:
        (await db.execute(select(ProductIntegrationLink))).scalars().one().external_price = 40.00
        await db.commit()
    second = await link_another_store(shop, SECOND, IntegrationStatus.ACTIVE)
    await shop.add(
        ProductIntegrationLink(
            product_id=shop.product_id,
            integration_id=second,
            external_product_id=SECOND,
            external_variant_id="gid://shopify/ProductVariant/2",
            external_price=40.00,
        )
    )
    await link_another_store(shop, PAUSED, IntegrationStatus.PAUSED)
    return shop


async def measured_in(shop: Shop, recommendation_id: UUID) -> list[str]:
    """The product's id in each store that measures the outcome of the recommendation, the shop's only one,
    once the paused store is connected again and has taken a later price."""
    async with shop.sessions() as db:
        query = select(ProductIntegrationLink).where(ProductIntegrationLink.external_product_id == PAUSED)
        link = (await db.execute(query)).scalars().one()
        link.last_price_push_at = datetime.now(UTC)
        (await db.get(Integration, link.integration_id)).status = IntegrationStatus.ACTIVE
        await db.commit()
        outcome = (await db.execute(select(RecommendationOutcome))).scalars().one()
        assert outcome.recommendation_id == recommendation_id
        stores = await outcome_measurement_tasks._linked_stores(db, outcome)
    return sorted(store.external_product_id for store in stores)


@pytest.mark.parametrize("path", EVERY_PATH)
async def test_an_outcome_is_measured_in_the_stores_that_took_its_price(app, shop, pushed, pricing_tasks, path):
    """BUG-1003: the paused store took a later price only, and counted as well."""
    applied = await apply_through(path, app, pricing_tasks, shop)

    assert pushed == [FIRST, SECOND, SECOND]
    assert await measured_in(shop, applied) == [FIRST, SECOND]


async def test_so_is_that_of_a_push_that_failed_and_was_tried_again(app, shop, pushed):
    recommendation_id = await shop.recommendation(RecommendationStatus.APPROVED)
    refused = AsyncMock(return_value={"platform": "shopify", "success": False, "error": "No", "error_code": "X"})
    async with shop.sessions() as db:
        service = app.approval.ApprovalService(db)
        with (
            patch.object(app.ecommerce_push.EcommercePushService, "_push_to_platform", refused),
            pytest.raises(app.approval.ApprovalError),
        ):
            await service.apply_price(recommendation_id, shop.user_id)

        await service.apply_price(recommendation_id, shop.user_id)

    assert await measured_in(shop, recommendation_id) == [FIRST, SECOND]


async def test_so_is_one_whose_links_could_not_be_written(app, shop, pushed, pricing_tasks):
    """BUG-930: the stores have the price, but no link says so. Before BUG-1003 was fixed, the outcome was
    measured in the store that took the later price."""
    with patch.object(app.ecommerce_push, "write_push_to_links", AsyncMock(return_value=False)):
        applied = await apply_through(APPLY, app, pricing_tasks, shop)

    assert await measured_in(shop, applied) == [FIRST, SECOND]
