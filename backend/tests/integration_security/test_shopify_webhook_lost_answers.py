"""
BUG-506: a webhook registration or unregistration whose answer was lost.

webhookSubscriptionCreate and webhookSubscriptionDelete go through RetryableClient, which
sends a request again after a 5xx answer, a connection error or a timeout
(ShopifyService.retry_config: 3 more times). When the first request went through and only
its answer was lost, the second one finds the work done:

  * a create gets the userError "Address for this topic has already been taken": the topic
    was reported failed, and the id of the subscription Shopify had created was never
    stored, so unregistering could not delete it;
  * a delete gets "Webhook subscription does not exist" (and deletedWebhookSubscriptionId
    null): unregister_webhooks returned False, and the route answered "partial".

Now Shopify's state decides, never the text of a userError (UserError has a field and a
message, no code): after a create refused with userErrors, the app's subscriptions to the
topic at that exact address are asked for (admin-graphql/2026-01 queries/webhookSubscriptions:
arguments `topics`, "List of webhook subscription topics to filter by", and `uri`, "URI to
filter by"; objects/WebhookSubscription: `uri`, "The URI to which the webhook subscription
will send events", with callbackUrl and endpoint deprecated) and the one found is stored as
registered; after a delete Shopify did not confirm, webhookSubscription(id:) (nullable)
being null counts as deleted. The product push does the same for productDelete (BUG-470).
An app topic that is there already counts as registered too (BUG-645, 2026-12-23), but without
the subscription's id (TestTwoIntegrationsOfOneShop): its address is shop-wide, so what is there
can be another integration's of the shop.

The real ShopifyService and RetryableClient; the shop is a stand-in behind the `network`
fixture (conftest.py) that keeps its subscriptions and loses the answers it is told to.
"""

import importlib
import json
import logging
from types import SimpleNamespace

import httpx
import pytest

from .graphql_cost import SINGLE_QUERY_MAX_COST, check_request, requested_cost

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
TOKEN = "shpat_the_merchants_access_token"
BACKEND = "https://api.actualprice.test"  # conftest: settings.BACKEND_URL
CALLBACK_URL = f"{BACKEND}/api/v1/webhooks/shopify/1"
LOGGER = "services.integration.shopify_webhooks"
TOPICS = ["PRODUCTS_CREATE", "PRODUCTS_UPDATE", "PRODUCTS_DELETE", "APP_SUBSCRIPTIONS_UPDATE", "APP_UNINSTALLED"]
# Registered at the integration's own route (its id in the address) / at the shop-wide billing routes.
PRODUCT_TOPICS = TOPICS[:3]
APP_TOPICS = TOPICS[3:]
TAKEN = "Address for this topic has already been taken"
DOES_NOT_EXIST = "Webhook subscription does not exist"


@pytest.fixture
def shopify():
    return SimpleNamespace(
        service=importlib.import_module("services.integration.shopify_service"),
        webhooks=importlib.import_module("services.integration.shopify_webhooks"),
    )


@pytest.fixture
def svc(shopify, network):
    return shopify.service.ShopifyService()


def gid(number: int) -> str:
    return f"gid://shopify/WebhookSubscription/{number}"


class Shop:
    """
    A shop's Admin GraphQL API for webhook subscriptions, as Shopify documents it: it keeps the
    app's subscriptions; a create for a topic and address it has is refused (TAKEN), a delete
    of an id it does not have too (DOES_NOT_EXIST). `lose`: how many of the next answers to
    each mutation (by its field name) are lost after the work was done: a 502 instead.
    """

    def __init__(self, lose: dict[str, int] | None = None):
        self.subscriptions: dict[str, tuple[str, str]] = {}  # gid -> (topic, uri)
        self.lose = dict(lose or {})
        self.next_id = 8589934600
        self.bodies: list[dict] = []
        self.filters = True  # False: webhookSubscriptions answers every subscription, whatever it was asked

    def has(self, topic: str, uri: str) -> str | None:
        return next((g for g, (t, u) in self.subscriptions.items() if (t, u) == (topic, uri)), None)

    def _lost(self, field: str) -> bool:
        if self.lose.get(field, 0) > 0:
            self.lose[field] -= 1
            return True
        return False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.bodies.append(body)
        query, variables = body["query"], body.get("variables") or {}
        if "webhookSubscriptionCreate" in query:
            topic, uri = variables["topic"], variables["url"]
            if self.has(topic, uri):
                payload = {"webhookSubscription": None, "userErrors": [{"field": ["callbackUrl"], "message": TAKEN}]}
            else:
                self.next_id += 1
                self.subscriptions[gid(self.next_id)] = (topic, uri)
                payload = {"webhookSubscription": {"id": gid(self.next_id)}, "userErrors": []}
                if self._lost("webhookSubscriptionCreate"):
                    return httpx.Response(502, text="Bad Gateway")
            return httpx.Response(200, json={"data": {"webhookSubscriptionCreate": payload}})
        if "webhookSubscriptionDelete" in query:
            if variables["id"] in self.subscriptions:
                del self.subscriptions[variables["id"]]
                if self._lost("webhookSubscriptionDelete"):
                    return httpx.Response(502, text="Bad Gateway")
                payload = {"deletedWebhookSubscriptionId": variables["id"], "userErrors": []}
            else:
                payload = {
                    "deletedWebhookSubscriptionId": None,
                    "userErrors": [{"field": ["id"], "message": DOES_NOT_EXIST}],
                }
            return httpx.Response(200, json={"data": {"webhookSubscriptionDelete": payload}})
        if "webhookSubscriptions(" in query:
            nodes = [
                {"id": g, "topic": t, "uri": u}
                for g, (t, u) in self.subscriptions.items()
                if (t, u) == (variables["topic"], variables["uri"]) or not self.filters
            ]
            return httpx.Response(200, json={"data": {"webhookSubscriptions": {"nodes": nodes}}})
        if "webhookSubscription(" in query:
            node = {"id": variables["id"]} if variables["id"] in self.subscriptions else None
            return httpx.Response(200, json={"data": {"webhookSubscription": node}})
        return httpx.Response(400, json={"errors": [{"message": "a query this shop does not know"}]})

    def asked(self, field: str) -> list[dict]:
        return [body["variables"] for body in self.bodies if field in body["query"]]


def address_of(shopify, topic: str) -> str:
    return shopify.webhooks.webhook_callback_url(topic, CALLBACK_URL)


# ---------------------------------------------------------------------------
# register_webhooks
# ---------------------------------------------------------------------------


class TestACreateWhoseAnswerWasLost:
    async def test_is_registered_with_the_id_of_the_subscription_shopify_created(self, svc, shopify, network):
        """
        A product topic: its address names this integration, so the subscription there is
        this integration's. An app topic is registered without the id (see
        TestTwoIntegrationsOfOneShop): its address is shop-wide, so the subscription there
        can be another integration's of the same shop; Shopify removes it on uninstall.
        """
        shop = Shop(lose={"webhookSubscriptionCreate": len(TOPICS)})
        network.answer("POST", GRAPHQL_URL, shop)

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        created = {topic: shop.has(topic, address_of(shopify, topic)) for topic in TOPICS}
        assert all(created.values())  # the first create of each topic went through
        assert [(r.success, r.webhook_id, r.error) for r in results] == [
            (True, created[topic].rsplit("/", 1)[-1], None) for topic in PRODUCT_TOPICS
        ] + [(True, None, None)] * len(APP_TOPICS)
        assert [v["topic"] for v in shop.asked("webhookSubscriptionCreate")] == [t for t in TOPICS for _ in (1, 2)]
        assert shop.asked("webhookSubscriptions(") == [
            {"topic": topic, "uri": address_of(shopify, topic)} for topic in TOPICS
        ]

    async def test_a_create_shopify_answered_asks_nothing_more(self, svc, network):
        """The positive control: no userErrors, no question afterwards."""
        shop = Shop()
        network.answer("POST", GRAPHQL_URL, shop)

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        assert [r.success for r in results] == [True] * len(TOPICS)
        assert shop.asked("webhookSubscriptions(") == []

    async def test_the_state_decides_not_the_message(self, svc, shopify, network):
        """Whatever userError refused the create: the shop has the subscription, so it is registered."""
        subscription = gid(77)
        topic = "PRODUCTS_UPDATE"
        refused = {"webhookSubscription": None, "userErrors": [{"field": None, "message": "Something else"}]}

        def answer(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            if "webhookSubscriptions(" in body["query"]:
                node = {"id": subscription, "topic": topic, "uri": address_of(shopify, topic)}
                nodes = [node] if body["variables"]["topic"] == topic else []
                return httpx.Response(200, json={"data": {"webhookSubscriptions": {"nodes": nodes}}})
            return httpx.Response(200, json={"data": {"webhookSubscriptionCreate": refused}})

        network.answer("POST", GRAPHQL_URL, answer)

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        assert [(r.topic, r.success, r.webhook_id) for r in results if r.success] == [("products/update", True, "77")]
        assert {r.error for r in results if not r.success} == {"Something else"}

    async def test_a_subscription_at_another_address_or_to_another_topic_is_not_ours(self, svc, shopify, network):
        """
        Each node is checked again: a filter that matched more than it should (here the shop
        ignores both) does not make another integration's subscription, or a subscription to
        another topic, ours.
        """
        shop = Shop()
        shop.filters = False
        for n, topic in enumerate(TOPICS):
            shop.subscriptions[gid(500 + n)] = (topic, f"{BACKEND}/api/v1/webhooks/shopify/another-integration")
        # At the product topics' address, but to a topic registered elsewhere (the billing routes).
        shop.subscriptions[gid(600)] = ("APP_UNINSTALLED", CALLBACK_URL)
        assert address_of(shopify, "APP_UNINSTALLED") != CALLBACK_URL
        # Every create is refused, as when Shopify refuses the address.
        refused = {"webhookSubscription": None, "userErrors": [{"field": ["callbackUrl"], "message": TAKEN}]}
        network.answer(
            "POST",
            GRAPHQL_URL,
            lambda request: (
                shop(request)
                if "webhookSubscriptionCreate" not in request.content.decode()
                else httpx.Response(200, json={"data": {"webhookSubscriptionCreate": refused}})
            ),
        )

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        assert [(r.success, r.webhook_id, r.error) for r in results] == [(False, None, TAKEN)] * len(TOPICS)

    @pytest.mark.parametrize(
        "nodes",
        [
            pytest.param(None, id="nodes-null"),
            pytest.param("gid://shopify/WebhookSubscription/1", id="nodes-text"),
            pytest.param([None], id="node-null"),
            pytest.param([{"topic": "PRODUCTS_CREATE", "uri": CALLBACK_URL}], id="node-without-id"),
            pytest.param([{"id": "1", "topic": "PRODUCTS_CREATE", "uri": CALLBACK_URL}], id="id-not-a-global-id"),
            pytest.param([{"id": gid(1), "uri": CALLBACK_URL}], id="node-without-topic"),
            pytest.param([{"id": gid(1), "topic": "PRODUCTS_CREATE"}], id="node-without-uri"),
        ],
    )
    async def test_an_answer_that_names_no_subscription_of_ours_keeps_the_failure(self, svc, network, nodes):
        refused = {"webhookSubscription": None, "userErrors": [{"field": ["callbackUrl"], "message": TAKEN}]}

        def answer(request: httpx.Request) -> httpx.Response:
            if "webhookSubscriptions(" in json.loads(request.content)["query"]:
                return httpx.Response(200, json={"data": {"webhookSubscriptions": {"nodes": nodes}}})
            return httpx.Response(200, json={"data": {"webhookSubscriptionCreate": refused}})

        network.answer("POST", GRAPHQL_URL, answer)

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        assert (results[0].success, results[0].webhook_id, results[0].error) == (False, None, TAKEN)

    @pytest.mark.parametrize(
        "check_answer",
        [
            pytest.param(httpx.Response(200, json={"errors": [{"message": "Access denied"}]}), id="graphql-error"),
            pytest.param(httpx.Response(500, text="Internal Server Error"), id="http-500"),
            pytest.param(httpx.Response(200, json={"data": None}), id="no-data"),
            pytest.param(httpx.ConnectError("connection refused"), id="connection-error"),
        ],
    )
    async def test_a_check_that_fails_keeps_the_failure_and_is_logged_by_type(self, svc, network, caplog, check_answer):
        caplog.set_level(logging.WARNING, logger=LOGGER)
        refused = {"webhookSubscription": None, "userErrors": [{"field": ["callbackUrl"], "message": TAKEN}]}

        def answer(request: httpx.Request) -> httpx.Response:
            if "webhookSubscriptions(" in json.loads(request.content)["query"]:
                if isinstance(check_answer, Exception):
                    raise check_answer
                return check_answer
            return httpx.Response(200, json={"data": {"webhookSubscriptionCreate": refused}})

        network.answer("POST", GRAPHQL_URL, answer)

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        assert [(r.success, r.webhook_id, r.error) for r in results] == [(False, None, TAKEN)] * len(TOPICS)
        checks = [r.getMessage() for r in caplog.records if "the check after a refused create failed" in r.getMessage()]
        assert len(checks) == len(TOPICS)
        assert not any("Access denied" in m or "connection refused" in m for m in checks)
        assert all(TOKEN not in r.getMessage() for r in caplog.records)

    async def test_the_question_is_a_valid_cheap_query(self, shopify):
        query = shopify.webhooks._SUBSCRIPTIONS_AT_ADDRESS
        variables = {"topic": "PRODUCTS_CREATE", "uri": CALLBACK_URL}

        operation = check_request(query, variables)

        assert operation.kind == "query"
        assert requested_cost(query, variables) <= 10 < SINGLE_QUERY_MAX_COST
        assert "uri" in query and "callbackUrl" not in query and "endpoint" not in query  # 2026-01: deprecated


# ---------------------------------------------------------------------------
# unregister_webhooks
# ---------------------------------------------------------------------------


class TestADeleteWhoseAnswerWasLost:
    async def test_counts_as_deleted(self, svc, network):
        shop = Shop(lose={"webhookSubscriptionDelete": 2})
        shop.subscriptions = {gid(11): ("PRODUCTS_CREATE", CALLBACK_URL), gid(12): ("PRODUCTS_UPDATE", CALLBACK_URL)}
        network.answer("POST", GRAPHQL_URL, shop)

        assert await svc.unregister_webhooks(SHOP, TOKEN, ["11", "12"]) is True
        assert shop.subscriptions == {}
        assert shop.asked("webhookSubscriptionDelete") == [{"id": gid(11)}] * 2 + [{"id": gid(12)}] * 2
        assert shop.asked("webhookSubscription(") == [{"id": gid(11)}, {"id": gid(12)}]

    async def test_a_confirmed_delete_asks_nothing_more(self, svc, network):
        shop = Shop()
        shop.subscriptions = {gid(11): ("PRODUCTS_CREATE", CALLBACK_URL)}
        network.answer("POST", GRAPHQL_URL, shop)

        assert await svc.unregister_webhooks(SHOP, TOKEN, ["11"]) is True
        assert shop.asked("webhookSubscription(") == []

    async def test_a_subscription_the_shop_still_has_is_not_deleted(self, svc, network, caplog):
        """Shopify refused the delete, and webhookSubscription(id:) answers the subscription: not deleted."""
        caplog.set_level(logging.WARNING, logger=LOGGER)
        refused = {"deletedWebhookSubscriptionId": None, "userErrors": [{"field": ["id"], "message": "Not now"}]}

        def answer(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            if "webhookSubscriptionDelete" in body["query"]:
                return httpx.Response(200, json={"data": {"webhookSubscriptionDelete": refused}})
            return httpx.Response(200, json={"data": {"webhookSubscription": {"id": body["variables"]["id"]}}})

        network.answer("POST", GRAPHQL_URL, answer)

        assert await svc.unregister_webhooks(SHOP, TOKEN, ["11"]) is False
        [warning] = [r.getMessage() for r in caplog.records]
        assert "webhook subscription 11 of shop my-store.myshopify.com was not deleted" in warning

    @pytest.mark.parametrize(
        "check_answer",
        [
            pytest.param(httpx.Response(200, json={"data": {}}), id="no-field"),
            pytest.param(httpx.Response(200, json={"data": {"webhookSubscription": "gone"}}), id="field-text"),
            pytest.param(httpx.Response(200, json={"errors": [{"message": "Access denied"}]}), id="graphql-error"),
            pytest.param(httpx.Response(500, text="Internal Server Error"), id="http-500"),
            pytest.param(httpx.ConnectError("connection refused"), id="connection-error"),
        ],
    )
    async def test_no_answer_is_no_gone(self, svc, network, caplog, check_answer):
        caplog.set_level(logging.WARNING, logger=LOGGER)
        refused = {"deletedWebhookSubscriptionId": None, "userErrors": [{"field": ["id"], "message": DOES_NOT_EXIST}]}

        def answer(request: httpx.Request) -> httpx.Response:
            if "webhookSubscriptionDelete" in json.loads(request.content)["query"]:
                return httpx.Response(200, json={"data": {"webhookSubscriptionDelete": refused}})
            if isinstance(check_answer, Exception):
                raise check_answer
            return check_answer

        network.answer("POST", GRAPHQL_URL, answer)

        assert await svc.unregister_webhooks(SHOP, TOKEN, ["11"]) is False
        assert not any(
            "Access denied" in r.getMessage() or "connection refused" in r.getMessage() for r in caplog.records
        )
        assert all(TOKEN not in r.getMessage() for r in caplog.records)

    async def test_the_question_is_a_valid_cheap_query(self, shopify):
        query = shopify.webhooks._SUBSCRIPTION_STILL_THERE
        variables = {"id": gid(11)}

        assert check_request(query, variables).kind == "query"
        assert requested_cost(query, variables) <= 1


class TestTheRouteStoresWhatShopifyHas:
    """POST /webhooks/{id}/register stores the ids of the registered topics (WebhookRegistrationService too)."""

    async def test_a_lost_answer_keeps_the_id_for_the_unregistration(self, svc, shopify, network):
        shop = Shop(lose={"webhookSubscriptionCreate": 1})
        network.answer("POST", GRAPHQL_URL, shop)

        results = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)
        ids = [r.webhook_id for r in results if r.success and r.webhook_id]

        assert len(ids) == len(TOPICS)
        assert await svc.unregister_webhooks(SHOP, TOKEN, ids) is True
        assert shop.subscriptions == {}  # nothing left behind in the shop


class TestTwoIntegrationsOfOneShop:
    """
    A shop can have more than one integration (one per user and platform, and unowned rows:
    shop_integrations.py, BUG-807). The app topics' address is shop-wide (APP_TOPIC_PATHS:
    it names no integration) and Shopify keeps one subscription per topic and address, so the
    second integration's create of an app topic is refused (TAKEN) while the first one's
    subscription serves both. The second must not store that subscription's id as its own:
    disconnecting it (crud.py -> WebhookRegistrationService.unregister_webhooks) would delete
    it, and the integration that stays connected would no longer hear of plan changes,
    cancellations or the uninstall.
    """

    SECOND_CALLBACK_URL = f"{BACKEND}/api/v1/webhooks/shopify/2"

    async def test_the_second_does_not_take_the_shop_wide_subscriptions(self, svc, shopify, network):
        shop = Shop()
        network.answer("POST", GRAPHQL_URL, shop)
        first = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)
        first_app_ids = {r.webhook_id for r in first[len(PRODUCT_TOPICS) :]}
        assert [r.success for r in first] == [True] * len(TOPICS)

        second = await svc.register_webhooks(SHOP, TOKEN, self.SECOND_CALLBACK_URL)

        assert [(r.success, r.error) for r in second] == [(True, None)] * len(TOPICS)
        assert [r.webhook_id for r in second[len(PRODUCT_TOPICS) :]] == [None] * len(APP_TOPICS)
        # Named apart, for the integration that has them stored to know they are still there (BUG-645).
        assert {r.shared_id for r in second[len(PRODUCT_TOPICS) :]} == first_app_ids
        second_ids = [r.webhook_id for r in second if r.success and r.webhook_id]
        assert len(second_ids) == len(PRODUCT_TOPICS)
        assert not first_app_ids & set(second_ids)

        # The second integration is disconnected: the first one keeps its app-topic subscriptions.
        assert await svc.unregister_webhooks(SHOP, TOKEN, second_ids) is True
        assert {(t, u) for t, u in shop.subscriptions.values()} == {
            (topic, address_of(shopify, topic)) for topic in TOPICS
        }
        assert {g.rsplit("/", 1)[-1] for g in shop.subscriptions} == {r.webhook_id for r in first}

    async def test_the_second_still_keeps_its_own_lost_product_subscriptions(self, svc, shopify, network):
        """Its product topics' address names it: what is there after a lost answer is its own."""
        shop = Shop()
        network.answer("POST", GRAPHQL_URL, shop)
        await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)
        shop.lose = {"webhookSubscriptionCreate": len(PRODUCT_TOPICS)}

        second = await svc.register_webhooks(SHOP, TOKEN, self.SECOND_CALLBACK_URL)

        assert [(r.success, r.webhook_id) for r in second[: len(PRODUCT_TOPICS)]] == [
            (True, shop.has(topic, self.SECOND_CALLBACK_URL).rsplit("/", 1)[-1]) for topic in PRODUCT_TOPICS
        ]
        assert [v["uri"] for v in shop.asked("webhookSubscriptions(")] == [
            address_of(shopify, topic) if topic in APP_TOPICS else self.SECOND_CALLBACK_URL for topic in TOPICS
        ]


class TestARegistrationThatIsRepeated:
    """BUG-645: a daily job registers every shop's webhooks again."""

    async def test_finds_everything_there_and_adds_nothing(self, svc, network, caplog):
        shop = Shop()
        network.answer("POST", GRAPHQL_URL, shop)
        first = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)
        before = dict(shop.subscriptions)
        caplog.set_level(logging.WARNING, logger=LOGGER)

        again = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        assert shop.subscriptions == before
        assert [(r.success, r.error) for r in again] == [(True, None)] * len(TOPICS)
        assert [r.webhook_id for r in again] == [r.webhook_id for r in first[: len(PRODUCT_TOPICS)]] + [None, None]
        assert caplog.records == []  # nothing to warn of, day after day

    @pytest.mark.parametrize("gone", TOPICS)
    async def test_brings_back_a_subscription_shopify_has_deleted(self, svc, shopify, network, gone):
        """Shopify deletes one after eight failed deliveries in a row, whatever its topic."""
        shop = Shop()
        network.answer("POST", GRAPHQL_URL, shop)
        await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)
        del shop.subscriptions[shop.has(gone, address_of(shopify, gone))]

        again = await svc.register_webhooks(SHOP, TOKEN, CALLBACK_URL)

        assert [r.success for r in again] == [True] * len(TOPICS)
        assert set(shop.subscriptions.values()) == {(topic, address_of(shopify, topic)) for topic in TOPICS}
        # The one made now is this integration's own, an app topic too.
        assert again[TOPICS.index(gone)].webhook_id == shop.has(gone, address_of(shopify, gone)).rsplit("/", 1)[-1]
