"""
Shopify Webhooks Mixin - Webhook lifecycle management.

All Shopify Admin API calls use GraphQL Admin API version 2025-10.
No REST Admin API calls are made in this module.

Methods:
  - register_webhooks: Create webhook subscriptions via GraphQL
    (webhookSubscriptionCreate mutation)
  - unregister_webhooks: Delete webhook subscriptions via GraphQL
    (webhookSubscriptionDelete mutation)
  - verify_webhook_signature: HMAC-SHA256 validation of incoming payloads

Webhook topics registered here (via ShopifyService.WEBHOOK_TOPICS_GQL):
  PRODUCTS_CREATE, PRODUCTS_UPDATE, PRODUCTS_DELETE
      -> the callback URL the caller gives: the integration's own route,
         /api/v1/webhooks/shopify/{integration_id} (api/v1/routes/webhooks.py)
  APP_SUBSCRIPTIONS_UPDATE, APP_UNINSTALLED
      -> the billing webhook routes, whatever URL the caller gives (APP_TOPIC_PATHS):
         /api/v1/integrations/shopify/billing/webhook/subscriptions-update and
         /app-uninstalled (api/v1/routes/integrations/shopify_billing_webhooks.py)

FIXED (2026-12-01): every topic, the two app topics included, was registered at the
integration's route, which only handled products. The billing handlers never ran: an
uninstall revoked no token and a cancelled subscription never reached the database. Shopify
signs the deliveries of subscriptions an app creates through the Admin API with the app's
client secret, as it signs every webhook of the app; the billing routes verify that HMAC
with settings.SHOPIFY_CLIENT_SECRET, as the integration's route already did for these
deliveries (its secret is the client secret: no code stores a webhook secret).

FIXED (2026-12-14): BUG-490. register_webhooks read the answer with
data.get("webhookSubscriptionCreate", {}): a null payload, a null webhookSubscription, or
userErrors that were not a list of objects raised AttributeError, which its except clause
does not catch, so the topics after it were not registered and the route answered 500; and an
answer without the subscription's id was reported as registered, with webhook_id ''.
unregister_webhooks counted a delete as done whenever the answer had no userErrors, even
without a deletedWebhookSubscriptionId. Now a topic is registered only when the answer has no
userErrors and gives the subscription's id (gid://shopify/<type>/<id>), and a webhook is
deleted only when deletedWebhookSubscriptionId is the id that was asked to delete; anything
else is a failure with a fixed error (WEBHOOK_*), or Shopify's own messages for userErrors.

FIXED (2026-12-16): BUG-506. Both mutations go through RetryableClient, which sends a request
again after a 5xx answer, a connection error or a timeout. When the first create went through
and its answer was lost, the second got the userError "Address for this topic has already
been taken": the topic was reported failed and the subscription's id was never stored, so it
could not be deleted later. A delete whose answer was lost got "Webhook subscription does not
exist", and unregistering reported "partial". Now Shopify's state decides, as for the product
push's productDelete (BUG-470), never the text of a userError: after a create refused with
userErrors, webhookSubscriptions(topics: [topic], uri: address) is asked for the topic's
subscription at that exact address, and its id is stored as a success; after a delete that
was not confirmed, webhookSubscription(id:) being null counts as deleted. The create check
is for the product topics only, whose address names the integration: an app topic's address
(APP_TOPIC_PATHS) is shop-wide, and a shop can have more than one integration, so the
subscription found there can be another integration's; storing its id would let
disconnecting this integration delete the billing and uninstall webhooks the other relies on.
BUG-490 follow-up: a request that failed (an httpx error, a GraphQL error, an answer that
cannot be read) put str(e) in WebhookRegistration.error, which POST /webhooks/{id}/register
returns to the client and WebhookRegistrationService logs: a redirect's text names the
address it points to, a GraphQL error carries Shopify's messages. The error is now a fixed
text (_request_error_text), and the log has the exception's type.

FIXED (2026-12-23): BUG-645. Every shop's webhooks are registered again once a day
(workers/tasks/webhook_tasks.py), and a shop that has them all answers each app topic with a
userError: it was reported and logged as a failure. The create check is asked for the app
topics too now. One that is there counts as registered, WITHOUT its id: what the BUG-506 note
says about storing it still holds. Its id is given apart (SharedSubscription.shared_id), for
the caller that stored it when it created the subscription to know that it is still in use.

GDPR webhooks (CUSTOMERS_DATA_REQUEST, CUSTOMERS_REDACT, SHOP_REDACT) are
NOT registered here. Shopify requires GDPR webhooks to be configured via the
Partner Dashboard or shopify.app.toml [webhooks.privacy_compliance] section —
they cannot be registered through the webhookSubscriptionCreate API. The
endpoint handlers live in api/v1/routes/integrations/shopify_gdpr.py and the
URLs are declared in shopify.app.toml. This is required for App Store submission.

Uses from ShopifyService (via self):
  - _graphql(), _get_shop_domain(), _gid()
  - retry_config, WEBHOOK_TOPICS, WEBHOOK_TOPICS_GQL

Place at: backend/services/integration/shopify_webhooks.py
"""

import base64
import hashlib
import hmac
import logging
from dataclasses import dataclass

import httpx

from core.config import settings

from .http_client import RetryableClient, ShopLookupFailedError, StoreAnswerRefusedError, StoreUrlNotAllowedError
from .schemas import WebhookRegistration
from .shopify_auth import InvalidShopDomainError

logger = logging.getLogger(__name__)

# Topics about the app on a shop, not about a product: where their handlers are mounted
# (api/v1/routes/integrations/shopify_billing_webhooks.py, under /api/v1/integrations).
# Those handlers find the shop's accounts themselves, so the address names no integration.
APP_TOPIC_PATHS = {
    "APP_SUBSCRIPTIONS_UPDATE": "/api/v1/integrations/shopify/billing/webhook/subscriptions-update",
    "APP_UNINSTALLED": "/api/v1/integrations/shopify/billing/webhook/app-uninstalled",
}


@dataclass
class SharedSubscription(WebhookRegistration):
    """
    An app topic the shop has the app's subscription to already: registered, with webhook_id
    None, because the subscription can be another integration's of the shop. `shared_id` is its
    id: for whoever has it stored already, not to be stored anew.
    """

    shared_id: str | None = None


def webhook_callback_url(gql_topic: str, callback_url: str) -> str:
    """
    The address a topic is registered at: an app topic's billing route on this backend
    (settings.BACKEND_URL), every other topic at `callback_url`, the integration's route.
    """
    path = APP_TOPIC_PATHS.get(gql_topic)
    if path is None:
        return callback_url
    return settings.BACKEND_URL.rstrip("/") + path


# The errors of answers that do not say the mutation was done (BUG-490). Fixed texts: they
# carry nothing the answer held.
WEBHOOK_NOT_CREATED = "Shopify's answer did not include the webhook subscription it created"
WEBHOOK_NOT_DELETED = "Shopify's answer did not confirm that the webhook subscription was deleted"
WEBHOOK_USER_ERRORS_UNREADABLE = "Shopify refused the request, and its reasons cannot be read"

# The errors of a registration whose request failed (BUG-490 follow-up): fixed texts, never
# the exception's (_request_error_text).
WEBHOOK_REQUEST_FAILED = "The request to Shopify failed"
WEBHOOK_HTTP_ERROR = "Shopify answered the request with an HTTP error"
WEBHOOK_GRAPHQL_ERROR = "Shopify answered the request with an error"
# ShopifyThrottledError's own default message, the text a throttled topic always reported
# (tests/integration_security/test_shopify_graphql_answers.py pins it); now the constant, not
# the error's text, which _graphql() builds from Shopify's messages.
WEBHOOK_THROTTLED = "GraphQL error: Throttled"
WEBHOOK_ANSWER_UNREADABLE = "Shopify's answer cannot be read"

# What register_webhooks and unregister_webhooks log for userErrors, whose messages are
# Shopify's text (BUG-711).
_USER_ERRORS = "Shopify refused it (userErrors)"

# BUG-506: what is asked after Shopify refused a webhookSubscriptionCreate with userErrors,
# or did not confirm a webhookSubscriptionDelete (admin-graphql/2026-01, and 2025-10 alike):
# webhookSubscriptions filters by `topics` and by `uri` ("URI to filter by"), and a
# WebhookSubscription's `uri` is "The URI to which the webhook subscription will send events"
# (callbackUrl and endpoint are deprecated); webhookSubscription(id:) is nullable. At most
# one of the app's subscriptions has a topic and an address (Shopify refuses a second one:
# "Address for this topic has already been taken"); a page of 10 leaves room for a filter
# that matched more than it should, and each node is checked again here. Cost: 2 + 4 x 1.
_SUBSCRIPTIONS_AT_ADDRESS = """
    query WebhookSubscriptionsAt($topic: WebhookSubscriptionTopic!, $uri: String!) {
        webhookSubscriptions(first: 10, topics: [$topic], uri: $uri) {
            nodes { id topic uri }
        }
    }
"""
_SUBSCRIPTION_STILL_THERE = "query WebhookSubscriptionStillThere($id: ID!) { webhookSubscription(id: $id) { id } }"


def _payload(data: object, field: str) -> dict | None:
    """A mutation's payload in an answer's data, or None when it is missing, null or not an object."""
    payload = data.get(field) if isinstance(data, dict) else None
    return payload if isinstance(payload, dict) else None


def _user_error_text(payload: dict) -> str | None:
    """
    None when a payload's userErrors are empty (or absent); else their messages, "; " between
    them. An error that is not an object, or whose message is not text, adds none; when none
    can be read (userErrors that are not a list among them): WEBHOOK_USER_ERRORS_UNREADABLE.
    """
    errors = payload.get("userErrors")
    if not errors:
        return None
    entries = errors if isinstance(errors, list) else []
    messages = [e["message"] for e in entries if isinstance(e, dict) and isinstance(e.get("message"), str)]
    return "; ".join(message for message in messages if message) or WEBHOOK_USER_ERRORS_UNREADABLE


def _for_the_log(problem: str) -> str:
    """What went wrong with a subscription, for the log: one of the WEBHOOK_* texts, or _USER_ERRORS."""
    fixed = (WEBHOOK_NOT_CREATED, WEBHOOK_NOT_DELETED, WEBHOOK_USER_ERRORS_UNREADABLE)
    return problem if problem in fixed else _USER_ERRORS


def _created_subscription_id(subscription: object) -> str | None:
    """
    The id stored for a webhook subscription Shopify created, the last part of its global id
    (gid://shopify/WebhookSubscription/8589934634 -> "8589934634"); None when the answer's
    webhookSubscription has no such id (missing, null, not text, empty).
    """
    gid = subscription.get("id") if isinstance(subscription, dict) else None
    if not isinstance(gid, str) or not gid.startswith("gid://shopify/"):
        return None
    return gid.rsplit("/", 1)[-1] or None


def _registration(data: object) -> tuple[str | None, str | None]:
    """
    What an answer to webhookSubscriptionCreate says: (the subscription's id, None) when
    Shopify created it; else (None, what went wrong): its userErrors (_user_error_text), or
    WEBHOOK_NOT_CREATED for a payload that is missing, null or not an object, or a
    webhookSubscription without an id (BUG-490).
    """
    payload = _payload(data, "webhookSubscriptionCreate")
    if payload is None:
        return None, WEBHOOK_NOT_CREATED
    problem = _user_error_text(payload)
    if problem is not None:
        return None, problem
    webhook_id = _created_subscription_id(payload.get("webhookSubscription"))
    if webhook_id is None:
        return None, WEBHOOK_NOT_CREATED
    return webhook_id, None


def _deletion_problem(data: object, gid: str) -> str | None:
    """
    None when an answer to webhookSubscriptionDelete says that Shopify deleted the
    subscription `gid`: no userErrors, and deletedWebhookSubscriptionId is `gid`. Else what
    went wrong: its userErrors, or WEBHOOK_NOT_DELETED (BUG-490: an answer without the id was
    counted as a delete).
    """
    payload = _payload(data, "webhookSubscriptionDelete")
    if payload is None:
        return WEBHOOK_NOT_DELETED
    problem = _user_error_text(payload)
    if problem is not None:
        return problem
    if payload.get("deletedWebhookSubscriptionId") != gid:
        return WEBHOOK_NOT_DELETED
    return None


def _refused_with_user_errors(data: object, field: str) -> bool:
    """Whether the payload `field` of an answer has userErrors (in any form): Shopify refused the mutation."""
    payload = _payload(data, field)
    return payload is not None and bool(payload.get("userErrors"))


def _subscription_at_address(data: object, gql_topic: str, address: str) -> str | None:
    """
    From an answer to _SUBSCRIPTIONS_AT_ADDRESS: the id (as _created_subscription_id gives it)
    of the subscription to `gql_topic` whose uri is exactly `address`; None when the answer
    has none, or cannot be read (BUG-506).
    """
    connection = data.get("webhookSubscriptions") if isinstance(data, dict) else None
    nodes = connection.get("nodes") if isinstance(connection, dict) else None
    for node in nodes if isinstance(nodes, list) else []:
        if isinstance(node, dict) and node.get("topic") == gql_topic and node.get("uri") == address:
            webhook_id = _created_subscription_id(node)
            if webhook_id is not None:
                return webhook_id
    return None


def _says_no_such_subscription(data: object) -> bool:
    """
    Whether an answer to _SUBSCRIPTION_STILL_THERE says that the shop has no such subscription
    for the app: its `webhookSubscription` is there, and null. Nothing else does (no such
    field, an object, an answer with errors, which ShopifyService._graphql() raises for).
    """
    return isinstance(data, dict) and "webhookSubscription" in data and data["webhookSubscription"] is None


def _request_error_text(error: Exception) -> str:
    """
    What register_webhooks reports for a request that raised `error` (BUG-490 follow-up): a
    fixed text, never str(error). An httpx error's text names URLs (a redirect's, the address
    it points to) and a GraphQL error's carries Shopify's messages; the result is returned
    to the client by POST /api/v1/webhooks/{id}/register.

    The errors whose messages are already fixed keep them: a store URL that is not allowed or
    not a shop, a shop host that does not resolve, a store answer that was refused, and the
    GRAPHQL_* texts of an answer ShopifyService._graphql() cannot read.
    """
    # shopify_service imports this module (its ShopifyService is built on the mixin below).
    from .shopify_service import (
        GRAPHQL_ANSWER_NOT_AN_OBJECT,
        GRAPHQL_DATA_NOT_AN_OBJECT,
        GRAPHQL_ERRORS_UNREADABLE,
        GRAPHQL_NO_DATA,
        ShopifyGraphQLError,
        ShopifyThrottledError,
    )

    for fixed in (StoreUrlNotAllowedError, InvalidShopDomainError, ShopLookupFailedError, StoreAnswerRefusedError):
        if isinstance(error, fixed):
            return fixed.MESSAGE
    if isinstance(error, httpx.HTTPStatusError):
        return WEBHOOK_HTTP_ERROR
    if isinstance(error, httpx.RequestError):
        return WEBHOOK_REQUEST_FAILED
    if isinstance(error, ShopifyThrottledError):
        return WEBHOOK_THROTTLED
    for fixed_text in (
        GRAPHQL_ANSWER_NOT_AN_OBJECT,
        GRAPHQL_DATA_NOT_AN_OBJECT,
        GRAPHQL_NO_DATA,
        GRAPHQL_ERRORS_UNREADABLE,
    ):
        if str(error) == fixed_text:
            return fixed_text
    if isinstance(error, ShopifyGraphQLError):
        return WEBHOOK_GRAPHQL_ERROR
    # Any other ValueError: an answer that is not JSON (json.JSONDecodeError), and the like.
    return WEBHOOK_ANSWER_UNREADABLE


def _status_of(error: Exception) -> str:
    """The HTTP status of an httpx.HTTPStatusError, for a log line after its type (" 502"; "" for any other error)."""
    return f" {error.response.status_code}" if isinstance(error, httpx.HTTPStatusError) else ""


class ShopifyWebhooksMixin:
    """Webhook registration and verification for ShopifyService."""

    async def register_webhooks(
        self,
        store_url: str,
        access_token: str,
        callback_url: str,
    ) -> list[WebhookRegistration]:
        """
        Subscribe the shop to WEBHOOK_TOPICS_GQL. `callback_url` is the integration's own
        route and receives the product topics; the app topics go to the billing routes
        (webhook_callback_url).

        One result per topic. Registered (success, webhook_id: the subscription's id) only
        when Shopify's answer has no userErrors and gives the subscription it created with
        its id (BUG-490), or, after Shopify refused the topic with userErrors, when the shop has
        the app's subscription to that topic at that exact address already (BUG-506: the answer
        to a create that went through was lost, and RetryableClient sent it again; BUG-645: it
        is there from an earlier registration). A product topic's address names this integration,
        so the id found is this one's. An app topic's address is shop-wide, and the subscription
        there can be another integration's of the shop: success, with webhook_id None, and its id
        in shared_id (SharedSubscription). Otherwise failed: Shopify's userErrors messages,
        WEBHOOK_NOT_CREATED for an answer without the subscription's id, or a fixed text for a
        request that failed (_request_error_text).
        """
        shop_domain = self._get_shop_domain(store_url)
        results: list[WebhookRegistration] = []

        mutation = """
            mutation WebhookCreate($topic: WebhookSubscriptionTopic!, $url: URL!) {
                webhookSubscriptionCreate(
                    topic: $topic
                    webhookSubscription: { callbackUrl: $url, format: JSON }
                ) {
                    webhookSubscription { id }
                    userErrors { field message }
                }
            }
        """

        async with RetryableClient(store_url, "shopify", self.retry_config, 10.0) as rc:
            for gql_topic, rest_topic in zip(self.WEBHOOK_TOPICS_GQL, self.WEBHOOK_TOPICS):
                address = webhook_callback_url(gql_topic, callback_url)
                try:
                    data = await self._graphql(
                        rc,
                        shop_domain,
                        access_token,
                        mutation,
                        {"topic": gql_topic, "url": address},
                    )
                except (httpx.HTTPStatusError, httpx.RequestError, ValueError) as e:
                    # The class (and HTTP status) only: the text can carry what the remote side sent.
                    logger.warning(
                        "Shopify webhook topic %s of shop %s was not registered: the request failed: %s%s",
                        gql_topic,
                        shop_domain,
                        type(e).__name__,
                        _status_of(e),
                    )
                    results.append(WebhookRegistration(success=False, topic=rest_topic, error=_request_error_text(e)))
                    continue
                webhook_id, problem = _registration(data)
                if problem is not None and _refused_with_user_errors(data, "webhookSubscriptionCreate"):
                    existing_id = await self._subscription_already_there(
                        rc, shop_domain, access_token, gql_topic, address
                    )
                    if existing_id is not None:
                        logger.info(
                            "Shopify refused webhook topic %s for shop %s, and the shop has the app's subscription "
                            "to it at this address already: registered",
                            gql_topic,
                            shop_domain,
                        )
                        # An app topic's address is shop-wide, so the subscription there can be another
                        # integration's of the same shop, which disconnecting this one would then
                        # delete: its id is given as shared_id only. Shopify removes it on uninstall.
                        if gql_topic in APP_TOPIC_PATHS:
                            results.append(SharedSubscription(success=True, topic=rest_topic, shared_id=existing_id))
                            continue
                        webhook_id, problem = existing_id, None
                if problem is not None:
                    logged_as = _for_the_log(problem)
                    logger.warning(
                        "Shopify did not register webhook topic %s for shop %s: %s", gql_topic, shop_domain, logged_as
                    )
                    results.append(
                        WebhookRegistration(success=False, topic=rest_topic, error=problem, logged_as=logged_as)
                    )
                else:
                    results.append(WebhookRegistration(success=True, webhook_id=webhook_id, topic=rest_topic))

        return results

    async def unregister_webhooks(
        self,
        store_url: str,
        access_token: str,
        webhook_ids: list[str],
    ) -> bool:
        """
        Delete the shop's webhook subscriptions `webhook_ids` (the ids register_webhooks
        returned). True only when Shopify confirmed every delete: its answer has no
        userErrors and its deletedWebhookSubscriptionId is the subscription asked for
        (BUG-490), or, after an answer that did not confirm it, Shopify answers that the app
        has no such subscription (webhookSubscription(id:) is null: BUG-506, the answer to a
        delete that went through was lost, and RetryableClient sent it again). Each one is
        asked for, whatever happened to the others; each that was not deleted is logged.
        """
        shop_domain = self._get_shop_domain(store_url)
        success = True

        mutation = """
            mutation WebhookDelete($id: ID!) {
                webhookSubscriptionDelete(id: $id) {
                    deletedWebhookSubscriptionId
                    userErrors { field message }
                }
            }
        """

        async with RetryableClient(store_url, "shopify", self.retry_config, 10.0) as rc:
            for wid in webhook_ids:
                gid = self._gid("WebhookSubscription", wid)
                try:
                    data = await self._graphql(rc, shop_domain, access_token, mutation, {"id": gid})
                except (httpx.HTTPStatusError, httpx.RequestError, ValueError) as e:
                    # The class only: the text can carry what the remote side sent.
                    logger.warning(
                        "Shopify webhook subscription %s of shop %s was not deleted: %s",
                        wid,
                        shop_domain,
                        type(e).__name__,
                    )
                    success = False
                    continue
                problem = _deletion_problem(data, gid)
                if problem is not None and await self._subscription_is_gone(rc, shop_domain, access_token, gid):
                    logger.info(
                        "Shopify did not confirm the deletion of webhook subscription %s of shop %s, and the shop "
                        "has no such subscription: deleted",
                        wid,
                        shop_domain,
                    )
                    problem = None
                if problem is not None:
                    logger.warning(
                        "Shopify webhook subscription %s of shop %s was not deleted: %s",
                        wid,
                        shop_domain,
                        _for_the_log(problem),
                    )
                    success = False

        return success

    async def _subscription_already_there(
        self,
        rc: RetryableClient,
        shop_domain: str,
        access_token: str,
        gql_topic: str,
        address: str,
    ) -> str | None:
        """
        The id of the app's subscription to `gql_topic` at exactly `address`, when the shop has
        one (BUG-506); None when it has none, or when the question could not be asked or its
        answer read: the topic then stays failed.
        """
        try:
            data = await self._graphql(
                rc, shop_domain, access_token, _SUBSCRIPTIONS_AT_ADDRESS, {"topic": gql_topic, "uri": address}
            )
        except (httpx.HTTPStatusError, httpx.RequestError, ValueError) as e:
            logger.warning(
                "Shopify webhook topic %s of shop %s: the check after a refused create failed: %s%s",
                gql_topic,
                shop_domain,
                type(e).__name__,
                _status_of(e),
            )
            return None
        return _subscription_at_address(data, gql_topic, address)

    async def _subscription_is_gone(self, rc: RetryableClient, shop_domain: str, access_token: str, gid: str) -> bool:
        """
        Whether Shopify answers that the app has no subscription `gid` (webhookSubscription(id:)
        is null), after a delete it did not confirm (BUG-506). False when the question could
        not be asked or its answer read: no answer is no "gone".
        """
        try:
            data = await self._graphql(rc, shop_domain, access_token, _SUBSCRIPTION_STILL_THERE, {"id": gid})
        except (httpx.HTTPStatusError, httpx.RequestError, ValueError) as e:
            logger.warning(
                "Shopify webhook subscription %s of shop %s: the check after an unconfirmed delete failed: %s%s",
                gid.rsplit("/", 1)[-1],
                shop_domain,
                type(e).__name__,
                _status_of(e),
            )
            return False
        return _says_no_such_subscription(data)

    def verify_webhook_signature(self, payload: bytes, signature: str, secret: str) -> bool:
        """Validate Shopify HMAC-SHA256 webhook signature.

        Verification MUST happen before any payload processing.
        Handles both plain base64 signatures and the "sha256=<base64>" prefix
        that some Shopify webhook deliveries include.
        """
        if signature.startswith("sha256="):
            signature = signature[7:]
        computed = base64.b64encode(hmac.new(secret.encode(), payload, hashlib.sha256).digest()).decode()
        return hmac.compare_digest(computed, signature)
