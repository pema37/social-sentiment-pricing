"""
Shopify's app webhooks reach the billing handlers; the product route ignores them.

Per-integration registration (services/integration/webhook_registration.py through
ShopifyWebhooksMixin.register_webhooks) subscribed EVERY topic at the integration's route,
/api/v1/webhooks/shopify/{integration_id}, which handles products only and chose its action by
"create"/"delete" in the topic name. shopify.app.toml declares no app-level subscription. So
app/uninstalled and app_subscriptions/update never reached
/api/v1/integrations/shopify/billing/webhook/app-uninstalled and /subscriptions-update: an
uninstall revoked nothing, a cancelled subscription never reached the database, and
app/uninstalled became a product "update" of the shop's id.

Now the two app topics are registered at the billing routes (they verify Shopify's HMAC with
the client secret, as the product route does for these deliveries), and the product route
answers 200 and does nothing, after checking the signature, for any topic that is not a
product topic.

Real routes, real WebhookRegistrationService and ShopifyService, real AsyncSession on SQLite;
the shop behind an httpx.MockTransport (conftest.py).
"""

import base64
import hashlib
import hmac
import importlib
import importlib.util
import json
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from slowapi.errors import RateLimitExceeded
from sqlmodel import select

from .conftest import BACKEND_DIR, BACKEND_URL

SHOP = "merchant-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
TOKEN = "shpat_the_merchants_offline_token"
PRODUCT_ID = "632910392"  # a product of the shop, linked to a product of ours

# The class itself, kept before `network` replaces httpx.AsyncClient (as conftest.py does).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

PRODUCT_TOPICS = ["PRODUCTS_CREATE", "PRODUCTS_UPDATE", "PRODUCTS_DELETE"]
APP_TOPIC_ROUTES = {
    "APP_SUBSCRIPTIONS_UPDATE": "/api/v1/integrations/shopify/billing/webhook/subscriptions-update",
    "APP_UNINSTALLED": "/api/v1/integrations/shopify/billing/webhook/app-uninstalled",
}


def encrypt(plaintext: str) -> bytes:
    return importlib.import_module("core.encryption").encrypt_token(plaintext)


def signature(body: bytes, secret: str) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def expected_addresses(integration_id) -> dict[str, str]:
    product_route = f"{BACKEND_URL}/api/v1/webhooks/shopify/{integration_id}"
    return {
        **{topic: product_route for topic in PRODUCT_TOPICS},
        **{topic: BACKEND_URL + path for topic, path in APP_TOPIC_ROUTES.items()},
    }


def registered(network) -> dict[str, str]:
    """Topic -> address of every webhookSubscriptionCreate the shop received."""
    variables = [json.loads(request.content)["variables"] for request in network.requests]
    assert len({v["topic"] for v in variables}) == len(variables), "a topic was registered twice"
    return {v["topic"]: v["url"] for v in variables}


def webhook_created(request: httpx.Request) -> httpx.Response:
    topic = json.loads(request.content)["variables"]["topic"]
    created = {"webhookSubscription": {"id": f"gid://shopify/WebhookSubscription/{topic}"}, "userErrors": []}
    return httpx.Response(200, json={"data": {"webhookSubscriptionCreate": created}})


@pytest.fixture(scope="module")
def webhook_routes(real_application_modules):
    """api/v1/routes/webhooks.py, loaded from its file like the integration route modules (conftest._Routes)."""
    path = BACKEND_DIR / "api" / "v1" / "routes" / "webhooks.py"
    spec = importlib.util.spec_from_file_location("integration_security_webhooks_routes", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest_asyncio.fixture
async def shop(network, db, tables):
    """A merchant with the shop connected (ACTIVE, token) and one product linked to the shop's product."""
    network.answer("POST", GRAPHQL_URL, webhook_created)
    merchant = tables.User(email="merchant@example.test", hashed_password="not-used-here", is_active=True)
    db.add(merchant)
    await db.commit()
    integration = tables.Integration(
        user_id=merchant.id,
        platform=tables.EcommercePlatform.SHOPIFY,
        store_url=SHOP,
        status=tables.IntegrationStatus.ACTIVE,
        access_token_encrypted=encrypt(TOKEN),
    )
    product = tables.Product(user_id=merchant.id, name="Linked product", current_price="19.99")
    db.add_all([integration, product])
    await db.commit()
    link = tables.ProductIntegrationLink(
        product_id=product.id, integration_id=integration.id, external_product_id=PRODUCT_ID, external_price=19.99
    )
    db.add(link)
    await db.commit()

    async def links():
        db.expire_all()
        return [
            (row.external_product_id, row.sync_enabled, row.external_price, row.updated_at)
            for row in (await db.execute(select(tables.ProductIntegrationLink))).scalars().all()
        ]

    return SimpleNamespace(
        merchant_id=merchant.id, integration_id=integration.id, product_id=product.id, links=links, network=network
    )


# ---------------------------------------------------------------------------
# Registration: each topic at its route
# ---------------------------------------------------------------------------


class TestRegistration:
    async def test_the_registration_service_sends_each_topic_to_its_route(self, shop, db):
        service = importlib.import_module("services.integration.webhook_registration").WebhookRegistrationService

        results = await service(db).register_webhooks(shop.integration_id)

        assert shop.network.sent == [("POST", GRAPHQL_URL)] * 5
        assert {request.headers["X-Shopify-Access-Token"] for request in shop.network.requests} == {TOKEN}
        assert registered(shop.network) == expected_addresses(shop.integration_id)
        assert [result.success for result in results] == [True] * 5

    async def test_any_caller_of_the_shopify_service_gets_the_same_addresses(self, shop):
        """
        ShopifyService.register_webhooks is where every registration passes: the service above
        and POST /api/v1/webhooks/{id}/register both call it with the integration's route.
        """
        service = importlib.import_module("services.integration.shopify_service").ShopifyService()
        product_route = f"{BACKEND_URL}/api/v1/webhooks/shopify/{shop.integration_id}"

        results = await service.register_webhooks(SHOP, TOKEN, product_route)

        assert registered(shop.network) == expected_addresses(shop.integration_id)
        assert [result.topic for result in results] == service.WEBHOOK_TOPICS

    @pytest.mark.parametrize("backend_url", ["https://api.actualprice.test/", "https://api.actualprice.test"])
    async def test_the_app_topic_addresses_follow_the_backend_url(self, shop, db, settings, monkeypatch, backend_url):
        monkeypatch.setattr(settings, "BACKEND_URL", backend_url)
        service = importlib.import_module("services.integration.webhook_registration").WebhookRegistrationService

        await service(db).register_webhooks(shop.integration_id)

        addresses = registered(shop.network)
        for topic, path in APP_TOPIC_ROUTES.items():
            assert addresses[topic] == "https://api.actualprice.test" + path

    async def test_a_registered_app_topic_reaches_its_handler(
        self, shop, db, tables, make_app, routes, settings, session_factory
    ):
        """
        The addresses are the billing handlers' routes, and those handlers accept what Shopify
        signs for a subscription the app created: the HMAC with the app's client secret.
        """
        service = importlib.import_module("services.integration.webhook_registration").WebhookRegistrationService
        await service(db).register_webhooks(shop.integration_id)
        addresses = registered(shop.network)
        db.add(
            tables.Subscription(
                user_id=shop.merchant_id,
                tier="professional",
                status="active",
                monthly_price="99.00",
                shopify_charge_id="gid://shopify/AppSubscription/7",
            )
        )
        await db.commit()
        # Mounted where the application mounts it (/api/v1/integrations).
        billing = make_app(routes.shopify_billing_webhooks, session=session_factory)

        deliveries = {
            "APP_SUBSCRIPTIONS_UPDATE": {
                "app_subscription": {"admin_graphql_api_id": "gid://shopify/AppSubscription/7", "status": "FROZEN"}
            },
            "APP_UNINSTALLED": {"id": 1, "myshopify_domain": SHOP},
        }
        answers = {}
        for topic, payload in deliveries.items():
            body = json.dumps(payload).encode()
            headers = {
                "X-Shopify-Hmac-Sha256": signature(body, settings.SHOPIFY_CLIENT_SECRET),
                "X-Shopify-Shop-Domain": SHOP,
                "X-Shopify-Topic": topic.lower(),
                "Content-Type": "application/json",
            }
            answers[topic] = await billing.post(urlsplit(addresses[topic]).path, content=body, headers=headers)

        assert {topic: response.status_code for topic, response in answers.items()} == {
            "APP_SUBSCRIPTIONS_UPDATE": 200,
            "APP_UNINSTALLED": 200,
        }
        db.expire_all()
        integration = await db.get(tables.Integration, shop.integration_id)
        subscription = (await db.execute(select(tables.Subscription))).scalars().one()
        assert (integration.status, integration.access_token_encrypted) == (
            tables.IntegrationStatus.DISCONNECTED,
            b"revoked",
        )
        assert (subscription.tier, subscription.status) == ("free", "active")


# ---------------------------------------------------------------------------
# The product route: products only
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def product_route(webhook_routes, session_factory, monkeypatch):
    """
    POST /api/v1/webhooks/shopify/{id}, mounted where main.py mounts it. `product_route.syncs`
    records what the route asks of SyncService (stand-in), unless `real_sync=True` is used.
    """
    rate_limit = importlib.import_module("core.rate_limit")
    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    app.include_router(webhook_routes.router, prefix="/api/v1")

    async def _get_session():
        async with session_factory() as request_session:
            yield request_session

    app.dependency_overrides[webhook_routes.get_session] = _get_session
    rate_limit.limiter.reset()
    syncs = []
    real_sync_service = webhook_routes.SyncService

    class RecordingSyncService:
        def __init__(self, db):
            self.db = db

        async def sync_single_product(self, integration_id, external_product_id, action):
            syncs.append((integration_id, external_product_id, action))
            return None

    clients = []

    def use(real_sync=False):
        monkeypatch.setattr(webhook_routes, "SyncService", real_sync_service if real_sync else RecordingSyncService)
        client = _REAL_ASYNC_CLIENT(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=BACKEND_URL
        )
        clients.append(client)
        return client

    yield SimpleNamespace(use=use, syncs=syncs)

    for client in clients:
        await client.aclose()
    rate_limit.limiter.reset()


async def deliver(client, integration_id, topic, payload, secret):
    body = json.dumps(payload).encode()
    headers = {"X-Shopify-Shop-Domain": SHOP, "Content-Type": "application/json"}
    if topic is not None:
        headers["X-Shopify-Topic"] = topic
    if secret is not None:
        headers["X-Shopify-Hmac-Sha256"] = signature(body, secret)
    return await client.post(f"/api/v1/webhooks/shopify/{integration_id}", content=body, headers=headers)


NOT_PRODUCT_TOPICS = [
    pytest.param("app/uninstalled", {"id": int(PRODUCT_ID), "myshopify_domain": SHOP}, id="app-uninstalled"),
    pytest.param(
        "app_subscriptions/update",
        {"id": int(PRODUCT_ID), "app_subscription": {"admin_graphql_api_id": "gid://shopify/AppSubscription/7"}},
        id="app-subscriptions-update",
    ),
    pytest.param("orders/create", {"id": int(PRODUCT_ID)}, id="orders-create"),
    pytest.param("products/create/extra", {"id": int(PRODUCT_ID)}, id="look-alike"),
    # Matched exactly, as Shopify sends them (lower case, nothing around them).
    pytest.param("PRODUCTS/UPDATE", {"id": int(PRODUCT_ID)}, id="upper-case"),
    pytest.param("Products/Delete", {"id": int(PRODUCT_ID)}, id="mixed-case"),
    pytest.param(" products/update", {"id": int(PRODUCT_ID)}, id="leading-space"),
    pytest.param("products/delete ", {"id": int(PRODUCT_ID)}, id="trailing-space"),
    pytest.param(None, {"id": int(PRODUCT_ID)}, id="no-topic"),
]


class TestTheProductRoute:
    @pytest.mark.parametrize(("topic", "payload"), NOT_PRODUCT_TOPICS)
    async def test_a_topic_that_is_not_a_product_topic_changes_no_product(
        self, shop, product_route, settings, caplog, topic, payload
    ):
        client = product_route.use()
        links_before = await shop.links()

        with caplog.at_level("INFO"):
            response = await deliver(client, shop.integration_id, topic, payload, settings.SHOPIFY_CLIENT_SECRET)

        assert (response.status_code, response.json()) == (200, {"status": "ignored", "reason": "Not a product topic"})
        assert product_route.syncs == []
        assert shop.network.sent == []
        assert await shop.links() == links_before
        assert any("is not a product topic" in record.getMessage() for record in caplog.records)

    @pytest.mark.parametrize("status", ["DISCONNECTED", "ERROR"])
    async def test_it_is_acknowledged_for_an_integration_that_is_no_longer_active(
        self, shop, product_route, db, tables, settings, status
    ):
        """An app topic of a subscription registered before the change, arriving after the token was revoked."""
        integration = await db.get(tables.Integration, shop.integration_id)
        integration.status = getattr(tables.IntegrationStatus, status)
        await db.commit()
        client = product_route.use()

        response = await deliver(
            client, shop.integration_id, "app/uninstalled", {"id": 1}, settings.SHOPIFY_CLIENT_SECRET
        )

        assert (response.status_code, response.json()) == (200, {"status": "ignored", "reason": "Not a product topic"})

    @pytest.mark.parametrize("secret", [None, "not-the-client-secret"], ids=["unsigned", "wrong-secret"])
    async def test_the_signature_is_checked_before_the_topic(self, shop, product_route, secret):
        client = product_route.use()

        response = await deliver(client, shop.integration_id, "app/uninstalled", {"id": 1}, secret)

        assert response.status_code == 401
        assert product_route.syncs == []

    @pytest.mark.parametrize(
        ("topic", "action"),
        [("products/create", "create"), ("products/update", "update"), ("products/delete", "delete")],
    )
    async def test_product_topics_still_reach_the_sync(self, shop, product_route, settings, topic, action):
        client = product_route.use()

        response = await deliver(
            client, shop.integration_id, topic, {"id": int(PRODUCT_ID)}, settings.SHOPIFY_CLIENT_SECRET
        )

        assert (response.status_code, response.json()["action"]) == (200, action)
        assert product_route.syncs == [(shop.integration_id, PRODUCT_ID, action)]

    async def test_a_product_deleted_in_the_shop_is_unlinked_as_before(self, shop, product_route, settings):
        """The real SyncService, end to end: products/delete turns the product's link off."""
        client = product_route.use(real_sync=True)

        response = await deliver(
            client, shop.integration_id, "products/delete", {"id": int(PRODUCT_ID)}, settings.SHOPIFY_CLIENT_SECRET
        )

        assert response.status_code == 200, response.text
        [(external_id, sync_enabled, _price, _updated)] = await shop.links()
        assert (external_id, sync_enabled) == (PRODUCT_ID, False)

    @pytest.mark.parametrize("integration_id", ["not-a-uuid", str(uuid4())], ids=["malformed", "unknown"])
    async def test_an_unknown_integration_is_a_404(self, shop, product_route, settings, integration_id):
        client = product_route.use()

        response = await deliver(
            client, integration_id, "products/update", {"id": int(PRODUCT_ID)}, settings.SHOPIFY_CLIENT_SECRET
        )

        assert response.status_code == 404
