# backend/services/integration/stored_credentials.py
"""
A store's saved credentials that cannot be read: a Shopify token or WooCommerce keys (BUG-012).

decrypt_token raises ValueError for a value encrypted under another ENCRYPTION_KEY, for a
placeholder ("pending", "revoked") and for an empty one. Only reconnecting the store helps, so
callers read with credential_reader(), which raises CredentialsInvalidError for it and for
nothing else, and record it with record_reconnect_required(): the merchant can reconnect a
store in ERROR, not one that is ACTIVE (_RECONNECTABLE_STATUSES in oauth.py).
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from services.integration.exceptions import CredentialsInvalidError
from services.integration.shopify_auth import holds_token

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from models.integration import Integration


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


async def record_reconnect_required(db: "AsyncSession", integration: "Integration") -> bool:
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
