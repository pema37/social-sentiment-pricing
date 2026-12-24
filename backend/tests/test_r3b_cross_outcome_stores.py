"""
An applied price is measured in the stores it was pushed to, whichever path applied it (step
cross, 2026-12-23).

The outcome measurement counts a store as having taken a price when its link's last_price_push_at
is not older than the outcome's price_applied_at by more than APPLY_CLAIM_LEASE
(workers/tasks/outcome_measurement_tasks._linked_stores). tests/test_r3b_outcomes_follow_the_push.py
writes the two times itself. Here the code that applies a price writes them: EcommercePushService
stamps each link whose store took the price, ApprovalService marks the recommendation applied
afterwards, and OutcomeService copies that time to the outcome.

The services, the database and the shop are those of tests/test_r3b_guards_cooldown.py; only the
stores' API clients are stand-ins. Imported from there, so the tests' parameters of the same
names are no redefinition.
"""

# ruff: noqa: F811

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlmodel import select

from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.recommendation_outcome import RecommendationOutcome
from tests.test_r3b_cross_automatic_applies import EVERY_PATH, apply_through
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


async def link_another_store(shop: Shop, external_product_id: str, status: IntegrationStatus) -> None:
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


@pytest.mark.parametrize("path", EVERY_PATH)
async def test_an_outcome_is_measured_in_the_stores_that_took_its_price(app, sessions, pushed, pricing_tasks, path):
    """The product is linked to two connected stores and to a paused one."""
    shop = await a_shop(sessions)
    async with sessions() as db:
        (await db.execute(select(ProductIntegrationLink))).scalars().one().external_price = 40.00
        await db.commit()
    await link_another_store(shop, SECOND, IntegrationStatus.ACTIVE)
    await link_another_store(shop, PAUSED, IntegrationStatus.PAUSED)

    applied = await apply_through(path, app, pricing_tasks, shop)

    assert pushed == [FIRST, SECOND]
    async with sessions() as db:
        outcome = (await db.execute(select(RecommendationOutcome))).scalars().one()
        assert outcome.recommendation_id == applied
        stores = await outcome_measurement_tasks._linked_stores(db, outcome)
    assert sorted(store.external_product_id for store in stores) == [FIRST, SECOND]
