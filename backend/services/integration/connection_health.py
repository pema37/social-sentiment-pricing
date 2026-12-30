# backend/services/integration/connection_health.py
"""
What a health check writes about a store (BUG-809, BUG-816 and BUG-952, 2026-12-23).

The scheduled check (check_all_integration_health in workers/tasks/sync_verification_tasks.py)
and GET /integrations/{id}/health ask a store whether it takes its token, and record the answer
as the store's status. By the time the answer is there, the store may have been paused,
disconnected, connected again with another token, or deleted. So the result is one conditional
UPDATE, committed at once: it reaches only a store that is ACTIVE or in ERROR at that moment and
still holds the token that was checked. Any other result is dropped.

A store in ERROR gets no prices, so ERROR takes an answer that says something about the
connection. "Too many requests" from Shopify does not: its limit passes within seconds.
WooCommerce has no limit of its own, so there it is the store's host or a firewall that refuses,
maybe for days: that is ERROR, or every job would go on asking the store and lose its time on it.
An error of ours (a database that cannot be reached) says nothing either. Where a check learns
nothing about the connection, it writes nothing.

A refresh token that Shopify refuses is not written here either: token_manager records it.
"""

from sqlalchemy import ColumnElement, and_, case, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.integration import EcommercePlatform, Integration, IntegrationStatus
from services.integration.exceptions import CredentialsInvalidError
from services.integration.schemas import ConnectionStatus

# Only these are written over: PAUSED and DISCONNECTED are the merchant's, or an uninstall's.
_WRITTEN_OVER = (IntegrationStatus.ACTIVE, IntegrationStatus.ERROR)

# Change these texts together with their copies: the first one and CREDENTIALS_UNREADABLE in
# services/integration/exceptions.py (RECONNECT_TEXTS), and all of them in the frontend's
# lib/domain/integration-errors.ts, which shows a merchant no text that it does not know.
_ERROR_TEXTS = {
    ConnectionStatus.UNAUTHORIZED: "Shopify access token was revoked. Reconnect your store.",
    ConnectionStatus.UNHEALTHY: "Could not reach the store. Check the store URL.",
    ConnectionStatus.RATE_LIMITED: (  # a WooCommerce store's only
        "Your store's host is limiting requests from ActualPrice. We will try again soon; "
        "if this keeps happening, ask your host to allow them."
    ),
}
CREDENTIALS_UNREADABLE = "Stored credentials are invalid. Please reconnect."

# A healthy store keeps no text but the one of a failed sync: the check says nothing about that,
# and nothing writes it again (BUG-952). sync_status is "error" until the next sync, also when a
# text about the connection was written over the sync's.
_ABOUT_THE_CONNECTION = (
    *_ERROR_TEXTS.values(),
    CREDENTIALS_UNREADABLE,
    CredentialsInvalidError.DEFAULT_MESSAGE,
    "Shopify API rate limit hit. Will retry automatically.",  # written by the checks until 2026-12-23
)
_TEXT_OF_A_FAILED_SYNC = case(
    (
        and_(Integration.sync_status == "error", Integration.error_message.not_in(_ABOUT_THE_CONNECTION)),
        Integration.error_message,
    ),
    else_=None,
)


async def record_connection_status(
    db: AsyncSession, integration: Integration, found: ConnectionStatus
) -> IntegrationStatus | None:
    """
    Write what a check found, and commit: ACTIVE for a healthy store, else ERROR with the reason.

    Returns the status written. None if nothing was: Shopify is limiting requests, or the store is in
    another state by now (see above). `integration`, as it was read for the check, is not changed.
    """
    if found == ConnectionStatus.RATE_LIMITED and integration.platform == EcommercePlatform.SHOPIFY:
        return None
    if found == ConnectionStatus.HEALTHY:
        written = await _write(db, integration, IntegrationStatus.ACTIVE, _TEXT_OF_A_FAILED_SYNC)
        return IntegrationStatus.ACTIVE if written else None
    text = _ERROR_TEXTS.get(found, f"Integration check failed: {found.value}")
    return IntegrationStatus.ERROR if await _write(db, integration, IntegrationStatus.ERROR, text) else None


async def record_unreadable_credentials(db: AsyncSession, integration: Integration) -> bool:
    """The same for a store that was not asked, because its stored token or keys cannot be read. True if written."""
    return await _write(db, integration, IntegrationStatus.ERROR, CREDENTIALS_UNREADABLE)


async def _write(
    db: AsyncSession,
    integration: Integration,
    status: IntegrationStatus,
    text: str | ColumnElement[str | None],
) -> bool:
    result = await db.execute(
        update(Integration)
        .where(
            Integration.id == integration.id,
            Integration.status.in_(_WRITTEN_OVER),
            Integration.access_token_encrypted == integration.access_token_encrypted,
        )
        .values(status=status, error_message=text)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    return result.rowcount == 1
