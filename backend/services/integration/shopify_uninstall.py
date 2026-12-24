"""
What ends when a merchant removes the app from the shop: Shopify's app/uninstalled webhook.

Two routes receive it. Both check the signature, read the shop and call record_uninstall():
  - the billing route (api/v1/routes/integrations/shopify_billing_webhooks.py), where it is
    registered since 2026-12-01. Until 2026-12-23 that route did all of this itself;
  - the integration's own route (api/v1/routes/webhooks.py), where a shop whose webhooks were
    registered before that still sends it (BUG-815).

FIXED (2026-12-23, BUG-817): Shopify sends a delivery that failed again, for hours. An uninstall
that arrived after the merchant had installed the app again revoked the token of the new
installation and ended the plan. A token issued after the uninstall is left alone now
(_connected_since).
"""

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.integration import EcommercePlatform, Integration, IntegrationStatus
from models.subscription import Subscription
from services.integration.shop_integrations import is_store_url_of_shop, shopify_integrations_of_shop
from services.integration.shopify_auth import InvalidShopDomainError, holds_token, normalize_shop_domain
from services.integration.token_manager import shop_lock_key

logger = logging.getLogger(__name__)

# How long an expiring offline access token lives, as Shopify documents it (an expires_in of 3600):
# https://shopify.dev/docs/apps/build/authentication-authorization/access-tokens/offline-access-tokens
# An integration keeps when its token expires, not how long it was given
# (token_manager.store_token_pair). If Shopify gives longer lives one day, change this: tokens
# would seem issued later than they were, and an uninstall that arrives in time would spare them.
EXPIRING_TOKEN_LIFETIME = timedelta(hours=1)


def shop_host_of(shop_domain: object) -> str | None:
    """The shop host a webhook's shop stands for. None for a value that names no shop."""
    try:
        return normalize_shop_domain(shop_domain)
    except InvalidShopDomainError:
        return None


def parse_triggered_at(header: str | None) -> datetime | None:
    """
    When the event of a webhook happened, in UTC: its X-Shopify-Triggered-At, which Shopify
    writes as "2026-12-23T22:10:05.123456789Z". What follows the microseconds is cut off.

    None for a missing header and for one that names no moment (no time zone, not a date): the
    uninstall is then handled as before BUG-817. The signature does not cover the header.
    """
    try:
        moment = datetime.fromisoformat(header or "")
        return moment.astimezone(UTC) if moment.tzinfo is not None else None
    except (ValueError, OverflowError):  # OverflowError: outside the calendar once it is in UTC
        return None


def _stored_token(integration: Integration) -> object:
    token = integration.access_token_encrypted
    if isinstance(token, str):
        return token.encode()
    if isinstance(token, bytearray | memoryview):
        return bytes(token)
    return token


def _taken_out_of_use(integration: Integration) -> bool:
    """
    True for an account's integration whose token the hourly token migration took out of
    use because another account holds a newer pair of the shop (FIXED 2026-12-21, BUG-811:
    token_manager.migrate_integration_token, "superseded"): b"revoked" on an integration
    that is not DISCONNECTED (the uninstall writes b"revoked" with DISCONNECTED). That
    account may still pay through the shop, so an uninstall decides its plan as it does for
    an integration that holds a token.
    """
    return (
        integration.user_id is not None
        and integration.status != IntegrationStatus.DISCONNECTED
        and _stored_token(integration) == b"revoked"
    )


def _connected_since(integration: Integration, uninstalled_at: datetime | None) -> bool:
    """
    True if the integration holds a token that Shopify issued after the uninstall: the app was
    installed again since (2026-12-23, BUG-817). A refreshed token shows that as well, as
    Shopify refreshes none of an app that is not installed. False when the time of the
    uninstall is not known.

    An expiring token was issued EXPIRING_TOKEN_LIFETIME before it expires. The integration can be
    younger than its token: a claim copies a waiting token into the claimer's own integration of the
    shop (2026-12-24). A token without an expiry does not say when it was issued. One of an
    integration made after the uninstall counts as issued since, one of an older integration does not.

    There is no margin. The token's time is on this server's clock (counted from when Shopify's
    answer arrived), the uninstall's on Shopify's. With this clock some seconds ahead, a token
    issued in the seconds before the uninstall is left alone although it is dead: its next use
    finds that out, for an active integration the health poll within half an hour. With this
    clock behind, a token issued in the seconds after the uninstall is revoked, as before
    BUG-817 was fixed: the merchant connects once more.
    """
    if uninstalled_at is None or not holds_token(integration):
        return False
    expires_at = integration.token_expires_at
    issued_at = integration.created_at if expires_at is None else expires_at - EXPIRING_TOKEN_LIFETIME
    return issued_at > uninstalled_at


def _held_a_token(integration: Integration) -> bool:
    """
    True for an integration that holds an access token or held one, False for one that never
    completed OAuth.

    A completed code exchange records the scopes Shopify granted (the callback, and a claim,
    which copies them), and neither a reconnect (/oauth/init keeps a token until the new one
    arrives, and puts the b"pending" placeholder in place of b"revoked") nor an uninstall
    (b"revoked", written only over a token) removes them. A row that never completed OAuth
    has neither: anyone signed in creates one for any shop name by typing it into POST
    /oauth/init.
    """
    return holds_token(integration) or _stored_token(integration) == b"revoked" or bool(integration.scopes)


async def _plan_billed_through_this_shop_alone(db: AsyncSession, user_id, shop_host: str) -> Subscription | None:
    """
    The account's subscription if an uninstall of this shop ends it, None otherwise.

    The subscription row records which AppSubscription pays for the plan, not which shop it
    is on. A shop's uninstall therefore ends the plan only of an account whose plan Shopify
    bills (shopify_charge_id set) and that has no Shopify integration of any other shop that
    holds or once held a token: then the charge can only be on this shop. Any other account
    is left to the exact app_subscriptions/update (CANCELLED) for its own AppSubscription.

    Only such integrations count because only they can have paid: /verify checks a charge
    with the token of one of the account's ACTIVE Shopify integrations
    (services/integration/shopify_billing.py). An integration of another shop that never
    completed OAuth does not count (until 2026-12-01 every one did): a shop name typed into
    /oauth/init, even mistyped, kept a plan that the uninstalled shop alone paid for.
    """
    result = await db.execute(select(Subscription).where(Subscription.user_id == user_id))
    subscription = result.scalar_one_or_none()
    if subscription is None or not subscription.shopify_charge_id:
        logger.info(f"app/uninstalled: the plan of user {user_id} is not billed by Shopify; not changed")
        return None
    result = await db.execute(
        select(Integration).where(
            Integration.user_id == user_id,
            Integration.platform == EcommercePlatform.SHOPIFY,
        )
    )
    if any(not is_store_url_of_shop(row.store_url, shop_host) and _held_a_token(row) for row in result.scalars().all()):
        logger.info(
            f"app/uninstalled: user {user_id} is connected to another Shopify shop as well; "
            "their plan is left to app_subscriptions/update"
        )
        return None
    return subscription


def downgrade_to_free(subscription: Subscription, now: datetime) -> None:
    """The local subscription back to free, its Shopify charge forgotten."""
    subscription.tier = "free"
    subscription.status = "active"
    subscription.monthly_price = "0.00"
    subscription.shopify_charge_id = None
    subscription.shopify_plan_name = None
    subscription.cancelled_at = now
    subscription.updated_at = now


async def record_uninstall(db: AsyncSession, shop_domain: str, *, triggered_at: datetime | None) -> int:
    """
    Record that the app was uninstalled from the shop, and commit it. `triggered_at`: when that
    happened (parse_triggered_at), None if it is not known. Returns how many integrations it
    changed.

    Actions, for every integration of the shop that holds a token, and every one whose token
    the token migration took out of use (_taken_out_of_use: its owner may pay through the shop):
      1. Mark integration as DISCONNECTED
      2. Clear the stored access token (token is now invalid)
      3. Downgrade its owner's local subscription to free, once, when that plan can only
         be billed through this shop (below)

    Uninstalling revokes the app's access to the shop, so every token of the shop is dead,
    however many integrations hold one: two accounts that each connected the shop, a
    connection waiting for a claim next to one of an account, connections completed
    without the session and never claimed. Integrations of the shop that hold no token
    are left as they are.

    Except a token issued after the uninstall (_connected_since; 2026-12-23, BUG-817): the app
    has been installed again, and this delivery is late. The integration that holds it is left
    as it is, and so is its owner's plan, which may have been taken since. A plan of before the
    uninstall ends then with the app_subscriptions/update for its charge, if that arrives.

    Who is downgraded (2026-12-01). Shopify cancels the app's subscription on the shop when
    the app is uninstalled (AppSubscriptionStatus CANCELLED: "the app being uninstalled" is
    one of its causes), so the plan that subscription paid for ends here. That the matching
    app_subscriptions/update reaches us as well is not something to rely on: the shop's
    subscriptions to it are the per-shop ones registered at connection, which go away with
    the app, and Shopify documents no order between the two deliveries. But the subscription
    row records which AppSubscription pays (shopify_charge_id), not which shop it is on. So the
    uninstall downgrades an owner only when the plan can only be on this shop: Shopify bills it
    and the account has no Shopify integration of any other shop that holds or once held a token
    (_plan_billed_through_this_shop_alone; one that never completed OAuth, such as a shop name
    typed into /oauth/init, could not have paid and does not count). Every other owner (an
    account that also holds another shop, for instance one attached by a claim) is left to the
    update of its own AppSubscription, which handle_subscription_update matches exactly. Until
    2026-12-01 every owner was downgraded, and an owner without a subscription was given a
    free one.
    """
    shop = shop_host_of(shop_domain)
    stored = []
    if shop is not None:
        # The OAuth callback and a token refresh hold this lock until they have stored the token
        # Shopify gave them. Read before that, their integration would be ended with its new token.
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": shop_lock_key(shop)})
        stored = await shopify_integrations_of_shop(db, shop)
    for row in stored:
        await db.refresh(row)  # the integration's own route has read its row before the wait
    connected_since, integrations = [], []
    for row in stored:
        if _connected_since(row, triggered_at):
            connected_since.append(row)
        elif holds_token(row) or _taken_out_of_use(row):
            integrations.append(row)
    if connected_since:
        logger.info(
            f"app/uninstalled: {len(connected_since)} integration(s) of {shop_domain} hold a token issued after "
            f"the uninstall of {triggered_at}: left alone"
        )
    if not integrations:
        logger.info(f"app/uninstalled: no integration of {shop_domain} holds a token to revoke")
        return 0

    now = datetime.now(UTC)
    owners = []

    for integration in integrations:
        # Mark integration disconnected and invalidate the token
        integration.status = IntegrationStatus.DISCONNECTED
        integration.error_message = "App was uninstalled by the merchant."
        integration.access_token_encrypted = b"revoked"
        integration.updated_at = now
        db.add(integration)
        if integration.user_id and integration.user_id not in owners:
            owners.append(integration.user_id)

    # Downgrade the plans this shop alone pays for, but for an account that is connected again
    connected_again = {row.user_id for row in connected_since}
    for user_id in owners:
        if user_id in connected_again:
            continue
        subscription = await _plan_billed_through_this_shop_alone(db, user_id, shop)
        if subscription is not None:
            downgrade_to_free(subscription, now)
            logger.info(f"app/uninstalled: downgraded user {user_id} to free (shop={shop_domain})")
    logger.info(f"app/uninstalled: marked {len(integrations)} integration(s) of {shop_domain} DISCONNECTED")

    await db.commit()

    return len(integrations)
