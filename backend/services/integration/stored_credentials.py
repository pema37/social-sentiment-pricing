# backend/services/integration/stored_credentials.py
"""
A store's saved credentials that cannot be read: a Shopify token or WooCommerce keys (BUG-012).

decrypt_token raises ValueError for a value encrypted under another ENCRYPTION_KEY, for a
placeholder ("pending", "revoked") and for an empty one. Only reconnecting the store helps, so
callers read with credential_reader(), which raises CredentialsInvalidError for it and for
nothing else, and record it with record_reconnect_required(): the merchant can reconnect a
store in ERROR, not one that is ACTIVE (_RECONNECTABLE_STATUSES in oauth.py).
"""

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NamedTuple
from uuid import UUID

from services.integration.exceptions import RECONNECT_TEXTS, CredentialsInvalidError
from services.integration.shopify_auth import holds_token

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from models.integration import Integration

logger = logging.getLogger(__name__)


class LostCredentials(NamedTuple):
    """What record_reconnect_required() reads of a store, for a caller that rolls back first, which expires the row."""

    id: UUID
    access_token_encrypted: bytes | None


def credential_reader(integration: "Integration", decrypt: Callable[[Any], str]) -> Callable[[Any], str]:
    """
    `decrypt` (decrypt_token) for this store's saved values, raising CredentialsInvalidError for
    one it cannot read. Pass it to get_access_token() as `decrypt`: a ValueError from the rest of
    that call (a refresh, a shop domain) says nothing about the credential and stays one.
    """

    def read(encrypted: Any) -> str:
        try:
            return decrypt(encrypted)
        except ValueError as exc:
            raise CredentialsInvalidError(
                store_url=integration.store_url,
                integration_id=str(integration.id),
                detail="the stored token cannot be decrypted",
            ) from exc

    return read


def asks_for_a_reconnect(integration: "Integration") -> bool:
    """Whether the store is in the reconnect state, whoever wrote it: ERROR with one of RECONNECT_TEXTS."""
    from models.integration import IntegrationStatus

    return integration.status == IntegrationStatus.ERROR and integration.error_message in RECONNECT_TEXTS


def is_still_synced(integration: "Integration") -> bool:
    """
    Whether the store is ACTIVE or in ERROR, the ones a sync takes. Only there a failed sync writes its
    text (BUG-1128): "Please try again" is no word for a store that was paused, disconnected or
    uninstalled while the sync ran, and it hid why. Ask it of a row read under its lock.
    """
    from models.integration import IntegrationStatus

    return integration.status in (IntegrationStatus.ACTIVE, IntegrationStatus.ERROR)


async def record_reconnect_required(db: "AsyncSession", integration: "Integration | LostCredentials") -> bool:
    """
    Set the store to ERROR with the reconnect code; True if it is. The caller commits.

    The rules of the product sync (workers/tasks/sync_tasks.py, _ask_for_a_reconnect): only an
    ACTIVE or ERROR store is moved, so a paused or disconnected one keeps its state, and nothing
    is written when the store holds another token by now (a reconnect finished meanwhile). So
    the row is read again and stays locked until the commit.
    """
    from models.integration import Integration, IntegrationStatus

    unreadable = integration.access_token_encrypted
    row = await db.get(Integration, integration.id, populate_existing=True, with_for_update={"key_share": True})
    if row is None or row.status not in (IntegrationStatus.ACTIVE, IntegrationStatus.ERROR):
        return False
    if holds_token(row) and row.access_token_encrypted != unreadable:
        return False
    if (row.status, row.error_message) != (IntegrationStatus.ERROR, CredentialsInvalidError.DEFAULT_MESSAGE):
        row.status = IntegrationStatus.ERROR
        row.error_message = CredentialsInvalidError.DEFAULT_MESSAGE
        row.updated_at = datetime.now(UTC)
    return True


async def take_back_an_earlier_reconnect(db: "AsyncSession", integration_id: UUID, taken_token: bytes) -> None:
    """
    For a sync, each time the store has answered to `taken_token`: if it was asking for a reconnect it is
    ACTIVE again, without a text, as after a health check. So what asks for a reconnect when the sync
    fails later on is newer than the store's last answer, and stays.

    One UPDATE, on the row as it is by now: a store that was given another state or another token meanwhile
    keeps them. Committed at once, or the sync would hold the store's row before those of the links it
    writes (see unlinked_items.unlink).
    """
    from sqlalchemy import update

    from models.integration import Integration, IntegrationStatus

    statement = (
        update(Integration)
        .where(
            Integration.id == integration_id,
            Integration.status == IntegrationStatus.ERROR,
            Integration.error_message.in_(RECONNECT_TEXTS),
            Integration.access_token_encrypted == taken_token,
        )
        .values(status=IntegrationStatus.ACTIVE, error_message=None)
        .returning(Integration.id)
        .execution_options(synchronize_session=False)
    )
    if (await db.execute(statement)).scalars().first() is not None:
        await db.commit()
        logger.info(
            "Integration %s: the store takes its credentials, so it needs no reconnect any more", integration_id
        )
