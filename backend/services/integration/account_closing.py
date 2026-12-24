# backend/services/integration/account_closing.py

"""
What closing an account does to its stores (BUG-812, 2026-12-23).

DELETE /users/me and PATCH /users/{id}/deactivate (api/v1/routes/users.py) set the account
inactive and left its stores connected. The health poll went on renewing their tokens, and a
pricing rule that applies by itself could go on changing their prices, for an account nobody can
sign in to. The jobs select stores, rules and products, not accounts. So the stores themselves are
disconnected: no job, no price push and no webhook delivery is taken for a DISCONNECTED store.

Both routes call disconnect_stores() in the transaction that closes the account, and
clean_up_stores() once that is committed. A request that was let in before and is about to connect a
store, after a wait for it, asks account_is_open() first (2026-12-24).

A plan that Shopify bills is left alone: Shopify goes on billing it until the merchant uninstalls
the app or cancels the plan.
"""

import asyncio
import logging
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from models.integration import EcommercePlatform, Integration, IntegrationStatus
from models.user import User
from services.integration.shopify_auth import holds_token
from services.integration.token_manager import shop_lock_key
from services.integration.webhook_registration import WebhookRegistrationService

logger = logging.getLogger(__name__)

# For all the stores of the account together: the request that closes it waits this long at most.
WEBHOOK_REMOVAL_SECONDS = 15


async def account_is_open(db: AsyncSession, user_id: UUID) -> bool:
    """
    False when the account has been closed since the request was let in. The account's row stays locked
    until the caller's commit, against the UPDATE that closes it: a closing is seen here, or it waits
    and then disconnects the store as well. To be called before a store is locked, for the closing
    takes the account's row first, too.
    """
    stmt = select(User.is_active).where(User.id == user_id).with_for_update(read=True)
    return (await db.execute(stmt)).scalar() is not False


async def disconnect_stores(db: AsyncSession, user_id: UUID) -> None:
    """
    Disconnect every store of the account, of both platforms, in the caller's transaction: the
    caller commits it together with the account's is_active = False.

    A connection in progress cannot be finished any more (oauth_state). The credentials stay for
    clean_up_stores. The stores stay disconnected if the account is activated again: the merchant
    connects them.
    """
    for store in await _lock_stores(db, user_id):
        store.status = IntegrationStatus.DISCONNECTED
        store.oauth_state = None


async def clean_up_stores(db: AsyncSession, user_id: UUID, *, forget_tokens: bool) -> None:
    """
    Delete the webhooks at the account's stores and then, if asked, forget the credentials that
    open them. Call it after the commit that closed the account.

    The webhooks are best effort, as the account is closed whatever its stores answer: a delivery
    for a disconnected store is refused, and both platforms end a webhook that keeps being refused.

    `forget_tokens`: for an account its owner closes. An administrator's deactivation can be undone
    (PATCH /users/{id}/activate) and keeps them.
    """
    try:
        await asyncio.wait_for(_delete_webhooks(db, user_id), WEBHOOK_REMOVAL_SECONDS)
    except Exception as exc:
        logger.warning("The webhooks of a closed account's stores were not all deleted: %s", type(exc).__name__)

    if not forget_tokens:
        return
    await _lock_shops(db, user_id)
    for store in await _lock_stores(db, user_id):
        # Again: a connection that was on its way may have been finished since.
        store.status = IntegrationStatus.DISCONNECTED
        # Over a token only. b"revoked" says that there was one, which an app/uninstalled takes for a
        # shop that can have paid for a plan (_held_a_token); a typed shop name has b"pending".
        if holds_token(store):
            store.access_token_encrypted = b"revoked"
        store.refresh_token_encrypted = None
        store.token_expires_at = None
        store.webhook_secret_encrypted = None
    await db.commit()


async def _lock_shops(db: AsyncSession, user_id: UUID) -> None:
    """
    Wait for the token refreshes of the account's shops, and hold up new ones until the caller's commit.
    A refresh holds its shop's lock while Shopify answers, not the row: it wrote the new tokens over the
    forgotten ones (2026-12-24). The shops' locks come before the rows, as everywhere.
    """
    stmt = select(Integration.store_url).where(
        Integration.user_id == user_id, Integration.platform == EcommercePlatform.SHOPIFY
    )
    for key in sorted({shop_lock_key(shop) for shop in (await db.execute(stmt)).scalars()}):
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})


async def _lock_stores(db: AsyncSession, user_id: UUID) -> list[Integration]:
    """
    The account's integrations as they are now, locked until the caller's commit. The lock is the one
    an UPDATE takes: FOR UPDATE would also wait for the links a running sync inserts. The order is
    that of whatever else locks several integrations at once, such as POST /woocommerce/connect.
    """
    result = await db.execute(
        select(Integration)
        .where(Integration.user_id == user_id)
        .order_by(Integration.id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars().all())


async def _delete_webhooks(db: AsyncSession, user_id: UUID) -> None:
    """
    One store after the other, each in a session of its own. A store that fails, or the time limit,
    which cancels whatever is running, then leaves the caller's session as it was.
    """
    async with AsyncSession(db.bind, expire_on_commit=False) as session:
        result = await session.execute(select(Integration.id).where(Integration.user_id == user_id))
        store_ids = result.scalars().all()
    for store_id in store_ids:
        try:
            async with AsyncSession(db.bind, expire_on_commit=False) as session:
                await WebhookRegistrationService(session).unregister_webhooks(store_id)
        except Exception as exc:
            # The type only: a store client's error can quote the store's addresses and answers.
            logger.warning("The webhooks of integration %s were not deleted: %s", store_id, type(exc).__name__)
