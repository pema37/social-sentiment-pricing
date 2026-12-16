"""
Shopify expiring offline access tokens: hand out a usable access token, refresh it before
it expires, and migrate stored non-expiring tokens.

ADDED (2026-12-14). From 2027-01-01 Shopify delists public apps that still use
non-expiring offline tokens and blocks their new installs. An expiring token lives 1
hour; its refresh token 90 days, and every refresh returns a new pair and retires the old
refresh token. Shopify keeps one current token per app and shop, and says to refresh one
shop at a time: two workers refreshing at once leave one of them holding a token the
other has already replaced, and acquiring a token (OAuth callback) and refreshing one each
retire the other's result.
https://shopify.dev/docs/apps/build/authentication-authorization/migrate-to-expiring-offline-access-tokens

So:
  * get_access_token(db, integration) is how code that calls a store gets the token. For a
    WooCommerce integration, or a Shopify one still on a non-expiring token, it is
    decrypt_token() as before. For an expiring Shopify token that has less than
    REFRESH_MARGIN left it refreshes first.
  * A refresh or a migration runs under the shop's Postgres advisory lock, the same key
    the OAuth callback takes (oauth.py: crc32("shopify:<shop>")), so refreshes, migrations
    and new installs of one shop never overlap. Under the lock the row is read again: if
    another worker refreshed meanwhile, its token is used and nothing is sent.
  * The new access token, refresh token and expiry are written in one row update
    (store_token_pair) and committed before the token is used.
  * A refresh token Shopify refuses (400/401) is final: the integration is set to ERROR
    with CREDENTIALS_INVALID_RECONNECT_REQUIRED, the reconnect state the frontend
    already shows, and CredentialsInvalidError is raised. Any other failure is retried on
    the next call: the current access token is still used while it has not expired
    (refreshes start REFRESH_MARGIN early), TokenRefreshUnavailableError otherwise. The
    same goes for a lock or a write that does not succeed within LOCK_TIMEOUT.

The refresh runs in its own session on the caller's engine and commits only the token
columns: the caller's session, and whatever it has pending, is never committed here. The
caller's Integration object is updated in place without being marked changed
(set_committed_value), so a later commit of the caller writes nothing stale.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zlib import crc32

from .exceptions import CredentialsInvalidError, IntegrationError
from .shopify_auth import holds_token, normalize_shop_domain

# SQLAlchemy, the models and core.encryption are imported where they are used: every
# store-calling service imports this module, and several of their unit tests import them
# with stand-ins for those packages. decrypt_token is also looked up at call time, so a
# test that patches core.encryption.decrypt_token patches it here too.
if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from models.integration import Integration

    from .schemas import OAuthResult

logger = logging.getLogger(__name__)

# Refresh this long before the access token expires (Shopify's template uses 5 minutes).
REFRESH_MARGIN = timedelta(minutes=5)

# How long a refresh waits for the shop's lock or the integration row (Postgres syntax).
LOCK_TIMEOUT = "10s"

# Only these statuses are moved to ERROR when Shopify says the token is dead: a PAUSED or
# DISCONNECTED integration keeps the state its merchant chose (IntegrationStatus values).
_STATUSES_SET_TO_ERROR = ("active", "error")

# The columns a refresh or a migration writes, copied back onto the caller's object.
_TOKEN_COLUMNS = (
    "access_token_encrypted",
    "refresh_token_encrypted",
    "token_expires_at",
    "status",
    "error_message",
    "updated_at",
)


class TokenRefreshUnavailableError(IntegrationError):
    """
    The access token has expired and Shopify could not be asked for a new one just now
    (no answer, 429, 5xx, an unreadable answer). Transient: the refresh token is kept and
    the next call tries again. Not a reconnect.
    """

    def __init__(self, store_url: str, integration_id: str | None = None) -> None:
        self.store_url = store_url
        self.integration_id = integration_id
        super().__init__("Shopify access token expired and could not be refreshed yet; retry later")


def shop_lock_key(store_url: str) -> int:
    """The advisory lock key of a Shopify shop: the OAuth callback's (oauth.py)."""
    return crc32(f"shopify:{normalize_shop_domain(store_url)}".encode()) & 0x7FFFFFFF


def _decrypt(ciphertext: Any) -> str:
    from core.encryption import decrypt_token

    return decrypt_token(ciphertext)


def store_token_pair(integration: "Integration", result: "OAuthResult") -> None:
    """
    Write the token answer onto the integration: access token, refresh token and expiry
    together. A non-expiring answer clears the refresh token and the expiry, so a row
    never pairs a new access token with an old refresh token.
    """
    if not result.access_token:
        raise ValueError("a token answer without an access token cannot be stored")
    from core.encryption import encrypt_token

    integration.access_token_encrypted = encrypt_token(result.access_token)
    integration.refresh_token_encrypted = encrypt_token(result.refresh_token) if result.refresh_token else None
    integration.token_expires_at = result.expires_at if result.refresh_token else None


def _aware(value: Any) -> Any:
    """Stored expiries are UTC; a driver that drops the zone (SQLite) gives them back naive."""
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


def _is_shopify(integration: Any) -> bool:
    platform = getattr(integration, "platform", None)
    return str(getattr(platform, "value", platform)).lower() == "shopify"


def _holds_refresh_token(integration: Any) -> bool:
    value = getattr(integration, "refresh_token_encrypted", None)
    return isinstance(value, bytes | bytearray | memoryview | str) and len(value) > 0


def needs_refresh(integration: Any, now: datetime | None = None) -> bool:
    """True for a Shopify integration holding an expiring token with under REFRESH_MARGIN left."""
    if not _is_shopify(integration) or not _holds_refresh_token(integration) or not holds_token(integration):
        return False
    expires_at = _aware(getattr(integration, "token_expires_at", None))
    if not isinstance(expires_at, datetime):
        return True  # a refresh token without a known expiry: refresh rather than guess
    return expires_at - REFRESH_MARGIN <= (now or datetime.now(UTC))


def _shopify_service() -> Any:
    from .shopify_service import ShopifyService  # imported late: shopify_service is large

    return ShopifyService()


def _copy_token_columns(source: "Integration", target: "Integration") -> None:
    from sqlalchemy.orm.attributes import set_committed_value

    if source is target:
        return
    for column in _TOKEN_COLUMNS:
        set_committed_value(target, column, getattr(source, column))


async def _lock_shop(session: "AsyncSession", store_url: str) -> None:
    from sqlalchemy import text

    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": shop_lock_key(store_url)})


def _mark_reconnect_required(row: "Integration", now: datetime) -> None:
    from models.integration import IntegrationStatus

    if str(getattr(row.status, "value", row.status)) in _STATUSES_SET_TO_ERROR:
        row.status = IntegrationStatus.ERROR
        row.error_message = CredentialsInvalidError.DEFAULT_MESSAGE
        row.updated_at = now


async def get_access_token(
    db: "AsyncSession",
    integration: "Integration",
    *,
    decrypt: Callable[[Any], str] | None = None,
    service: Any = None,
) -> str:
    """
    The plaintext access token to call the integration's store with.

    Raises what decrypt_token() raises for a token that cannot be decrypted, and for an
    expiring Shopify token that had to be refreshed: CredentialsInvalidError when Shopify
    refused the refresh token (the integration is now ERROR, reconnect required), or
    TokenRefreshUnavailableError when the token has expired and the refresh failed for
    now.

    `decrypt` is the decrypt_token the call site imported (core.encryption's by default):
    call sites pass their own name, `decrypt=decrypt_token`, so that tests which patch
    decrypt_token on the calling module keep working. `service` replaces ShopifyService
    (tests).
    """
    decrypt = decrypt or _decrypt
    if not needs_refresh(integration):
        return decrypt(integration.access_token_encrypted)
    return await _refresh(db, integration, service or _shopify_service(), decrypt)


async def _refresh(db: "AsyncSession", integration: "Integration", service: Any, decrypt: Callable[[Any], str]) -> str:
    from sqlalchemy.exc import SQLAlchemyError

    try:
        return await _refresh_under_lock(db, integration, service, decrypt)
    except SQLAlchemyError as exc:
        # The lock or the row could not be had in LOCK_TIMEOUT (for instance the caller's
        # own open transaction has updated this integration row and waits for us), or the
        # write failed. Nothing stored: if Shopify did rotate the pair, the old refresh
        # token stays usable until the new one is used, so the next call can refresh.
        logger.warning(
            "Could not store a refreshed Shopify token of integration %s (%s); will retry",
            integration.id,
            type(exc).__name__,
        )
        expires_at = _aware(integration.token_expires_at)
        if isinstance(expires_at, datetime) and expires_at > datetime.now(UTC):
            return decrypt(integration.access_token_encrypted)
        raise TokenRefreshUnavailableError(store_url=integration.store_url, integration_id=str(integration.id)) from exc


async def _refresh_under_lock(
    db: "AsyncSession", integration: "Integration", service: Any, decrypt: Callable[[Any], str]
) -> str:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession

    from models.integration import Integration

    engine = db.bind
    if engine is None:
        raise RuntimeError("get_access_token needs a session bound to an engine")
    integration_id = str(integration.id)

    async with AsyncSession(engine, expire_on_commit=False) as session:
        if engine.dialect.name == "postgresql":
            # Never wait forever: the caller's session is still open and may hold a lock
            # on this row (it waits for us, we would wait for it).
            await session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
        await _lock_shop(session, integration.store_url)
        row = await session.get(Integration, integration.id, populate_existing=True)
        if row is None:
            await session.rollback()
            raise CredentialsInvalidError(
                store_url=integration.store_url, integration_id=integration_id, detail="integration no longer exists"
            )
        now = datetime.now(UTC)
        if not needs_refresh(row, now):
            # Another worker refreshed this shop while we waited for the lock. (Read the row
            # before the rollback, which expires it.)
            _copy_token_columns(row, integration)
            access_token_encrypted = row.access_token_encrypted
            await session.rollback()
            return decrypt(access_token_encrypted)

        result = await service.refresh_access_token(row.store_url, decrypt(row.refresh_token_encrypted))
        if result.success:
            store_token_pair(row, result)
            row.updated_at = now
            session.add(row)
            await session.commit()
            _copy_token_columns(row, integration)
            logger.info("Refreshed the Shopify access token of integration %s", integration_id)
            return result.access_token

        from .shopify_service import OAUTH_ERROR_TOKEN_DEAD

        if result.error == OAUTH_ERROR_TOKEN_DEAD:
            _mark_reconnect_required(row, now)
            session.add(row)
            await session.commit()
            _copy_token_columns(row, integration)
            logger.warning("Shopify refused the refresh token of integration %s: reconnect required", integration_id)
            raise CredentialsInvalidError(
                store_url=row.store_url, integration_id=integration_id, detail="refresh token rejected by Shopify"
            )

        expires_at = _aware(row.token_expires_at)
        access_token_encrypted = row.access_token_encrypted
        await session.rollback()  # releases the lock; the refresh token is still the current one
        logger.warning(
            "Could not refresh the Shopify access token of integration %s (%s); will retry",
            integration_id,
            result.error,
        )
        if isinstance(expires_at, datetime) and expires_at > now:
            return decrypt(access_token_encrypted)
        raise TokenRefreshUnavailableError(store_url=integration.store_url, integration_id=integration_id)


@dataclass(frozen=True)
class MigrationOutcome:
    integration_id: str
    outcome: str  # migrated | skipped | dead | undecryptable | failed
    error: str | None = None


def needs_migration(integration: Any) -> bool:
    """A Shopify integration holding a token without a refresh token: a non-expiring one."""
    return _is_shopify(integration) and not _holds_refresh_token(integration) and holds_token(integration)


async def migrate_integration_token(
    session: "AsyncSession", integration_id: Any, *, service: Any = None
) -> MigrationOutcome:
    """
    Swap one integration's non-expiring Shopify token for an expiring pair (token exchange)
    and commit it. `session` must be a fresh session this call may commit.

    Shopify invalidates the old token as soon as the exchange succeeds. If the commit then
    fails, the row still holds the old token, and the next run repeats the exchange with
    it, which Shopify answers with the same pair for seven days.
    """
    from models.integration import Integration

    service = service or _shopify_service()
    row = await session.get(Integration, integration_id, populate_existing=True)
    if row is None or not needs_migration(row):
        await session.rollback()
        return MigrationOutcome(str(integration_id), "skipped")
    await _lock_shop(session, row.store_url)
    row = await session.get(Integration, integration_id, populate_existing=True)
    if row is None or not needs_migration(row):  # migrated or reconnected while we waited
        await session.rollback()
        return MigrationOutcome(str(integration_id), "skipped")

    try:
        old_token = _decrypt(row.access_token_encrypted)
    except Exception:  # InvalidToken, or a key that is missing or malformed
        # ENCRYPTION_KEY mismatch (Bug 313.01): nothing to send. The health check reports it.
        await session.rollback()
        return MigrationOutcome(str(integration_id), "undecryptable")

    result = await service.migrate_to_expiring_token(row.store_url, old_token)
    now = datetime.now(UTC)
    if result.success:
        store_token_pair(row, result)
        row.updated_at = now
        session.add(row)
        await session.commit()
        logger.info("Migrated integration %s to an expiring Shopify token", integration_id)
        return MigrationOutcome(str(integration_id), "migrated")

    from .shopify_service import OAUTH_ERROR_TOKEN_DEAD

    if result.error == OAUTH_ERROR_TOKEN_DEAD:
        _mark_reconnect_required(row, now)
        session.add(row)
        await session.commit()
        logger.warning("Shopify refused the stored token of integration %s: reconnect required", integration_id)
        return MigrationOutcome(str(integration_id), "dead", result.error)

    await session.rollback()
    return MigrationOutcome(str(integration_id), "failed", result.error)
