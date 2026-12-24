"""
Shopify expiring offline access tokens: hand out a usable access token, refresh it before
it expires, and migrate stored non-expiring tokens.

ADDED (2026-12-14). From 2027-01-01 Shopify delists public apps that still use
non-expiring offline tokens and blocks their new installs. An expiring token lives 1
hour; its refresh token 90 days, and every refresh returns a new pair and retires the old
refresh token. Shopify keeps one current token per app and shop: acquiring a token (the
OAuth code exchange), refreshing one and migrating one each retire the refresh tokens
issued before, and Shopify says to refresh one shop at a time.
https://shopify.dev/docs/apps/build/authentication-authorization/migrate-to-expiring-offline-access-tokens

So:
  * get_access_token(db, integration) is how code that calls a store gets the token. For a
    WooCommerce integration, or a Shopify one still on a non-expiring token, it is
    decrypt_token() as before. For an expiring Shopify token that has less than
    REFRESH_MARGIN left it refreshes first.
  * A refresh or a migration runs under the shop's Postgres advisory lock, the same key
    the OAuth callback takes (oauth.py: crc32("shopify:<shop>")), so refreshes, migrations
    and new installs of one shop never overlap. Under the lock the rows are read again: if
    another worker refreshed meanwhile, its token is used and nothing is sent.
  * One pair per account and shop (FIXED 2026-12-15). An account can hold several
    integrations of one shop (its store URL typed as `my-store` once and as
    `https://my-store.myshopify.com` another time). Shopify keeps one current pair for
    all of them, so until then refreshing one retired the others' refresh tokens, and the
    next refresh of each of them asked the merchant to reconnect. Now, under the lock, the
    newest pair among them (the latest expiry: each acquisition sets it to now + 1 hour
    and retires the pairs issued before it) is the one used or refreshed, and the result
    is written to each of them that holds a token.
    Never across accounts: an unowned integration (an install nobody has claimed) and
    another account's integration of the shop keep their own pair. Moving a token from
    one account to another is the claim's job (oauth.py claim_integration), which the
    merchant confirms; copying it here would hand a store's token to whichever account
    once held one for it.
  * A migration looks at every integration of the shop, whoever owns it (FIXED
    2026-12-21, BUG-811). Its exchange retires the shop's current pair wherever it is
    stored, and a code grant leaves a non-expiring token valid, so an old token of
    another account, or of an unclaimed install, can outlive the merchant's newer pair:
    exchanging it made the merchant reconnect. Only an integration an account owns is
    migrated, and the account's own live pair is adopted only if no integration of the
    shop holds a newer one. Otherwise, while another account's integration links the
    shop, nothing is sent: when that account holds a newer pair, this integration's token
    is taken out of use, and otherwise both are left for the owner to settle. After an exchange the shop's unclaimed installs that held a
    token are deleted, as after the OAuth callback's code exchange.
  * The new access token, refresh token and expiry are written together on each row
    (store_token_pair) and committed before the token is used.
  * A refresh token Shopify says is dead (ShopifyService: 401 invalid_request, or
    invalid_grant) is final: the account's integrations of the shop that hold an expiring
    pair are set to ERROR with CREDENTIALS_INVALID_RECONNECT_REQUIRED, the reconnect state
    the frontend already shows, and CredentialsInvalidError is raised. Any other failure,
    among them a 400/401 about the app's credentials rather than the token
    (OAUTH_ERROR_REFUSED), changes nothing and is retried by a later call: the current
    access token is still used while it has not expired (refreshes start REFRESH_MARGIN
    early), TokenRefreshUnavailableError otherwise. The same goes for a lock or a write
    that does not succeed within LOCK_TIMEOUT. While the current token lasts, the calls of
    the next REFRESH_RETRY_AFTER use it without asking again (FIXED 2026-12-16).
  * A migration does not change an integration's status (FIXED 2026-12-15), except when
    it takes a token out of use ("superseded", BUG-811): when Shopify does not take the
    old token, the health check, which calls the Admin API with that
    token, decides whether the store needs a reconnect. Until then a refused migration set
    ERROR at minute 20 of every hour and the health poll set ACTIVE again at minute 30.

The refresh runs in its own session on the caller's engine and commits only what it
changed on those rows: the caller's session, and whatever it has pending, is never
committed here. The caller's Integration object gets the new token columns without being
marked changed (set_committed_value), so a later commit of the caller writes nothing
stale. Its status is copied only when this module changed it (a dead refresh token): a
pause the merchant made meanwhile is never put back to the status the caller read.
"""

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from zlib import crc32

from .exceptions import CredentialsInvalidError, IntegrationError
from .shopify_auth import InvalidShopDomainError, holds_newer_pair, holds_token, links_its_shop, normalize_shop_domain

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

# After a refresh that did not happen (FIXED 2026-12-16), the calls of the next
# REFRESH_RETRY_AFTER use the token they hold while it has not expired, instead of asking
# Shopify again: a loop over a store's products (the price verification) sent the
# refresh, twice and under the shop's lock, once for each product while Shopify was
# failing. Per process, keyed by the integration and the expiry of the pair whose refresh
# failed, so a pair stored meanwhile is refreshed as usual; an expired token is always
# refreshed (there is nothing else to use).
REFRESH_RETRY_AFTER = timedelta(seconds=60)
_failed_refreshes: dict[tuple[str, datetime], datetime] = {}

# Only these statuses are moved to ERROR when Shopify says the token is dead: a PAUSED or
# DISCONNECTED integration keeps the state its merchant chose (IntegrationStatus values).
_STATUSES_SET_TO_ERROR = ("active", "error")

# The columns of a token pair: written together, and copied onto the caller's object.
_PAIR_COLUMNS = ("access_token_encrypted", "refresh_token_encrypted", "token_expires_at")
# Copied onto the caller's object as well, only when this module changed them.
_STATUS_COLUMNS = ("status", "error_message", "updated_at")

_NO_EXPIRY = datetime.min.replace(tzinfo=UTC)


class TokenRefreshUnavailableError(IntegrationError):
    """
    The access token has expired and Shopify could not be asked for a new one just now
    (no answer, 429, 5xx, an unreadable answer, the app's own credentials refused).
    Transient: the refresh token is kept and the next call tries again. Not a reconnect.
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


def _expiry(integration: Any) -> datetime:
    """When the access token expires; the earliest time there is when that is not known."""
    value = _aware(getattr(integration, "token_expires_at", None))
    return value if isinstance(value, datetime) else _NO_EXPIRY


def _is_shopify(integration: Any) -> bool:
    platform = getattr(integration, "platform", None)
    return str(getattr(platform, "value", platform)).lower() == "shopify"


def _holds_refresh_token(integration: Any) -> bool:
    value = getattr(integration, "refresh_token_encrypted", None)
    return isinstance(value, bytes | bytearray | memoryview | str) and len(value) > 0


def _holds_pair(integration: Any) -> bool:
    """An access token (not a placeholder) with a refresh token: an expiring pair."""
    return holds_token(integration) and _holds_refresh_token(integration)


def needs_refresh(integration: Any, now: datetime | None = None) -> bool:
    """True for a Shopify integration holding an expiring token with under REFRESH_MARGIN left."""
    if not _is_shopify(integration) or not _holds_pair(integration):
        return False
    expires_at = _aware(getattr(integration, "token_expires_at", None))
    if not isinstance(expires_at, datetime):
        return True  # a refresh token without a known expiry: refresh rather than guess
    return expires_at - REFRESH_MARGIN <= (now or datetime.now(UTC))


def _shopify_service() -> Any:
    from .shopify_service import ShopifyService  # imported late: shopify_service is large

    return ShopifyService()


def _copy_columns(source: "Integration", target: "Integration", columns: tuple[str, ...] = _PAIR_COLUMNS) -> None:
    from sqlalchemy.orm.attributes import set_committed_value

    if source is target:
        return
    for column in columns:
        set_committed_value(target, column, getattr(source, column))


def _same_shop(store_url: Any, shop: str) -> bool:
    try:
        return normalize_shop_domain(store_url) == shop
    except (InvalidShopDomainError, TypeError, AttributeError):
        return False


async def _pair_rows(session: "AsyncSession", row: "Integration", shop: str) -> list["Integration"]:
    """
    The integrations that share `row`'s token pair, read again from the database: `row`,
    and the same account's other Shopify integrations of the shop (their store URLs
    compared as shop domains: they are stored as they were typed). Only `row` when it
    belongs to no account.
    """
    if row.user_id is None:
        return [row]
    from sqlalchemy import select

    from models.integration import EcommercePlatform, Integration

    result = await session.execute(
        select(Integration)
        .where(Integration.platform == EcommercePlatform.SHOPIFY)
        .where(Integration.user_id == row.user_id)
        .execution_options(populate_existing=True)
    )
    others = [other for other in result.scalars().all() if other is not row and _same_shop(other.store_url, shop)]
    return [row, *others]


def _newest_pair(rows: Iterable["Integration"]) -> "Integration | None":
    """The row holding the current pair: of those holding an expiring pair, the latest to expire."""
    return max((row for row in rows if _holds_pair(row)), key=_expiry, default=None)


def _share_pair(source: "Integration", rows: Iterable["Integration"]) -> None:
    """Write source's pair onto each of `rows` that holds a token (never onto a placeholder)."""
    for row in rows:
        if row is source or not holds_token(row):
            continue
        for column in _PAIR_COLUMNS:
            if getattr(row, column) != getattr(source, column):
                setattr(row, column, getattr(source, column))


async def _lock_shop(session: "AsyncSession", store_url: str) -> None:
    from sqlalchemy import text

    await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": shop_lock_key(store_url)})


def _mark_reconnect_required(row: "Integration", now: datetime) -> bool:
    """Set ERROR with the reconnect message on an ACTIVE or ERROR integration; True if it changed."""
    from models.integration import IntegrationStatus

    if str(getattr(row.status, "value", row.status)) not in _STATUSES_SET_TO_ERROR:
        return False
    if row.status == IntegrationStatus.ERROR and row.error_message == CredentialsInvalidError.DEFAULT_MESSAGE:
        return False
    row.status = IntegrationStatus.ERROR
    row.error_message = CredentialsInvalidError.DEFAULT_MESSAGE
    row.updated_at = now
    return True


def _current_token_or_unavailable(
    integration: "Integration", expires_at: datetime, access_token_encrypted: Any, decrypt: Callable[[Any], str]
) -> str:
    """After a refresh that did not happen: the current access token while it lasts."""
    if expires_at > datetime.now(UTC):
        return decrypt(access_token_encrypted)
    raise TokenRefreshUnavailableError(store_url=integration.store_url, integration_id=str(integration.id))


def _note_failed_refresh(integration: Any, now: datetime) -> None:
    """Remember that the refresh of the pair `integration` holds did not happen just now."""
    for key, failed_at in list(_failed_refreshes.items()):
        if now - failed_at >= REFRESH_RETRY_AFTER:
            _failed_refreshes.pop(key, None)
    _failed_refreshes[(str(integration.id), _expiry(integration))] = now


def _refresh_failed_recently(integration: Any, now: datetime) -> bool:
    """True while the token `integration` holds lasts and its refresh failed under REFRESH_RETRY_AFTER ago."""
    expires_at = _expiry(integration)
    if expires_at <= now:
        return False
    failed_at = _failed_refreshes.get((str(integration.id), expires_at))
    return failed_at is not None and now - failed_at < REFRESH_RETRY_AFTER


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
    said the refresh token is dead (the integration is now ERROR, reconnect required), or
    TokenRefreshUnavailableError when the token has expired and the refresh failed for
    now (transient: a caller must not ask the merchant to reconnect for it).

    `decrypt` is the decrypt_token the call site imported (core.encryption's by default):
    call sites pass their own name, `decrypt=decrypt_token`, so that tests which patch
    decrypt_token on the calling module keep working. `service` replaces ShopifyService
    (tests).
    """
    decrypt = decrypt or _decrypt
    if not needs_refresh(integration) or _refresh_failed_recently(integration, datetime.now(UTC)):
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
        now = datetime.now(UTC)
        if _expiry(integration) > now:
            _note_failed_refresh(integration, now)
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
    shop = normalize_shop_domain(integration.store_url)

    async with AsyncSession(engine, expire_on_commit=False) as session:
        if engine.dialect.name == "postgresql":
            # Never wait forever: the caller's session is still open and may hold a lock
            # on this row (it waits for us, we would wait for it).
            await session.execute(text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
        await _lock_shop(session, shop)
        row = await session.get(Integration, integration.id, populate_existing=True)
        if row is None:
            await session.rollback()
            raise CredentialsInvalidError(
                store_url=integration.store_url, integration_id=integration_id, detail="integration no longer exists"
            )
        now = datetime.now(UTC)
        if not needs_refresh(row, now):
            # Refreshed, or reconnected, while we waited for the lock. (Read the row before
            # the rollback, which expires it.)
            _copy_columns(row, integration)
            access_token_encrypted = row.access_token_encrypted
            await session.rollback()
            return decrypt(access_token_encrypted)
        if not _same_shop(row.store_url, shop):
            # Its store URL changed while we waited: this is not that shop's lock. The
            # next call takes the right one.
            expires_at, access_token_encrypted = _expiry(row), row.access_token_encrypted
            await session.rollback()
            return _current_token_or_unavailable(integration, expires_at, access_token_encrypted, decrypt)

        rows = await _pair_rows(session, row, shop)
        newest = _newest_pair(rows) or row
        if not needs_refresh(newest, now):
            # Another integration of this account and shop holds a newer pair (a reconnect
            # stored it there), and acquiring it retired this one's refresh token: take
            # that pair instead of sending a refresh token Shopify would refuse.
            _share_pair(newest, rows)
            await session.commit()
            _copy_columns(row, integration)
            logger.info("Integration %s took the newer Shopify token of its shop", integration_id)
            return decrypt(newest.access_token_encrypted)

        result = await service.refresh_access_token(newest.store_url, decrypt(newest.refresh_token_encrypted))
        if result.success:
            store_token_pair(newest, result)
            _share_pair(newest, rows)
            await session.commit()
            _copy_columns(row, integration)
            logger.info("Refreshed the Shopify access token of integration %s", integration_id)
            return result.access_token

        from .shopify_service import OAUTH_ERROR_TOKEN_DEAD

        if result.error == OAUTH_ERROR_TOKEN_DEAD:
            # The newest pair is dead, and every older one was retired by it. The statuses are
            # read again, and locked until the commit (FIXED 2026-12-23, BUG-809): a pause or a
            # disconnection made while Shopify was asked was overwritten with ERROR. The lock is
            # the one an UPDATE takes: it does not wait for the product links that a sync is
            # inserting. In the order of the ids, as the uninstall webhook's commit takes them.
            holding = sorted((other for other in rows if _holds_pair(other)), key=lambda other: other.id)
            for other in holding:
                await session.refresh(other, _STATUS_COLUMNS, with_for_update={"key_share": True})
            changed = [other for other in holding if _mark_reconnect_required(other, now)]
            await session.commit()
            row_changed = any(other is row for other in changed)
            _copy_columns(row, integration, _PAIR_COLUMNS + (_STATUS_COLUMNS if row_changed else ()))
            # The id and secret of another valid Shopify app are expected to be refused in the
            # same words, for every store (BUG-823). Put right, the next health poll recovers them.
            logger.warning(
                "Shopify refused the refresh token of integration %s: reconnect required (if every store gets "
                "this, SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET may be another app's)",
                integration_id,
            )
            raise CredentialsInvalidError(
                store_url=row.store_url, integration_id=integration_id, detail="refresh token rejected by Shopify"
            )

        expires_at, access_token_encrypted = _expiry(newest), newest.access_token_encrypted
        await session.rollback()  # releases the lock; the refresh token is still the current one
        logger.warning(
            "Could not refresh the Shopify access token of integration %s (%s); will retry",
            integration_id,
            result.error,
        )
        _note_failed_refresh(integration, datetime.now(UTC))
        return _current_token_or_unavailable(integration, expires_at, access_token_encrypted, decrypt)


@dataclass(frozen=True)
class MigrationOutcome:
    integration_id: str
    # migrated | adopted | superseded | contested | skipped | dead | refused | declined |
    # undecryptable | failed
    outcome: str
    error: str | None = None


def needs_migration(integration: Any) -> bool:
    """A Shopify integration holding a token without a refresh token: a non-expiring one."""
    return _is_shopify(integration) and not _holds_refresh_token(integration) and holds_token(integration)


async def migrate_integration_token(
    session: "AsyncSession", integration_id: Any, *, service: Any = None
) -> MigrationOutcome:
    """
    Swap one integration's non-expiring Shopify token for an expiring pair (token exchange)
    and commit it, on this integration and on the same account's other integrations of
    the shop that hold a token. `session` must be a fresh session this call may commit.

    The exchange retires the shop's current pair, whichever integration holds it, and a
    code grant leaves a non-expiring token valid: an old token can outlive a newer pair.
    So, under the shop's lock, every integration of the shop is read, whoever owns it
    (FIXED 2026-12-21, BUG-811: only the account's own were, and exchanging another
    account's old token, or an unclaimed install's, made the merchant reconnect). An
    integration nobody owns is not migrated: the integration that claims it is.

    Outcomes:
      migrated       the pair is stored. The shop's integrations that nobody owns and that
                     held a token are deleted: the exchange retired a pair they held,
                     and a non-expiring token they hold is older than the new pair, which
                     a claim of theirs would replace
                     (shop_integrations.delete_superseded_unowned_integrations, the
                     OAuth callback's rule after a code exchange)
      adopted        another integration of the account and shop already holds a live
                     expiring pair, and no integration of the shop holds a newer one:
                     this one takes it and nothing is sent (an exchange would retire that
                     pair)
      superseded     another account's integration that links the shop
                     (shopify_auth.links_its_shop) holds a pair issued after every token
                     this account holds: that account connected the shop last, and an
                     exchange would retire its pair. Also when Shopify has since refused
                     that pair: the later connection owns the shop, and one reconnect
                     settles it. Nothing is sent, and this
                     integration's token is taken out of use: b"revoked", and ERROR with
                     the reconnect message unless the merchant paused it
      contested      another account's integration links the shop and holds no newer
                     pair: nothing is sent or changed. One token cannot serve both
                     accounts, and nothing here tells which one the shop belongs to: a
                     warning names both integrations, each run, for the owner to
                     disconnect one
      skipped        nothing to migrate; or a store URL that is not a shop domain
                     (error "invalid_shop_domain"), or an integration nobody owns
                     ("unowned")
      dead           Shopify did not take the old token (OAUTH_ERROR_TOKEN_DEAD)
      refused        Shopify refused the request for a reason that is not the token, or
                     it was not sent: the app's credentials or configuration
                     (OAUTH_ERROR_REFUSED, OAUTH_ERROR_NOT_CONFIGURED)
      declined       the shop answered with another 4xx (402 frozen, 404 no such shop,
                     423 locked: OAUTH_ERROR_DECLINED); Shopify was reached
      undecryptable  the stored token cannot be decrypted (ENCRYPTION_KEY)
      failed         anything else (no answer, an unreadable one, 429, 5xx); it may pass
    Only "migrated", "adopted" and "superseded" change anything, and only "superseded" a
    status: when Shopify does not take the token, the health check decides whether the
    store needs a reconnect. Celery's soft time limit is raised, not reported as an
    outcome (FIXED 2026-12-21, BUG-819).

    Shopify invalidates the old token as soon as the exchange succeeds. If its answer is
    lost or the commit then fails, the row still holds the old token, and the next run
    repeats the exchange with it, which Shopify answers with the same pair for seven days:
    also once the health poll has found the old token refused and set ERROR (the hourly
    task takes ERROR integrations too, FIXED 2026-12-16).
    """
    from celery.exceptions import SoftTimeLimitExceeded

    from models.integration import Integration

    from .shop_integrations import delete_superseded_unowned_integrations, shopify_integrations_of_shop

    service = service or _shopify_service()
    row = await session.get(Integration, integration_id, populate_existing=True)
    if row is None or not needs_migration(row):
        await session.rollback()
        return MigrationOutcome(str(integration_id), "skipped")
    try:
        shop = normalize_shop_domain(row.store_url)
    except InvalidShopDomainError:
        await session.rollback()
        return MigrationOutcome(str(integration_id), "skipped", "invalid_shop_domain")
    await _lock_shop(session, shop)
    row = await session.get(Integration, integration_id, populate_existing=True)
    if row is None or not needs_migration(row) or not _same_shop(row.store_url, shop):
        await session.rollback()  # migrated, reconnected or moved while we waited
        return MigrationOutcome(str(integration_id), "skipped")
    if row.user_id is None:
        await session.rollback()
        return MigrationOutcome(str(integration_id), "skipped", "unowned")

    rows = await _pair_rows(session, row, shop)
    # The session is fresh and `row` was read again under the lock: these are read under it too.
    others = [other for other in await shopify_integrations_of_shop(session, shop) if other.user_id != row.user_id]
    newest = _newest_pair(rows)
    if (
        newest is not None
        and _expiry(newest) > datetime.now(UTC)
        and not any(holds_newer_pair(other, newest) for other in others)
    ):
        _share_pair(newest, rows)
        await session.commit()
        logger.info("Integration %s took the expiring Shopify token its shop already holds", integration_id)
        return MigrationOutcome(str(integration_id), "adopted")

    now = datetime.now(UTC)
    linked_elsewhere = [other for other in others if links_its_shop(other)]
    newer = [other for other in linked_elsewhere if holds_newer_pair(other, newest if newest is not None else row)]
    if newer:
        newer_ids = ", ".join(str(other.id) for other in newer)  # read before the commit expires them
        row.access_token_encrypted = b"revoked"
        row.refresh_token_encrypted = None
        row.token_expires_at = None
        if not _mark_reconnect_required(row, now):
            row.updated_at = now
        await session.commit()
        logger.warning(
            "Shopify token migration: the token of integration %s was taken out of use: integration %s of "
            "another account holds a newer token of its shop",
            integration_id,
            newer_ids,
        )
        return MigrationOutcome(str(integration_id), "superseded")
    if linked_elsewhere:
        linked_ids = ", ".join(str(other.id) for other in linked_elsewhere)  # read before the rollback expires them
        await session.rollback()
        logger.warning(
            "Shopify token migration: integration %s not migrated: integration %s of another account also links "
            "its shop. Decide which account the shop belongs to and disconnect the other's integration",
            integration_id,
            linked_ids,
        )
        return MigrationOutcome(str(integration_id), "contested")

    try:
        old_token = _decrypt(row.access_token_encrypted)
    except SoftTimeLimitExceeded:
        raise  # the task's time is up (BUG-819): an Exception, but not an unreadable token
    except Exception:  # InvalidToken, or a key that is missing or malformed
        # ENCRYPTION_KEY mismatch (Bug 313.01): nothing to send. The health check reports it.
        await session.rollback()
        return MigrationOutcome(str(integration_id), "undecryptable")

    result = await service.migrate_to_expiring_token(row.store_url, old_token)
    if result.success:
        store_token_pair(row, result)
        _share_pair(row, rows)
        deleted = await delete_superseded_unowned_integrations(session, shop, keep=row)
        await session.commit()
        logger.info("Migrated integration %s to an expiring Shopify token", integration_id)
        if deleted:
            logger.info(
                "Deleted %s unclaimed install(s) of the shop of integration %s: their tokens predate the new pair",
                deleted,
                integration_id,
            )
        return MigrationOutcome(str(integration_id), "migrated")

    await session.rollback()
    from .shopify_service import (
        OAUTH_ERROR_DECLINED,
        OAUTH_ERROR_NOT_CONFIGURED,
        OAUTH_ERROR_REFUSED,
        OAUTH_ERROR_TOKEN_DEAD,
    )

    if result.error == OAUTH_ERROR_TOKEN_DEAD:
        logger.warning(
            "Shopify did not take the stored token of integration %s for a migration; "
            "its health check decides whether the store needs a reconnect (if every store gets this, "
            "SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET may be another app's)",
            integration_id,
        )
        return MigrationOutcome(str(integration_id), "dead", result.error)
    if result.error in (OAUTH_ERROR_REFUSED, OAUTH_ERROR_NOT_CONFIGURED):
        return MigrationOutcome(str(integration_id), "refused", result.error)
    if result.error == OAUTH_ERROR_DECLINED:
        return MigrationOutcome(str(integration_id), "declined", result.error)
    return MigrationOutcome(str(integration_id), "failed", result.error)
