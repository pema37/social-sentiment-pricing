"""
ShopifyService._graphql: every answer it cannot read is a ValueError (BUG-471), and Shopify's
GraphQL cost limit slows a store down before Shopify refuses its requests (BUG-472).

BUG-471: _graphql took every answer for a JSON object with a list of error objects, and
returned its "data" as it was. A body that was a list, a string or null, an "errors" that was
text or held anything but objects, or a message that was not text raised AttributeError or
TypeError, and a "data" that was null or not an object made the caller raise AttributeError.
The callers catch ValueError and httpx errors: the result was an unreadable 500 or a crashed
task instead of their usual failure. An answer with neither data nor errors came back as {}
(no "data") or null: a caller that takes a missing payload for success took {} for one. A
GraphQL answer has data, or errors that say why it has none (GraphQL spec, 7.1.1-7.1.2). Now
each such answer raises ValueError with a fixed message, and every answer that could be read
is read as before.

BUG-472: the GraphQL Admin API limits by query cost. Every answer reports the app's bucket for
the store in extensions.cost.throttleStatus, and a request the bucket cannot pay for comes back
(HTTP 200) as a GraphQL error with extensions.code "THROTTLED". Nothing read either: the
tracker only knew the REST call-limit header. Now each answer's cost updates the store's
rate-limit state, so the store's next request waits while its bucket refills, and THROTTLED
raises ShopifyThrottledError (a ValueError, as the error was, and a RateLimitedError) with the
seconds to wait.

The real service, RetryableClient and rate-limit tracker; Shopify behind an
httpx.MockTransport (conftest.py). Time is a clock the tests move, and what the tracker
would sleep is recorded instead of slept. Application modules are imported inside fixtures.
"""

import asyncio
import importlib
import logging
import pickle
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

SHOP = "my-store.myshopify.com"
OTHER_SHOP = "other-store.myshopify.com"
TOKEN = "shpat_the_merchants_access_token"
QUERY = "{ shop { id } }"
DATA = {"shop": {"id": "gid://shopify/Shop/1"}}
LOGGER = "services.integration.shopify_service"
START = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
CALLBACK_URL = "https://api.actualprice.test/api/v1/webhooks/shopify/1"
THROTTLED_MESSAGE = "GraphQL error: Throttled"
# Text only the remote side could have produced; it must not come back in a message.
REMOTE_TEXT = "REMOTE-qx9k-<script>"


def _module(name: str):
    return importlib.import_module(name)


def cost(available, *, requested=1, bucket=2000.0, restore=100.0) -> dict:
    """extensions.cost as Shopify sends it (a Standard plan's bucket unless told otherwise)."""
    return {
        "requestedQueryCost": requested,
        "actualQueryCost": requested,
        "throttleStatus": {"maximumAvailable": bucket, "currentlyAvailable": available, "restoreRate": restore},
    }


def answered(data=None, *, with_cost: dict | None = None) -> dict:
    body: dict = {"data": DATA if data is None else data}
    if with_cost is not None:
        body["extensions"] = {"cost": with_cost}
    return body


def throttled(with_cost: dict | None = None) -> dict:
    """A THROTTLED answer: Shopify ran nothing, so the cost has no actual figure."""
    body: dict = {
        "errors": [
            {
                "message": "Throttled",
                "extensions": {"code": "THROTTLED", "documentation": "https://shopify.dev/api/usage/rate-limits"},
            }
        ]
    }
    if with_cost is not None:
        body["extensions"] = {"cost": {**with_cost, "actualQueryCost": None}}
    return body


def json_text(text: str, headers: dict | None = None) -> httpx.Response:
    """An answer whose body is this JSON text, as it is (httpx's json= cannot send a bare null)."""
    return httpx.Response(200, content=text.encode(), headers={"content-type": "application/json", **(headers or {})})


@pytest.fixture
def shopify(network, monkeypatch):
    """
    The modules, imported fresh for this file; no (shop, served version) pair reported yet
    (BUG-463's warning is logged once per pair and process).
    """
    service = _module("services.integration.shopify_service")
    monkeypatch.setattr(service, "_api_version_mismatches", set(), raising=False)
    return SimpleNamespace(
        service=service,
        rate_limit=_module("services.integration.rate_limit"),
        exceptions=_module("services.integration.exceptions"),
        http_client=_module("services.integration.http_client"),
        retry=_module("services.integration.retry"),
        schemas=_module("services.integration.schemas"),
        products=_module("services.integration.shopify_products"),
    )


@pytest.fixture
def svc(shopify):
    return shopify.service.ShopifyService()


def graphql_url(shopify, shop: str = SHOP) -> str:
    return f"https://{shop}/admin/api/{shopify.service.ShopifyService.API_VERSION}/graphql.json"


class _Clock:
    """Stands in for the datetime class rate_limit.py uses: now() is what the test says."""

    def __init__(self):
        self.current = START

    def now(self, tz=None):
        return self.current

    def advance(self, seconds: float) -> None:
        self.current += timedelta(seconds=seconds)


@pytest.fixture
def clock(shopify, monkeypatch):
    c = _Clock()
    monkeypatch.setattr(shopify.rate_limit, "datetime", c)
    return c


@pytest.fixture
def sleeps(shopify, clock, network, monkeypatch):
    """
    What the tracker sleeps before a request (wait_if_needed): (seconds, requests sent by
    then), recorded instead of slept, the clock moved on by as much.
    """
    slept: list[tuple[float, int]] = []

    async def sleep(seconds):
        slept.append((seconds, len(network.requests)))
        clock.advance(seconds)

    monkeypatch.setattr(shopify.rate_limit, "asyncio", SimpleNamespace(sleep=sleep, Lock=asyncio.Lock))
    return slept


async def ask(shopify, network, body=None, *, response: httpx.Response | None = None, shop: str = SHOP):
    """One _graphql call on a real RetryableClient that does not retry; Shopify answers `body` (or `response`)."""
    network.answer(
        "POST", graphql_url(shopify, shop), response if response is not None else httpx.Response(200, json=body)
    )
    retry_config = shopify.retry.RetryConfig(max_retries=0)
    async with shopify.http_client.RetryableClient(shop, "shopify", retry_config, timeout=5.0) as rc:
        return await shopify.service.ShopifyService()._graphql(rc, shop, TOKEN, QUERY)


async def state_of(shopify, shop: str = SHOP):
    return await shopify.rate_limit.rate_limit_tracker.get_state(shop)


# ──────────────────────────────────────────────
# BUG-471: an answer that cannot be read is a ValueError
# ──────────────────────────────────────────────

NOT_AN_OBJECT = [
    pytest.param("[]", id="empty-list"),
    pytest.param('[{"data": {"shop": {"id": "1"}}}]', id="list-of-answers"),
    pytest.param('"Throttled"', id="string"),
    pytest.param("42", id="number"),
    pytest.param("true", id="boolean"),
    pytest.param("null", id="null"),
]

UNREADABLE_ERRORS = [
    pytest.param("Not Found", id="text"),
    pytest.param({"query": "Required parameter missing or invalid"}, id="object"),
    pytest.param(1, id="number"),
    pytest.param(True, id="boolean"),
    pytest.param(["Throttled"], id="list-of-text"),
    pytest.param([{"message": "a"}, "b"], id="object-then-text"),
    pytest.param([None], id="list-of-null"),
    pytest.param([["nested"]], id="list-of-lists"),
]

# Answers with neither data nor errors (JSON text).
NEITHER_DATA_NOR_ERRORS = [
    pytest.param('{"data": null}', id="null-data"),
    pytest.param("{}", id="no-data"),
    pytest.param('{"data": null, "errors": []}', id="null-data-empty-errors"),
    pytest.param('{"errors": []}', id="empty-errors"),
    pytest.param('{"data": null, "errors": null}', id="null-data-null-errors"),
    pytest.param('{"extensions": {"cost": {"requestedQueryCost": 1}}}', id="extensions-only"),
]


class TestAnAnswerThatCannotBeReadIsAValueError:
    @pytest.mark.parametrize("text", NOT_AN_OBJECT)
    async def test_a_body_that_is_not_an_object(self, shopify, network, text):
        with pytest.raises(ValueError) as raised:
            await ask(shopify, network, response=json_text(text))

        assert type(raised.value) is ValueError
        assert str(raised.value) == shopify.service.GRAPHQL_ANSWER_NOT_AN_OBJECT

    @pytest.mark.parametrize("errors", UNREADABLE_ERRORS)
    async def test_errors_that_are_not_a_list_of_objects(self, shopify, network, errors):
        """Still an answer with errors: a ShopifyGraphQLError (a ValueError), with no code to go by."""
        with pytest.raises(ValueError) as raised:
            await ask(shopify, network, {"data": None, "errors": errors})

        assert type(raised.value) is shopify.service.ShopifyGraphQLError
        assert str(raised.value) == shopify.service.GRAPHQL_ERRORS_UNREADABLE
        assert str(raised.value).startswith("GraphQL error")
        assert (raised.value.codes, raised.value.has_codeless_error) == ((), True)

    @pytest.mark.parametrize(
        ("errors", "message"),
        [
            pytest.param([{"message": None}], "GraphQL error: ", id="null"),
            pytest.param([{"message": 42}, {"message": "b"}], "GraphQL error: ; b", id="number-then-text"),
            pytest.param([{"message": {"text": "a"}}], "GraphQL error: ", id="object"),
        ],
    )
    async def test_error_messages_that_are_not_text_add_nothing(self, shopify, network, errors, message):
        """As an error without a message always did; such a message used to raise TypeError."""
        with pytest.raises(ValueError) as raised:
            await ask(shopify, network, {"errors": errors})

        assert type(raised.value) is shopify.service.ShopifyGraphQLError
        assert str(raised.value) == message

    @pytest.mark.parametrize("data", [[], [DATA], "data", 3, 0, False, True])
    async def test_data_that_is_not_an_object(self, shopify, network, data):
        with pytest.raises(ValueError) as raised:
            await ask(shopify, network, {"data": data})

        assert type(raised.value) is ValueError
        assert str(raised.value) == shopify.service.GRAPHQL_DATA_NOT_AN_OBJECT

    @pytest.mark.parametrize("text", NEITHER_DATA_NOR_ERRORS)
    async def test_an_answer_with_neither_data_nor_errors(self, shopify, network, text):
        """
        Null data reached the callers as null (their .get() raised); no "data" came back as {}, a
        success to the callers that take a missing payload for one (TestNoDataIsNotASuccess).
        """
        with pytest.raises(ValueError) as raised:
            await ask(shopify, network, response=json_text(text))

        assert type(raised.value) is ValueError
        assert str(raised.value) == shopify.service.GRAPHQL_NO_DATA

    @pytest.mark.parametrize(
        "body",
        [[REMOTE_TEXT], {"errors": REMOTE_TEXT}, {"errors": [REMOTE_TEXT]}, {"data": REMOTE_TEXT}],
        ids=["body", "errors", "error", "data"],
    )
    async def test_the_message_is_fixed(self, shopify, network, body):
        with pytest.raises(ValueError) as raised:
            await ask(shopify, network, body)

        assert REMOTE_TEXT not in str(raised.value)

    async def test_the_served_version_is_still_reported_first(self, shopify, network, caplog):
        """BUG-463's warning explains an answer the code cannot read: it comes before the body is read."""
        served = "2026-01" if shopify.service.ShopifyService.API_VERSION != "2026-01" else "2026-04"

        with caplog.at_level(logging.WARNING, logger=LOGGER), pytest.raises(ValueError):
            await ask(shopify, network, response=json_text("[]", headers={"X-Shopify-API-Version": served}))

        [warning] = [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]
        assert served in warning


class TestAnAnswerThatCanBeReadIsReadAsBefore:
    @pytest.mark.parametrize(
        ("body", "data"),
        [
            pytest.param({"data": DATA}, DATA, id="data"),
            pytest.param({"data": DATA, "errors": []}, DATA, id="no-errors"),
            pytest.param({"data": DATA, "errors": None}, DATA, id="null-errors"),
            pytest.param({"data": DATA, "extensions": {"cost": cost(1997, requested=3)}}, DATA, id="with-cost"),
            pytest.param({"data": DATA, "extensions": "anything"}, DATA, id="odd-extensions"),
            pytest.param({"data": {}}, {}, id="empty-data"),
        ],
    )
    async def test_the_data(self, shopify, network, body, data):
        assert await ask(shopify, network, body) == data

    @pytest.mark.parametrize(
        ("errors", "message", "codes"),
        [
            pytest.param([{"message": "a"}, {"message": "b"}], "GraphQL error: a; b", (), id="two"),
            pytest.param([{}], "GraphQL error: ", (), id="no-message"),
            pytest.param(
                [
                    {
                        "message": "Access denied for productVariantsBulkUpdate field.",
                        "extensions": {"code": "ACCESS_DENIED"},
                    }
                ],
                "GraphQL error: Access denied for productVariantsBulkUpdate field.",
                ("ACCESS_DENIED",),
                id="access-denied",
            ),
            pytest.param([{"message": "Throttled"}], THROTTLED_MESSAGE, (), id="throttled-text-without-the-code"),
        ],
    )
    async def test_errors_are_a_shopify_graphql_error_with_shopifys_messages(
        self, shopify, network, errors, message, codes
    ):
        """
        The message _graphql has always raised, on a ValueError subclass that also keeps the
        errors' codes (BUG-470 follow-up): product_sync_service tells by them whether Shopify
        refused a productCreate before running it.
        """
        with pytest.raises(ValueError) as raised:
            await ask(shopify, network, {"data": None, "errors": errors})

        assert type(raised.value) is shopify.service.ShopifyGraphQLError
        assert str(raised.value) == message
        assert raised.value.codes == codes

    async def test_an_answer_that_is_not_json_raises_what_it_raised(self, shopify, network):
        """json.JSONDecodeError, which shopify_products reads as "Shopify's answer is not JSON"."""
        with pytest.raises(ValueError) as raised:
            await ask(shopify, network, response=httpx.Response(200, text="<html>maintenance</html>"))

        assert type(raised.value).__name__ == "JSONDecodeError"


def coded(code: object, message: str = "Shopify's message") -> dict:
    """A GraphQL error whose extensions.code is `code`."""
    return {"message": message, "extensions": {"code": code}}


class TestTheErrorsCodes:
    """
    BUG-470 follow-up: ShopifyGraphQLError.codes keeps the errors' extensions.code, in their
    order and each once, () when none has one; has_codeless_error says that an error of the
    answer has none (or that the errors cannot be read), so that the codes do not tell the
    whole answer. _graphql raised a plain ValueError and dropped them: product_sync_service
    could not tell a productCreate Shopify refused before running it (ACCESS_DENIED, ...) from
    one that may have run (INTERNAL_SERVER_ERROR), and warned that the product might exist
    after either.
    """

    @pytest.mark.parametrize(
        ("errors", "codes", "codeless"),
        [
            pytest.param([coded("ACCESS_DENIED")], ("ACCESS_DENIED",), False, id="one"),
            pytest.param(
                [coded("SHOP_INACTIVE"), coded("INTERNAL_SERVER_ERROR"), coded("SHOP_INACTIVE")],
                ("SHOP_INACTIVE", "INTERNAL_SERVER_ERROR"),
                False,
                id="in-order-each-once",
            ),
            pytest.param([coded("ACCESS_DENIED"), {"message": "m"}], ("ACCESS_DENIED",), True, id="one-without-code"),
            pytest.param([{"message": "m", "extensions": {}}], (), True, id="extensions-without-code"),
            pytest.param([{"message": "m", "extensions": "ACCESS_DENIED"}], (), True, id="extensions-not-an-object"),
            pytest.param([coded(5), coded(None), coded(""), coded(["ACCESS_DENIED"])], (), True, id="not-text"),
            pytest.param([coded("ACCESS_DENIED"), "b"], ("ACCESS_DENIED",), True, id="errors-not-all-objects"),
        ],
    )
    async def test_the_codes(self, shopify, network, errors, codes, codeless):
        with pytest.raises(shopify.service.ShopifyGraphQLError) as raised:
            await ask(shopify, network, {"data": None, "errors": errors})

        assert (raised.value.codes, raised.value.has_codeless_error) == (codes, codeless)

    async def test_the_message_is_the_one_it_was(self, shopify, network):
        """shopify_products classifies a failed cursor page by the message's first words: they stay."""
        message = "Query cost is 2003, which exceeds the single query max cost limit (1000)."

        with pytest.raises(ValueError) as raised:
            await ask(shopify, network, {"errors": [coded("MAX_COST_EXCEEDED", message)]})

        assert str(raised.value) == f"GraphQL error: {message}"
        assert raised.value.args == (f"GraphQL error: {message}",)

    async def test_a_throttled_request_raises_one_too(self, shopify, network, clock):
        with pytest.raises(shopify.service.ShopifyGraphQLError) as raised:
            await ask(shopify, network, throttled(cost(0, requested=10)))

        assert type(raised.value) is shopify.service.ShopifyThrottledError
        assert isinstance(raised.value, shopify.exceptions.RateLimitedError)
        assert (raised.value.codes, raised.value.has_codeless_error) == (("THROTTLED",), False)

    def test_made_by_hand(self, shopify):
        error = shopify.service.ShopifyGraphQLError("GraphQL error: x")
        throttled_error = shopify.service.ShopifyThrottledError(store_url=SHOP, retry_after=3)

        assert (str(error), error.codes, error.has_codeless_error) == ("GraphQL error: x", (), False)
        assert (throttled_error.codes, throttled_error.has_codeless_error) == (("THROTTLED",), False)

    def test_the_error_survives_pickling(self, shopify):
        """Celery may pickle what a task raised."""
        error = shopify.service.ShopifyGraphQLError(
            "GraphQL error: x", codes=("ACCESS_DENIED", "INTERNAL_SERVER_ERROR"), has_codeless_error=True
        )

        copy = pickle.loads(pickle.dumps(error))

        assert type(copy) is shopify.service.ShopifyGraphQLError
        assert (str(copy), copy.codes, copy.has_codeless_error) == (
            "GraphQL error: x",
            ("ACCESS_DENIED", "INTERNAL_SERVER_ERROR"),
            True,
        )


class TestTheCallersGetTheirUsualFailure:
    """With a body that is a JSON list each of these raised AttributeError, which none of them catches."""

    LIST_BODY = json_text('[{"data": {}}]')

    async def test_health_check(self, svc, shopify, network):
        network.answer("POST", graphql_url(shopify), self.LIST_BODY)

        assert await svc.health_check(SHOP, TOKEN) == shopify.schemas.ConnectionStatus.UNHEALTHY

    async def test_verify_credentials(self, svc, shopify, network):
        network.answer("POST", graphql_url(shopify), self.LIST_BODY)

        assert await svc.verify_credentials(SHOP, TOKEN) is False

    async def test_validate_token_or_raise(self, svc, shopify, network):
        network.answer("POST", graphql_url(shopify), self.LIST_BODY)

        with pytest.raises(ValueError, match=shopify.service.GRAPHQL_ANSWER_NOT_AN_OBJECT):
            await svc.validate_token_or_raise(SHOP, TOKEN, integration_id="integration-1")

    async def test_fetch_products(self, svc, shopify, network):
        network.answer("POST", graphql_url(shopify), self.LIST_BODY)

        result = await svc.fetch_products(SHOP, TOKEN)

        assert (result.success, result.error) == (False, shopify.service.GRAPHQL_ANSWER_NOT_AN_OBJECT)

    async def test_fetch_product_cursors(self, svc, shopify, network):
        network.answer("POST", graphql_url(shopify), self.LIST_BODY)

        with pytest.raises(shopify.products.ProductCursorEnumerationError) as raised:
            await svc.fetch_product_cursors(SHOP, TOKEN)

        assert shopify.service.GRAPHQL_ANSWER_NOT_AN_OBJECT in str(raised.value)
        assert raised.value.pages_read == 0

    @pytest.mark.parametrize("response", [LIST_BODY, json_text('{"data": null}')], ids=["list", "null-data"])
    async def test_fetch_single_product(self, svc, shopify, network, response):
        network.answer("POST", graphql_url(shopify), response)

        assert await svc.fetch_single_product(SHOP, TOKEN, "42") is None

    async def test_update_price(self, svc, shopify, network):
        """The product fetch and the mutation both get the list: a FAILED push, not an exception."""
        network.answer("POST", graphql_url(shopify), self.LIST_BODY)
        request = shopify.schemas.PriceUpdateRequest(external_product_id="42", external_variant_id="7", new_price=5.0)

        response = await svc.update_price(SHOP, TOKEN, request)

        assert response.result == shopify.schemas.PriceUpdateResult.FAILED
        assert response.error == shopify.service.GRAPHQL_ANSWER_NOT_AN_OBJECT
        assert len(network.requests) == 2

    async def test_register_webhooks(self, svc, shopify, network):
        network.answer("POST", graphql_url(shopify), self.LIST_BODY)

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        error = shopify.service.GRAPHQL_ANSWER_NOT_AN_OBJECT
        assert [(r.success, r.error) for r in results] == [(False, error)] * len(svc.WEBHOOK_TOPICS)


NO_DATA = [pytest.param('{"data": null}', id="null-data"), pytest.param("{}", id="no-data")]


class TestNoDataIsNotASuccess:
    """
    Callers that take a missing payload for success. Given {} for an answer with neither data
    nor errors, cancel_subscription downgraded the merchant's plan here and said the
    subscription was cancelled, though the answer never said Shopify had cancelled it (it might
    go on charging); register_webhooks reported every topic registered and unregister_webhooks
    every webhook deleted; health_check, verify_credentials and validate_token_or_raise, which
    only ask whether _graphql raised, took the store for healthy and the token for accepted.
    Such an answer is now a failure for each.
    """

    @pytest.fixture
    def billing(self, shopify, monkeypatch):
        """ShopifyBillingService for a merchant whose shop has an active subscription; no database."""
        module = _module("services.integration.shopify_billing")
        status = _module("schemas.shopify_billing").ShopifyBillingStatusResponse(
            has_active_subscription=True, tier="starter", shopify_subscription_id="gid://shopify/AppSubscription/1"
        )
        # A database without rows: no plan is recorded, so no other store pays for it (BUG-825).
        session = AsyncMock()
        session.execute.return_value = MagicMock(**{"scalar_one_or_none.return_value": None})
        service = module.ShopifyBillingService(session=session)
        integration = SimpleNamespace(id="integration-1", user_id="user-1", store_url=SHOP, settings={})
        monkeypatch.setattr(service, "_get_shopify_integration", AsyncMock(return_value=integration))
        monkeypatch.setattr(service, "_get_access_token", AsyncMock(return_value=TOKEN))
        # cancel_subscription reads the subscription through _read_subscription_status (BUG-507).
        monkeypatch.setattr(service, "_read_subscription_status", AsyncMock(return_value=(status, None)))
        monkeypatch.setattr(service, "_downgrade_local_subscription", AsyncMock())
        return service

    @pytest.mark.parametrize("text", NO_DATA)
    async def test_cancel_subscription_cancels_nothing(self, billing, shopify, network, text):
        network.answer("POST", graphql_url(shopify), json_text(text))

        response = await billing.cancel_subscription(user_id="user-1", shop_domain=SHOP)

        # A fixed text since BUG-507: it was "Failed to cancel: " and the ValueError's message.
        assert (response.success, response.message) == (
            False,
            "Could not cancel your subscription with Shopify right now, so your plan was not changed. "
            "Please try again.",
        )
        billing._downgrade_local_subscription.assert_not_awaited()
        assert len(network.requests) == 1

    @pytest.mark.parametrize("text", NO_DATA)
    async def test_register_webhooks_registers_nothing(self, svc, shopify, network, text):
        network.answer("POST", graphql_url(shopify), json_text(text))

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        error = shopify.service.GRAPHQL_NO_DATA
        assert [(r.success, r.webhook_id, r.error) for r in results] == [(False, None, error)] * len(svc.WEBHOOK_TOPICS)

    @pytest.mark.parametrize("text", NO_DATA)
    async def test_unregister_webhooks_deletes_nothing(self, svc, shopify, network, text):
        network.answer("POST", graphql_url(shopify), json_text(text))

        assert await svc.unregister_webhooks(SHOP, TOKEN, ["11", "12"]) is False
        assert len(network.requests) == 2

    @pytest.mark.parametrize("text", NO_DATA)
    async def test_the_credential_checks_confirm_nothing(self, svc, shopify, network, text):
        """An answer without a shop took the store for healthy and the token for accepted."""
        network.answer("POST", graphql_url(shopify), json_text(text))

        assert await svc.health_check(SHOP, TOKEN) == shopify.schemas.ConnectionStatus.UNHEALTHY
        assert await svc.verify_credentials(SHOP, TOKEN) is False
        with pytest.raises(ValueError) as raised:
            await svc.validate_token_or_raise(SHOP, TOKEN, integration_id="integration-1")
        assert str(raised.value) == shopify.service.GRAPHQL_NO_DATA


# ──────────────────────────────────────────────
# BUG-472: the cost bucket slows the store down
# ──────────────────────────────────────────────


class TestTheCostBucketSlowsTheStoreDown:
    async def test_a_nearly_empty_bucket_makes_the_next_request_wait_until_it_has_refilled(
        self, shopify, network, clock, sleeps
    ):
        """50 points left after a 102-point query, 100 points a second: the next request waits 0.52 s."""
        assert await ask(shopify, network, answered(with_cost=cost(50, requested=102))) == DATA

        state = await state_of(shopify)
        assert state.is_limited is True
        assert state.reset_at == START + timedelta(seconds=0.52)

        assert await ask(shopify, network, answered(with_cost=cost(1997, requested=3))) == DATA

        [(seconds, sent_before)] = sleeps
        assert seconds == pytest.approx(0.52)
        assert sent_before == 1  # slept before the second request went out
        assert len(network.requests) == 2

    async def test_a_bucket_with_room_makes_no_request_wait(self, shopify, network, clock, sleeps):
        for _ in range(3):
            assert await ask(shopify, network, answered(with_cost=cost(1990, requested=10))) == DATA

        assert sleeps == []
        assert (await state_of(shopify)).is_limited is False

    async def test_an_answer_with_errors_reports_the_bucket_too(self, shopify, network, clock):
        body = {"errors": [{"message": "Field 'x' doesn't exist on type 'Shop'"}], "extensions": {"cost": cost(0)}}

        with pytest.raises(ValueError, match="doesn't exist"):
            await ask(shopify, network, body)

        assert (await state_of(shopify)).reset_at == START + timedelta(seconds=1)

    async def test_an_answer_with_no_data_reports_the_bucket_too(self, shopify, network, clock):
        with pytest.raises(ValueError, match=shopify.service.GRAPHQL_NO_DATA):
            await ask(shopify, network, {"data": None, "extensions": {"cost": cost(0)}})

        assert (await state_of(shopify)).reset_at == START + timedelta(seconds=1)

    async def test_a_query_over_the_single_query_limit_makes_no_request_wait(self, shopify, network, clock, sleeps):
        """
        Shopify refuses a query that asks for more than 1,000 points before it runs it, whatever
        the bucket holds (MAX_COST_EXCEEDED; its example costs 2003). Waiting cannot help that
        query, and the next request is another one: 1500 of 2000 points left, no wait. Counted
        as the mark, its cost had the next request wait 5.03 s, and up to MAX_WAIT_SECONDS.
        """
        refused = {
            "errors": [
                {
                    "message": "Query cost is 2003, which exceeds the single query max cost limit (1000).",
                    "extensions": {"code": "MAX_COST_EXCEEDED", "cost": 2003, "maxCost": 1000},
                }
            ],
            "extensions": {"cost": {**cost(1500, requested=2003), "actualQueryCost": None}},
        }

        with pytest.raises(ValueError, match="exceeds the single query max cost limit") as raised:
            await ask(shopify, network, refused)
        assert await ask(shopify, network, answered()) == DATA

        assert type(raised.value) is shopify.service.ShopifyGraphQLError
        assert raised.value.codes == ("MAX_COST_EXCEEDED",)
        assert sleeps == []
        assert (await state_of(shopify)).is_limited is False

    async def test_a_query_refused_for_its_cost_makes_no_request_wait_whatever_its_cost(
        self, shopify, network, clock, sleeps
    ):
        """
        BUG-472 follow-up: the requested cost of a query Shopify refused for it (MAX_COST_EXCEEDED)
        sets no mark, whether or not it is over the limit this code knows (1,000 points): the code
        says Shopify refused it, and ran nothing. Here 900 points asked, 500 of 2000 left: as the
        cost of a query that ran, that is a 4 s wait for the next request (the control below).
        """
        refused = {
            "errors": [coded("MAX_COST_EXCEEDED", "Query cost is 900, which exceeds the single query max cost limit.")],
            "extensions": {"cost": {**cost(500, requested=900), "actualQueryCost": None}},
        }

        with pytest.raises(shopify.service.ShopifyGraphQLError):
            await ask(shopify, network, refused)
        assert await ask(shopify, network, answered()) == DATA

        assert sleeps == []
        assert (await state_of(shopify)).is_limited is False

        assert await ask(shopify, network, answered(with_cost=cost(500, requested=900))) == DATA
        assert (await state_of(shopify)).reset_at == START + timedelta(seconds=4)

    async def test_each_shop_has_its_own_bucket(self, shopify, network, clock, sleeps):
        await ask(shopify, network, answered(with_cost=cost(0, requested=100)))

        assert await ask(shopify, network, answered(), shop=OTHER_SHOP) == DATA

        assert sleeps == []

    async def test_an_answer_without_a_cost_changes_nothing(self, shopify, network, clock):
        await ask(shopify, network, answered())

        state = await state_of(shopify)
        assert (state.is_limited, state.reset_at) == (False, None)


class TestAThrottledRequest:
    async def test_raises_a_retryable_error_and_not_a_generic_one(self, shopify, network, clock):
        """Throttled at 92 points for a 752-point query, 50 points a second: 13.2 s, 14 in whole seconds."""
        with pytest.raises(shopify.service.ShopifyThrottledError) as raised:
            await ask(shopify, network, throttled(cost(92, requested=752, bucket=1000.0, restore=50.0)))

        error = raised.value
        assert isinstance(error, ValueError)  # what every caller of _graphql catches
        assert isinstance(error, shopify.exceptions.RateLimitedError)
        assert str(error) == THROTTLED_MESSAGE  # the message the callers had
        assert (error.retry_after, error.store_url) == (14, SHOP)
        assert TOKEN not in str(error)
        assert len(network.requests) == 1  # Shopify ran nothing; sending it again is the caller's choice

    async def test_the_store_is_limited_and_its_next_request_waits(self, shopify, network, clock, sleeps):
        with pytest.raises(shopify.service.ShopifyThrottledError):
            await ask(shopify, network, throttled(cost(92, requested=752, bucket=1000.0, restore=50.0)))

        assert (await state_of(shopify)).reset_at == START + timedelta(seconds=13.2)

        assert await ask(shopify, network, answered(with_cost=cost(1000, requested=752, bucket=1000.0))) == DATA

        [(seconds, sent_before)] = sleeps
        assert (seconds, sent_before) == (pytest.approx(13.2), 1)

    async def test_without_a_cost_the_default_backoff(self, shopify, network, clock):
        backoff = shopify.rate_limit.DEFAULT_BACKOFF_SECONDS

        with pytest.raises(shopify.service.ShopifyThrottledError) as raised:
            await ask(shopify, network, throttled())

        assert raised.value.retry_after == backoff
        assert (await state_of(shopify)).reset_at == START + timedelta(seconds=backoff)

    async def test_the_wait_is_capped(self, shopify, network, clock, sleeps):
        cap = shopify.rate_limit.MAX_WAIT_SECONDS

        with pytest.raises(shopify.service.ShopifyThrottledError) as raised:
            await ask(shopify, network, throttled(cost(0, requested=1000, restore=1.0)))
        await ask(shopify, network, answered())

        assert raised.value.retry_after == cap
        assert [seconds for seconds, _ in sleeps] == [cap]

    async def test_throttled_next_to_other_errors_is_still_throttled(self, shopify, network, clock):
        body = throttled()
        body["errors"] = ["not an object", {"message": "Other"}, *body["errors"]]

        with pytest.raises(shopify.service.ShopifyThrottledError) as raised:
            await ask(shopify, network, body)

        assert str(raised.value) == THROTTLED_MESSAGE

    async def test_the_log_names_the_shop_and_never_the_token(self, shopify, network, clock, caplog):
        with caplog.at_level(logging.DEBUG), pytest.raises(shopify.service.ShopifyThrottledError):
            await ask(shopify, network, throttled(cost(0, requested=100)))

        [warning] = [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]
        assert SHOP in warning
        assert "1.0s" in warning
        assert all(TOKEN not in r.getMessage() for r in caplog.records)

    def test_the_error_survives_pickling(self, shopify):
        """Celery may pickle what a task raised."""
        error = shopify.service.ShopifyThrottledError(THROTTLED_MESSAGE, store_url=SHOP, retry_after=13.2)

        copy = pickle.loads(pickle.dumps(error))

        assert type(copy) is shopify.service.ShopifyThrottledError
        assert (str(copy), copy.retry_after, copy.store_url) == (THROTTLED_MESSAGE, 14, SHOP)
        assert (copy.codes, copy.has_codeless_error) == (("THROTTLED",), False)


class TestTheCallersOfAThrottledRequest:
    async def test_health_check_reports_the_rate_limit(self, svc, shopify, network, clock):
        """Was UNHEALTHY, which the health poll stores as "Could not reach the store. Check the store URL."."""
        network.answer("POST", graphql_url(shopify), httpx.Response(200, json=throttled(cost(0))))

        assert await svc.health_check(SHOP, TOKEN) == shopify.schemas.ConnectionStatus.RATE_LIMITED

    async def test_validate_token_or_raise_raises_the_rate_limited_error(self, svc, shopify, network, clock):
        network.answer("POST", graphql_url(shopify), httpx.Response(200, json=throttled(cost(0, requested=100))))

        with pytest.raises(shopify.exceptions.RateLimitedError) as raised:
            await svc.validate_token_or_raise(SHOP, TOKEN, integration_id="integration-1")

        assert raised.value.retry_after == 1
        assert len(network.requests) == 1

    async def test_verify_credentials_is_false_as_before(self, svc, shopify, network, clock):
        network.answer("POST", graphql_url(shopify), httpx.Response(200, json=throttled()))

        assert await svc.verify_credentials(SHOP, TOKEN) is False

    async def test_fetch_products_fails_with_a_fixed_text(self, svc, shopify, network, clock):
        """It answered Shopify's message ("GraphQL error: Throttled"); a fixed text since R8-G (2026-12-16)."""
        network.answer("POST", graphql_url(shopify), httpx.Response(200, json=throttled()))

        result = await svc.fetch_products(SHOP, TOKEN)

        assert (result.success, result.error) == (False, shopify.products.ERROR_THROTTLED)

    async def test_fetch_product_cursors_reports_a_graphql_error(self, svc, shopify, network, clock):
        network.answer("POST", graphql_url(shopify), httpx.Response(200, json=throttled()))

        with pytest.raises(shopify.products.ProductCursorEnumerationError) as raised:
            await svc.fetch_product_cursors(SHOP, TOKEN)

        assert raised.value.reason == shopify.products.ProductCursorEnumerationError.GRAPHQL_ERROR
        assert str(raised.value).endswith(f"{shopify.products.ERROR_THROTTLED} (THROTTLED)")

    async def test_register_webhooks_waits_before_each_mutation_after_a_throttled_one(
        self, svc, shopify, network, clock, sleeps
    ):
        """One client for all five mutations: after each THROTTLED, the next one waits (2 s without a cost)."""
        network.answer("POST", graphql_url(shopify), httpx.Response(200, json=throttled()))

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        topics = len(svc.WEBHOOK_TOPICS)
        assert [(r.success, r.error) for r in results] == [(False, THROTTLED_MESSAGE)] * topics
        backoff = shopify.rate_limit.DEFAULT_BACKOFF_SECONDS
        assert sleeps == [(backoff, sent) for sent in range(1, topics)]


class TestTheNetworkFixtureSkipsTheTrackersPauses:
    """
    conftest.py's `network` skips the rate-limit tracker's pauses (RateLimitTracker.wait_if_needed),
    as it skips the retry helper's: a test that leaves a store rate limited (THROTTLED, a nearly
    empty bucket, a 429) used to sleep for it, up to MAX_WAIT_SECONDS, unless it set a recorder
    of its own (test_product_sync_bulk_relink.py's [throttled] case slept 2 s). A recorder set by
    the test, after `network`, still gets every pause (`sleeps` here, `waits` in the push tests).
    """

    async def test_without_a_recorder_nothing_is_slept(self, shopify, network):
        tracker = shopify.rate_limit.rate_limit_tracker
        await tracker.mark_rate_limited(SHOP, retry_after=20)

        waited = await asyncio.wait_for(tracker.wait_if_needed(SHOP), timeout=5)

        assert 19 < waited <= 20  # the pause it would have slept

    async def test_a_recorder_the_test_sets_still_gets_the_pause(self, shopify, network, clock, sleeps):
        await shopify.rate_limit.rate_limit_tracker.mark_rate_limited(SHOP, retry_after=20)

        assert await shopify.rate_limit.rate_limit_tracker.wait_if_needed(SHOP) == 20.0

        assert sleeps == [(20.0, 0)]
