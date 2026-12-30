# backend/tests/integration_security/test_unreadable_store_credentials.py
"""
A stored store credential that cannot be read means "reconnect the store" (BUG-012).

core.encryption.decrypt_token raises ValueError for a token encrypted under another
ENCRYPTION_KEY, for a placeholder ("pending", "revoked") and for an empty value. The product
push, the live price read, the product webhook, registering and removing webhooks, the
integration diagnostic and the Shopify billing calls must then set the integration to ERROR with
CREDENTIALS_INVALID_RECONNECT_REQUIRED, as the product sync does (workers/tasks/sync_tasks.py):
POST /integrations/oauth/init lets a
merchant reconnect only a store that is not ACTIVE. The merchant is told to reconnect, not that
something unknown failed. What may pass, and any other ValueError, changes nothing.

Everything first-party is real (see conftest.py); the network and the database are the test's.
"""

import base64
import hashlib
import hmac
import importlib
import importlib.util
import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import SQLModel

from .conftest import BACKEND_URL, CLIENT_SECRET

pytestmark = pytest.mark.timeout(300)

# The class itself: the network fixture replaces httpx.AsyncClient.
_REAL_ASYNC_CLIENT = httpx.AsyncClient
ROUTES = Path(__file__).resolve().parents[2] / "api" / "v1" / "routes"

SHOP = "widgets.myshopify.com"
OTHER_SHOP = "gadgets.myshopify.com"
WOO = "https://shop.example"
RECONNECT_CODE = "CREDENTIALS_INVALID_RECONNECT_REQUIRED"
RECONNECT_TEXT = "The store's saved credentials could not be read. Reconnect the store."
SECRET = "shpat_the_real_token"

UNREADABLE = {
    "encrypted-under-another-key": Fernet(Fernet.generate_key()).encrypt(SECRET.encode()),
    "pending": b"pending",
    "revoked": b"revoked",
    "empty": b"",
}
PLATFORMS = ("shopify", "woocommerce")

each_unreadable = pytest.mark.parametrize("stored", UNREADABLE.values(), ids=UNREADABLE.keys())
each_platform = pytest.mark.parametrize("platform", PLATFORMS)


def encrypted(token: str) -> bytes:
    return importlib.import_module("core.encryption").encrypt_token(token)


@pytest.fixture(scope="module")
def route_modules(real_application_modules):
    """The route files, loaded from their paths (not through the routes package)."""
    paths = {
        "diagnostic": ROUTES / "diagnostic.py",
        "product_sync": ROUTES / "product_sync.py",
        "webhooks": ROUTES / "webhooks.py",
        "billing": ROUTES / "integrations" / "shopify_billing.py",
    }
    loaded = {}
    for name, path in paths.items():
        spec = importlib.util.spec_from_file_location(f"unreadable_credentials_{name}_routes", path)
        loaded[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(loaded[name])
    return SimpleNamespace(**loaded)


@pytest_asyncio.fixture
async def client(route_modules, network, session_factory, sqlite, settings, user_id):
    """The routes behind the app's own error handlers (as in main.py), signed in as `user_id`."""
    handlers = importlib.import_module("core.exception_handlers")
    limiter = importlib.import_module("core.rate_limit").limiter
    history = importlib.import_module("models.price_history").PriceHistory
    async with sqlite.engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=[history.__table__])

    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(HTTPException, handlers.http_exception_handler)
    app.add_exception_handler(SQLAlchemyError, handlers.database_exception_handler)
    app.add_exception_handler(Exception, handlers.unhandled_exception_handler)
    for router in (
        route_modules.diagnostic.router,
        route_modules.product_sync.router,
        route_modules.product_sync.import_router,
        route_modules.webhooks.router,
    ):
        app.include_router(router, prefix="/api/v1")
    app.include_router(route_modules.billing.router, prefix="/api/v1/integrations")

    async def request_session():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[importlib.import_module("db.session").get_session] = request_session
    app.dependency_overrides[importlib.import_module("core.deps").get_current_user] = lambda: SimpleNamespace(
        id=user_id
    )
    network.resolve("shop.example")
    limiter.reset()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url=BACKEND_URL) as http:
        yield http
    limiter.reset()


@pytest.fixture
def merchant(session_factory, tables, user_id):
    """Adds stores and products of `user_id`, and reads a store's state back in a fresh session."""

    async def store(platform="shopify", stored=b"", status=None, url=None, **columns):
        shopify = platform == "shopify"
        async with session_factory() as session:
            row = tables.Integration(
                user_id=user_id,
                platform=tables.EcommercePlatform.SHOPIFY if shopify else tables.EcommercePlatform.WOOCOMMERCE,
                store_url=url or (SHOP if shopify else WOO),
                status=status or tables.IntegrationStatus.ACTIVE,
                access_token_encrypted=stored,
                **columns,
            )
            session.add(row)
            await session.commit()
            return row

    async def product(*stores, enabled=True):
        """A product at 10.00, linked to each of `stores` (an external price of 12.00)."""
        async with session_factory() as session:
            row = tables.Product(
                user_id=user_id,
                name="Widget",
                sku=f"W-{uuid4().hex[:8]}",
                base_price=Decimal("10.00"),
                current_price=Decimal("10.00"),
            )
            session.add(row)
            await session.flush()
            for linked in stores:
                session.add(
                    tables.ProductIntegrationLink(
                        product_id=row.id,
                        integration_id=linked.id,
                        external_product_id="101",
                        external_price=12.0,
                        sync_enabled=enabled,
                    )
                )
            await session.commit()
            return row

    async def state(row):
        async with session_factory() as session:
            now = await session.get(tables.Integration, row.id)
            return now.status.value, now.error_message

    return SimpleNamespace(store=store, product=product, state=state)


ASKS_TO_RECONNECT = ("error", RECONNECT_CODE)
UNTOUCHED = ("active", None)


def assert_no_secret_logged(caplog):
    for record in caplog.records:
        text = record.getMessage() + (logging.Formatter().formatException(record.exc_info) if record.exc_info else "")
        assert SECRET not in text
        # decrypt_token's own exception texts
        assert "Token not set" not in text
        assert "Token decryption failed" not in text


def expiring(refresh_token: bytes) -> dict:
    """The columns of a Shopify token that ran out, with `refresh_token` stored for its renewal."""
    return {"refresh_token_encrypted": refresh_token, "token_expires_at": datetime.now(UTC) - timedelta(minutes=5)}


# ---------------------------------------------------------------------------
# Pushing products to a store
# ---------------------------------------------------------------------------


class TestProductPush:
    @each_unreadable
    @each_platform
    async def test_a_new_product(self, client, merchant, network, platform, stored, caplog):
        store = await merchant.store(platform, stored)
        product = await merchant.product()

        response = await client.post(f"/api/v1/products/{product.id}/sync", json={"integration_id": str(store.id)})

        assert response.status_code == 200, response.text
        result = response.json()["results"][0]
        assert (result["success"], result["error"], result["error_code"]) == (False, RECONNECT_TEXT, RECONNECT_CODE)
        assert await merchant.state(store) == ASKS_TO_RECONNECT
        assert network.requests == []
        assert_no_secret_logged(caplog)

    @each_unreadable
    @each_platform
    async def test_a_product_whose_link_is_turned_off(self, client, merchant, network, platform, stored):
        """The store has to be asked first: "try again later" would never work."""
        store = await merchant.store(platform, stored)
        product = await merchant.product(store, enabled=False)

        response = await client.post(f"/api/v1/products/{product.id}/sync", json={"integration_id": str(store.id)})

        result = response.json()["results"][0]
        assert (result["success"], result["error"], result["error_code"]) == (False, RECONNECT_TEXT, RECONNECT_CODE)
        assert await merchant.state(store) == ASKS_TO_RECONNECT
        assert network.requests == []

    async def test_the_other_store_still_gets_the_product(self, client, merchant, network):
        broken = await merchant.store("shopify", UNREADABLE["encrypted-under-another-key"])
        working = await merchant.store("woocommerce", encrypted("ck_1:cs_1"))
        product = await merchant.product()
        network.answer("POST", f"{WOO}/wp-json/wc/v3/products", httpx.Response(201, json={"id": 77}))

        response = await client.post("/api/v1/products/sync/bulk", json={"product_ids": [str(product.id)]})

        body = response.json()
        assert (body["pushed"], body["failed"]) == (1, 1)
        assert await merchant.state(broken) == ASKS_TO_RECONNECT
        assert await merchant.state(working) == UNTOUCHED

    async def test_a_refresh_token_that_cannot_be_read(self, client, merchant, network):
        store = await merchant.store(
            "shopify", encrypted(SECRET), **expiring(UNREADABLE["encrypted-under-another-key"])
        )
        product = await merchant.product()

        response = await client.post(f"/api/v1/products/{product.id}/sync", json={"integration_id": str(store.id)})

        assert response.json()["results"][0]["error_code"] == RECONNECT_CODE
        assert await merchant.state(store) == ASKS_TO_RECONNECT
        assert network.requests == []

    async def test_a_refresh_shopify_cannot_answer_now_is_no_reason_to_reconnect(self, client, merchant, network):
        """The merchant reads that a later try can work (BUG-1127), for one product and in a bulk push."""
        network.answer("POST", f"https://{SHOP}/admin/oauth/access_token", httpx.Response(503))
        store = await merchant.store("shopify", encrypted(SECRET), **expiring(encrypted("shprt_x")))
        product = await merchant.product()

        one = await client.post(f"/api/v1/products/{product.id}/sync", json={"integration_id": str(store.id)})
        bulk = await client.post("/api/v1/products/sync/bulk", json={"product_ids": [str(product.id)]})

        assert (bulk.json()["pushed"], bulk.json()["failed"]) == (0, 1)
        for result in (one.json()["results"][0], bulk.json()["details"][0]):
            assert (result["success"], result["error_code"]) == (False, "TOKEN_REFRESH_UNAVAILABLE")
            assert result["error"] == (
                "The store's access could not be renewed just now. Nothing was created: try again in a few minutes."
            )
        assert {request.url.path for request in network.requests} == {"/admin/oauth/access_token"}
        assert await merchant.state(store) == UNTOUCHED

    async def test_another_value_error_is_no_reason_to_reconnect(self, client, merchant, monkeypatch):
        """A ValueError from around the decryption, here from the token refresh, is not about the credential."""
        module = importlib.import_module("services.integration.product_sync_service")

        async def refuse(db, integration, *, decrypt):
            raise ValueError("not about the stored token")

        monkeypatch.setattr(module, "get_access_token", refuse)
        store = await merchant.store("shopify", encrypted(SECRET))
        product = await merchant.product()

        response = await client.post(f"/api/v1/products/{product.id}/sync", json={"integration_id": str(store.id)})

        assert response.json()["results"][0]["error_code"] == "UNKNOWN_ERROR"
        assert await merchant.state(store) == UNTOUCHED

    async def test_a_store_reconnected_since_it_was_read_gets_the_product(
        self, client, merchant, network, session_factory, tables
    ):
        """A bulk push reads its stores once; the merchant can reconnect one before its product's turn."""
        network.answer("POST", f"{WOO}/wp-json/wc/v3/products", httpx.Response(201, json={"id": 77}))
        store = await merchant.store("woocommerce", UNREADABLE["encrypted-under-another-key"])
        product = await merchant.product()
        push = importlib.import_module("services.integration.product_sync_service").ProductSyncService
        async with session_factory() as bulk:
            read_before = await bulk.get(tables.Integration, store.id)
            async with session_factory() as reconnect:
                (await reconnect.get(tables.Integration, store.id)).access_token_encrypted = encrypted("ck_1:cs_1")
                await reconnect.commit()

            result = await push(bulk).push_product_to_store(await bulk.get(tables.Product, product.id), read_before)

        assert (result["success"], result.get("action")) == (True, "created"), result
        assert len(network.requests) == 1
        assert await merchant.state(store) == UNTOUCHED


# ---------------------------------------------------------------------------
# The product sync
# ---------------------------------------------------------------------------


class TestProductSync:
    @pytest.fixture
    def handler(self, real_application_modules):
        return importlib.import_module("services.integration.handlers.product_sync_handler").ProductSyncHandler

    @each_unreadable
    @each_platform
    async def test_credentials_that_cannot_be_read(self, handler, merchant, db, network, tables, platform, stored):
        store = await db.get(tables.Integration, (await merchant.store(platform, stored)).id)

        with pytest.raises(Exception) as raised:
            await handler(db, None, None).sync_all_products(store, "full")

        assert type(raised.value).__name__ == "CredentialsInvalidError"
        assert network.requests == []

    async def test_a_store_address_that_is_no_shop_is_no_reason_to_reconnect(
        self, handler, merchant, db, network, tables
    ):
        """The token can be read; its renewal has no shop to go to, and a reconnect would not give it one."""
        row = await merchant.store(
            "shopify", encrypted(SECRET), url="https://www.widgets.example", **expiring(encrypted("shprt_x"))
        )
        store = await db.get(tables.Integration, row.id)

        with pytest.raises(Exception) as raised:
            await handler(db, None, None).sync_all_products(store, "full")

        assert type(raised.value).__name__ == "InvalidShopDomainError"
        assert network.requests == []


# ---------------------------------------------------------------------------
# What is recorded, and when nothing is
# ---------------------------------------------------------------------------


class TestRecordReconnectRequired:
    @pytest.fixture
    def record(self, real_application_modules):
        return importlib.import_module("services.integration.stored_credentials").record_reconnect_required

    @pytest.mark.parametrize("status", ["PAUSED", "DISCONNECTED"])
    async def test_a_store_that_is_not_in_use_keeps_its_state(self, record, merchant, db, tables, status):
        row = await merchant.store(stored=b"revoked", status=tables.IntegrationStatus[status])
        before = await merchant.state(row)

        assert await record(db, await db.get(tables.Integration, row.id)) is False
        await db.commit()

        assert await merchant.state(row) == before

    async def test_a_token_stored_meanwhile_is_left_alone(self, record, merchant, session_factory, tables):
        """A reconnect that finished after the old token was read."""
        row = await merchant.store(stored=UNREADABLE["encrypted-under-another-key"])
        async with session_factory() as reader:
            read_before = await reader.get(tables.Integration, row.id)
            async with session_factory() as reconnect:
                now = await reconnect.get(tables.Integration, row.id)
                now.access_token_encrypted = encrypted("shpat_new")
                await reconnect.commit()

            assert await record(reader, read_before) is False
            await reader.commit()

        assert await merchant.state(row) == UNTOUCHED

    async def test_a_store_in_error_gets_the_reason_that_can_be_acted_on(self, record, merchant, db, tables):
        row = await merchant.store(
            stored=b"pending", status=tables.IntegrationStatus.ERROR, error_message="The last sync failed"
        )

        assert await record(db, await db.get(tables.Integration, row.id)) is True
        await db.commit()

        assert await merchant.state(row) == ASKS_TO_RECONNECT

    async def test_a_store_that_is_gone(self, record, merchant, session_factory, tables):
        row = await merchant.store(stored=b"pending")
        async with session_factory() as reader:
            read_before = await reader.get(tables.Integration, row.id)
            async with session_factory() as other:
                await other.delete(await other.get(tables.Integration, row.id))
                await other.commit()

            assert await record(reader, read_before) is False


# ---------------------------------------------------------------------------
# The live price a recommendation starts from
# ---------------------------------------------------------------------------


class TestLivePrice:
    @pytest.fixture
    def price_sync(self, real_application_modules):
        return importlib.import_module("services.pricing.price_sync_service").PriceSyncService

    @each_unreadable
    @each_platform
    async def test_the_stored_price_stays_and_the_store_asks_to_be_reconnected(
        self, price_sync, client, merchant, db, network, tables, user_id, platform, stored, caplog
    ):
        store = await merchant.store(platform, stored)
        product = await db.get(tables.Product, (await merchant.product(store)).id)

        assert await price_sync(db).sync_product_price(product, user_id) is False

        assert product.current_price == Decimal("10.00")
        assert await merchant.state(store) == ASKS_TO_RECONNECT
        assert network.requests == []
        assert_no_secret_logged(caplog)

    async def test_a_store_that_does_not_answer_is_no_reason_to_reconnect(
        self, price_sync, client, merchant, db, network, tables, user_id
    ):
        network.answer("GET", f"{WOO}/wp-json/wc/v3/products/101", httpx.ConnectError("down"))
        store = await merchant.store("woocommerce", encrypted("ck_1:cs_1"))
        product = await db.get(tables.Product, (await merchant.product(store)).id)

        assert await price_sync(db).sync_product_price(product, user_id) is False

        assert await merchant.state(store) == UNTOUCHED


# ---------------------------------------------------------------------------
# All the pending prices of a store (POST /integrations/{id}/push-prices)
# ---------------------------------------------------------------------------


class TestPendingPrices:
    @pytest.fixture
    def price_push(self, real_application_modules):
        return importlib.import_module("services.integration.price_push_service").PricePushService

    @each_unreadable
    @each_platform
    async def test_every_product_says_reconnect_and_the_store_asks_for_it(
        self, price_push, merchant, db, network, tables, user_id, platform, stored, caplog
    ):
        store = await merchant.store(platform, stored)
        products = [await merchant.product(store) for _ in range(2)]
        for number, product in enumerate(products):  # each has a second variant in the store
            db.add(
                tables.ProductIntegrationLink(
                    product_id=product.id,
                    integration_id=store.id,
                    external_product_id="101",
                    external_variant_id=str(number),
                    external_price=12.0,
                )
            )
        await db.commit()

        result = await price_push(db).push_all_pending_prices(store.id, user_id)

        assert (result["pushed"], result["failed"]) == (0, 4)
        assert [error["error_code"] for error in result["errors"]] == [RECONNECT_CODE] * 4
        assert await merchant.state(store) == ASKS_TO_RECONNECT
        assert network.requests == []
        assert_no_secret_logged(caplog)

    async def test_a_store_address_that_is_no_shop_is_no_reason_to_reconnect(self, price_push, merchant, db, user_id):
        store = await merchant.store(
            stored=encrypted("shpat_1"), url="https://not-a-shop.example", **expiring(encrypted("shprt_1"))
        )
        await merchant.product(store)

        result = await price_push(db).push_all_pending_prices(store.id, user_id)

        assert [error["error_code"] for error in result["errors"]] == ["CREDENTIAL_ERROR"]
        assert await merchant.state(store) == UNTOUCHED


# ---------------------------------------------------------------------------
# The product webhook
# ---------------------------------------------------------------------------


def shopify_delivery(body: bytes) -> dict:
    signature = base64.b64encode(hmac.new(CLIENT_SECRET.encode(), body, hashlib.sha256).digest()).decode()
    return {"X-Shopify-Topic": "products/update", "X-Shopify-Hmac-Sha256": signature}


@each_unreadable
async def test_a_product_webhook_is_answered_and_the_store_asks_to_be_reconnected(
    client, merchant, network, stored, caplog
):
    """200: Shopify deletes a subscription whose deliveries keep failing."""
    store = await merchant.store("shopify", stored)
    body = json.dumps({"id": 101}).encode()

    response = await client.post(f"/api/v1/webhooks/shopify/{store.id}", content=body, headers=shopify_delivery(body))

    assert (response.status_code, response.json()["link_id"]) == (200, None)
    assert await merchant.state(store) == ASKS_TO_RECONNECT
    assert network.requests == []
    assert_no_secret_logged(caplog)


async def test_a_product_webhook_the_store_answers_with_nonsense_is_no_reason_to_reconnect(client, merchant, network):
    network.answer("POST", f"https://{SHOP}/admin/api/2025-10/graphql.json", httpx.Response(200, text="not json"))
    store = await merchant.store("shopify", encrypted(SECRET))
    body = json.dumps({"id": 101}).encode()

    response = await client.post(f"/api/v1/webhooks/shopify/{store.id}", content=body, headers=shopify_delivery(body))

    assert response.status_code == 200
    assert await merchant.state(store) == UNTOUCHED


@pytest.mark.parametrize("own", ["cannot be read", "can be read"])
async def test_a_product_webhook_is_verified_with_the_apps_secret_alone(client, merchant, own):
    """
    Shopify signs an app's webhooks with the app's client secret. A secret stored with the
    integration, which nothing stores for a Shopify store, answered 500 when it could not be
    read, and 401 for every delivery when it could.
    """
    secret = UNREADABLE["encrypted-under-another-key"] if own == "cannot be read" else encrypted("a secret of its own")
    store = await merchant.store("shopify", encrypted(SECRET), webhook_secret_encrypted=secret)
    body = json.dumps({"id": 101}).encode()
    signed = {**shopify_delivery(body), "X-Shopify-Topic": "products/other"}
    forged = {**signed, "X-Shopify-Hmac-Sha256": base64.b64encode(b"a" * 32).decode()}

    answers = [
        await client.post(f"/api/v1/webhooks/shopify/{store.id}", content=body, headers=headers)
        for headers in (signed, forged)
    ]

    assert [answer.status_code for answer in answers] == [200, 401]


# ---------------------------------------------------------------------------
# Registering a store's webhooks, and removing them
# ---------------------------------------------------------------------------


class TestWebhookRegistration:
    @each_platform
    @each_unreadable
    async def test_registering_them(self, client, merchant, network, platform, stored, caplog):
        store = await merchant.store(platform, stored)

        response = await client.post(f"/api/v1/webhooks/{store.id}/register")

        assert response.status_code == 400
        assert "reconnect" in response.text
        assert await merchant.state(store) == ASKS_TO_RECONNECT
        assert network.requests == []
        assert_no_secret_logged(caplog)

    @each_platform
    @each_unreadable
    async def test_removing_them(self, client, merchant, db, network, tables, platform, stored, caplog):
        store = await merchant.store(platform, stored, webhook_ids=["1", "2"])

        response = await client.delete(f"/api/v1/webhooks/{store.id}/unregister")

        assert (response.status_code, response.json()["status"]) == (200, "partial")
        assert await merchant.state(store) == ASKS_TO_RECONNECT
        assert (await db.get(tables.Integration, store.id)).webhook_ids == []
        assert network.requests == []
        assert_no_secret_logged(caplog)

    async def test_removing_those_of_a_paused_store_keeps_the_pause(self, client, merchant, tables):
        store = await merchant.store(
            "woocommerce", UNREADABLE["revoked"], status=tables.IntegrationStatus.PAUSED, webhook_ids=["1"]
        )

        response = await client.delete(f"/api/v1/webhooks/{store.id}/unregister")

        assert response.json()["status"] == "partial"
        assert await merchant.state(store) == ("paused", None)

    async def test_a_refresh_shopify_cannot_answer_now_is_no_reason_to_reconnect(self, client, merchant, network):
        network.answer("POST", f"https://{SHOP}/admin/oauth/access_token", httpx.Response(503))
        columns = expiring(encrypted("shprt_refresh"))
        store = await merchant.store("shopify", encrypted(SECRET), webhook_ids=["1"], **columns)

        registered = await client.post(f"/api/v1/webhooks/{store.id}/register")
        removed = await client.delete(f"/api/v1/webhooks/{store.id}/unregister")

        assert (registered.status_code, removed.json()["status"]) == (503, "partial")
        assert await merchant.state(store) == UNTOUCHED

    async def test_a_store_that_does_not_answer_is_no_reason_to_reconnect(self, client, merchant, network):
        network.answer("DELETE", f"{WOO}/wp-json/wc/v3/webhooks/1?force=true", httpx.ConnectError("down"))
        store = await merchant.store("woocommerce", encrypted("ck_1:cs_1"), webhook_ids=["1"])

        response = await client.delete(f"/api/v1/webhooks/{store.id}/unregister")

        assert response.json()["status"] == "partial"
        assert await merchant.state(store) == UNTOUCHED


# ---------------------------------------------------------------------------
# The integration diagnostic
# ---------------------------------------------------------------------------


class TestDiagnostic:
    @each_unreadable
    @each_platform
    async def test_the_store_is_reported_as_one_to_reconnect(self, client, merchant, network, platform, stored, caplog):
        store = await merchant.store(platform, stored)
        product = await merchant.product(store)

        response = await client.get("/api/v1/diagnostic/integration-health")

        assert response.status_code == 200, response.text
        report = response.json()
        assert [(i["status"], i["is_active"]) for i in report["integrations"]] == [("error", False)]
        inactive = [issue for issue in report["issues"] if issue["type"] == "INTEGRATION_INACTIVE"]
        assert [issue["integration_id"] for issue in inactive] == [str(store.id)]
        assert inactive[0]["suggestion"] == "Reconnect your store in the Integrations page"
        assert report["products"][str(product.id)]["platforms_linked"][0]["would_push"] is False
        assert await merchant.state(store) == ASKS_TO_RECONNECT
        assert network.requests == []
        assert_no_secret_logged(caplog)

    async def test_products_without_a_link_are_not_sent_to_fix_now_first(self, route_modules, client, merchant):
        await merchant.store("shopify", UNREADABLE["encrypted-under-another-key"])
        await merchant.product()

        report = (await client.get("/api/v1/diagnostic/integration-health")).json()

        unlinked = [issue for issue in report["issues"] if issue["type"] == "PRODUCT_NOT_LINKED"]
        assert [issue["suggestion"] for issue in unlinked] == [
            route_modules.diagnostic.UNLINKED_STORE_NOT_CONNECTED_SUGGESTION
        ]

    async def test_a_store_that_works_is_active_as_before(self, client, merchant, network):
        network.answer("GET", f"{WOO}/wp-json/wc/v3/products/101", httpx.ConnectError("down"))
        broken = await merchant.store("shopify", b"revoked")
        working = await merchant.store("woocommerce", encrypted("ck_1:cs_1"))
        await merchant.product(working)

        report = (await client.get("/api/v1/diagnostic/integration-health")).json()

        assert {i["id"]: i["is_active"] for i in report["integrations"]} == {
            str(broken.id): False,
            str(working.id): True,
        }
        assert await merchant.state(working) == UNTOUCHED

    async def test_a_refresh_shopify_cannot_answer_now_is_no_reason_to_reconnect(self, client, merchant, network):
        network.answer("POST", f"https://{SHOP}/admin/oauth/access_token", httpx.Response(503))
        store = await merchant.store("shopify", encrypted(SECRET), **expiring(encrypted("shprt_x")))

        report = (await client.get("/api/v1/diagnostic/integration-health")).json()

        assert [i["is_active"] for i in report["integrations"]] == [True]
        assert await merchant.state(store) == UNTOUCHED


# ---------------------------------------------------------------------------
# Shopify billing
# ---------------------------------------------------------------------------


BILLING = "/api/v1/integrations/shopify/billing"


@each_unreadable
@pytest.mark.parametrize(
    ("method", "path", "body", "expected"),
    [
        ("GET", "status", None, 400),
        ("POST", "subscribe", {"tier": "starter"}, 400),
        ("POST", "change-plan", {"new_tier": "starter"}, 400),
        ("POST", "cancel", {}, 400),
        ("POST", "verify", {"charge_id": "123"}, 200),
    ],
    ids=["status", "subscribe", "change-plan", "cancel", "verify"],
)
async def test_a_billing_call_leaves_a_store_that_can_be_reconnected(
    client, merchant, network, method, path, body, expected, stored, caplog
):
    store = await merchant.store("shopify", stored)

    response = await client.request(method, f"{BILLING}/{path}", json=body)

    assert response.status_code == expected, response.text
    answer = response.json()
    assert "Reconnect your store" in (answer.get("detail") or answer.get("message"))
    assert await merchant.state(store) == ASKS_TO_RECONNECT
    assert network.requests == []
    assert_no_secret_logged(caplog)


async def test_a_billing_call_that_may_work_later_changes_nothing(client, merchant, network):
    network.answer("POST", f"https://{SHOP}/admin/oauth/access_token", httpx.Response(503))
    store = await merchant.store("shopify", encrypted(SECRET), **expiring(encrypted("shprt_x")))

    response = await client.post(f"{BILLING}/verify", json={"charge_id": "123"})

    assert response.json()["status"] == "error", response.text
    assert "Reconnect" not in response.json()["message"]
    assert await merchant.state(store) == UNTOUCHED


async def test_a_state_that_cannot_be_saved_still_answers_reconnect(client, merchant, monkeypatch, caplog):
    """The billing answer does not depend on writing the store's state."""
    billing = importlib.import_module("services.integration.shopify_billing")

    async def database_down(db, integration):
        raise RuntimeError("the database's own text")

    monkeypatch.setattr(billing, "record_reconnect_required", database_down, raising=False)
    await merchant.store("shopify", b"revoked")

    response = await client.get(f"{BILLING}/status")

    assert response.status_code == 400, response.text
    assert "Reconnect your store" in response.json()["detail"]
    assert "the database's own text" not in caplog.text


class TestBillingWithTwoShops:
    """
    One plan, billed in SHOP, whose token cannot be read. OTHER_SHOP works, has no subscription and
    does not know the plan's charge.
    """

    CHARGE = "gid://shopify/AppSubscription/1"

    @pytest_asyncio.fixture
    async def plan(self, client, merchant, network, session_factory, tables, user_id):
        """The account's plan and charge as stored now."""
        no_subscription = {"data": {"currentAppInstallation": {"activeSubscriptions": []}, "node": None}}
        network.answer(
            "POST",
            f"https://{OTHER_SHOP}/admin/api/2025-10/graphql.json",
            lambda request: httpx.Response(200, json=no_subscription),
        )
        async with session_factory() as session:
            row = tables.Subscription(
                user_id=user_id,
                tier="professional",
                status="active",
                monthly_price="99.00",
                shopify_charge_id=self.CHARGE,
            )
            session.add(row)
            await session.commit()

        async def read():
            async with session_factory() as session:
                now = await session.get(tables.Subscription, row.id)
                return now.tier, now.shopify_charge_id

        return read

    @pytest.mark.parametrize(
        ("path", "body"),
        [
            ("change-plan", {"new_tier": "free"}),
            ("change-plan", {"new_tier": "starter"}),
            ("subscribe", {"tier": "free"}),
            ("subscribe", {"tier": "starter"}),
        ],
    )
    async def test_a_change_that_names_no_shop_does_not_go_to_the_other_one(
        self, client, merchant, network, plan, path, body
    ):
        await merchant.store("shopify", UNREADABLE["encrypted-under-another-key"])
        await merchant.store("shopify", encrypted(SECRET), url=OTHER_SHOP)

        for _ in range(2):  # the first request puts SHOP in ERROR
            response = await client.post(f"{BILLING}/{path}", json=body)

            assert response.status_code == 400, response.text
        assert await plan() == ("professional", self.CHARGE)
        assert network.requests == []

    async def test_a_subscription_of_the_other_shop_is_not_cancelled_either(
        self, client, merchant, network, plan, tables
    ):
        listed = [{"id": "gid://shopify/AppSubscription/2", "name": "ActualPrice Starter", "status": "ACTIVE"}]
        network.answer(
            "POST",
            f"https://{OTHER_SHOP}/admin/api/2025-10/graphql.json",
            lambda request: httpx.Response(
                200, json={"data": {"currentAppInstallation": {"activeSubscriptions": listed}}}
            ),
        )
        await merchant.store("shopify", b"revoked", status=tables.IntegrationStatus.ERROR)
        await merchant.store("shopify", encrypted(SECRET), url=OTHER_SHOP)

        response = await client.post(f"{BILLING}/cancel", json={})

        assert response.status_code == 400, response.text
        assert await plan() == ("professional", self.CHARGE)
        assert not any(b"appSubscriptionCancel" in request.content for request in network.requests)

    async def test_an_old_row_of_the_same_shop_does_not_stop_the_change(self, client, merchant, plan, tables):
        error = tables.IntegrationStatus.ERROR
        await merchant.store("shopify", b"revoked", status=error, url=f"https://{OTHER_SHOP}")
        await merchant.store("shopify", encrypted(SECRET), url=OTHER_SHOP)

        response = await client.post(f"{BILLING}/change-plan", json={"new_tier": "free"})

        assert response.status_code == 200, response.text
        assert await plan() == ("free", None)

    async def test_which_shop_a_change_goes_to(self, merchant, db, tables, user_id):
        """A shop in ERROR that never held a token pays for nothing; one that did asks for the reconnect."""
        billing = importlib.import_module("services.integration.shopify_billing")
        error = tables.IntegrationStatus.ERROR
        find = billing.ShopifyBillingService(db)._get_shopify_integration
        other = await merchant.store("shopify", encrypted(SECRET), url=OTHER_SHOP)
        await merchant.store("shopify", b"pending", status=error, url="typed-in.myshopify.com")

        assert (await find(user_id, changes_plan=True)).id == other.id

        broken = await merchant.store("shopify", UNREADABLE["encrypted-under-another-key"], status=error)

        with pytest.raises(billing.BillingReconnectRequiredError) as raised:
            await find(user_id, changes_plan=True)
        assert raised.value.integration_id == str(broken.id)
        assert (await find(user_id)).id == other.id  # to read the status or a charge
        assert (await find(user_id, OTHER_SHOP, changes_plan=True)).id == other.id

    async def test_a_change_that_names_its_shop_is_about_that_shop(self, client, merchant, plan, tables):
        await merchant.store("shopify", b"revoked", status=tables.IntegrationStatus.ERROR)
        await merchant.store("shopify", encrypted(SECRET), url=OTHER_SHOP)

        response = await client.post(f"{BILLING}/subscribe", json={"tier": "free", "shop_domain": OTHER_SHOP})

        assert "Reconnect" not in response.text
