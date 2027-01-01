"""
A page of another site cannot make a signed-in merchant's browser act as the merchant.

The session cookie (ssp_access_token) is SameSite=None: the frontend calls this API from
another site. So a browser also attaches it to requests that a page of any site makes it
send, and an HTML form, or fetch() with a body that has no content type (FastAPI read such
a body as JSON until 0.132), needs no CORS preflight. The request is made and acted on; CORS only
keeps the answer from the page. The security verifier's probe C: one visit to such a page
cancelled the merchant's Shopify plan (appSubscriptionCancel sent to the merchant's shop
with the merchant's token, the local subscription downgraded).

Now core.deps.get_current_user refuses (403) a request authenticated by the cookie that
may change something and carries an Origin that is not one of the frontend origins. The
sign-in routes apply the same rule (test_login_csrf.py), and so do the integration routes
through get_current_user (test_login_csrf.py, TestOtherSitesCannotActWithTheSession).

Real billing route, real get_current_user (no override), real AsyncSession on SQLite, the
shop behind an httpx.MockTransport (conftest.py).
"""

import importlib
import json
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlmodel import select

CANCEL = "/api/v1/integrations/shopify/billing/cancel"
FRONTEND = "https://app.actualprice.test"  # conftest.FRONTEND_URL
LOCAL_FRONTEND = "http://localhost:3000"
ATTACKER_SITE = "https://evil.example"

SHOP = "victim-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
MERCHANTS_TOKEN = "shpat_the_merchants_real_offline_token"
SUBSCRIPTION_ID = "gid://shopify/AppSubscription/55"

OTHER_ORIGINS = [
    pytest.param(ATTACKER_SITE, id="another-site"),
    pytest.param("null", id="null"),
    pytest.param("", id="empty"),
    pytest.param(f"{FRONTEND}.evil.example", id="frontend-as-prefix"),
    pytest.param("http://app.actualprice.test", id="other-scheme"),
    pytest.param("HTTPS://APP.ACTUALPRICE.TEST", id="other-case"),
]


def graphql(request: httpx.Request) -> httpx.Response:
    query = json.loads(request.content)["query"]
    subscription = {"id": SUBSCRIPTION_ID, "name": "ActualPrice Professional", "status": "ACTIVE"}
    if "appSubscriptionCancel" in query:
        data = {"appSubscriptionCancel": {"appSubscription": {**subscription, "status": "CANCELLED"}, "userErrors": []}}
    else:
        data = {"currentAppInstallation": {"activeSubscriptions": [{**subscription, "lineItems": []}]}}
    return httpx.Response(200, json={"data": data})


def session_of(user_id) -> str:
    return importlib.import_module("core.security").create_access_token({"sub": str(user_id)})


@pytest_asyncio.fixture
async def shop(make_app, routes, network, session_factory, db, tables, settings, monkeypatch):
    """The merchant: signed in, the shop connected, a paid plan billed by Shopify."""
    monkeypatch.setattr(settings, "CORS_ORIGINS", f"{FRONTEND},{LOCAL_FRONTEND}")
    network.answer("POST", GRAPHQL_URL, graphql)
    merchant = tables.User(email="merchant@example.test", hashed_password="not-used-here", is_active=True)
    db.add(merchant)
    await db.commit()
    db.add_all(
        [
            tables.Integration(
                user_id=merchant.id,
                platform=tables.EcommercePlatform.SHOPIFY,
                store_url=SHOP,
                status=tables.IntegrationStatus.ACTIVE,
                access_token_encrypted=importlib.import_module("core.encryption").encrypt_token(MERCHANTS_TOKEN),
            ),
            tables.Subscription(
                user_id=merchant.id,
                tier="professional",
                status="active",
                monthly_price="99.00",
                shopify_charge_id=SUBSCRIPTION_ID,
            ),
        ]
    )
    await db.commit()

    async def subscription():
        db.expire_all()
        row = (await db.execute(select(tables.Subscription))).scalars().one()
        return row.tier, row.status

    return SimpleNamespace(
        client=make_app(routes.shopify_billing, session=session_factory),  # no user override: the real sign-in
        merchant_id=merchant.id,
        network=network,
        subscription=subscription,
    )


@pytest.mark.parametrize("body", ["untyped", "form"])
@pytest.mark.parametrize("origin", OTHER_ORIGINS)
async def test_another_site_cannot_cancel_the_merchants_plan(shop, origin, body):
    sent = (
        {"content": b"{}"}  # fetch(url, {method: "POST", mode: "no-cors", credentials: "include", body: <Blob>})
        if body == "untyped"
        else {"content": b"prorate=true", "headers": {"Content-Type": "application/x-www-form-urlencoded"}}
    )
    headers = {"Origin": origin, "Cookie": f"ssp_access_token={session_of(shop.merchant_id)}"}

    response = await shop.client.post(CANCEL, content=sent["content"], headers={**headers, **sent.get("headers", {})})

    assert (response.status_code, response.json()) == (403, {"detail": "Origin not allowed"})
    assert shop.network.sent == []
    assert await shop.subscription() == ("professional", "active")


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param(lambda token: {"Origin": FRONTEND, "Cookie": f"ssp_access_token={token}"}, id="frontend"),
        pytest.param(lambda token: {"Origin": LOCAL_FRONTEND, "Cookie": f"ssp_access_token={token}"}, id="local"),
        pytest.param(lambda token: {"Cookie": f"ssp_access_token={token}"}, id="cookie-without-origin"),
        pytest.param(lambda token: {"Origin": ATTACKER_SITE, "Authorization": f"Bearer {token}"}, id="bearer-only"),
    ],
)
async def test_the_merchant_still_cancels(shop, headers):
    """The frontend; a client without an Origin; a bearer token, which no page of another site can attach."""
    response = await shop.client.post(CANCEL, json={"prorate": True}, headers=headers(session_of(shop.merchant_id)))

    assert response.status_code == 200, response.text
    queries = [json.loads(request.content)["query"] for request in shop.network.requests]
    assert any("appSubscriptionCancel" in query for query in queries)
    assert await shop.subscription() == ("free", "active")


async def test_reading_is_not_refused(shop):
    """A GET is not checked (CORS keeps its answer from another site's page); Shopify's redirects are GETs."""
    headers = {"Origin": ATTACKER_SITE, "Cookie": f"ssp_access_token={session_of(shop.merchant_id)}"}

    response = await shop.client.get("/api/v1/integrations/shopify/billing/status", headers=headers)

    assert response.status_code == 200, response.text
    assert await shop.subscription() == ("professional", "active")
