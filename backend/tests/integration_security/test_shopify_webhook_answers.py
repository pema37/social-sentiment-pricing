"""
BUG-490: ShopifyWebhooksMixin read Shopify's answers to webhookSubscriptionCreate and
webhookSubscriptionDelete as if they always had the documented shape.

register_webhooks took data.get("webhookSubscriptionCreate", {}) for the payload: a null
payload, a null webhookSubscription, or userErrors that were not a list of objects raised
AttributeError, which its except clause (httpx errors, ValueError) does not catch. The topics
after it were never asked for, WebhookRegistrationService stored no id at all, and POST
/api/v1/webhooks/{id}/register answered 500. An answer without the subscription's id came
back as registered, with webhook_id ''. unregister_webhooks counted a delete as done
whenever the answer had no userErrors, without deletedWebhookSubscriptionId.

Shopify's reference (admin-graphql/2026-01): webhookSubscriptionCreate returns
`webhookSubscription` (WebhookSubscription, nullable: "The webhook subscription that was
created") and `userErrors`; webhookSubscriptionDelete returns `deletedWebhookSubscriptionId`
("The ID of the deleted webhook subscription", null with a userError when nothing was
deleted). "The response confirms that a mutation succeeded only when it has no top-level
errors and the mutation payload error field is empty."

Now a topic counts as registered only with the subscription's id, and a webhook as deleted
only when Shopify names it as the one deleted; every other answer is a failure with a fixed
error (or Shopify's own messages), never AttributeError.

The real ShopifyService and RetryableClient, WebhookRegistrationService on SQLite; the shop
behind an httpx.MockTransport (conftest.py). Application modules are imported inside fixtures.
"""

import importlib
import json
import logging
from collections.abc import Callable
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlmodel import select

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
TOKEN = "shpat_the_merchants_access_token"
CALLBACK_URL = "https://api.actualprice.test/api/v1/webhooks/shopify/1"
LOGGER = "services.integration.shopify_webhooks"
TOPICS = ["PRODUCTS_CREATE", "PRODUCTS_UPDATE", "PRODUCTS_DELETE", "APP_SUBSCRIPTIONS_UPDATE", "APP_UNINSTALLED"]
# The ids of the subscriptions Shopify creates in these tests, by topic (Shopify's are numbers).
CREATED_IDS = {topic: str(8589934626 + n) for n, topic in enumerate(TOPICS)}


@pytest.fixture
def shopify():
    return SimpleNamespace(
        service=importlib.import_module("services.integration.shopify_service"),
        webhooks=importlib.import_module("services.integration.shopify_webhooks"),
    )


@pytest.fixture
def svc(shopify, network):
    return shopify.service.ShopifyService()


def created(topic: str) -> dict:
    """webhookSubscriptionCreate's payload for a subscription Shopify created (its reference's shape)."""
    return {"webhookSubscription": {"id": f"gid://shopify/WebhookSubscription/{CREATED_IDS[topic]}"}, "userErrors": []}


def shop_answering(
    payload_for_topic: Callable[[str], object], subscriptions: list | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    """
    The shop's endpoint: each webhookSubscriptionCreate answered with payload_for_topic(topic) as
    its payload; the webhookSubscriptions query asked after userErrors (BUG-506) with the nodes
    `subscriptions` (none by default: the shop has no subscription at the address).
    """

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "webhookSubscriptions(" in body["query"]:
            return httpx.Response(200, json={"data": {"webhookSubscriptions": {"nodes": subscriptions or []}}})
        topic = body["variables"]["topic"]
        return httpx.Response(200, json={"data": {"webhookSubscriptionCreate": payload_for_topic(topic)}})

    return answer


def _mutations(network, field: str) -> list[dict]:
    """The variables of the requests that sent the mutation `field`, in order."""
    bodies = [json.loads(request.content) for request in network.requests]
    return [body["variables"] for body in bodies if field in body["query"]]


def topics_asked(network) -> list[str]:
    return [variables["topic"] for variables in _mutations(network, "webhookSubscriptionCreate")]


def deleted(gid) -> dict:
    return {"deletedWebhookSubscriptionId": gid, "userErrors": []}


# A webhookSubscriptionCreate payload with neither a subscription nor a userError.
NO_SUBSCRIPTION = {"webhookSubscription": None, "userErrors": []}


# ---------------------------------------------------------------------------
# register_webhooks
# ---------------------------------------------------------------------------

# Payloads that do not say Shopify created the subscription, and give no reason.
NOT_CREATED = [
    pytest.param(None, id="null-payload"),
    pytest.param([], id="payload-a-list"),
    pytest.param("created", id="payload-text"),
    pytest.param({"userErrors": []}, id="no-subscription"),
    pytest.param({"webhookSubscription": None, "userErrors": []}, id="null-subscription"),
    pytest.param({"webhookSubscription": {}, "userErrors": []}, id="subscription-without-id"),
    pytest.param({"webhookSubscription": {"id": None}, "userErrors": []}, id="null-id"),
    pytest.param({"webhookSubscription": {"id": ""}, "userErrors": []}, id="empty-id"),
    pytest.param({"webhookSubscription": {"id": 8589934626}, "userErrors": []}, id="id-a-number"),
    pytest.param({"webhookSubscription": {"id": "8589934626"}, "userErrors": []}, id="id-not-a-global-id"),
    pytest.param(
        {"webhookSubscription": {"id": "gid://shopify/WebhookSubscription/"}, "userErrors": []}, id="id-ends-empty"
    ),
    pytest.param(
        {"webhookSubscription": "gid://shopify/WebhookSubscription/1", "userErrors": []}, id="subscription-text"
    ),
]

# userErrors that say Shopify refused the subscription, without a message that can be read.
UNREADABLE_USER_ERRORS = [
    pytest.param("Address is invalid", id="text"),
    pytest.param({"message": "Address is invalid"}, id="an-object-not-a-list"),
    pytest.param([None], id="list-of-null"),
    pytest.param(["Address is invalid"], id="list-of-text"),
    pytest.param([{"field": ["callbackUrl"]}], id="no-message"),
    pytest.param([{"message": 42}], id="message-a-number"),
    pytest.param([{"message": ""}], id="empty-message"),
]


class TestRegisterWebhooks:
    async def test_a_created_subscription_is_registered_with_its_id(self, svc, network):
        """The positive control: Shopify's documented answer."""
        network.answer("POST", GRAPHQL_URL, shop_answering(created))

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        assert [(r.success, r.webhook_id, r.error) for r in results] == [
            (True, CREATED_IDS[topic], None) for topic in TOPICS
        ]
        assert topics_asked(network) == TOPICS

    @pytest.mark.parametrize("payload", NOT_CREATED)
    async def test_an_answer_without_the_subscriptions_id_registers_nothing(self, svc, shopify, network, payload):
        """
        A null payload or subscription raised AttributeError out of register_webhooks; a
        subscription without an id came back registered, with webhook_id ''.
        """
        network.answer("POST", GRAPHQL_URL, shop_answering(lambda _topic: payload))

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        assert [(r.success, r.webhook_id) for r in results] == [(False, None)] * len(TOPICS)
        assert {r.error for r in results} == {shopify.webhooks.WEBHOOK_NOT_CREATED}
        assert topics_asked(network) == TOPICS  # each topic is asked for, whatever the one before answered

    @pytest.mark.parametrize("user_errors", UNREADABLE_USER_ERRORS)
    async def test_user_errors_that_cannot_be_read_are_a_failure(self, svc, shopify, network, user_errors):
        """They raised AttributeError (e.get on text) or TypeError (a message that is not text)."""
        payload = {"webhookSubscription": None, "userErrors": user_errors}
        network.answer("POST", GRAPHQL_URL, shop_answering(lambda _topic: payload))

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        assert [(r.success, r.webhook_id) for r in results] == [(False, None)] * len(TOPICS)
        assert {r.error for r in results} == {shopify.webhooks.WEBHOOK_USER_ERRORS_UNREADABLE}

    async def test_shopifys_user_errors_are_passed_on(self, svc, network):
        """As before: the messages, "; " between them; one that cannot be read adds nothing."""
        user_errors = [
            {
                "field": ["webhookSubscription", "callbackUrl"],
                "message": "Address for this topic has already been taken",
            },
            {"field": None, "message": None},
            {"field": ["topic"], "message": "Topic is not supported"},
        ]
        payload = {"webhookSubscription": None, "userErrors": user_errors}
        network.answer("POST", GRAPHQL_URL, shop_answering(lambda _topic: payload))

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        assert {(r.success, r.webhook_id, r.error) for r in results} == {
            (False, None, "Address for this topic has already been taken; Topic is not supported")
        }

    async def test_user_errors_next_to_a_subscription_are_a_failure(self, svc, network):
        """Shopify: a mutation succeeded only when its payload's error field is empty."""
        payload = {
            "webhookSubscription": {"id": "gid://shopify/WebhookSubscription/1"},
            "userErrors": [{"field": ["topic"], "message": "Topic is not supported"}],
        }
        network.answer("POST", GRAPHQL_URL, shop_answering(lambda _topic: payload))

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        assert {(r.success, r.webhook_id, r.error) for r in results} == {(False, None, "Topic is not supported")}

    async def test_one_unreadable_answer_does_not_stop_the_other_topics(self, svc, shopify, network):
        """The AttributeError of the first topic ended the loop: no topic after it was asked for."""
        network.answer(
            "POST",
            GRAPHQL_URL,
            shop_answering(lambda topic: None if topic == "PRODUCTS_CREATE" else created(topic)),
        )

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        assert [(r.success, r.webhook_id) for r in results] == [(False, None)] + [
            (True, CREATED_IDS[topic]) for topic in TOPICS[1:]
        ]
        assert results[0].error == shopify.webhooks.WEBHOOK_NOT_CREATED
        assert topics_asked(network) == TOPICS

    async def test_a_failed_topic_is_logged_without_the_token(self, svc, network, caplog):
        caplog.set_level(logging.DEBUG)
        network.answer("POST", GRAPHQL_URL, shop_answering(lambda _topic: NO_SUBSCRIPTION))

        await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        warnings = [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]
        assert len(warnings) == len(TOPICS)
        assert all(SHOP in warning for warning in warnings)
        assert all(TOKEN not in r.getMessage() for r in caplog.records)


class TestTheRegistrationServiceKeepsWhatWasCreated:
    """WebhookRegistrationService stores the ids of the subscriptions created, for the unregistration."""

    @pytest_asyncio.fixture
    async def integration_id(self, db, tables, network):
        """A merchant's ACTIVE Shopify integration with a token, and no webhook ids yet."""
        encrypt = importlib.import_module("core.encryption").encrypt_token
        merchant = tables.User(email="merchant@example.test", hashed_password="not-used-here", is_active=True)
        db.add(merchant)
        await db.commit()
        row = tables.Integration(
            user_id=merchant.id,
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url=SHOP,
            status=tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=encrypt(TOKEN),
        )
        db.add(row)
        await db.commit()
        return row.id

    async def test_an_unreadable_answer_for_one_topic_keeps_the_others_ids(self, db, tables, network, integration_id):
        """The AttributeError escaped the service too: it stored no id, and the caller got an exception."""
        network.answer(
            "POST",
            GRAPHQL_URL,
            shop_answering(lambda topic: NO_SUBSCRIPTION if topic == "PRODUCTS_UPDATE" else created(topic)),
        )
        service = importlib.import_module("services.integration.webhook_registration").WebhookRegistrationService

        results = await service(db).register_webhooks(integration_id)

        assert [r.success for r in results] == [True, False, True, True, True]
        db.expire_all()
        query = select(tables.Integration).where(tables.Integration.id == integration_id)
        stored = (await db.execute(query)).scalar_one()
        assert stored.webhook_ids == [CREATED_IDS[topic] for topic in TOPICS if topic != "PRODUCTS_UPDATE"]


# ---------------------------------------------------------------------------
# unregister_webhooks
# ---------------------------------------------------------------------------

WEBHOOK_IDS = ["11", "12"]
GIDS = [f"gid://shopify/WebhookSubscription/{wid}" for wid in WEBHOOK_IDS]


def deletes_answering(payload_for_gid: Callable[[str], object]) -> Callable[[httpx.Request], httpx.Response]:
    """
    Each webhookSubscriptionDelete answered with payload_for_gid(gid) as its payload; the
    webhookSubscription(id:) query asked after a delete that was not confirmed (BUG-506)
    answers that the subscription is still there.
    """

    def answer(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        gid = body["variables"]["id"]
        if "webhookSubscriptionDelete" not in body["query"]:
            return httpx.Response(200, json={"data": {"webhookSubscription": {"id": gid}}})
        return httpx.Response(200, json={"data": {"webhookSubscriptionDelete": payload_for_gid(gid)}})

    return answer


def gids_asked(network) -> list[str]:
    return [variables["id"] for variables in _mutations(network, "webhookSubscriptionDelete")]


class TestUnregisterWebhooks:
    async def test_deletes_shopify_confirms_are_a_success(self, svc, network):
        """The positive control: deletedWebhookSubscriptionId is the subscription asked for."""
        network.answer("POST", GRAPHQL_URL, deletes_answering(deleted))

        assert await svc.unregister_webhooks(SHOP, TOKEN, WEBHOOK_IDS) is True
        assert gids_asked(network) == GIDS

    @pytest.mark.parametrize(
        "payload",
        [
            pytest.param({"userErrors": []}, id="no-deleted-id"),
            pytest.param({"deletedWebhookSubscriptionId": None, "userErrors": []}, id="null-deleted-id"),
            pytest.param({"deletedWebhookSubscriptionId": "", "userErrors": []}, id="empty-deleted-id"),
            pytest.param(
                {"deletedWebhookSubscriptionId": "gid://shopify/WebhookSubscription/99", "userErrors": []},
                id="another-subscription",
            ),
            pytest.param({"deletedWebhookSubscriptionId": 11, "userErrors": []}, id="deleted-id-a-number"),
            pytest.param({"deletedWebhookSubscriptionId": "11", "userErrors": []}, id="deleted-id-not-a-global-id"),
            pytest.param(None, id="null-payload"),
            pytest.param([], id="payload-a-list"),
            pytest.param("deleted", id="payload-text"),
        ],
    )
    async def test_an_answer_that_does_not_name_the_deleted_subscription_is_a_failure(self, svc, network, payload):
        """Without the id, an answer with no userErrors counted as a delete; a payload that was text raised AttributeError."""
        network.answer("POST", GRAPHQL_URL, deletes_answering(lambda _gid: payload))

        assert await svc.unregister_webhooks(SHOP, TOKEN, WEBHOOK_IDS) is False
        assert gids_asked(network) == GIDS  # each one is asked for, whatever the one before answered

    @pytest.mark.parametrize(
        "user_errors",
        [
            pytest.param([{"field": ["id"], "message": "Webhook subscription does not exist"}], id="shopifys"),
            pytest.param("Webhook subscription does not exist", id="text"),
            pytest.param([None], id="list-of-null"),
        ],
    )
    async def test_user_errors_are_a_failure(self, svc, network, user_errors):
        """Shopify's answer for a subscription it does not have (or another app's): null id and a userError."""
        payload = {"deletedWebhookSubscriptionId": None, "userErrors": user_errors}
        network.answer("POST", GRAPHQL_URL, deletes_answering(lambda _gid: payload))

        assert await svc.unregister_webhooks(SHOP, TOKEN, WEBHOOK_IDS) is False
        assert gids_asked(network) == GIDS

    async def test_one_failure_is_enough(self, svc, network):
        network.answer(
            "POST",
            GRAPHQL_URL,
            deletes_answering(lambda gid: deleted(gid) if gid == GIDS[0] else {"userErrors": []}),
        )

        assert await svc.unregister_webhooks(SHOP, TOKEN, WEBHOOK_IDS) is False

    async def test_each_failure_is_logged_with_the_subscription_and_never_the_token(self, svc, network, caplog):
        caplog.set_level(logging.DEBUG)
        answers = {GIDS[0]: {"userErrors": []}}
        network.answer("POST", GRAPHQL_URL, deletes_answering(lambda gid: answers.get(gid) or deleted(gid)))

        assert await svc.unregister_webhooks(SHOP, TOKEN, WEBHOOK_IDS) is False

        [warning] = [r.getMessage() for r in caplog.records if r.name == LOGGER and r.levelno == logging.WARNING]
        assert "webhook subscription 11 of shop my-store.myshopify.com was not deleted" in warning
        assert all(TOKEN not in r.getMessage() for r in caplog.records)

    async def test_a_request_that_failed_is_logged_too(self, svc, network, caplog):
        """It was a failure without a word in the log."""
        caplog.set_level(logging.WARNING, logger=LOGGER)
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"errors": [{"message": "Access denied"}]}))

        assert await svc.unregister_webhooks(SHOP, TOKEN, ["11"]) is False

        [warning] = [r.getMessage() for r in caplog.records if r.name == LOGGER]
        assert warning.endswith("was not deleted: ShopifyGraphQLError")
