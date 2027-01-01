# backend/tests/integration_security/test_push_without_an_access_token.py
"""
A price goes to no store when the access token of a linked store cannot be had, and a store that
only a reconnect helps can be reconnected at once (BUG-012, 2026-12-29).

A saved token that cannot be read failed only the push to its own store. A store before it had the
new price by then, so the product's store prices differed and no later push was possible, with or
without a reconnect. The merchant was asked to reconnect the store, but it stayed ACTIVE until the
next health poll, and POST /integrations/oauth/init reconnects no ACTIVE store. Any other error on
the way to a token, such as a store address that is no shop, asked for a reconnect too.

Everything first-party is real (see conftest.py); the network and the database are the test's.
"""

# ruff: noqa: F811

import importlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlmodel import select

from .test_push_to_a_store_in_error import FIRST, OLD, SECOND, merchant, routes_file  # noqa: F401  merchant: a fixture
from .test_unreadable_store_credentials import (
    ASKS_TO_RECONNECT,
    RECONNECT_CODE,
    UNREADABLE,
    UNTOUCHED,
    assert_no_secret_logged,
    each_unreadable,
    encrypted,
    expiring,
)

pytestmark = pytest.mark.timeout(300)

RECOMMENDED = Decimal("10.90")
UNREADABLE_TOKEN = {"access_token_encrypted": UNREADABLE["encrypted-under-another-key"]}
RECONNECT_TEXT = "ActualPrice can't use the saved credentials of your store. Reconnect your store under Integrations."


@pytest.fixture
def push_service(merchant):
    return importlib.import_module("services.pricing.ecommerce_push_service")


@pytest.fixture
def row(session_factory, tables):
    """row(store, **columns) -> the state of the store's row, once these columns are written to it."""

    async def write(store, **columns):
        async with session_factory() as session:
            integration = await session.get(tables.Integration, store.id)
            for name, value in columns.items():
                setattr(integration, name, value)
            await session.commit()
            return integration.status.value, integration.error_message

    return write


@pytest_asyncio.fixture
async def approve(merchant, session_factory, user_id):
    """approve() -> the merchant approves a recommendation of 10.90: the refusal's code, and its status then."""
    approvals = importlib.import_module("services.pricing.approval_service")
    model = merchant.recommendations.PriceRecommendation
    async with session_factory() as session:
        recommendation = model(
            user_id=user_id,
            product_id=merchant.product_id,
            current_price=OLD,
            recommended_price=RECOMMENDED,
            change_percent=Decimal("9.00"),
            confidence_score=Decimal("0.90"),
            reasoning="Competitors raised their prices.",
            status=merchant.recommendations.RecommendationStatus.PENDING,
            valid_until=datetime.now(UTC) + timedelta(days=1),
        )
        session.add(recommendation)
        await session.commit()

    async def run():
        code = None
        async with session_factory() as session:
            try:
                await approvals.ApprovalService(session).auto_approve_and_apply(
                    recommendation.id, user_id, automatic=False
                )
            except approvals.ApprovalError as refused:
                code = refused.error_code
        async with session_factory() as session:
            return code, (await session.get(model, recommendation.id)).status.value

    return run


@pytest.fixture
def push_price(routes, make_app, session_factory, tables, user_id):
    """push_price(store) -> the answer to the merchant's own new price for the product's link to `store`."""

    async def request(store):
        async with session_factory() as session:
            links = select(tables.ProductIntegrationLink).where(
                tables.ProductIntegrationLink.integration_id == store.id
            )
            link = (await session.execute(links)).scalar_one()
        client = make_app(routes.operations, session=session_factory, user=SimpleNamespace(id=user_id))
        return await client.post(
            f"/api/v1/integrations/{store.id}/push-price", json={"product_link_id": str(link.id), "new_price": "12.00"}
        )

    return request


@pytest.fixture
def diagnostic(merchant, make_app, session_factory, user_id):
    """diagnostic(path) -> what this route of the diagnostic answers."""
    client = make_app(routes_file("diagnostic.py"), session=session_factory, user=SimpleNamespace(id=user_id))

    async def ask(path):
        answer = await client.get(f"/api/v1/integrations/diagnostic/{path}")
        assert answer.status_code == 200
        return answer.json()

    return ask


@pytest.fixture
def push_status(merchant, diagnostic):
    """push_status() -> what the diagnostic says of a push of the product's price."""
    return lambda: diagnostic(f"product/{merchant.product_id}/push-status")


@pytest.fixture
def panel(merchant, diagnostic):
    """panel() -> the stores that would get a price by the Integrations page, and its advice when none would."""

    async def ask():
        said = await diagnostic("integration-health")
        product = said["products"][str(merchant.product_id)]
        targets = [link["would_push"] for link in product["platforms_linked"]].count(True)
        assert product["active_push_targets"] == targets
        return targets, [issue["suggestion"] for issue in said["issues"] if issue["type"] == "NO_ACTIVE_PUSH_TARGET"]

    return ask


# ---------------------------------------------------------------------------
# Credentials that only a reconnect replaces
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("broken", [0, 1], ids=["the first store", "the second store"])
async def test_an_approval_reaches_no_store_until_the_reconnect_and_then_both(
    merchant, approve, row, tables, broken, caplog
):
    stores = [await merchant.store(FIRST), await merchant.store(SECOND)]
    await row(stores[broken], **UNREADABLE_TOKEN)

    assert await approve() == (RECONNECT_CODE, "pending")

    assert [store.asked for store in stores] == [[], []]
    assert await merchant.price() == OLD
    assert await row(stores[broken]) == ASKS_TO_RECONNECT
    assert await row(stores[1 - broken]) == UNTOUCHED
    assert_no_secret_logged(caplog)

    await row(
        stores[broken],
        access_token_encrypted=encrypted("shpat_new"),
        status=tables.IntegrationStatus.ACTIVE,
        error_message=None,
    )
    assert await approve() == (None, "applied")
    assert [store.price for store in stores] == [RECOMMENDED, RECOMMENDED]


@each_unreadable
async def test_the_store_a_price_is_pushed_to(merchant, push_price, row, stored):
    store = await merchant.store(FIRST)
    await row(store, access_token_encrypted=stored)

    answer = await push_price(store)

    assert answer.status_code == 400
    assert answer.json()["detail"] == "Stored credentials are invalid. Please reconnect your integration."
    assert await row(store) == ASKS_TO_RECONNECT
    assert (store.asked, await merchant.price()) == ([], OLD)


async def test_another_store_of_a_product_whose_price_is_pushed(merchant, push_price, row):
    works, broken = await merchant.store(FIRST), await merchant.store(SECOND)
    await row(broken, **UNREADABLE_TOKEN)

    answer = await push_price(works)

    assert (answer.status_code, answer.json()["success"], answer.json()["error"]) == (200, False, RECONNECT_TEXT)
    assert (await row(works), await row(broken)) == (UNTOUCHED, ASKS_TO_RECONNECT)
    assert (works.asked, broken.asked, await merchant.price()) == ([], [], OLD)


async def test_the_diagnostic_knows_that_no_store_gets_the_price(merchant, push_status, row):
    works, broken = await merchant.store(FIRST), await merchant.store(SECOND)
    await row(broken, **UNREADABLE_TOKEN)

    said = await push_status()

    assert (said["would_succeed"], said["push_targets"], said["active_links_count"]) == (False, [], 1)
    assert sorted(said["diagnosis"]["skip_reasons"]) == [
        "Integration status is error",
        "The connection of another linked store is in error, and a price goes to every store or to none",
    ]
    assert (await row(works), await row(broken)) == (UNTOUCHED, ASKS_TO_RECONNECT)
    assert (await merchant.push())["success"] is False


async def test_the_diagnostic_knows_that_different_prices_are_not_overwritten(
    merchant, push_status, panel, session_factory, tables
):
    """BUG-1137: it said that both stores would get the price, which the push then refused."""
    stores = [await merchant.store(FIRST), await merchant.store(SECOND)]
    assert (await push_status())["would_succeed"] is True
    assert await panel() == (2, [])
    async with session_factory() as session:
        links = select(tables.ProductIntegrationLink).where(
            tables.ProductIntegrationLink.integration_id == stores[1].id
        )
        (await session.execute(links)).scalar_one().external_price = Decimal("25.00")
        await session.commit()

    said, (targets, advice) = await push_status(), await panel()

    assert (said["would_succeed"], said["push_targets"], targets) == (False, [], 0)
    assert said["diagnosis"]["skip_reasons"] == [
        "The linked stores or variants have different prices, and one price would overwrite them"
    ]
    assert [text.startswith("The stores or variants this product is linked to have different") for text in advice] == [
        True
    ]
    assert (await merchant.push())["error_code"] == "VARIANT_PRICES_DIFFER"


async def test_the_diagnostic_knows_that_a_store_price_is_not_known(
    merchant, push_status, panel, session_factory, tables
):
    """BUG-674: of a link whose store could not be asked it said that the prices differ."""
    stores = [await merchant.store(FIRST), await merchant.store(SECOND)]
    async with session_factory() as session:
        links = select(tables.ProductIntegrationLink).where(
            tables.ProductIntegrationLink.integration_id == stores[1].id
        )
        (await session.execute(links)).scalar_one().external_price = None
        await session.commit()

    said, (targets, advice) = await push_status(), await panel()

    assert (said["would_succeed"], said["push_targets"], targets) == (False, [], 0)
    assert sorted(said["diagnosis"]["skip_reasons"]) == [
        f"The store price of {whose} link is not known yet, and a price goes to every store or to none"
        for whose in ("another", "this")
    ]
    assert advice == [
        "The price of one of the store items this product is linked to is not known yet, so a new price goes to none "
        "of them. Sync the store on the Integrations page. If the item has no price in the store, set one there first."
    ]
    assert (await merchant.push())["error_code"] == "VARIANT_PRICE_UNKNOWN"


async def test_a_renewal_token_that_cannot_be_read(merchant, approve, row):
    store = await merchant.store(FIRST)
    await row(store, **expiring(UNREADABLE["revoked"]))

    assert await approve() == (RECONNECT_CODE, "pending")
    assert await row(store) == ASKS_TO_RECONNECT


async def test_a_reconnect_that_finished_meanwhile_stays(merchant, push_service, session_factory, row):
    store = await merchant.store(FIRST)
    await row(store, **UNREADABLE_TOKEN)
    push = await merchant.push()
    assert push["error_code"] == RECONNECT_CODE
    await row(store, access_token_encrypted=encrypted("shpat_new"))

    async with session_factory() as session:
        await push_service.record_stores_to_reconnect(session, push)

    assert await row(store) == UNTOUCHED


async def test_the_merchant_is_told_all_the_same_when_the_state_cannot_be_recorded(
    merchant, push_service, approve, row, monkeypatch, caplog
):
    async def fails(db, store):
        raise RuntimeError("UPDATE integrations SET ... [parameters: ('the secret',)]")

    monkeypatch.setattr(push_service, "record_reconnect_required", fails)
    store = await merchant.store(FIRST)
    await row(store, **UNREADABLE_TOKEN)

    assert await approve() == (RECONNECT_CODE, "pending")

    assert await row(store) == UNTOUCHED
    assert "Could not record that 1 store(s) have to be reconnected: RuntimeError" in caplog.text
    assert "the secret" not in caplog.text


# ---------------------------------------------------------------------------
# No token just now
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("columns", "code"),
    [
        pytest.param({}, "TOKEN_REFRESH_UNAVAILABLE", id="Shopify cannot renew it now"),
        pytest.param({"store_url": "https://www.widgets.example"}, "CREDENTIAL_ERROR", id="the address is no shop"),
    ],
)
async def test_another_reason_asks_for_no_reconnect(merchant, network, row, columns, code):
    network.answer("POST", f"https://{SECOND}/admin/oauth/access_token", httpx.Response(503))
    stores = [await merchant.store(FIRST), await merchant.store(SECOND)]
    await row(stores[1], **expiring(encrypted("shprt_x")), **columns)

    push = await merchant.push()

    assert (push["success"], push["error_code"], push["platforms_pushed"]) == (False, "ALL_PLATFORMS_FAILED", 0)
    assert [detail["error_code"] for detail in push["details"]] == [code]
    assert push["reconnect"] == []
    assert [store.asked for store in stores] == [[], []]
    assert [await row(store) for store in stores] == [UNTOUCHED, UNTOUCHED]


async def test_the_diagnostic_knows_a_token_that_cannot_be_renewed_now(merchant, network, push_status, panel, row):
    network.answer("POST", f"https://{SECOND}/admin/oauth/access_token", httpx.Response(503))
    stores = [await merchant.store(FIRST), await merchant.store(SECOND)]
    await row(stores[1], **expiring(encrypted("shprt_x")))

    said = await push_status()

    assert (said["would_succeed"], said["push_targets"], said["active_links_count"]) == (False, [], 2)
    assert sorted(said["diagnosis"]["skip_reasons"]) == [
        f"The access token of {whose} cannot be renewed just now, and a price goes to every store or to none"
        for whose in ("another linked store", "this store")
    ]
    targets, advice = await panel()
    assert (targets, ["cannot be renewed just now" in text for text in advice]) == (0, [True])
    assert [await row(store) for store in stores] == [UNTOUCHED, UNTOUCHED]
    assert (await merchant.push())["success"] is False
