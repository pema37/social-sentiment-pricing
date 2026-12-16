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
integration's route, which only handles products. The billing handlers never ran: an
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

import httpx

from core.config import settings

from .http_client import RetryableClient
from .schemas import WebhookRegistration

logger = logging.getLogger(__name__)

# Topics about the app on a shop, not about a product: where their handlers are mounted
# (api/v1/routes/integrations/shopify_billing_webhooks.py, under /api/v1/integrations).
# Those handlers find the shop's accounts themselves, so the address names no integration.
APP_TOPIC_PATHS = {
    "APP_SUBSCRIPTIONS_UPDATE": "/api/v1/integrations/shopify/billing/webhook/subscriptions-update",
    "APP_UNINSTALLED": "/api/v1/integrations/shopify/billing/webhook/app-uninstalled",
}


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

# The most characters of what went wrong (Shopify's userErrors messages, or a WEBHOOK_* text)
# that register_webhooks and unregister_webhooks log.
_LOGGED_MESSAGE_LIMIT = 200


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
        its id (BUG-490). Otherwise failed: Shopify's userErrors messages, WEBHOOK_NOT_CREATED
        for an answer without the subscription's id, or the error of a request that failed.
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
                try:
                    data = await self._graphql(
                        rc,
                        shop_domain,
                        access_token,
                        mutation,
                        {"topic": gql_topic, "url": webhook_callback_url(gql_topic, callback_url)},
                    )
                except (httpx.HTTPStatusError, httpx.RequestError, ValueError) as e:
                    results.append(WebhookRegistration(success=False, topic=rest_topic, error=str(e)))
                    continue
                webhook_id, problem = _registration(data)
                if problem is not None:
                    logger.warning(
                        "Shopify did not register webhook topic %s for shop %s: %.*r",
                        gql_topic,
                        shop_domain,
                        _LOGGED_MESSAGE_LIMIT,
                        problem,
                    )
                    results.append(WebhookRegistration(success=False, topic=rest_topic, error=problem))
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
        (BUG-490). Each one is asked for, whatever happened to the others; each that was not
        deleted is logged.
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
                if problem is not None:
                    logger.warning(
                        "Shopify webhook subscription %s of shop %s was not deleted: %.*r",
                        wid,
                        shop_domain,
                        _LOGGED_MESSAGE_LIMIT,
                        problem,
                    )
                    success = False

        return success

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
