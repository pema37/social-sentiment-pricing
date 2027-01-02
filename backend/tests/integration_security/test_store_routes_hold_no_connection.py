"""
BUG-726 (2026-12-24), BUG-727: a request that waits for a store, a search or another website holds no
database connection, and the pushes that have to keep one leave most of them to the others.

The reason is that of test_ai_routes_hold_no_connection.py: the pool of db/session.py has 15, and
with fifteen requests waiting for a slow store, every other request waited 30 seconds for a
connection and answered 503. Checked here on main.py's application, with the real sign-in, routes,
services and store clients, on a database file behind a pool of db/session.py's class and size
(conftest.py). Whatever is outside is replaced: each contact notes how many connections are out of
the pool.

  * On every route that waits for a store, a search or another website, none is. The list of these
    routes is compared with the application's, so a new one has to be added here. Only where
    Shopify's token endpoint is asked is there one, for the lock of the shop (token_manager.py).
  * The push of a price or of a product keeps a connection for its locks, so these run in turns
    (services/integration/store_turns.py). One that waits for its turn holds no connection, and with
    more of them open than the pool has connections, another request is answered.

Nothing is sent over the network.
"""

import asyncio
import base64
import hashlib
import hmac
import importlib
import inspect
import json
import re
import socket
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from fastapi.routing import APIRoute

from .conftest import CLIENT_SECRET
from .test_r2b_payments_confirm_retry import BLOCK, KEY, SSP_ETH_ADDRESS, STARTER_PRICE, TX, receipt

# The first test pays for importing the whole application.
pytestmark = pytest.mark.timeout(300)

# The merchant's own.
PRODUCT = UUID("2f1c8a5e-6b0d-4c7e-9a43-5d8e71b0c926")
UNLINKED = UUID("6d90b7c3-51fe-4a28-b0d6-83c2e94f7a15")  # a product no store has
OFFER = UUID("b7d2e4f0-3a19-4e65-8c5b-0f6a92d7e138")  # a competitor's product
WOO = UUID("91c4e6a2-7d58-4b3f-a1e9-24f07b6d5c83")
SHOPIFY = UUID("c85a13f7-0e2b-4d96-8f74-b6a9d1e3520c")
UNCLAIMED = UUID("3eb06d94-a7c1-4f52-9d08-71e5fc2b8a6d")  # connected, and nobody's yet
APPROVED = UUID("d41f9b68-25ac-4e07-b3d5-0c86a7f1e92b")
PENDING = UUID("58a7c0d2-9f36-4b81-ae4c-d7130e6b2f95")
PAYMENT = UUID("a90e5b17-c4d8-4f63-92e1-3b7f60d8a254")
PLAN = UUID("0b6e3d71-48ca-4f95-a2d8-e97c15f3b064")

SHOP = "a-shop.myshopify.com"
STORE = "https://store.example"
NEW_STORE = "https://new-store.example"
KEYS = {"consumer_key": "ck_0123456789", "consumer_secret": "cs_0123456789"}
CHARGE, NEW_CHARGE = "gid://shopify/AppSubscription/100", "gid://shopify/AppSubscription/200"
OLD_CHARGE = "gid://shopify/AppSubscription/50"  # SHOP does not list it
WALLET = "1BoatSLRHtKNngkdXEeobR76b53LETtpyT"
SECRET = "the-secret-of-the-store's-webhooks"
WOO_PRODUCT = {
    "id": 77,
    "name": "Serum",
    "type": "simple",
    "status": "publish",
    "sku": "S-1",
    "price": "35.00",
    "regular_price": "35.00",
    "date_modified": "2026-12-23T10:00:00",
}
A_VARIATION = {"id": 79, "parent_id": 77, "type": "variation"}  # of a product, which the store is asked for


def delivery(payload, secret, **headers):
    """What a store sends: the body, and its signature in the header named first."""
    body = json.dumps(payload).encode()
    signature = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()
    name, *_ = headers
    return {"content": body, "headers": {**headers, name: signature, "Content-Type": "application/json"}}


BILLING = "/api/v1/integrations/shopify/billing"
RECOMMENDATIONS = "/api/v1/pricing/recommendations"
PENDING_PRICES = "/api/v1/integrations/{integration_id}/push-prices"

# Every request that waits for something outside and holds no lock: the method, the path as the
# application has it, what is sent.
WAITS = [
    ("POST", "/api/v1/competitors/match/search", {"json": {"product_name": "Serum"}}),
    # nor for the currency of the product, which says where to look (BUG-685)
    ("POST", "/api/v1/competitors/match/search", {"json": {"product_name": "Serum", "product_id": str(PRODUCT)}}),
    ("POST", "/api/v1/competitors/match/product", {"json": {"product_id": str(PRODUCT)}}),
    ("POST", "/api/v1/competitors/match/bulk", {"json": {"product_ids": [str(PRODUCT), str(UNLINKED)]}}),
    ("POST", "/api/v1/competitors/products/{competitor_product_id}/scrape", {}),
    ("GET", "/api/v1/diagnostic/integration-health", {}),
    ("GET", "/api/v1/diagnostic/product/{product_id}/push-status", {}),
    ("GET", "/api/v1/integrations/{integration_id}/health", {}),
    (
        "POST",
        "/api/v1/products/{product_id}/link",
        {"json": {"integration_id": str(WOO), "external_product_id": "77", "external_variant_id": "79"}},
    ),
    ("PATCH", "/api/v1/integrations/{integration_id}", {"json": KEYS}),
    ("DELETE", "/api/v1/integrations/{integration_id}", {}),
    (
        "POST",
        "/api/v1/integrations/{integration_id}/links",
        {"json": {"product_id": str(UNLINKED), "external_product_id": "77"}},
    ),
    ("POST", "/api/v1/integrations/woocommerce/connect", {"json": {"store_url": NEW_STORE, **KEYS}}),
    ("GET", "/api/v1/integrations/oauth/callback", {}),
    ("POST", "/api/v1/integrations/{integration_id}/claim", {}),
    ("POST", "/api/v1/webhooks/{integration_id}/register", {}),
    ("DELETE", "/api/v1/webhooks/{integration_id}/unregister", {}),
    (
        "POST",
        "/api/v1/webhooks/woocommerce/{integration_id}",
        delivery(A_VARIATION, SECRET, **{"X-WC-Webhook-Signature": "", "X-WC-Webhook-Topic": "product.updated"}),
    ),
    (
        "POST",
        "/api/v1/webhooks/shopify/{integration_id}",
        delivery({"id": 77}, CLIENT_SECRET, **{"X-Shopify-Hmac-Sha256": "", "X-Shopify-Topic": "products/update"}),
    ),
    ("GET", RECOMMENDATIONS + "/diagnose/{product_id}", {}),
    ("POST", RECOMMENDATIONS + "/generate/{product_id}", {}),
    ("POST", RECOMMENDATIONS + "/generate-all", {}),
    ("POST", BILLING + "/subscribe", {"json": {"tier": "professional"}}),
    ("POST", BILLING + "/change-plan", {"json": {"new_tier": "professional"}}),
    ("POST", BILLING + "/verify", {"json": {"charge_id": "200"}}),
    ("GET", BILLING + "/callback", {}),
    ("GET", BILLING + "/status", {}),
    ("POST", BILLING + "/cancel", {"json": {}}),
    (
        "POST",
        BILLING + "/webhook/subscriptions-update",
        delivery(
            {"app_subscription": {"admin_graphql_api_id": NEW_CHARGE, "status": "ACTIVE"}},
            CLIENT_SECRET,
            **{"X-Shopify-Hmac-Sha256": "", "X-Shopify-Shop-Domain": SHOP},
        ),
    ),
    ("GET", "/api/v1/payments/wallet", {}),
    ("PUT", "/api/v1/payments/wallet", {"json": {"bsv_wallet_address": WALLET}}),
    ("GET", "/api/v1/payments/balance/{address}", {}),
    ("POST", "/api/v1/payments/{payment_id}/confirm", {"json": {"transaction_hash": TX}}),
    ("DELETE", "/api/v1/users/me", {}),
    ("POST", "/api/v1/users/me/email-confirmation", {}),
    ("PATCH", "/api/v1/users/{user_id}/deactivate", {}),
    ("POST", "/api/v1/audit/retrospective/email", {"json": {"to_email": "prospect@example.com"}}),
]

# What SHOP is asked when the account has a second shop: also whether it knows the plan's charge
# (BUG-825, BUG-980). With the number of questions and changes that makes.
WITH_TWO_SHOPS = [
    ("POST", BILLING + "/subscribe", {"json": {"tier": "professional", "shop_domain": SHOP}}, 2),
    ("POST", BILLING + "/change-plan", {"json": {"new_tier": "professional", "shop_domain": SHOP}}, 2),
    ("GET", BILLING + "/status", {"params": {"shop_domain": SHOP}}, 2),
    ("POST", BILLING + "/cancel", {"json": {"shop_domain": SHOP}}, 3),
]

# Every request that changes a price or a product at the stores, which it does under a lock.
PUSHES = [
    ("POST", "/api/v1/products/{product_id}/sync", {}),
    ("POST", "/api/v1/products/sync/bulk", {}),
    ("POST", "/api/v1/integrations/{integration_id}/push-price", {"json": {"product_link_id": "", "new_price": "41"}}),
    ("POST", PENDING_PRICES, {}),
    ("POST", RECOMMENDATIONS + "/{recommendation_id}/approve", {}),
    ("POST", RECOMMENDATIONS + "/{recommendation_id}/apply", {}),
    ("POST", RECOMMENDATIONS + "/process-auto-approvals", {}),
]

TO_WOO = {"json": {"integration_id": str(WOO)}}

# What the source of a handler names when it asks something outside other than an AI model.
_ASKS_OUTSIDE = re.compile(
    r"\b(find_competitors|read_page|_get_live_external_price_for_link|get_access_token|verify_credentials"
    r"|_check_saved_credentials"
    r"|register_webhooks|unregister_webhooks|register_if_active|sync_single_product|push_all_pending_prices"
    r"|ShopifyBillingService|_activate_an_approved_charge|get_mnee_service|clean_up_stores|send_audit_pdf"
    r"|PriceSyncService|generate_recommendation\w*|push_product_to_store|bulk_push_products|store_turn"
    r"|auto_approve_and_apply|apply_price|process_auto_approvals|confirm_payment|exchange_code"
    r"|send_confirmation_email|read_item_prices|link_existing_product)\("
)


# ---------------------------------------------------------------------------
# What is outside, and a merchant
# ---------------------------------------------------------------------------


def subscription(charge, name):
    return {"id": charge, "name": name, "status": "ACTIVE", "test": True, "trialDays": 0, "lineItems": []}


# One answer for every question: a GraphQL client reads the field it has asked for.
SHOPIFY_ANSWER = {
    "shop": {"name": "A shop", "currencyCode": "USD"},
    "product": None,
    "currentAppInstallation": {
        "activeSubscriptions": [
            subscription(CHARGE, "ActualPrice Starter"),
            subscription(NEW_CHARGE, "ActualPrice Professional"),
        ]
    },
    "node": None,  # it knows no charge by its id
    "appSubscriptionCreate": {
        "appSubscription": subscription("gid://shopify/AppSubscription/300", "ActualPrice Professional"),
        "confirmationUrl": f"https://{SHOP}/admin/charges/300/confirm",
        "userErrors": [],
    },
    "appSubscriptionCancel": {"appSubscription": {"id": CHARGE, "status": "CANCELLED"}, "userErrors": []},
    "webhookSubscriptionCreate": {
        "webhookSubscription": {"id": "gid://shopify/WebhookSubscription/1"},
        "userErrors": [],
    },
}
NEW_TOKENS = {
    "access_token": "shpat_new",
    "scope": "read_products,write_products",
    "expires_in": 3600,
    "refresh_token": "shprt_new",
    "refresh_token_expires_in": 7776000,
}


class Outside:
    """
    The stores, which do what they are asked, and every other website. A contact notes how many
    connections are out of the pool, not counting the one that Shopify's token endpoint is asked with
    (the lock of the shop), and waits until `answers` is set.
    """

    def __init__(self, pool):
        self._pool = pool
        self.contacts: list[tuple[str, int]] = []  # in order: with whom, and the connections out of the pool
        self.answers = asyncio.Event()
        self.answers.set()
        self.created: list[dict] = []  # what WooCommerce was asked to create
        self._product = dict(WOO_PRODUCT)

    @property
    def store_price(self) -> str:
        """What the WooCommerce store asks for its product."""
        return self._product["price"]

    async def ask(self, request: httpx.Request) -> httpx.Response:
        for_tokens = request.url.path == "/admin/oauth/access_token"
        self.contacts.append((f"{request.method} {request.url}", self._pool.checkedout() - for_tokens))
        await self.answers.wait()
        if for_tokens:
            return httpx.Response(200, json=NEW_TOKENS)
        if request.url.host == SHOP:
            return httpx.Response(200, json={"data": SHOPIFY_ANSWER})
        if request.url.host == "api.etherscan.io":
            return httpx.Response(200, json=self._etherscan(request.url.params["action"]))
        if request.url.path == "/v2/balance":
            return httpx.Response(200, json=[{"address": WALLET, "amt": 100000, "precised": 1}])
        if "/wp-json/" in request.url.path:
            return self._woocommerce(request.method, request.url.path.partition("/wc/v3")[2], request.content)
        return httpx.Response(200, html='<html><span class="price">$36.00</span></html>')

    def _etherscan(self, action: str) -> dict:
        """TX has paid PAYMENT, a minute ago."""
        if action == "eth_getTransactionReceipt":
            return receipt()
        if action == "eth_blockNumber":
            return {"jsonrpc": "2.0", "id": 1, "result": hex(BLOCK + 12)}
        return {"jsonrpc": "2.0", "id": 1, "result": {"timestamp": hex(int(time.time()) - 60)}}

    def _woocommerce(self, method: str, path: str, sent: bytes) -> httpx.Response:
        if method == "POST":
            self.created.append(json.loads(sent))
            return httpx.Response(201, json={**WOO_PRODUCT, **self.created[-1], "id": 78})
        if path == "/products/77":
            if sent:  # a new price
                self._product["price"] = self._product["regular_price"] = json.loads(sent)["regular_price"]
            return httpx.Response(200, json=self._product)
        if path == "/products/77/variations/79":
            return httpx.Response(200, json={**WOO_PRODUCT, "id": 79})
        return httpx.Response(200, json=[], headers={"X-WP-TotalPages": "1"})


@pytest.fixture
def outside(engine, network, settings, monkeypatch):
    stand_in = Outside(engine.pool)
    monkeypatch.setattr(network, "_answer", stand_in.ask)

    hosts = {"store.example", "new-store.example", "acme.example", "html.duckduckgo.com"}
    for host in hosts:
        network.resolve(host)

    def lookup(host, *args, **kwargs):  # a store that is about to be connected is only looked up at first
        if host in hosts:
            stand_in.contacts.append((host, engine.pool.checkedout()))
        return network.getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    # A search that has been answered is not asked again, and the wallet's client is kept once it has been made.
    importlib.import_module("services.competitor_matching.service").competitor_matching_service.clear_cache()
    monkeypatch.setattr(importlib.import_module("services.payment.mnee_service"), "_service_instance", None)
    monkeypatch.setattr(settings, "MNEE_API_KEY", "test-mnee-key", raising=False)
    ethereum = importlib.import_module("services.payment.eth_service").ethereum_payment_service
    monkeypatch.setattr(ethereum, "_client", None)
    monkeypatch.setattr(ethereum, "api_key", KEY)
    monkeypatch.setattr(settings, "SSP_ETH_WALLET_ADDRESS", SSP_ETH_ADDRESS)
    monkeypatch.setattr(settings, "SENDGRID_API_KEY", "test-sendgrid-key")
    monkeypatch.setattr(settings, "SENDGRID_FROM_EMAIL", "audit@actualprice.example")
    # An audit with something in it, which takes a longer history than the merchant below has.
    audit = importlib.import_module("api.v1.routes.audit_email")
    amounts = {"total_estimated_impact": Decimal(100), "currency": None}
    summary = SimpleNamespace(total_products_analyzed=1, assumed_daily_units=5, **amounts)
    generate = AsyncMock(return_value=SimpleNamespace(summary=summary))
    monkeypatch.setattr(audit.RetrospectiveAuditService, "generate_audit", generate)
    monkeypatch.setattr(audit, "generate_audit_pdf", lambda _audit: b"%PDF-1.7")
    return stand_in


@pytest.fixture
def signed_by_shopify(signed):
    """conftest's `signed`: the parameters of a redirect with the hmac Shopify adds."""
    return signed


@pytest_asyncio.fixture
async def merchant(engine, tables, account, api, signed_by_shopify):
    """
    An administrator's account with a WooCommerce store (WOO), which has PRODUCT and its price of
    yesterday, and a Shopify shop (SHOPIFY), whose token has to be renewed and which bills a plan.
    sends(method, path, sent) -> the answer to one of the requests above; change(table, id, **fields).
    """
    own = await account()
    encrypt = importlib.import_module("core.encryption").encrypt_token
    recommendations = importlib.import_module("models.price_recommendation")
    now = datetime.now(UTC)

    def shopify(id_, owner, **fields):
        return tables.Integration(
            id=id_,
            user_id=owner,
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url=SHOP,
            access_token_encrypted=encrypt("shpat_old"),
            refresh_token_encrypted=encrypt("shprt_old"),
            token_expires_at=now - timedelta(hours=1),
            scopes=["read_products", "write_products"],
            **fields,
        )

    def recommendation(id_, status):
        return recommendations.PriceRecommendation(
            id=id_,
            user_id=own.id,
            product_id=PRODUCT,
            current_price=Decimal(40),
            recommended_price=Decimal(41),
            change_percent=Decimal("2.5"),
            confidence_score=Decimal("0.9"),
            reasoning="A rule says so",
            factors={},
            status=status,
            valid_until=now + timedelta(days=1),
        )

    competitor = importlib.import_module("models.competitor").Competitor(user_id=own.id, name="Acme")
    link = tables.ProductIntegrationLink(
        product_id=PRODUCT, integration_id=WOO, external_product_id="77", external_price=35.0
    )
    pricing = importlib.import_module("models.pricing_settings").PricingSettings(
        user_id=own.id, auto_approve_enabled=False, global_cooldown_hours=0
    )
    status = recommendations.RecommendationStatus
    sessions = importlib.import_module("db.session").async_session
    async with sessions() as db:
        user = await db.get(tables.User, own.id)
        user.role = "ADMIN"
        user.bsv_wallet_address = WALLET
        db.add_all(
            [
                tables.Product(id=PRODUCT, user_id=own.id, name="Serum", sku="S-1", current_price=Decimal(40)),
                tables.Product(id=UNLINKED, user_id=own.id, name="Cream", sku="S-2", current_price=Decimal(20)),
                tables.Integration(
                    id=WOO,
                    user_id=own.id,
                    platform=tables.EcommercePlatform.WOOCOMMERCE,
                    store_url=STORE,
                    access_token_encrypted=encrypt(":".join(KEYS.values())),
                    webhook_secret_encrypted=encrypt(SECRET),
                    webhook_ids=["5"],
                ),
                shopify(
                    SHOPIFY,
                    own.id,
                    oauth_state="a-state",
                    settings={"pending_shopify_subscription_id": NEW_CHARGE, "pending_tier": "professional"},
                ),
                tables.Subscription(id=PLAN, user_id=own.id, tier="starter", status="active", shopify_charge_id=CHARGE),
                pricing,
                competitor,
            ]
        )
        await db.flush()
        db.add_all(
            [
                link,
                importlib.import_module("models.competitor_product").CompetitorProduct(
                    id=OFFER,
                    product_id=PRODUCT,
                    competitor_id=competitor.id,
                    competitor_product_name="Acme Serum",
                    competitor_product_url="https://acme.example/serum",
                    current_price=Decimal(36),
                    currency="USD",
                    last_price_update=now,
                ),
            ]
        )
        await db.commit()

    async def change(table, id_, **fields):
        async with sessions() as db:
            row = await db.get(table, id_)
            for name, value in fields.items():
                setattr(row, name, value)
            await db.commit()

    async def add(row):
        async with sessions() as db:
            db.add(row)
            await db.commit()

    async def sends(method, path, sent):
        sent = {"headers": own.headers, **sent}
        ids = {
            "product_id": PRODUCT,
            "competitor_product_id": OFFER,
            "integration_id": WOO,
            "user_id": own.id,
            "address": WALLET,
            "recommendation_id": PENDING,
            "payment_id": PAYMENT,
        }
        if path.endswith("/webhooks/shopify/{integration_id}"):
            ids["integration_id"] = SHOPIFY
        elif path.endswith("/claim"):
            await add(shopify(UNCLAIMED, None))
            ids["integration_id"] = UNCLAIMED
        elif path.endswith("/products/{product_id}/sync"):
            ids["product_id"] = UNLINKED
        elif path.endswith("/links"):  # nothing is linked to the item yet
            await change(tables.ProductIntegrationLink, link.id, external_product_id="76")
        elif path.endswith("/oauth/callback"):
            params = {"code": "a-code", "shop": SHOP, "state": "a-state", "timestamp": str(int(time.time()))}
            sent["params"] = signed_by_shopify(params)
        elif path == BILLING + "/callback":
            state = importlib.import_module("services.integration.shopify_billing").make_billing_return_state
            sent["params"] = {"charge_id": "200", "shop": SHOP, "state": state(own.id, SHOP)}
        elif path.endswith("/users/me"):
            hashed = importlib.import_module("core.security").hash_password("the-password")
            await change(tables.User, own.id, hashed_password=hashed)
            sent["json"] = {"current_password": "the-password"}
        elif path.endswith("/deactivate"):  # somebody else, who has the stores now
            ids["user_id"] = (await account()).id
            await change(tables.Integration, WOO, user_id=ids["user_id"])
            await change(tables.Integration, SHOPIFY, user_id=ids["user_id"])
        elif path.endswith("/confirm"):
            await add(
                importlib.import_module("models.payment").Payment(
                    id=PAYMENT,
                    user_id=own.id,
                    amount="29",
                    amount_raw=STARTER_PRICE,
                    payment_type="subscription",
                    metadata_json=json.dumps({"tier": "starter", "billing_cycle": "monthly", "network": "ethereum"}),
                )
            )
        elif path.endswith("/push-status"):  # a store whose token has to be renewed has the product too
            await add(
                tables.ProductIntegrationLink(product_id=PRODUCT, integration_id=SHOPIFY, external_product_id="1")
            )
        elif path.endswith("/push-price"):
            sent["json"] = {**sent["json"], "product_link_id": str(link.id)}
        elif path.endswith("/apply"):
            ids["recommendation_id"] = APPROVED
            await add(recommendation(APPROVED, status.APPROVED))
        elif path.endswith(("/approve", "/process-auto-approvals")):
            await add(recommendation(PENDING, status.PENDING))
            automatic = {"auto_approve_enabled": True, "blackout_hours_start": None, "blackout_hours_end": None}
            await change(type(pricing), pricing.id, **automatic)
            await change(tables.Product, PRODUCT, auto_pricing_enabled=True)
        return await api.request(method, path.format(**ids), **sent)

    return SimpleNamespace(id=own.id, headers=own.headers, sends=sends, change=change)


# ---------------------------------------------------------------------------
# The tests
# ---------------------------------------------------------------------------


async def test_the_webhooks_of_a_store_disconnected_meanwhile_go_without_a_connection(
    engine, merchant, outside, tables
):
    outside.answers.clear()
    request = asyncio.create_task(merchant.sends("POST", "/api/v1/webhooks/{integration_id}/register", {}))
    async with asyncio.timeout(60):
        while not any("https://" in where for where, _ in outside.contacts):  # its name is looked up first
            await asyncio.sleep(0.01)
    await merchant.change(tables.Integration, WOO, status=tables.IntegrationStatus.DISCONNECTED)
    outside.answers.set()

    await request

    assert "DELETE https://store.example/wp-json/wc/v3/webhooks/78?force=true" in dict(outside.contacts)
    assert [contact for contact in outside.contacts if contact[1]] == []


def test_every_route_that_asks_outside_is_in_a_list(production):
    """
    A new one: end its transaction before it waits (await db.commit(), or
    core.deps.get_user_and_release_connection) and add it to WAITS, or add it to PUSHES when it
    needs its lock.
    """
    found = {
        (method, route.path)
        for route in production.routes
        if isinstance(route, APIRoute) and _ASKS_OUTSIDE.search(inspect.getsource(route.endpoint))
        for method in route.methods
    }

    assert found == {(method, path) for method, path, _ in WAITS + PUSHES}


def names(requests):
    return [f"{method} {path[8:]}" for method, path, _ in requests]


@pytest.mark.parametrize(("method", "path", "sent"), WAITS, ids=names(WAITS))
async def test_no_connection_is_held_while_something_outside_is_asked(method, path, sent, engine, merchant, outside):
    response = await merchant.sends(method, path, sent)

    assert response.status_code < 400, response.text
    assert outside.contacts, f"nothing outside was asked: {response.text}"
    assert [contact for contact in outside.contacts if contact[1]] == []
    assert engine.pool.checkedout() == 0


@pytest.mark.parametrize(
    ("method", "path", "sent", "asked"), WITH_TWO_SHOPS, ids=names(case[:3] for case in WITH_TWO_SHOPS)
)
async def test_nor_while_a_shop_is_asked_whether_the_plan_is_billed_on_it(
    method, path, sent, asked, engine, merchant, outside, tables, monkeypatch
):
    """The other store is a Shopify shop, too, which the plan may be billed on. SHOP knows the charge."""
    platform = tables.EcommercePlatform.SHOPIFY
    await merchant.change(tables.Integration, WOO, platform=platform, store_url="another-shop.myshopify.com")
    await merchant.change(tables.Subscription, PLAN, shopify_charge_id=OLD_CHARGE)
    monkeypatch.setitem(SHOPIFY_ANSWER, "node", subscription(OLD_CHARGE, "ActualPrice Starter"))

    response = await merchant.sends(method, path, sent)

    assert response.status_code == 200, response.text
    assert sum(where.endswith("/graphql.json") for where, _ in outside.contacts) == asked, outside.contacts
    assert [contact for contact in outside.contacts if contact[1]] == []
    assert engine.pool.checkedout() == 0


async def test_nor_while_the_other_shop_is_asked(engine, merchant, outside, tables):
    """SHOP does not know the plan's charge. The other shop's answer cannot be read, so it may be the one."""
    platform = tables.EcommercePlatform.SHOPIFY
    await merchant.change(tables.Integration, WOO, platform=platform, store_url="another-shop.myshopify.com")
    await merchant.change(tables.Subscription, PLAN, shopify_charge_id=OLD_CHARGE)

    response = await merchant.sends("GET", BILLING + "/status", {"params": {"shop_domain": SHOP}})

    assert response.json()["paying_store"] == "another-shop.myshopify.com", response.text
    assert any(where.startswith("POST https://another-shop.myshopify.com/") for where, _ in outside.contacts)
    assert [contact for contact in outside.contacts if contact[1]] == []
    assert engine.pool.checkedout() == 0


class Turns(asyncio.Semaphore):
    """The turns, all of them taken. `asked`: a push has come for one."""

    def __init__(self):
        super().__init__(0)
        self.asked = asyncio.Event()

    async def acquire(self):
        self.asked.set()
        return await super().acquire()

    async def let_wait(self, request):
        """The request as a task, once it waits for its turn."""
        push = asyncio.create_task(request)
        asked = asyncio.create_task(self.asked.wait())
        await asyncio.wait({push, asked}, return_when=asyncio.FIRST_COMPLETED)
        assert not push.done(), f"answered without a turn: {push.result().text}"
        return push


@pytest_asyncio.fixture
async def turns(production, monkeypatch):
    """The turns of this test's event loop. release() gives the first push that waits its turn."""
    taken = Turns()
    monkeypatch.setitem(
        importlib.import_module("services.integration.store_turns")._turns, asyncio.get_running_loop(), taken
    )
    return taken


@pytest.mark.parametrize(("method", "path", "sent"), PUSHES, ids=names(PUSHES))
async def test_a_push_waits_for_its_turn_without_a_connection(method, path, sent, engine, merchant, outside, turns):
    push = await turns.let_wait(merchant.sends(method, path, sent))
    assert engine.pool.checkedout() == 0
    assert outside.contacts == []

    turns.release()
    response = await push

    assert response.status_code == 200, response.text
    assert {out for _, out in outside.contacts} == {1}  # its own, for its locks
    assert engine.pool.checkedout() == 0
    assert not turns.locked()  # given back


async def _delete_the_product(tables):
    async with importlib.import_module("db.session").async_session() as db:
        await db.delete(await db.get(tables.Product, UNLINKED))
        await db.commit()


@pytest.mark.parametrize("gone", ["PRODUCT_NOT_FOUND", "INTEGRATION_NOT_ACTIVE"])
async def test_nothing_is_pushed_when_the_product_or_the_store_is_gone_by_its_turn(
    gone, merchant, outside, tables, turns
):
    push = await turns.let_wait(merchant.sends("POST", "/api/v1/products/{product_id}/sync", TO_WOO))
    if gone == "PRODUCT_NOT_FOUND":
        await _delete_the_product(tables)
    else:
        await merchant.change(tables.Integration, WOO, status=tables.IntegrationStatus.DISCONNECTED)
    turns.release()
    [result] = (await push).json()["results"]

    assert (result["success"], result["error_code"]) == (False, gone)
    assert outside.contacts == []


async def test_a_product_is_pushed_as_it_is_stored_when_its_turn_comes(merchant, outside, tables, turns):
    push = await turns.let_wait(merchant.sends("POST", "/api/v1/products/{product_id}/sync", TO_WOO))
    await merchant.change(tables.Product, UNLINKED, name="Night Cream", current_price=Decimal(25))
    turns.release()
    [result] = (await push).json()["results"]

    assert result["success"] is True, result
    [created] = outside.created
    assert (created["name"], Decimal(created["regular_price"])) == ("Night Cream", 25)


async def test_the_pending_prices_are_read_again_when_their_turn_comes(merchant, outside, tables, turns):
    """BUG-1005: the store got the price that the product had when the request came."""
    push = await turns.let_wait(merchant.sends("POST", PENDING_PRICES, {}))
    await merchant.change(tables.Product, PRODUCT, current_price=Decimal(43))
    turns.release()
    answer = (await push).json()

    assert (answer["pushed"], answer["failed"], answer["skipped"]) == (1, 0, 0)
    assert Decimal(outside.store_price) == 43


async def test_a_rejection_stands_that_was_made_while_an_automatic_apply_waited(merchant, outside, turns):
    recommendations = importlib.import_module("models.price_recommendation")
    rejected = recommendations.RecommendationStatus.REJECTED
    push = await turns.let_wait(merchant.sends("POST", RECOMMENDATIONS + "/process-auto-approvals", {}))
    out_of_date = datetime.now(UTC) - timedelta(minutes=1)
    await merchant.change(recommendations.PriceRecommendation, PENDING, status=rejected, valid_until=out_of_date)
    turns.release()
    await push

    async with importlib.import_module("db.session").async_session() as db:
        assert (await db.get(recommendations.PriceRecommendation, PENDING)).status == rejected
    assert outside.contacts == []


async def test_open_pushes_leave_connections_to_other_requests(api, engine, account, merchant, outside, tables):
    connections = engine.pool.size() + engine.pool._max_overflow
    turns = importlib.import_module("services.integration.store_turns").STORE_TURNS
    someone_else = await account()
    products = [
        tables.Product(user_id=merchant.id, name=f"Serum {n}", sku=f"M-{n}", current_price=Decimal(40))
        for n in range(connections + 1)
    ]
    async with importlib.import_module("db.session").async_session() as db:
        db.add_all(products)
        await db.commit()
    outside.answers.clear()  # the store takes its time over every push until the end of the test
    pushes = [
        asyncio.create_task(
            api.post(
                f"/api/v1/products/{product.id}/sync",
                headers=merchant.headers,
                json={"integration_id": str(WOO)},
            )
        )
        for product in products
    ]

    def at_the_store():
        return sum("https://" in where for where, _ in outside.contacts)

    try:
        async with asyncio.timeout(60):
            while not at_the_store() == engine.pool.checkedout() == turns:
                await asyncio.sleep(0.02)

        response = await api.get("/api/v1/auth/me", headers=someone_else.headers)
    finally:
        outside.answers.set()
        answers = await asyncio.gather(*pushes)

    assert response.status_code == 200, response.text
    assert [answer.json()["results"][0]["success"] for answer in answers] == [True] * len(pushes)


# ---------------------------------------------------------------------------
# The turns (services/integration/store_turns.py)
# ---------------------------------------------------------------------------


@pytest.fixture
def store_turns(real_application_modules):
    return importlib.import_module("services.integration.store_turns")


async def test_a_turn_is_given_back_after_an_error_and_after_a_cancellation(store_turns):
    db = AsyncMock()

    async def push(inside):
        async with store_turns.store_turn(db):
            await inside()

    async def fails():
        raise RuntimeError("the store")

    for _ in range(store_turns.STORE_TURNS + 1):
        with pytest.raises(RuntimeError, match="the store"):
            await push(fails)
        cancelled = asyncio.create_task(push(asyncio.Event().wait))
        await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled

    await asyncio.wait_for(push(AsyncMock()), 1)
    db.commit.assert_not_awaited()  # nobody had to wait, so nobody's transaction was ended


async def test_a_push_that_gives_up_waiting_takes_no_turn(store_turns):
    db, go_on = AsyncMock(), asyncio.Event()

    async def push():
        async with store_turns.store_turn(db):
            await go_on.wait()

    running = [asyncio.create_task(push()) for _ in range(store_turns.STORE_TURNS)]
    await asyncio.sleep(0)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(push(), 0.05)
    db.commit.assert_awaited_once()  # its connection went back before it waited
    go_on.set()
    await asyncio.gather(*running)

    await asyncio.wait_for(asyncio.gather(*(push() for _ in range(store_turns.STORE_TURNS))), 1)


def test_each_event_loop_has_its_own_turns(store_turns):
    """A Celery task runs in a loop of its own: a semaphore that another loop has waited on raises there."""

    async def more_pushes_than_turns():
        async def push():
            async with store_turns.store_turn(AsyncMock()):
                await asyncio.sleep(0)

        await asyncio.gather(*(push() for _ in range(store_turns.STORE_TURNS * 2)))

    for _ in range(2):
        asyncio.run(more_pushes_than_turns())
