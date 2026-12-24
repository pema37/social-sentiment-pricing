"""
BUG-490 follow-up: register_webhooks put str(e) of a request that failed into
WebhookRegistration.error.

POST /api/v1/webhooks/{id}/register (api/v1/routes/webhooks.py) returns that error to the
client in its "details", and WebhookRegistrationService logs it. The text of an httpx error
names URLs (a redirect's names the address it points to), a GraphQL error's carries
Shopify's messages, and an answer that is not JSON gave json's parser message.

Now the error is a fixed text for each kind of failure (shopify_webhooks._request_error_text),
the errors whose messages were already fixed keep them (a store URL that is not allowed, a
shop host that does not resolve, a store answer that was refused, and the GRAPHQL_* texts of
an answer ShopifyService._graphql() cannot read), and the log line has the exception's type
and HTTP status, never its text.

The real ShopifyService and RetryableClient behind the `network` fixture (conftest.py); the
route test runs the real route module with the production exception handlers, the database a
stand-in session (the route compares the integrations' UUID column with the text of the
path, which SQLite's UUID type cannot bind: see test_r2b_errors_fixed_texts.py).
"""

import importlib
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

# The first test pays for importing the route module and what it imports.
pytestmark = pytest.mark.timeout(300)

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
TOKEN = "shpat_the_merchants_access_token"
BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL
CALLBACK_URL = f"{BACKEND}/api/v1/webhooks/shopify/1"
LOGGER = "services.integration.shopify_webhooks"
TOPICS = ["products/create", "products/update", "products/delete", "app/subscriptions_update", "app/uninstalled"]

# Text only the remote side (or the way to it) could have produced: it must not come back.
REMOTE_TEXT = "REMOTE-qx9k-<script>-internal-10.0.0.5"
INTERNAL_ADDRESS = "10.0.0.5"
LEAKS = (REMOTE_TEXT, "qx9k", INTERNAL_ADDRESS, "graphql.json", "admin/api", "Expecting value")


def _raise(error: Exception):
    def answer(_request: httpx.Request) -> httpx.Response:
        raise error

    return answer


def _webhooks():
    return importlib.import_module("services.integration.shopify_webhooks")


def _service():
    return importlib.import_module("services.integration.shopify_service")


# (what the shop answers every request with, the error each topic gets, the exception type logged)
FAILURES = [
    pytest.param(
        httpx.Response(500, text=REMOTE_TEXT),
        lambda: _webhooks().WEBHOOK_HTTP_ERROR,
        "HTTPStatusError 500",
        id="http-500",
    ),
    pytest.param(
        httpx.Response(401, json={"errors": REMOTE_TEXT}),
        lambda: _webhooks().WEBHOOK_HTTP_ERROR,
        "HTTPStatusError 401",
        id="http-401",
    ),
    pytest.param(
        httpx.Response(302, headers={"Location": f"http://{INTERNAL_ADDRESS}:8080/qx9k-internal"}),
        lambda: _webhooks().WEBHOOK_HTTP_ERROR,
        "HTTPStatusError 302",
        id="redirect-to-an-internal-address",
    ),
    pytest.param(
        httpx.Response(200, json={"errors": [{"message": REMOTE_TEXT, "extensions": {"code": "ACCESS_DENIED"}}]}),
        lambda: _webhooks().WEBHOOK_GRAPHQL_ERROR,
        "ShopifyGraphQLError",
        id="graphql-error",
    ),
    pytest.param(
        httpx.Response(200, json={"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}]}),
        lambda: _webhooks().WEBHOOK_THROTTLED,
        "ShopifyThrottledError",
        id="throttled",
    ),
    pytest.param(
        httpx.Response(200, json={"errors": [{"message": REMOTE_TEXT, "extensions": {"code": "THROTTLED"}}]}),
        lambda: _webhooks().WEBHOOK_THROTTLED,
        "ShopifyThrottledError",
        id="throttled-with-another-message",
    ),
    pytest.param(
        httpx.Response(200, text=f"<html>{REMOTE_TEXT}</html>"),
        lambda: _webhooks().WEBHOOK_ANSWER_UNREADABLE,
        "JSONDecodeError",
        id="not-json",
    ),
    pytest.param(
        httpx.Response(200, json=[REMOTE_TEXT]),
        lambda: _service().GRAPHQL_ANSWER_NOT_AN_OBJECT,
        "ValueError",
        id="answer-a-list",
    ),
    pytest.param(
        httpx.Response(200, json={"data": [REMOTE_TEXT]}),
        lambda: _service().GRAPHQL_DATA_NOT_AN_OBJECT,
        "ValueError",
        id="data-a-list",
    ),
    pytest.param(httpx.Response(200, json={}), lambda: _service().GRAPHQL_NO_DATA, "ValueError", id="no-data"),
    pytest.param(
        httpx.Response(200, json={"errors": REMOTE_TEXT}),
        lambda: _service().GRAPHQL_ERRORS_UNREADABLE,
        "ShopifyGraphQLError",
        id="errors-unreadable",
    ),
    pytest.param(
        _raise(httpx.ConnectError(f"connect to {INTERNAL_ADDRESS} failed: {REMOTE_TEXT}")),
        lambda: _webhooks().WEBHOOK_REQUEST_FAILED,
        "ConnectError",
        id="connection-error",
    ),
    pytest.param(
        _raise(httpx.ReadTimeout(f"read timed out: {REMOTE_TEXT}")),
        lambda: _webhooks().WEBHOOK_REQUEST_FAILED,
        "ReadTimeout",
        id="timeout",
    ),
    pytest.param(
        _raise(httpx.RemoteProtocolError(f"peer closed the connection: {REMOTE_TEXT}")),
        lambda: _webhooks().WEBHOOK_REQUEST_FAILED,
        "RemoteProtocolError",
        id="broken-answer",
    ),
]


@pytest.fixture
def svc(network):
    return _service().ShopifyService()


class TestARequestThatFailed:
    @pytest.mark.parametrize("answer,error,logged", FAILURES)
    async def test_gives_a_fixed_text_and_logs_the_type(self, svc, network, caplog, answer, error, logged):
        caplog.set_level(logging.DEBUG)
        network.answer("POST", GRAPHQL_URL, answer)

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        assert [(r.topic, r.success, r.webhook_id, r.error) for r in results] == [
            (topic, False, None, error()) for topic in TOPICS
        ]
        warnings = [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]
        assert len(warnings) == len(TOPICS)
        assert all(w.endswith(f"was not registered: the request failed: {logged}") for w in warnings), warnings
        everything_logged = " ".join(r.getMessage() for r in caplog.records if r.name == LOGGER)
        assert not any(leak in everything_logged for leak in LEAKS)
        assert TOKEN not in " ".join(r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize(
        "error_class,module",
        [
            pytest.param("StoreUrlNotAllowedError", "services.integration.http_client", id="store-url-not-allowed"),
            pytest.param("ShopLookupFailedError", "services.integration.http_client", id="shop-host-not-resolved"),
            pytest.param("StoreAnswerRefusedError", "services.integration.http_client", id="answer-refused"),
            pytest.param("InvalidShopDomainError", "services.integration.shopify_auth", id="not-a-shop"),
        ],
    )
    def test_errors_with_a_fixed_message_keep_it(self, error_class, module):
        cls = getattr(importlib.import_module(module), error_class)

        assert _webhooks()._request_error_text(cls()) == cls.MESSAGE

    def test_every_text_is_fixed(self):
        """None of the texts is built from the error: the same error class with any text gives the same result."""
        text = _webhooks()._request_error_text
        request = httpx.Request("POST", GRAPHQL_URL)

        assert text(httpx.ConnectError("a", request=request)) == text(httpx.ConnectError("b", request=request))
        assert text(ValueError("a")) == text(ValueError("b")) == _webhooks().WEBHOOK_ANSWER_UNREADABLE
        graphql_error = _service().ShopifyGraphQLError
        assert text(graphql_error("GraphQL error: a")) == text(graphql_error("GraphQL error: b"))


# ---------------------------------------------------------------------------
# POST /api/v1/webhooks/{id}/register: what the client is answered
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def webhooks_route(real_application_modules):
    return importlib.import_module("api.v1.routes.webhooks")


@pytest.fixture
async def register_client(webhooks_route, tables):
    """
    register_client() -> (an httpx client of an app with the webhooks router at /api/v1, the
    merchant signed in, the production exception handlers; the merchant's ACTIVE Shopify
    integration, as the stand-in session finds it).
    """
    from fastapi import FastAPI, HTTPException
    from slowapi.errors import RateLimitExceeded
    from sqlalchemy.exc import SQLAlchemyError

    rate_limit = importlib.import_module("core.rate_limit")
    handlers = importlib.import_module("core.exception_handlers")
    encrypt = importlib.import_module("core.encryption").encrypt_token
    merchant = SimpleNamespace(id=uuid4(), email="merchant@example.test", is_active=True)
    integration = tables.Integration(
        id=uuid4(),
        user_id=merchant.id,
        platform=tables.EcommercePlatform.SHOPIFY,
        store_url=SHOP,
        status=tables.IntegrationStatus.ACTIVE,
        access_token_encrypted=encrypt(TOKEN),
    )
    found = SimpleNamespace(
        scalars=lambda: SimpleNamespace(first=lambda: integration), scalar_one_or_none=lambda: integration.status
    )
    session = SimpleNamespace(execute=AsyncMock(return_value=found), add=MagicMock(), commit=AsyncMock())

    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    app.add_exception_handler(HTTPException, handlers.http_exception_handler)
    app.add_exception_handler(SQLAlchemyError, handlers.database_exception_handler)
    app.add_exception_handler(Exception, handlers.unhandled_exception_handler)
    app.include_router(webhooks_route.router, prefix="/api/v1")

    async def _get_session():
        yield session

    app.dependency_overrides[importlib.import_module("db.session").get_session] = _get_session
    app.dependency_overrides[webhooks_route.get_current_user] = lambda: merchant
    rate_limit.limiter.reset()
    client = _REAL_ASYNC_CLIENT(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=BACKEND)
    try:
        yield client, integration
    finally:
        await client.aclose()
        rate_limit.limiter.reset()


class TestTheRegisterRoute:
    @pytest.mark.parametrize("answer,error,logged", FAILURES)
    async def test_answers_the_fixed_texts_and_nothing_of_the_failure(
        self, register_client, network, answer, error, logged
    ):
        client, integration = register_client
        network.answer("POST", GRAPHQL_URL, answer)

        response = await client.post(f"/api/v1/webhooks/{integration.id}/register")

        assert response.status_code == 200, response.text
        body = response.json()
        assert (body["status"], body["registered"], body["failed"]) == ("completed", 0, len(TOPICS))
        assert [(d["topic"], d["success"], d["webhook_id"], d["error"]) for d in body["details"]] == [
            (topic, False, None, error()) for topic in TOPICS
        ]
        # The answer names no address but the integration's own callback URL, which the route returns.
        assert body["callback_url"] == f"{BACKEND}/api/v1/webhooks/shopify/{integration.id}"
        details = str(body["details"])
        assert not any(leak in response.text for leak in LEAKS), response.text
        assert SHOP not in details and "://" not in details
        assert TOKEN not in response.text

    async def test_a_registration_shopify_confirmed_is_answered_with_the_ids(self, register_client, network):
        """The positive control."""
        client, integration = register_client
        created = {"webhookSubscription": {"id": "gid://shopify/WebhookSubscription/9"}, "userErrors": []}
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"data": {"webhookSubscriptionCreate": created}}))

        response = await client.post(f"/api/v1/webhooks/{integration.id}/register")

        assert response.status_code == 200, response.text
        assert [(d["success"], d["webhook_id"], d["error"]) for d in response.json()["details"]] == [
            (True, "9", None)
        ] * len(TOPICS)
        assert integration.webhook_ids == ["9"] * len(TOPICS)
