"""
POST /api/v1/webhooks/woocommerce/{integration_id} with an id that is not a UUID.

The route compared the integrations' UUID column with the text of the path. A text that is
not a UUID cannot be bound to that column: on SQLite (these tests) SQLAlchemy's UUID type
raises AttributeError ('str' object has no attribute 'hex'), wrapped in a StatementError; on
Postgres through asyncpg, its encoder refuses the parameter (asyncpg's client-side DataError,
an InterfaceError) and SQLAlchemy raises a DBAPIError. Either way a SQLAlchemyError, which
main.py answers with core.exception_handlers.database_exception_handler: 503 "A database
error occurred", a critical log line carrying str(exc) (the path's text), the exception
sent to Sentry, and in production a critical alert. Anyone could set that off: the route
needs no sign-in. And the answer told an id that is not a UUID from an unknown one (404).

Now the route reads the id as the Shopify route does: an id that is not a UUID is an unknown
integration, answered 404 "Integration not found" exactly as a UUID no integration has,
before the signature and the payload are looked at. For a real id the order of the checks
is unchanged: the integration's status (400), the signature header (401), the secret (401),
the signature (401), then the payload.

The real route module with the production exception handlers, the database SQLite; the
sync behind it a stand-in. Nothing is sent over the network.
"""

import base64
import hashlib
import hmac
import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

pytestmark = pytest.mark.timeout(300)

BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL
SECRET = "the-woocommerce-webhook-secret"
BODY = b'{"id": 123}'
NOT_FOUND = (404, {"detail": "Integration not found", "error": "Integration not found", "status_code": 404})

NOT_UUIDS = [
    pytest.param("1", id="a-number"),
    pytest.param("not-a-uuid", id="text"),
    pytest.param("0" * 31, id="31-hex-digits"),
    pytest.param("'; DROP TABLE integrations; --", id="sql-like"),
    pytest.param("%C3%A9t%C3%A9", id="not-ascii"),
]


def answer(response) -> tuple[int, dict]:
    """The status and the body, without the correlation id (one per request)."""
    body = dict(response.json())
    body.pop("correlation_id", None)
    return response.status_code, body


def signature(body: bytes = BODY, secret: str = SECRET) -> str:
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def headers(sig: str | None = None) -> dict:
    values = {"Content-Type": "application/json", "X-WC-Webhook-Topic": "product.updated"}
    if sig is not None:
        values["X-WC-Webhook-Signature"] = sig
    return values


@pytest.fixture(scope="module")
def webhooks_route(real_application_modules):
    return importlib.import_module("api.v1.routes.webhooks")


@pytest_asyncio.fixture
async def application(webhooks_route, session_factory):
    from fastapi import FastAPI, HTTPException
    from slowapi.errors import RateLimitExceeded
    from sqlalchemy.exc import SQLAlchemyError

    rate_limit = importlib.import_module("core.rate_limit")
    handlers = importlib.import_module("core.exception_handlers")
    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    app.add_exception_handler(HTTPException, handlers.http_exception_handler)
    app.add_exception_handler(SQLAlchemyError, handlers.database_exception_handler)
    app.add_exception_handler(Exception, handlers.unhandled_exception_handler)
    app.include_router(webhooks_route.router, prefix="/api/v1")

    async def _get_session():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[importlib.import_module("db.session").get_session] = _get_session
    rate_limit.limiter.reset()
    yield app
    rate_limit.limiter.reset()


@pytest_asyncio.fixture
async def client(application):
    test_client = _REAL_ASYNC_CLIENT(
        transport=httpx.ASGITransport(app=application, raise_app_exceptions=False), base_url=BACKEND
    )
    yield test_client
    await test_client.aclose()


@pytest_asyncio.fixture
async def owner(db, tables):
    """A merchant and their active WooCommerce integration: SimpleNamespace(user_id, integration_id)."""
    encrypt = importlib.import_module("core.encryption").encrypt_token
    user = tables.User(email="owner@example.test", hashed_password="x", is_active=True)
    db.add(user)
    await db.commit()
    row = tables.Integration(
        user_id=user.id,
        platform=tables.EcommercePlatform.WOOCOMMERCE,
        store_url="https://owner-shop.example",
        status=tables.IntegrationStatus.ACTIVE,
        access_token_encrypted=encrypt("ck_2:cs_2"),
        webhook_secret_encrypted=encrypt(SECRET),
    )
    db.add(row)
    await db.commit()
    return SimpleNamespace(user_id=user.id, integration_id=row.id)


@pytest_asyncio.fixture
async def signed_in(application, webhooks_route, owner):
    """A client of the same application, signed in as `owner` (the routes read current_user.id only)."""
    application.dependency_overrides[webhooks_route.get_current_user] = lambda: SimpleNamespace(id=owner.user_id)
    test_client = _REAL_ASYNC_CLIENT(
        transport=httpx.ASGITransport(app=application, raise_app_exceptions=False), base_url=BACKEND
    )
    yield test_client
    await test_client.aclose()


@pytest.fixture
def checks(webhooks_route, monkeypatch):
    """Records what the route does after it found the integration: the signature check and the sync."""
    recorded = SimpleNamespace(
        verify=MagicMock(side_effect=lambda payload, sig, secret: sig == signature(payload, secret)),
        sync=AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        webhooks_route.WooCommerceService, "verify_webhook_signature", lambda self, *a: recorded.verify(*a)
    )
    monkeypatch.setattr(
        webhooks_route, "SyncService", lambda session: SimpleNamespace(sync_single_product=recorded.sync)
    )
    return recorded


@pytest_asyncio.fixture
async def woo_integration(db, tables):
    """factory(status=ACTIVE) -> the id of a merchant's WooCommerce integration with a webhook secret."""
    encrypt = importlib.import_module("core.encryption").encrypt_token
    user = tables.User(email="merchant@example.test", hashed_password="x", is_active=True)
    db.add(user)
    await db.commit()

    async def make(status=None):
        row = tables.Integration(
            user_id=user.id,
            platform=tables.EcommercePlatform.WOOCOMMERCE,
            store_url="https://serum-shop.example",
            status=status or tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=encrypt("ck_1:cs_1"),
            webhook_secret_encrypted=encrypt(SECRET),
        )
        db.add(row)
        await db.commit()
        return row.id

    return make


class TestAnIdThatIsNotAUuid:
    @pytest.mark.parametrize("integration_id", NOT_UUIDS)
    async def test_is_answered_as_an_unknown_integration(self, client, checks, integration_id):
        unknown = await client.post(
            f"/api/v1/webhooks/woocommerce/{uuid4()}", content=BODY, headers=headers(signature())
        )
        not_a_uuid = await client.post(
            f"/api/v1/webhooks/woocommerce/{integration_id}", content=BODY, headers=headers(signature())
        )

        assert answer(unknown) == NOT_FOUND
        assert answer(not_a_uuid) == answer(unknown)
        assert (checks.verify.call_count, checks.sync.await_count) == (0, 0)

    @pytest.mark.parametrize("integration_id", NOT_UUIDS)
    async def test_without_a_signature_or_a_payload_it_is_the_same(self, client, checks, integration_id):
        """Nothing about the request is looked at before the integration is found."""
        response = await client.post(f"/api/v1/webhooks/woocommerce/{integration_id}", content=b"not json")

        assert answer(response) == NOT_FOUND
        assert (checks.verify.call_count, checks.sync.await_count) == (0, 0)

    async def test_the_database_handler_is_not_reached(self, client, checks, webhooks_route, monkeypatch):
        """It logged str(exc) at critical level, sent the exception to Sentry and, in production, an alert."""
        handlers = importlib.import_module("core.exception_handlers")
        critical = MagicMock()
        monkeypatch.setattr(
            handlers, "logger", SimpleNamespace(critical=critical, error=MagicMock(), warning=MagicMock())
        )

        response = await client.post(
            "/api/v1/webhooks/woocommerce/not-a-uuid", content=BODY, headers=headers(signature())
        )

        assert response.status_code == 404
        critical.assert_not_called()


class TestARealIdKeepsTheOrderOfTheChecks:
    async def test_a_signed_delivery_is_processed(self, client, checks, woo_integration):
        integration_id = await woo_integration()

        response = await client.post(
            f"/api/v1/webhooks/woocommerce/{integration_id}", content=BODY, headers=headers(signature())
        )

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "success"
        checks.verify.assert_called_once()
        assert checks.sync.await_args.kwargs == {
            "integration_id": integration_id,
            "external_product_id": "123",
            "action": "update",
            "product": None,  # the delivery has the id alone
        }

    async def test_the_id_in_upper_case_is_the_same_integration(self, client, checks, woo_integration):
        """A UUID in any of its forms names the integration, as Postgres read the text before."""
        integration_id = await woo_integration()

        response = await client.post(
            f"/api/v1/webhooks/woocommerce/{str(integration_id).upper()}", content=BODY, headers=headers(signature())
        )

        assert response.status_code == 200, response.text

    async def test_an_inactive_integration_is_refused_before_the_signature(
        self, client, checks, woo_integration, tables
    ):
        integration_id = await woo_integration(tables.IntegrationStatus.DISCONNECTED)

        response = await client.post(f"/api/v1/webhooks/woocommerce/{integration_id}", content=BODY, headers=headers())

        assert response.status_code == 400
        assert response.json()["detail"] == "Integration is not active"
        checks.verify.assert_not_called()

    async def test_a_missing_signature_is_refused(self, client, checks, woo_integration):
        integration_id = await woo_integration()

        response = await client.post(f"/api/v1/webhooks/woocommerce/{integration_id}", content=BODY, headers=headers())

        assert (response.status_code, response.json()["detail"]) == (401, "Missing webhook signature")
        checks.verify.assert_not_called()

    async def test_a_wrong_signature_is_refused_before_the_payload(self, client, checks, woo_integration):
        integration_id = await woo_integration()

        response = await client.post(
            f"/api/v1/webhooks/woocommerce/{integration_id}", content=b"not json", headers=headers(signature(b"other"))
        )

        assert (response.status_code, response.json()["detail"]) == (401, "Invalid webhook signature")
        checks.sync.assert_not_awaited()

    async def test_a_shopify_integrations_id_is_unknown_here(self, client, checks, db, tables):
        user = tables.User(email="shopify-merchant@example.test", hashed_password="x", is_active=True)
        db.add(user)
        await db.commit()
        row = tables.Integration(
            user_id=user.id,
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url="serum-shop.myshopify.com",
            status=tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=b"not-used-here",
        )
        db.add(row)
        await db.commit()

        response = await client.post(
            f"/api/v1/webhooks/woocommerce/{row.id}", content=BODY, headers=headers(signature())
        )

        assert answer(response) == NOT_FOUND


class TestTheRegistrationRoutesReadTheIdTheSameWay:
    """2026-12-16 follow-up. POST /webhooks/{id}/register and DELETE /webhooks/{id}/unregister
    (signed in) compared the UUID column with the path's text as well: an id that is not a UUID
    got 503 "A database error occurred", a critical log line and, in production, an alert. Now it
    is an unknown integration (404), as on the webhook routes."""

    @pytest.mark.parametrize("integration_id", NOT_UUIDS)
    async def test_register_answers_an_unknown_integration(self, signed_in, integration_id):
        unknown = await signed_in.post(f"/api/v1/webhooks/{uuid4()}/register")
        not_a_uuid = await signed_in.post(f"/api/v1/webhooks/{integration_id}/register")

        assert answer(unknown) == NOT_FOUND
        assert answer(not_a_uuid) == NOT_FOUND

    @pytest.mark.parametrize("integration_id", NOT_UUIDS)
    async def test_unregister_answers_an_unknown_integration(self, signed_in, integration_id):
        unknown = await signed_in.delete(f"/api/v1/webhooks/{uuid4()}/unregister")
        not_a_uuid = await signed_in.delete(f"/api/v1/webhooks/{integration_id}/unregister")

        assert answer(unknown) == NOT_FOUND
        assert answer(not_a_uuid) == NOT_FOUND

    async def test_the_database_handler_is_not_reached(self, signed_in, monkeypatch):
        handlers = importlib.import_module("core.exception_handlers")
        critical = MagicMock()
        monkeypatch.setattr(
            handlers, "logger", SimpleNamespace(critical=critical, error=MagicMock(), warning=MagicMock())
        )

        registered = await signed_in.post("/api/v1/webhooks/not-a-uuid/register")
        unregistered = await signed_in.delete("/api/v1/webhooks/not-a-uuid/unregister")

        assert (registered.status_code, unregistered.status_code) == (404, 404)
        critical.assert_not_called()

    async def test_another_accounts_integration_is_unknown(self, signed_in, woo_integration):
        others = await woo_integration()

        response = await signed_in.post(f"/api/v1/webhooks/{others}/register")

        assert answer(response) == NOT_FOUND

    async def test_any_spelling_of_the_id_registers_the_integrations_own_address(
        self, signed_in, owner, webhooks_route, monkeypatch
    ):
        """The callback address names the integration as stored: the webhook routes accept any
        spelling, and the lost-answer check (BUG-506) compares Shopify's address with this one."""
        register = AsyncMock(return_value=[])
        monkeypatch.setattr(
            webhooks_route.WooCommerceService, "register_webhooks", lambda self, **kwargs: register(**kwargs)
        )
        monkeypatch.setattr(webhooks_route, "get_access_token", AsyncMock(return_value="ck_2:cs_2"))

        response = await signed_in.post(f"/api/v1/webhooks/{str(owner.integration_id).upper()}/register")

        assert response.status_code == 200, response.text
        address = f"{BACKEND}/api/v1/webhooks/woocommerce/{owner.integration_id}"
        assert register.await_args.kwargs["callback_url"] == address
        assert response.json()["callback_url"] == address

    async def test_a_slash_at_the_end_of_the_backend_url_is_not_doubled(
        self, signed_in, owner, webhooks_route, settings, monkeypatch
    ):
        """The address webhook_registration.py registers too (it strips the slash): with "//api" the
        lost-answer check would not recognize the subscription made at connect time."""
        register = AsyncMock(return_value=[])
        monkeypatch.setattr(
            webhooks_route.WooCommerceService, "register_webhooks", lambda self, **kwargs: register(**kwargs)
        )
        monkeypatch.setattr(webhooks_route, "get_access_token", AsyncMock(return_value="ck_2:cs_2"))
        monkeypatch.setattr(settings, "BACKEND_URL", f"{BACKEND}/")

        response = await signed_in.post(f"/api/v1/webhooks/{owner.integration_id}/register")

        assert response.status_code == 200, response.text
        address = f"{BACKEND}/api/v1/webhooks/woocommerce/{owner.integration_id}"
        assert register.await_args.kwargs["callback_url"] == address

    async def test_nor_for_a_shopify_integration(
        self, signed_in, owner, db, tables, webhooks_route, settings, monkeypatch
    ):
        """The Shopify branch builds its address the same way (review of 2026-12-21: only the
        WooCommerce branch had a test)."""
        integration = await db.get(tables.Integration, owner.integration_id)
        integration.platform = tables.EcommercePlatform.SHOPIFY
        integration.store_url = "owner-shop.myshopify.com"
        await db.commit()
        register = AsyncMock(return_value=[])
        monkeypatch.setattr(
            webhooks_route.ShopifyService, "register_webhooks", lambda self, **kwargs: register(**kwargs)
        )
        monkeypatch.setattr(webhooks_route, "get_access_token", AsyncMock(return_value="shpat_test"))
        monkeypatch.setattr(settings, "BACKEND_URL", f"{BACKEND}/")

        response = await signed_in.post(f"/api/v1/webhooks/{owner.integration_id}/register")

        assert response.status_code == 200, response.text
        address = f"{BACKEND}/api/v1/webhooks/shopify/{owner.integration_id}"
        assert register.await_args.kwargs["callback_url"] == address


class TestTheUnknownIdLogLine:
    """The webhook routes need no sign-in, so the path's text is anyone's: the unknown-id warning
    logs the parsed id, or that there was none, never the text (it could forge log lines)."""

    async def test_carries_no_text_of_the_path(self, client, checks, webhooks_route, monkeypatch):
        warning = MagicMock()
        monkeypatch.setattr(
            webhooks_route, "logger", SimpleNamespace(warning=warning, info=MagicMock(), error=MagicMock())
        )

        woo = await client.post(
            "/api/v1/webhooks/woocommerce/forged%0Aline", content=BODY, headers=headers(signature())
        )
        shop = await client.post("/api/v1/webhooks/shopify/forged%0Aline", content=BODY)

        assert (woo.status_code, shop.status_code) == (404, 404)
        assert [call.args for call in warning.call_args_list] == [
            ("WooCommerce webhook for unknown integration: %s", "(not a UUID)"),
            ("Shopify webhook for unknown integration: %s", "(not a UUID)"),
        ]

    async def test_an_unknown_uuid_is_logged_as_parsed(self, client, checks, webhooks_route, monkeypatch):
        warning = MagicMock()
        monkeypatch.setattr(
            webhooks_route, "logger", SimpleNamespace(warning=warning, info=MagicMock(), error=MagicMock())
        )
        unknown = uuid4()

        await client.post(f"/api/v1/webhooks/woocommerce/{str(unknown).upper()}", content=BODY)

        assert warning.call_args.args == ("WooCommerce webhook for unknown integration: %s", unknown)


class TestTheLogsNameTheTypeOfAnErrorOnly:
    """2026-12-21. The payload's parse error and a failed unregistration were logged with the
    exception's text; now with its type only."""

    async def test_a_signed_payload_that_is_not_json(self, client, checks, woo_integration, caplog):
        integration_id = await woo_integration()
        body = b"not json"

        with caplog.at_level("DEBUG"):
            response = await client.post(
                f"/api/v1/webhooks/woocommerce/{integration_id}", content=body, headers=headers(signature(body))
            )

        assert (response.status_code, response.json()["detail"]) == (400, "Invalid JSON payload")
        messages = [record.getMessage() for record in caplog.records]
        assert "Failed to parse WooCommerce webhook payload: JSONDecodeError" in messages
        assert not any("Expecting value" in message for message in messages)
        checks.sync.assert_not_awaited()

    async def test_a_failed_unregistration(self, signed_in, owner, db, tables, webhooks_route, monkeypatch, caplog):
        integration = await db.get(tables.Integration, owner.integration_id)
        integration.webhook_ids = ["11", "12"]
        await db.commit()

        async def refuse(self, **kwargs):
            raise httpx.ConnectError("refused: https://owner-shop.example/wp-json/wc/v3/webhooks/11")

        monkeypatch.setattr(webhooks_route.WooCommerceService, "unregister_webhooks", refuse)

        with caplog.at_level("DEBUG"):
            response = await signed_in.delete(f"/api/v1/webhooks/{owner.integration_id}/unregister")

        assert (response.status_code, response.json()["status"]) == (200, "partial")
        messages = [record.getMessage() for record in caplog.records]
        assert "Failed to unregister webhooks: ConnectError" in messages
        assert not any("owner-shop.example/wp-json" in message for message in messages)
