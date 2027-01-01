"""
A WooCommerce store's product webhooks are signed with a secret this app knows (BUG-640).

WooCommerce signs a delivery with its webhook's own secret. The registration sent none, so
WooCommerce made a random one, which no answer of its API shows, and nothing here stored one:
POST /api/v1/webhooks/woocommerce/{integration_id} compared every delivery with the store's API
consumer secret and answered 401. No product change ever arrived, and after six refusals in a row
WooCommerce disabled the webhook. Connecting the store again added three more of them.

Now the registration service makes one random secret per integration, stores it (encrypted) before
the store hears of it, and sends it with each webhook. Registering again reuses the store's webhooks
for this integration's address: it gives them the secret, sets them active again and deletes
duplicates. It runs when a store is connected, and since the same day when one is resumed or gets
new keys (PATCH /integrations/{id}). A delivery for a store that is paused is answered 200 and
changes nothing: the 400 it got made WooCommerce disable the webhook and Shopify delete its
subscription, and nothing registered them again when the store was active once more. One for a store
in error is processed (test_product_webhooks.py).

`WooStore` below keeps webhooks as WooCommerce's REST API does (class-wc-rest-webhooks-controller.php
and class-wc-webhook.php, read on 2026-12-23). The routes, the services, the HTTP client and the
database (SQLite) are real; the network is replaced (conftest.py here).
"""

import asyncio
import base64
import hashlib
import hmac
import importlib
import json
import secrets
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import FastAPI
from slowapi.errors import RateLimitExceeded
from sqlmodel import select

from .conftest import BACKEND_URL

pytestmark = pytest.mark.timeout(300)

STORE = "https://shop.example"
API = f"{STORE}/wp-json/wc/v3"
CONSUMER_SECRET = "cs_0123456789"
KEYS = {"consumer_key": "ck_0123456789", "consumer_secret": CONSUMER_SECRET}
CREDENTIALS = f"{KEYS['consumer_key']}:{CONSUMER_SECRET}"
CONNECT = "/api/v1/integrations/woocommerce/connect"
KEY_CHECK = ("GET", f"{API}/products?per_page=1")
WRITE_CHECK = ("POST", f"{API}/products/batch")  # may the keys write (BUG-1120)
LIST = ("GET", f"{API}/webhooks?per_page=100&page=1")
CREATE = ("POST", f"{API}/webhooks")
RECONNECT = "Stored credentials are invalid. Please reconnect your integration."
TOPICS = ["product.created", "product.updated", "product.deleted", "product.restored"]
ACTIONS = ("create", "update", "delete", "update")  # what each one does to the product

# The class itself, kept before `network` replaces httpx.AsyncClient (as conftest.py does).
_REAL_ASYNC_CLIENT = httpx.AsyncClient


def encryption():
    return importlib.import_module("core.encryption")


def signature(body: bytes, secret: str) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


class WooStore:
    """
    The webhooks of one WooCommerce store.

    - A webhook created without a secret gets a random one, and no answer shows any secret.
    - The list is the newest first, `per_page` at most 100, X-WP-TotalPages in the headers, every
      status unless one is asked for.
    - A delivery is signed with the webhook's secret. An answer from 200 to 302 is a success and
      ends the count of failures; a failure when more than five came before it disables the webhook.
      Nothing is sent again.
    """

    def __init__(self, network):
        self.network = network
        self.webhooks: dict[int, dict] = {}
        self.next_id = 70
        self.counts_its_pages = True  # sends X-WP-TotalPages
        self.app = None  # the client deliveries are posted with
        network.resolve("shop.example")
        network.answer(*KEY_CHECK, httpx.Response(200, json=[]))
        network.answer(*WRITE_CHECK, httpx.Response(200, json=[]))
        for page in range(1, 12):
            network.answer("GET", f"{API}/webhooks?per_page=100&page={page}", self._list)
        network.answer(*CREATE, self._create)

    # -- what the store holds ----------------------------------------------
    def add(self, topic: str, delivery_url: str, secret: str | None = None, status: str = "active") -> int:
        webhook_id = self.next_id
        self.next_id += 1
        self.webhooks[webhook_id] = {
            "id": webhook_id,
            "topic": topic,
            "delivery_url": delivery_url,
            "status": status,
            "secret": secret or secrets.token_hex(25),
            "failures": 0,
        }
        self.network.answer("PUT", f"{API}/webhooks/{webhook_id}", self._update)
        self.network.answer("DELETE", f"{API}/webhooks/{webhook_id}?force=true", self._delete)
        return webhook_id

    def sent_to(self, integration_id) -> dict[str, list[int]]:
        """topic -> the ids of the webhooks sent to the integration's own address."""
        found: dict[str, list[int]] = {}
        for webhook in self.webhooks.values():
            if webhook["delivery_url"] == address_of(integration_id):
                found.setdefault(webhook["topic"], []).append(webhook["id"])
        return found

    @property
    def secrets(self) -> set[str]:
        return {webhook["secret"] for webhook in self.webhooks.values()}

    # -- its REST API --------------------------------------------------------
    @staticmethod
    def _shown(webhook: dict) -> dict:
        return {name: value for name, value in webhook.items() if name not in ("secret", "failures")}

    def _list(self, request):
        per_page, page = (int(request.url.params[name]) for name in ("per_page", "page"))
        newest_first = sorted(self.webhooks.values(), key=lambda webhook: -webhook["id"])
        pages = max(1, -(-len(newest_first) // per_page))
        items = [self._shown(webhook) for webhook in newest_first[(page - 1) * per_page : page * per_page]]
        return httpx.Response(200, json=items, headers={"X-WP-TotalPages": str(pages)} if self.counts_its_pages else {})

    def _create(self, request):
        asked = json.loads(request.content)
        webhook_id = self.add(asked["topic"], asked["delivery_url"], asked.get("secret"), asked["status"])
        return httpx.Response(201, json=self._shown(self.webhooks[webhook_id]))

    def _update(self, request):
        webhook = self.webhooks.get(int(request.url.path.rsplit("/", 1)[-1]))
        if webhook is None:
            return httpx.Response(404, json={"code": "woocommerce_rest_shop_webhook_invalid_id"})
        asked = json.loads(request.content)
        if asked.get("secret"):
            webhook["secret"] = asked["secret"]
        if asked.get("status"):
            webhook["status"] = asked["status"]
        return httpx.Response(200, json=self._shown(webhook))

    def _delete(self, request):
        webhook = self.webhooks.pop(int(request.url.path.rsplit("/", 1)[-1]), None)
        if webhook is None:
            return httpx.Response(404, json={"code": "woocommerce_rest_shop_webhook_invalid_id"})
        return httpx.Response(200, json=self._shown(webhook))

    # -- its deliveries --------------------------------------------------------
    async def change(self, topic: str, product_id: int = 123) -> list[httpx.Response]:
        """A product changes: every active webhook of the topic is delivered; the app's answers."""
        body = json.dumps({"id": product_id}).encode()
        answers = []
        for webhook in [w for w in self.webhooks.values() if w["topic"] == topic and w["status"] == "active"]:
            response = await self.app.post(
                urlsplit(webhook["delivery_url"]).path,
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-WC-Webhook-Topic": topic,
                    "X-WC-Webhook-Signature": signature(body, webhook["secret"]),
                },
            )
            if 200 <= response.status_code < 303:
                webhook["failures"] = 0
            else:
                if webhook["failures"] > 5:
                    webhook["status"] = "disabled"
                webhook["failures"] += 1
            answers.append(response)
        return answers


def address_of(integration_id) -> str:
    return f"{BACKEND_URL}/api/v1/webhooks/woocommerce/{integration_id}"


@pytest.fixture
def merchant(user_id):
    return SimpleNamespace(id=user_id)


@pytest.fixture(scope="module")
def webhooks_route(real_application_modules):
    return importlib.import_module("api.v1.routes.webhooks")


@pytest.fixture(scope="module")
def registration(real_application_modules):
    return importlib.import_module("services.integration.webhook_registration")


@pytest_asyncio.fixture
async def app(network, webhooks_route, routes, make_app, session_factory, merchant, monkeypatch):
    """
    The application as the merchant's browser and the store see it:
    - app.integrations: the integration routes (connect, PATCH), signed in as the merchant;
    - app.webhooks: the webhook routes, for the store's deliveries and POST /webhooks/{id}/register;
    - app.syncs: what the webhook routes asked of SyncService (a stand-in).
    """
    rate_limit = importlib.import_module("core.rate_limit")
    asgi = FastAPI()
    asgi.state.limiter = rate_limit.limiter
    asgi.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    asgi.include_router(webhooks_route.router, prefix="/api/v1")

    async def _get_session():
        async with session_factory() as session:
            yield session

    asgi.dependency_overrides[webhooks_route.get_session] = _get_session
    asgi.dependency_overrides[webhooks_route.get_current_user] = lambda: merchant
    syncs = []

    class RecordingSyncService:
        def __init__(self, db):
            pass

        async def sync_single_product(self, integration_id, external_product_id, action, product=None):
            syncs.append((integration_id, external_product_id, action))

    monkeypatch.setattr(webhooks_route, "SyncService", RecordingSyncService)
    rate_limit.limiter.reset()
    client = _REAL_ASYNC_CLIENT(
        transport=httpx.ASGITransport(app=asgi, raise_app_exceptions=False), base_url=BACKEND_URL
    )
    yield SimpleNamespace(
        integrations=make_app(routes.oauth, routes.crud, session=session_factory, user=merchant),
        webhooks=client,
        syncs=syncs,
        network=network,
    )
    await client.aclose()
    rate_limit.limiter.reset()


@pytest.fixture
def store(app):
    woo = WooStore(app.network)
    woo.app = app.webhooks
    return woo


@pytest.fixture
def row(db, tables):
    """row() -> the merchant's one integration as stored now; row(id) -> that one."""

    async def read(integration_id=None):
        db.expire_all()
        if integration_id is not None:
            return await db.get(tables.Integration, integration_id)
        return (await db.execute(select(tables.Integration))).scalars().one()

    return read


@pytest.fixture
def add_integration(db, tables, user_id):
    """An integration of the merchant as earlier code left it: no webhook secret stored."""

    async def add(status="ACTIVE", **fields):
        values = {
            "platform": tables.EcommercePlatform.WOOCOMMERCE,
            "store_url": STORE,
            "access_token_encrypted": encryption().encrypt_token(CREDENTIALS),
            **fields,
        }
        integration = tables.Integration(user_id=user_id, status=tables.IntegrationStatus[status], **values)
        db.add(integration)
        await db.commit()
        return integration

    return add


@pytest.fixture
def register(registration, session_factory):
    """register(id): WebhookRegistrationService.register_webhooks in a session of its own."""

    async def run(integration_id):
        async with session_factory() as session:
            return await registration.WebhookRegistrationService(session).register_webhooks(integration_id)

    return run


async def connect(app, **body) -> httpx.Response:
    response = await app.integrations.post(CONNECT, json={"store_url": STORE, **KEYS, **body})
    assert response.status_code == 200, response.text
    return response


def stored_secret(integration) -> str:
    return encryption().decrypt_token(integration.webhook_secret_encrypted)


async def assert_deliveries_are_accepted(app, store, integration_id):
    """One webhook per topic, and a change of each kind reaches the sync."""
    assert {topic: len(ids) for topic, ids in store.sent_to(integration_id).items()} == dict.fromkeys(TOPICS, 1)
    app.syncs.clear()
    for topic, action in zip(TOPICS, ACTIONS, strict=True):
        [answer] = await store.change(topic)
        assert (answer.status_code, answer.json().get("action")) == (200, action), answer.text
    assert app.syncs == [(integration_id, "123", action) for action in ACTIONS]


# ---------------------------------------------------------------------------
# A store that is connected now
# ---------------------------------------------------------------------------


class TestAConnectedStore:
    async def test_its_deliveries_are_accepted(self, app, store, row):
        await connect(app)

        integration = await row()
        await assert_deliveries_are_accepted(app, store, integration.id)
        assert sorted(integration.webhook_ids) == sorted(str(webhook_id) for webhook_id in store.webhooks)
        assert app.network.sent == [KEY_CHECK, WRITE_CHECK, LIST, *[CREATE] * len(TOPICS)]

    async def test_the_webhooks_are_named_and_active(self, app, store):
        await connect(app)

        created = [
            json.loads(request.content)
            for request in app.network.requests
            if request.method == "POST" and request.url.path.endswith("/webhooks")
        ]
        assert [(webhook["name"], webhook["topic"], webhook["status"]) for webhook in created] == [
            ("ActualPrice - Created", "product.created", "active"),
            ("ActualPrice - Updated", "product.updated", "active"),
            ("ActualPrice - Deleted", "product.deleted", "active"),
            ("ActualPrice - Restored", "product.restored", "active"),
        ]

    async def test_the_secret_is_the_apps_own_random_and_stored_encrypted(self, app, store, row):
        await connect(app)

        integration = await row()
        [secret] = store.secrets  # the webhooks share it
        assert secret == stored_secret(integration)
        assert len(secret) >= 43  # 32 random bytes
        assert CONSUMER_SECRET not in secret
        assert secret.encode() not in integration.webhook_secret_encrypted
        # WooCommerce decodes HTML entities in a secret before it signs with it.
        assert secret.replace("-", "").replace("_", "").isalnum()

    async def test_each_integration_has_its_own(self, app, store, add_integration, register, row):
        ids = [(await add_integration(store_url=address)).id for address in (STORE, f"{STORE}/")]

        for integration_id in ids:
            await register(integration_id)

        stored = {stored_secret(await row(integration_id)) for integration_id in ids}
        assert len(stored) == 2
        assert store.secrets == stored

    async def test_a_delivery_signed_with_the_consumer_secret_is_refused(self, app, store, row):
        """The secret the route compared with before: whoever holds the store's API keys knows it."""
        await connect(app)
        body = b'{"id": 123}'

        response = await app.webhooks.post(
            f"/api/v1/webhooks/woocommerce/{(await row()).id}",
            content=body,
            headers={
                "X-WC-Webhook-Topic": "product.updated",
                "X-WC-Webhook-Signature": signature(body, CONSUMER_SECRET),
            },
        )

        assert (response.status_code, response.json()["detail"]) == (401, "Invalid webhook signature")
        assert app.syncs == []

    async def test_a_registration_cut_off_after_the_store_took_a_webhook_leaves_one_that_verifies(
        self, app, store, row
    ):
        """The secret is stored before the store hears of it."""

        def take_it_and_break(request):
            store._create(request)
            raise RuntimeError("the process was stopped here")

        app.network.answer(*CREATE, take_it_and_break)

        await connect(app)

        assert (await row()).webhook_ids == []
        [answer] = await store.change("product.created")
        assert answer.status_code == 200, answer.text

    async def test_nothing_logs_the_secret(self, app, store, row, caplog):
        with caplog.at_level("DEBUG"):
            await connect(app)
            await store.change("product.updated")

        secret = stored_secret(await row())
        assert caplog.records
        assert not any(secret in record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# Registering again
# ---------------------------------------------------------------------------


class TestRegisteringAgain:
    async def test_a_store_connected_before_gets_the_topic_added_since(self, app, store, add_integration, register):
        """
        product.restored (2026-12-23): without it a product taken out of the store's trash stayed
        unlinked, for WooCommerce sends no other topic then. The daily registration adds it.
        """
        integration = await add_integration()
        for topic in TOPICS[:3]:
            store.add(topic, address_of(integration.id))

        await register(integration.id)

        await assert_deliveries_are_accepted(app, store, integration.id)

    async def test_keeps_the_stores_webhooks_and_the_secret(self, app, store, add_integration, register, row):
        integration = await add_integration()
        await register(integration.id)
        before = {webhook_id: dict(webhook) for webhook_id, webhook in store.webhooks.items()}
        ids = (await row()).webhook_ids

        results = await register(integration.id)

        assert [result.success for result in results] == [True] * len(TOPICS)
        assert store.webhooks == before
        assert (await row()).webhook_ids == ids

    async def test_repairs_the_webhooks_an_earlier_version_registered(self, app, store, add_integration, register, row):
        """They have a secret of the store's own making, and WooCommerce has disabled some of them."""
        integration = await add_integration()
        old = [store.add(topic, address_of(integration.id)) for topic in TOPICS]
        for _ in range(8):
            assert {answer.status_code for answer in await store.change("product.updated")} <= {401}
        assert store.webhooks[old[1]]["status"] == "disabled"

        results = await register(integration.id)

        assert [(result.topic, result.success, result.webhook_id) for result in results] == [
            (topic, True, str(webhook_id)) for topic, webhook_id in zip(TOPICS, old, strict=True)
        ]
        await assert_deliveries_are_accepted(app, store, integration.id)

    async def test_deletes_the_duplicates_of_earlier_connections(self, app, store, add_integration, register, row):
        integration = await add_integration()
        for _ in range(3):
            for topic in TOPICS:
                store.add(topic, address_of(integration.id))

        await register(integration.id)

        assert len(store.webhooks) == len(TOPICS)
        await assert_deliveries_are_accepted(app, store, integration.id)
        assert sorted((await row()).webhook_ids) == sorted(str(webhook_id) for webhook_id in store.webhooks)

    @pytest.mark.parametrize("statuses", [("paused", "active"), ("paused", "disabled", "active"), ("active", "paused")])
    async def test_of_several_it_keeps_one_that_is_not_paused(self, app, store, add_integration, register, statuses):
        """A merchant can have paused some of the duplicates; what is left has to deliver."""
        integration = await add_integration()
        for status in statuses:
            for topic in TOPICS:
                store.add(topic, address_of(integration.id), status=status)

        await register(integration.id)

        await assert_deliveries_are_accepted(app, store, integration.id)

    async def test_one_the_merchant_paused_gets_the_secret_and_stays_paused(
        self, app, store, add_integration, register, row
    ):
        """Resumed in WooCommerce, its deliveries are accepted at once."""
        integration = await add_integration()
        paused = store.add("product.updated", address_of(integration.id), status="paused")

        results = await register(integration.id)

        assert [result.success for result in results] == [True] * len(TOPICS)
        assert store.webhooks[paused]["status"] == "paused"
        assert str(paused) in (await row()).webhook_ids
        store.webhooks[paused]["status"] = "active"
        await assert_deliveries_are_accepted(app, store, integration.id)

    async def test_leaves_webhooks_of_other_addresses_alone(self, app, store, add_integration, register):
        integration = await add_integration()
        others = [
            store.add("product.updated", "https://another-app.example/hooks/7"),
            store.add("product.updated", address_of(uuid4())),
            store.add("product.updated", address_of(integration.id) + "/"),
            store.add("order.created", address_of(integration.id)),
        ]
        before = {webhook_id: dict(store.webhooks[webhook_id]) for webhook_id in others}

        await register(integration.id)

        assert {webhook_id: store.webhooks[webhook_id] for webhook_id in others} == before
        assert len(store.webhooks) == len(others) + len(TOPICS)

    @pytest.mark.parametrize("counts_its_pages", [True, False])
    async def test_finds_its_webhooks_behind_a_hundred_others(
        self, app, store, add_integration, register, counts_its_pages
    ):
        """Without X-WP-TotalPages too, which some hosts strip: a full page means there may be more."""
        store.counts_its_pages = counts_its_pages
        integration = await add_integration()
        old = [store.add(topic, address_of(integration.id)) for topic in TOPICS]
        for number in range(100):  # newer, so listed first
            store.add("order.created", f"https://another-app.example/hooks/{number}")

        results = await register(integration.id)

        assert [result.webhook_id for result in results] == [str(webhook_id) for webhook_id in old]
        assert app.network.sent[:2] == [LIST, ("GET", f"{API}/webhooks?per_page=100&page=2")]
        assert CREATE not in app.network.sent

    async def test_reads_ten_pages_at_most(self, app, store, add_integration, register):
        integration = await add_integration()
        for number in range(1100):
            store.add("order.created", f"https://another-app.example/hooks/{number}")

        results = await register(integration.id)

        assert [method for method, _url in app.network.sent] == ["GET"] * 10 + ["POST"] * len(TOPICS)
        assert [result.success for result in results] == [True] * len(TOPICS)


# ---------------------------------------------------------------------------
# A store that fails or answers something else
# ---------------------------------------------------------------------------

FAILED_ANSWERS = [
    pytest.param(httpx.Response(403, json={"code": "rest_forbidden"}), "The store returned an error", id="refused"),
    pytest.param(httpx.ConnectError("no route"), "Could not reach the store", id="unreachable"),
    pytest.param(httpx.Response(200, text="<html>"), "The store returned an unexpected answer", id="not-json"),
    pytest.param(httpx.Response(200, json={"id": 1}), "The store returned an unexpected answer", id="not-a-list"),
]


class TestAStoreThatFails:
    @pytest.mark.parametrize(("answer", "error"), FAILED_ANSWERS)
    async def test_a_list_that_cannot_be_read_registers_nothing(
        self, app, store, add_integration, register, row, answer, error
    ):
        """Creating without knowing what is there would add the duplicates again."""
        integration = await add_integration(webhook_ids=["5", "6", "7"])
        app.network.answer(*LIST, answer)

        results = await register(integration.id)

        assert [(result.topic, result.success, result.error) for result in results] == [
            (topic, False, error) for topic in TOPICS
        ]
        assert {method for method, _url in app.network.sent} == {"GET"}
        assert (await row()).webhook_ids == ["5", "6", "7"]

    async def test_one_webhook_that_cannot_be_updated_stops_no_other_and_is_not_forgotten(
        self, app, store, add_integration, register, row
    ):
        """Its id stays stored: disconnecting the store still deletes it."""
        integration = await add_integration()
        old = [store.add(topic, address_of(integration.id)) for topic in TOPICS]
        app.network.answer("PUT", f"{API}/webhooks/{old[0]}", httpx.Response(403, json={"code": "rest_forbidden"}))

        results = await register(integration.id)

        assert [(result.success, result.error) for result in results] == [
            (False, "The store returned an error"),
            *[(True, None)] * 3,
        ]
        assert sorted((await row()).webhook_ids) == sorted(str(webhook_id) for webhook_id in old)

    @pytest.mark.parametrize(
        "body", [{}, {"id": None}, {"id": "seven"}, [], None], ids=["empty", "null-id", "text-id", "list", "null"]
    )
    async def test_an_answer_without_the_webhooks_id_is_a_failure(
        self, app, store, add_integration, register, row, body
    ):
        """str(None) was stored as the webhook's id."""
        integration = await add_integration()
        app.network.answer(*CREATE, httpx.Response(201, json=body))

        results = await register(integration.id)

        assert [(result.success, result.webhook_id, result.error) for result in results] == [
            (False, None, "The store returned an unexpected answer")
        ] * len(TOPICS)
        assert (await row()).webhook_ids == []

    async def test_a_duplicate_that_cannot_be_deleted_changes_nothing_else(
        self, app, store, add_integration, register, row
    ):
        integration = await add_integration()
        kept = [store.add(topic, address_of(integration.id)) for topic in TOPICS]
        duplicate = store.add("product.created", address_of(integration.id))
        app.network.answer("DELETE", f"{API}/webhooks/{duplicate}?force=true", httpx.ConnectError("no route"))

        results = await register(integration.id)

        assert [result.success for result in results] == [True] * len(TOPICS)
        assert (await row()).webhook_ids == [str(webhook_id) for webhook_id in kept]

    @pytest.mark.parametrize("duplicates", [5, 6], ids=["before-the-next-topic", "between-two-duplicates"])
    async def test_one_left_alone_halfway_keeps_the_webhooks_it_has_by_then(
        self, app, store, add_integration, register, row, duplicates
    ):
        """
        The circuit breaker opens after five failed requests. Its error took the ids along, and
        disconnecting the store left those webhooks there.
        """
        integration = await add_integration()
        kept = store.add("product.created", address_of(integration.id))
        for _ in range(duplicates):
            duplicate = store.add("product.created", address_of(integration.id))
            app.network.answer("DELETE", f"{API}/webhooks/{duplicate}?force=true", httpx.ConnectError("no route"))

        results = await register(integration.id)

        assert [(result.success, result.error) for result in results] == [
            (True, None),
            *[(False, "Service temporarily unavailable")] * 3,
        ]
        assert (await row()).webhook_ids == [str(kept)]

    async def test_an_address_that_is_not_allowed_is_refused_before_any_request(
        self, app, store, add_integration, register
    ):
        integration = await add_integration(store_url="http://127.0.0.1")

        results = await register(integration.id)

        assert {result.error for result in results} == {"Store URL is not allowed. Check the store address."}
        assert app.network.sent == []


# ---------------------------------------------------------------------------
# The stored secret
# ---------------------------------------------------------------------------


class TestTheStoredSecret:
    async def test_one_saved_under_another_encryption_key_is_replaced(
        self, app, store, add_integration, register, row, caplog
    ):
        unreadable = Fernet(Fernet.generate_key()).encrypt(b"the-old-secret")
        integration = await add_integration(webhook_secret_encrypted=unreadable)
        for topic in TOPICS:
            store.add(topic, address_of(integration.id), secret="the-old-secret")
        [refused] = await store.change("product.updated")
        assert (refused.status_code, refused.json()["detail"]) == (401, "Webhook secret not configured")

        await register(integration.id)

        assert (await row()).webhook_secret_encrypted != unreadable
        await assert_deliveries_are_accepted(app, store, integration.id)

    async def test_two_registrations_at_once_use_one(
        self, app, store, add_integration, register, registration, row, monkeypatch
    ):
        """Both read the integration before either stored a secret."""
        integration = await add_integration()
        both_have_read_it = asyncio.Barrier(2)
        real = registration.get_access_token

        async def together(*args, **kwargs):
            await both_have_read_it.wait()
            return await real(*args, **kwargs)

        monkeypatch.setattr(registration, "get_access_token", together)

        await asyncio.wait_for(asyncio.gather(register(integration.id), register(integration.id)), timeout=60)

        assert store.secrets == {stored_secret(await row())}

    async def test_a_shopify_integration_gets_none(self, app, add_integration, register, tables, row):
        """
        Shopify signs with the app's client secret, and the Shopify route prefers a stored
        secret to it: one stored here would refuse every delivery.
        """
        shop = "merchant-store.myshopify.com"
        integration = await add_integration(platform=tables.EcommercePlatform.SHOPIFY, store_url=shop)
        created = {
            "webhookSubscriptionCreate": {
                "webhookSubscription": {"id": "gid://shopify/WebhookSubscription/9"},
                "userErrors": [],
            }
        }
        app.network.answer(
            "POST",
            f"https://{shop}/admin/api/2025-10/graphql.json",
            lambda _request: httpx.Response(200, json={"data": created}),
        )

        results = await register(integration.id)

        assert [result.success for result in results] == [True] * 5
        assert (await row()).webhook_secret_encrypted is None


# ---------------------------------------------------------------------------
# POST /webhooks/{id}/register
# ---------------------------------------------------------------------------


class TestTheRegisterRoute:
    async def test_it_repairs_a_store_connected_before(self, app, store, add_integration, row):
        integration = await add_integration()
        old = [store.add(topic, address_of(integration.id), status="disabled") for topic in TOPICS]

        response = await app.webhooks.post(f"/api/v1/webhooks/{integration.id}/register")

        assert (response.status_code, response.json()) == (
            200,
            {
                "status": "completed",
                "registered": len(TOPICS),
                "failed": 0,
                "callback_url": address_of(integration.id),
                "details": [
                    {"topic": topic, "success": True, "webhook_id": str(webhook_id), "error": None}
                    for topic, webhook_id in zip(TOPICS, old, strict=True)
                ],
            },
        )
        await assert_deliveries_are_accepted(app, store, integration.id)
        assert (await row()).webhook_ids == [str(webhook_id) for webhook_id in old]

    @pytest.mark.parametrize("status", ["PAUSED", "ERROR", "DISCONNECTED"])
    async def test_it_refuses_a_store_that_is_not_active(self, app, store, add_integration, status):
        integration = await add_integration(status)

        response = await app.webhooks.post(f"/api/v1/webhooks/{integration.id}/register")

        assert (response.status_code, response.json()) == (400, {"detail": "Integration is not active"})
        assert app.network.sent == []

    async def test_a_store_disconnected_meanwhile_gets_none(self, app, store, add_integration, monkeypatch):
        integration = await add_integration()
        client = importlib.import_module("services.integration.woocommerce_service").WooCommerceService
        real = client.register_webhooks

        async def register_webhooks(self, *args, **kwargs):
            results = await real(self, *args, **kwargs)
            assert len(store.webhooks) == len(TOPICS)
            answer = await app.integrations.delete(f"/api/v1/integrations/{integration.id}")
            assert answer.status_code == 204, answer.text
            return results

        monkeypatch.setattr(client, "register_webhooks", register_webhooks)

        response = await app.webhooks.post(f"/api/v1/webhooks/{integration.id}/register")

        assert (response.status_code, response.json()["detail"]) == (400, "Integration is not active")
        assert store.webhooks == {}

    async def test_it_says_when_the_store_is_left_alone_for_now(self, app, store, add_integration, register):
        """The circuit breaker opens after five failed requests: 503, as before."""
        integration = await add_integration()
        app.network.answer(*LIST, httpx.ConnectError("no route"))
        for _ in range(5):
            await register(integration.id)

        response = await app.webhooks.post(f"/api/v1/webhooks/{integration.id}/register")

        assert (response.status_code, response.json()) == (503, {"detail": "Platform temporarily unavailable"})

    @pytest.mark.parametrize(
        "stored", [Fernet(Fernet.generate_key()).encrypt(CREDENTIALS.encode()), b"revoked"], ids=["another key", "none"]
    )
    async def test_keys_that_cannot_be_read_are_a_reconnect(self, app, store, add_integration, stored):
        """BUG-012: decrypt_token's ValueError reached the client as a 500."""
        integration = await add_integration(access_token_encrypted=stored)

        response = await app.webhooks.post(f"/api/v1/webhooks/{integration.id}/register")

        assert (response.status_code, response.json()) == (400, {"detail": RECONNECT})
        assert app.network.sent == []

    @pytest.mark.parametrize(
        "module,failure,expected",
        [
            ("exceptions", "CredentialsInvalidError", (400, RECONNECT)),
            ("token_manager", "TokenRefreshUnavailableError", (503, "Platform temporarily unavailable")),
        ],
    )
    async def test_a_shopify_token_that_was_not_renewed(
        self, app, store, add_integration, registration, monkeypatch, module, failure, expected
    ):
        """What get_access_token raises for an expired Shopify token: refused for good, or not just now."""
        error = getattr(importlib.import_module(f"services.integration.{module}"), failure)

        async def get_access_token(db, integration, **kwargs):
            raise error(store_url=integration.store_url, integration_id=str(integration.id))

        monkeypatch.setattr(registration, "get_access_token", get_access_token)
        integration = await add_integration()

        response = await app.webhooks.post(f"/api/v1/webhooks/{integration.id}/register")

        assert (response.status_code, response.json()["detail"]) == expected
        assert app.network.sent == []


# ---------------------------------------------------------------------------
# Deliveries for a store that is not active
# ---------------------------------------------------------------------------


class TestAStoreThatIsNotActive:
    async def test_a_paused_stores_deliveries_change_nothing_and_do_not_disable_the_webhook(
        self, app, store, row, db, tables
    ):
        await connect(app)
        integration = await row()
        integration.status = tables.IntegrationStatus.PAUSED
        await db.commit()

        for _ in range(10):
            [answer] = await store.change("product.updated")
            assert (answer.status_code, answer.json()) == (
                200,
                {"status": "ignored", "reason": "Integration is not active"},
            )

        assert app.syncs == []
        integration.status = tables.IntegrationStatus.ACTIVE
        await db.commit()
        await assert_deliveries_are_accepted(app, store, integration.id)

    async def test_the_deliveries_of_a_store_in_error_are_processed(self, app, store, row, db, tables):
        """Many an error passes within the half hour, and WooCommerce sends nothing twice."""
        await connect(app)
        integration = await row()
        integration.status = tables.IntegrationStatus.ERROR
        await db.commit()

        await assert_deliveries_are_accepted(app, store, integration.id)

    @pytest.mark.parametrize("status", ["PAUSED", "ERROR"])
    @pytest.mark.parametrize(
        ("sent", "detail"),
        [(None, "Missing webhook signature"), ("not-the-signature", "Invalid webhook signature")],
        ids=["unsigned", "wrong"],
    )
    async def test_the_signature_is_still_checked(self, app, store, row, db, tables, status, sent, detail):
        await connect(app)
        integration = await row()
        integration.status = tables.IntegrationStatus[status]
        await db.commit()
        headers = {"X-WC-Webhook-Topic": "product.updated"} | ({} if sent is None else {"X-WC-Webhook-Signature": sent})

        response = await app.webhooks.post(
            f"/api/v1/webhooks/woocommerce/{integration.id}", content=b'{"id": 123}', headers=headers
        )

        assert (response.status_code, response.json()["detail"]) == (401, detail)

    async def test_a_disconnected_store_is_told_so(self, app, store, row, db, tables):
        """Its webhooks are to end: WooCommerce disables one after repeated refusals."""
        await connect(app)
        integration = await row()
        integration.status = tables.IntegrationStatus.DISCONNECTED
        await db.commit()

        for _ in range(7):
            [answer] = await store.change("product.updated")
            assert (answer.status_code, answer.json()["detail"]) == (400, "Integration is not active")

        assert await store.change("product.updated") == []


class TestDisconnectingAStore:
    async def test_whose_webhooks_cannot_be_removed(self, app, store, row, tables, registration, monkeypatch, caplog):
        """The store is disconnected all the same. The log had the error's text, whatever that was."""
        await connect(app)
        integration = await row()

        async def broken(self, _integration_id):
            raise RuntimeError("text-of-the-error-51c7")

        monkeypatch.setattr(registration.WebhookRegistrationService, "unregister_webhooks", broken)

        with caplog.at_level("DEBUG"):
            response = await app.integrations.delete(f"/api/v1/integrations/{integration.id}")

        assert response.status_code == 204, response.text
        assert (await row()).status == tables.IntegrationStatus.DISCONNECTED
        messages = [record.getMessage() for record in caplog.records]
        assert f"Failed to unregister webhooks of integration {integration.id}: RuntimeError" in messages
        assert not any("text-of-the-error-51c7" in message for message in messages)


# ---------------------------------------------------------------------------
# A store that becomes active again
# ---------------------------------------------------------------------------


class TestAStoreThatBecomesActive:
    async def patch(self, app, integration, **body):
        response = await app.integrations.patch(f"/api/v1/integrations/{integration.id}", json=body)
        assert response.status_code == 200, response.text
        return response.json()

    async def test_resuming_registers_its_webhooks(self, app, store, add_integration):
        """A paused store that was connected again has none: only an active one gets them."""
        integration = await add_integration("PAUSED")

        answer = await self.patch(app, integration, status="active")

        assert answer["status"] == "active"
        await assert_deliveries_are_accepted(app, store, integration.id)

    @pytest.mark.parametrize("before", ["ERROR", "DISCONNECTED", "ACTIVE"])
    async def test_new_keys_register_them(self, app, store, add_integration, before):
        integration = await add_integration(before)

        answer = await self.patch(app, integration, **KEYS)

        assert answer["status"] == "active"
        await assert_deliveries_are_accepted(app, store, integration.id)

    async def test_new_keys_for_a_paused_store_register_nothing(self, app, store, add_integration):
        integration = await add_integration("PAUSED")

        answer = await self.patch(app, integration, **KEYS)

        assert answer["status"] == "paused"
        assert app.network.sent == [KEY_CHECK, WRITE_CHECK]

    @pytest.mark.parametrize(
        "body",
        [{"store_name": "My shop"}, {"status": "active"}, {"status": "paused"}, {"settings": {"auto_sync": True}}],
        ids=["name", "active-already", "pause", "settings"],
    )
    async def test_other_changes_of_an_active_store_send_nothing(self, app, store, add_integration, body):
        integration = await add_integration()

        await self.patch(app, integration, **body)

        assert app.network.sent == []

    @pytest.mark.parametrize("failure", [httpx.ConnectError("no route"), httpx.Response(500, text="broken")])
    async def test_a_store_that_does_not_answer_keeps_the_change(
        self, app, store, add_integration, row, tables, failure
    ):
        integration = await add_integration("PAUSED")
        app.network.answer(*LIST, failure)

        answer = await self.patch(app, integration, status="active")

        assert answer["status"] == "active"
        assert (await row()).status == tables.IntegrationStatus.ACTIVE

    async def test_a_registration_that_breaks_keeps_the_change(
        self, app, store, add_integration, registration, row, tables, monkeypatch, caplog
    ):
        integration = await add_integration("PAUSED")

        async def broken(self, _integration):
            raise RuntimeError("words of the exception")

        monkeypatch.setattr(registration.WebhookRegistrationService, "_webhook_secret", broken)

        answer = await self.patch(app, integration, status="active")

        assert answer["status"] == "active"
        assert (await row()).status == tables.IntegrationStatus.ACTIVE
        messages = [record.getMessage() for record in caplog.records]
        assert "Auto webhook registration failed: RuntimeError" in messages
        assert not any("words of the exception" in message for message in messages)


class TestConnectingAPausedStoreAgain:
    async def test_registers_nothing_and_warns_of_nothing(self, app, store, add_integration, caplog):
        """The pause stays (BUG-821's rule), so the registration is left for its end."""
        await add_integration("PAUSED")

        with caplog.at_level("WARNING"):
            response = await connect(app)

        assert response.json()["status"] == "paused"
        assert app.network.sent == [KEY_CHECK, WRITE_CHECK]
        assert [record.getMessage() for record in caplog.records if "webhook" in record.getMessage().lower()] == []
