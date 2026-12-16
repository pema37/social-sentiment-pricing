"""
FILE: backend/workers/tasks/sync_tasks.py
FULL REPLACE

Patch history:
  2026-03-28: Cursor-based pagination — fetch_product_cursors() + parallel chord.
              sync_status set to "idle"/"error" (not "completed"/"failed").
  2026-03-29: [NEW] SyncBaseTask base class with on_failure + after_return hooks.
              Guarantees sync_status always reaches a terminal state even if an
              unhandled exception escapes all inner try/except blocks, or if the
              worker is OOM-killed between task completion and result ack.
              [FIXED] decrypt_token(integration.access_token_encrypted) used
              everywhere instead of integration.access_token (AttributeError).
              [FIXED] Chunk worker allows ACTIVE or ERROR status (not just ACTIVE).
              [FIXED] _orchestrate_sync wrapped in top-level try/except safety net.
  2026-03-29: AP-002 — validate_token_or_raise() called in _orchestrate_sync_inner()
              before dispatching the chunk chord.
  2026-03-29: AP-005 — Two sync completion bugs fixed:

  BUG 303.02 (PRODUCT NOT LINKED): _sync_chunk had no await db.commit() after
    handler.upsert_products(). The async session exited without a commit →
    implicit ROLLBACK. All db.add() calls inside upsert_products were discarded.
    Products got flushed (to get their UUID) but ProductIntegrationLink records
    were never persisted. Fix: await db.commit() after upsert_products().

  BUG 303.01 (SYNC NEVER COMPLETES): trigger_sync (sync.py) now creates an
    IntegrationSyncLog before dispatching. The Celery task closes it via
    _close_open_sync_log() in all terminal paths: _sync_single_pass (success
    and failure), _mark_sync_complete (chord success), _handle_sync_error
    (chord failure), and the orchestrator top-level safety net.
    This gives recover_stuck_syncs a reliable anchor — previously it fell to
    a fragile else branch for integrations with no open log, silently skipping
    integrations that had previously synced successfully.

  2026-12-10: the chord errback is linked to the chord's body before the chord is sent
    (it was linked to the returned AsyncResult, which raised AttributeError on every
    multi-page sync). run_async comes from workers/event_loop.py, shared by every task
    module; SyncBaseTask._reset_sync_status uses it too.

  2026-12-11:
    * The chord's body is a mutable signature (.s): the result backend calls it with the
      chunks' results (callback.delay(results)). As an immutable .si it was called without
      them, Celery's argument check raised TypeError (chunk_results missing), and every
      multi-page sync whose chunks had all stored their products ended as failed with
      "Callback error", 0 products.
    * The chord's errback only queues mark_sync_failed, which does the database work in a
      worker process: Celery calls an errback where the chord's last part is recorded, which
      can be the worker's main process (a chunk killed by its hard time limit).
    * A sync's terminal handlers act on its own IntegrationSyncLog, the one trigger_sync
      creates and passes on as sync_log_id: they close that log by id, and change the
      integration's sync status only while that log is still the integration's newest. A
      chord that ended after a newer sync had started used to overwrite that sync's status
      and close its log. Without a sync_log_id (a sync queued some other way) they close the
      newest open log and set the status, as before.
    * Chunk tasks no longer use SyncBaseTask: a failed chunk left the integration's status
      to the chord's handlers but reset it itself, whatever sync was running by then.
    * A chunk cut off by its soft time limit while waiting on the store is retried.
    * The orchestrator closes its log when the soft time limit cuts it off (run_async
      cancels it: asyncio.CancelledError, not an Exception).

  2026-12-11 (round 2b):
    * workers-r2-2: the single pass, the orchestrator's error handler, its credential and
      not-found paths, and SyncBaseTask's hooks change the integration's sync_status only while
      the sync's own log is still the integration's newest, as the chord's handlers do. They set
      "idle" or "error" whatever sync was running by then. A hook also closes the sync's own
      log when it is still open (the orchestrator could not record its failure itself).
    * OQ5 / BUG-467: an exception from the cursor enumeration (ProductCursorEnumerationError
      from shopify_products, or any other) ends the sync as failed: its log closed as failed,
      sync_status "error" while the sync is the newest, no chunk sent, nothing unlinked.
    * OQ4: the single pass's products each run in a SAVEPOINT of their own (the handler); a
      failed single pass is recorded on a rolled-back session and returned as
      {"success": False, ...}. It used to record on the session the failure had broken (a
      failed flush): that raised, was ignored, and the orchestrator's handler recorded the
      failure instead, with the exception's text.
    * workers-r2-1 / missed-1: sync_integration_products(adopt_by_sku=False). Only a sync
      started with adopt_by_sku=True links store items to the merchant's existing products by
      SKU; the orchestrator passes it to the single pass and to every chunk. The store products
      a sync skipped are counted, by fixed reasons, in its log's error_details.
    * What the merchant reads of a failure (integration.error_message, and the log's
      error_details, which GET /integrations/{id}/sync/logs returns) is the sync's own text or
      a fixed one (_public_failure_text), never an exception's text. The chord's failure path
      (mark_sync_failed) still records the chord error's text: see BUGS.md.

  2026-12-14 (after the round-2b review):
    * A token that cannot be used ends the sync as invalid credentials, wherever it is met:
      the store's token that cannot be decrypted (decrypt_token's ValueError: an
      ENCRYPTION_KEY mismatch, Bug 313.01, or a placeholder), or an expiring Shopify token
      Shopify refused to refresh (get_access_token's CredentialsInvalidError). As for a token
      validate_token_or_raise rejects: the integration ERROR with
      CREDENTIALS_INVALID_RECONNECT_REQUIRED (the integrations page's reconnect button),
      sync_status "idle" while the sync is the newest, its log closed as failed,
      {"success": False, "requires_reconnect": True}. Round 2b showed "unexpected error" for
      it and left the integration ACTIVE (before round 2b: the exception's text). A chunk is
      not retried for it: it marks the integration ERROR and reports a failed chunk.
    * The single pass's soft time limit inside a product fails the sync again
      (ProductSyncHandler.upsert_products lets SoftTimeLimitExceeded through).

Three layers of stuck-sync defense:
  Layer 1 — SyncBaseTask.on_failure (the orchestrator): fires on any unhandled exception.
            For the chunks of a chord: the chord's errback (mark_sync_failed).
  Layer 2 — SyncBaseTask.after_return (the orchestrator): fires after any task exit.
  Layer 3 — recover_stuck_syncs Beat task: scans DB every 5 min for integrations
             stuck in "syncing" past 15 min.

WooCommerce: offset pagination, single-pass only until parallel path is built.
Shopify: cursor-based parallel chord — fetch_product_cursors() first, then dispatch.
"""

import asyncio
from collections import Counter
from uuid import UUID

import celery as celery_lib
from celery import chord, group
from celery.exceptions import SoftTimeLimitExceeded
from sqlmodel import select

from core.encryption import decrypt_token
from core.logging import get_logger
from services.integration.exceptions import CredentialsInvalidError
from services.integration.token_manager import get_access_token
from workers.celery_app import celery_app
from workers.event_loop import run_async
from workers.tasks.ingestion_tasks import get_task_session_maker

logger = get_logger(__name__)

CHUNK_SIZE = 100
MAX_RETRIES = 3

# What the merchant reads of a failed sync (integration.error_message, the log's error_details):
# fixed texts, never an exception's (2026-12-11, round 2b)
SYNC_FAILED_MESSAGE = (
    "The sync stopped because of an unexpected error. Try again; if it keeps failing, contact support."
)
SOFT_TIME_LIMIT_MESSAGE = "Cancelled (soft time limit)"
CURSOR_ENUMERATION_FAILED_MESSAGE = (
    "The store's product list could not be read in full, so nothing was synced and nothing was unlinked. "
    "Try again later."
)
TOO_MANY_PAGES_MESSAGE = (
    "The store has more products than a sync can list, so nothing was synced and nothing was unlinked. Contact support."
)


def _public_failure_text(exc: BaseException) -> str:
    """What the merchant reads of a sync that ended with `exc`.

    The sync's own texts: the handler's SyncError (written for the merchant: a mass unlink
    refused, a store that kept answering the same page, a fetch the store client reported as
    failed), the credential error's code, the soft time limit. Anything else gets
    SYNC_FAILED_MESSAGE: an exception's text can carry SQL and its parameters, hosts, URLs or
    a store's answer, and it is logged on the server instead.

    Not yet clean: the handler's "Failed to fetch products: <error>" ends with the store
    client's ProductSyncResult.error, which for some failures is an exception's text
    (shopify_products.fetch_products: str(e) of httpx.RequestError and ValueError;
    woocommerce_service: "Invalid credentials: {e}"). Those clients are to return fixed texts.
    """
    if isinstance(exc, asyncio.CancelledError | SoftTimeLimitExceeded):
        return SOFT_TIME_LIMIT_MESSAGE
    if isinstance(exc, CredentialsInvalidError):
        return CredentialsInvalidError.DEFAULT_MESSAGE
    try:
        from services.integration.handlers.product_sync_handler import SyncError
    except Exception:  # the handler does not import: no text of the sync's own to show
        return SYNC_FAILED_MESSAGE
    if isinstance(exc, SyncError) and str(exc):
        return str(exc)
    return SYNC_FAILED_MESSAGE


def _sync_log_id_of(args, kwargs) -> str | None:
    """The sync_log_id an orchestrator task was sent with: trigger_sync passes it as a keyword."""
    return (kwargs or {}).get("sync_log_id") or (args[2] if args and len(args) > 2 else None)


# ==============================================================================
# LAYER 1 + 2: SyncBaseTask
# ==============================================================================


class SyncBaseTask(celery_lib.Task):
    """
    Custom Celery base class for sync tasks.

    Guarantees sync_status always reaches "idle" or "error" regardless of
    how the task exits — unhandled exception, worker crash, soft timeout.
    """

    abstract = True

    def _reset_sync_status(self, integration_id: str, error_msg: str, sync_log_id: str | None = None) -> None:
        """Reset sync_status to 'error' synchronously. Safe to call from hooks.

        FIXED (2026-12-10): runs through run_async, on the worker's loop, which replaces a
        closed or missing one. It ran on whatever asyncio.get_event_loop() returned: a
        closed loop if the task failed before reaching run_async after a task of a module
        that closed its loops had run in the process ("Event loop is closed": sync_status
        stayed "syncing" until recover_stuck_syncs), and after a soft time limit the loop on
        which the sync's own coroutine was still pending, which the reset then resumed.

        FIXED (2026-12-11, round 2b, workers-r2-2): with the sync's `sync_log_id`, the status
        is reset only while that log is still the integration's newest; a newer sync's
        "syncing" is left alone. That log, when still open (the orchestrator could not record
        its failure itself), is closed as failed with `error_msg`. Celery calls these hooks in
        the process that ran the task: not for a worker killed by the hard time limit, which
        recover_stuck_syncs covers.
        """
        from models.integration import Integration, IntegrationSyncLog

        async def _do_reset():
            session_maker = get_task_session_maker()
            async with session_maker() as db:
                stmt = select(Integration).where(Integration.id == UUID(integration_id))
                result = await db.execute(stmt)
                integration = result.scalars().first()
                if integration and integration.sync_status == "syncing":
                    if await _is_newest_sync_log(db, integration_id, sync_log_id):
                        integration.sync_status = "error"
                        integration.error_message = error_msg[:500]
                        logger.info(
                            "SyncBaseTask: reset sync_status to error",
                            integration_id=integration_id,
                        )
                    else:
                        logger.warning(
                            "SyncBaseTask: a newer sync of the integration has started — leaving its status alone",
                            integration_id=integration_id,
                            sync_log_id=sync_log_id,
                        )
                if sync_log_id:
                    own_log = await db.get(IntegrationSyncLog, UUID(sync_log_id))
                    if own_log is not None and own_log.completed_at is None:
                        await _close_open_sync_log(
                            db, integration_id, success=False, error_details=error_msg, sync_log_id=sync_log_id
                        )
                await db.commit()

        try:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                run_async(_do_reset())  # how Celery calls its hooks: no loop running
            else:
                # Called from inside a coroutine: run the reset on a loop of its own, in a thread of its own.
                import concurrent.futures

                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    future = pool.submit(asyncio.run, _do_reset())
                    future.result(timeout=10)
        except Exception as e:
            logger.error(
                "SyncBaseTask: failed to reset sync_status",
                integration_id=integration_id,
                error=str(e),
            )

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        """Layer 1: fires on any unhandled exception from the task.

        The merchant reads what it records: a fixed text (_public_failure_text), not the
        exception's (2026-12-11, round 2b). The orchestrator logged that before re-raising.
        """
        integration_id = args[0] if args else kwargs.get("integration_id")
        if integration_id:
            logger.error(
                "SyncBaseTask.on_failure",
                integration_id=integration_id,
                exc_type=type(exc).__name__,
                task_id=task_id,
            )
            self._reset_sync_status(
                integration_id,
                _public_failure_text(exc),
                sync_log_id=_sync_log_id_of(args, kwargs),
            )

    def after_return(self, status, retval, task_id, args, kwargs, einfo):
        """Layer 2: fires after any task exit. Safety net for non-SUCCESS."""
        if status in ("SUCCESS", "RETRY"):
            return
        integration_id = args[0] if args else kwargs.get("integration_id")
        if integration_id:
            logger.warning(
                "SyncBaseTask.after_return: non-success exit",
                integration_id=integration_id,
                status=status,
                task_id=task_id,
            )
            self._reset_sync_status(
                integration_id,
                f"Task ended with status: {status}",
                sync_log_id=_sync_log_id_of(args, kwargs),
            )


# ==============================================================================
# SYNC LOG HELPER (AP-005 BUG 303.01)
# ==============================================================================


async def _close_open_sync_log(
    db,
    integration_id: str,
    success: bool,
    created: int = 0,
    updated: int = 0,
    deleted: int = 0,
    error_details: str | None = None,
    sync_log_id: str | None = None,
) -> None:
    """
    Close the sync's IntegrationSyncLog: the one with id `sync_log_id`, or without
    one the most recent open log of this integration.

    Called from all terminal sync paths so that:
    - recover_stuck_syncs sees a completed log and stops treating this
      integration as stuck (previously it fell to a fragile else branch
      that silently skipped integrations with prior completed syncs).
    - get_sync_progress can show accurate results from the latest sync.

    The log is created by trigger_sync in sync.py, which passes its id on
    (2026-12-11). A log closed already (recover_stuck_syncs closes a log it took
    for stuck) gets the sync's real outcome. Without an id, a newer sync's open
    log could be closed instead; without any open log (a sync queued without
    one), this is a no-op. Caller is responsible for the commit.
    """
    from datetime import UTC, datetime

    from models.integration import IntegrationSyncLog

    try:
        stmt = select(IntegrationSyncLog).where(IntegrationSyncLog.integration_id == UUID(integration_id))
        if sync_log_id:
            stmt = stmt.where(IntegrationSyncLog.id == UUID(sync_log_id))
        else:
            stmt = (
                stmt.where(IntegrationSyncLog.completed_at.is_(None))
                .order_by(IntegrationSyncLog.started_at.desc())
                .limit(1)
            )
        result = await db.execute(stmt)
        sync_log = result.scalars().first()

        if sync_log:
            now = datetime.now(UTC)
            sync_log.success = success
            sync_log.completed_at = now
            sync_log.products_created = created
            sync_log.products_updated = updated
            sync_log.products_deleted = deleted
            sync_log.duration_seconds = (now - sync_log.started_at).total_seconds()
            sync_log.error_details = error_details[:1000] if error_details else None
            db.add(sync_log)
    except Exception as exc:
        # Never let log-closing failures propagate — sync result is already committed.
        logger.warning(
            "_close_open_sync_log failed (non-fatal)",
            integration_id=integration_id,
            error=str(exc),
        )


async def _is_newest_sync_log(db, integration_id: str, sync_log_id: str | None) -> bool:
    """
    Whether the sync with log `sync_log_id` is still the integration's latest: no log of the
    integration started after it. A sync's terminal handlers change the integration's
    sync_status, error_message and counts only while it is (2026-12-11); a sync that has been
    overtaken leaves them to the newer one. Without a log id (a sync queued without one),
    True: such a sync sets them, as before.
    """
    if not sync_log_id:
        return True

    from models.integration import IntegrationSyncLog

    stmt = (
        select(IntegrationSyncLog.id)
        .where(IntegrationSyncLog.integration_id == UUID(integration_id))
        .order_by(IntegrationSyncLog.started_at.desc())
        .limit(1)
    )
    newest = (await db.execute(stmt)).scalars().first()
    return newest is None or str(newest) == str(UUID(sync_log_id))  # asyncpg has a UUID class of its own


async def _record_sync_failure(
    db,
    integration_id: str,
    sync_log_id: str | None,
    error_message: str,
    error_details: str,
) -> None:
    """Record a sync the orchestrator could not run to its chord or single pass. Caller commits.

    Only while the integration is "syncing": otherwise the sync recorded its outcome itself,
    or never set the status (a sync queued without trigger_sync). Then the integration gets
    sync_status "error" and `error_message` only while the sync's own log is still its newest
    (2026-12-11, round 2b): a newer sync's "syncing" is left alone. The sync's log is closed as
    failed either way, with `error_details`.
    """
    from models.integration import Integration

    stmt = select(Integration).where(Integration.id == UUID(integration_id))
    integration = (await db.execute(stmt)).scalars().first()
    if not integration or integration.sync_status != "syncing":
        return
    if await _is_newest_sync_log(db, integration_id, sync_log_id):
        integration.sync_status = "error"
        integration.error_message = error_message[:500]
    else:
        logger.warning(
            "sync failed after a newer sync started — closing its own log only",
            integration_id=integration_id,
            sync_log_id=sync_log_id,
        )
    await _close_open_sync_log(
        db,
        integration_id,
        success=False,
        error_details=error_details,
        sync_log_id=sync_log_id,
    )


async def _access_token(db, integration) -> str:
    """The token to call the store with (get_access_token), or CredentialsInvalidError.

    decrypt_token raises ValueError for a token that is not set or cannot be decrypted: an
    ENCRYPTION_KEY that is not the one the token was stored with (Bug 313.01), a "pending" or
    "revoked" placeholder. Only a reconnect helps, as for a token the store refuses, so it is
    reported as invalid credentials (2026-12-14). get_access_token raises
    CredentialsInvalidError itself when Shopify refuses to refresh an expiring token, and
    TokenRefreshUnavailableError (a transient failure) when the refresh could not be made yet.
    """
    try:
        return await get_access_token(db, integration, decrypt=decrypt_token)
    except ValueError as exc:
        integration_id = getattr(integration, "id", None)
        raise CredentialsInvalidError(
            store_url=getattr(integration, "store_url", None) or "",
            integration_id=str(integration_id) if integration_id else None,
            detail="the stored token cannot be decrypted",
        ) from exc


async def _record_invalid_credentials(db, integration_id: str, sync_log_id: str | None) -> dict:
    """Record a sync that stopped on invalid credentials, and return the task's result. Caller commits.

    The integration: status ERROR and error_message CREDENTIALS_INVALID_RECONNECT_REQUIRED, the
    reconnect state the integrations page offers a reconnect for, and sync_status "idle" while
    the sync's own log is still the newest (2026-12-11, round 2b): a newer sync meets the same
    credentials and records them itself. The sync's log is closed as failed.
    """
    from models.integration import Integration, IntegrationStatus

    stmt = select(Integration).where(Integration.id == UUID(integration_id))
    integration = (await db.execute(stmt)).scalars().first()
    if integration:
        integration.status = IntegrationStatus.ERROR
        integration.error_message = CredentialsInvalidError.DEFAULT_MESSAGE
        if await _is_newest_sync_log(db, integration_id, sync_log_id):
            integration.sync_status = "idle"
        await _close_open_sync_log(
            db,
            integration_id,
            success=False,
            error_details=CredentialsInvalidError.DEFAULT_MESSAGE,
            sync_log_id=sync_log_id,
        )
    return {
        "success": False,
        "error": CredentialsInvalidError.DEFAULT_MESSAGE,
        "integration_id": integration_id,
        "requires_reconnect": True,
    }


async def _stop_on_invalid_credentials(session_maker, integration_id: str, sync_log_id: str | None) -> dict:
    """The orchestrator's end for a token that cannot be used: recorded, no chunk sent, nothing unlinked."""
    logger.warning(
        "sync orchestrator: token invalid — marking ERROR, skipping chord dispatch",
        integration_id=integration_id,
    )
    async with session_maker() as db:
        result = await _record_invalid_credentials(db, integration_id, sync_log_id)
        await db.commit()
    return result


# ==============================================================================
# ORCHESTRATOR
# ==============================================================================


@celery_app.task(
    name="workers.tasks.sync_tasks.sync_integration_products",
    bind=True,
    base=SyncBaseTask,
    max_retries=MAX_RETRIES,
    retry_backoff=True,
    retry_backoff_max=300,
    retry_jitter=True,
    soft_time_limit=270,
    time_limit=300,
)
def sync_integration_products(
    self,
    integration_id: str,
    user_id: str,
    sync_log_id: str | None = None,
    adopt_by_sku: bool = False,
) -> dict:
    """
    Orchestrate a full product sync for one integration.

    Shopify: fetch_product_cursors() → parallel chord of chunk tasks.
    WooCommerce: single-pass via sync_all_products.

    sync_log_id: the IntegrationSyncLog trigger_sync created for this sync; the sync closes
    that log, whatever other syncs of the integration do meanwhile.

    adopt_by_sku (2026-12-11, round 2b): link store items to the merchant's existing products
    with the same store SKU (ProductSyncHandler). Only for a sync the merchant started to relink
    the store's products; a routine sync skips such items and counts them in its log.
    """
    return run_async(_orchestrate_sync(self, integration_id, user_id, sync_log_id, adopt_by_sku=adopt_by_sku))


async def _orchestrate_sync(
    task_self,
    integration_id: str,
    user_id: str,
    sync_log_id: str | None = None,
    adopt_by_sku: bool = False,
) -> dict:
    session_maker = get_task_session_maker()

    try:
        return await _orchestrate_sync_inner(
            task_self,
            integration_id,
            user_id,
            session_maker,
            sync_log_id=sync_log_id,
            adopt_by_sku=adopt_by_sku,
        )
    except (Exception, asyncio.CancelledError) as exc:
        # CancelledError: the soft time limit cut the sync off while it waited (on the store,
        # on Postgres); run_async cancels the coroutine before SoftTimeLimitExceeded reaches
        # Celery (fixed 2026-12-11: the log stayed open and the status "syncing" until
        # recover_stuck_syncs). The cleanup below still runs: a cancelled task's awaits are
        # not cancelled again.
        # The merchant reads `message`: the sync's own text or a fixed one, never the
        # exception's, which is only logged (2026-12-11, round 2b).
        message = _public_failure_text(exc)
        logger.error(
            "sync orchestrator unhandled error — resetting sync_status",
            integration_id=integration_id,
            error_type=type(exc).__name__,
            error=str(exc) or message,
        )
        try:
            async with session_maker() as db:
                await _record_sync_failure(
                    db,
                    integration_id,
                    sync_log_id,
                    error_message=message,
                    error_details=f"Orchestrator error: {message}",
                )
                await db.commit()
        except Exception:
            logger.exception(
                "sync orchestrator: failed to reset sync_status after error",
                integration_id=integration_id,
            )
        raise


async def _orchestrate_sync_inner(
    task_self,
    integration_id: str,
    user_id: str,
    session_maker,
    sync_log_id: str | None = None,
    adopt_by_sku: bool = False,
) -> dict:
    from models.integration import Integration, IntegrationStatus

    async with session_maker() as db:
        stmt = select(Integration).where(
            Integration.id == UUID(integration_id),
            Integration.user_id == UUID(user_id),
            Integration.status.in_([IntegrationStatus.ACTIVE, IntegrationStatus.ERROR]),
        )
        result = await db.execute(stmt)
        integration = result.scalars().first()

        if not integration:
            logger.warning(
                "sync_integration_products: no active/error integration found",
                integration_id=integration_id,
                user_id=user_id,
            )
            # The newest-log check too (2026-12-11, round 2b)
            await _record_sync_failure(
                db,
                integration_id,
                sync_log_id,
                error_message="Integration not found or not active",
                error_details="Integration not found or not active",
            )
            await db.commit()
            return {
                "success": False,
                "error": "Integration not found or not active",
                "integration_id": integration_id,
            }

        platform = getattr(integration, "platform", "").lower()

        if platform != "shopify":
            return await _sync_single_pass(
                db, integration, integration_id, user_id, sync_log_id=sync_log_id, adopt_by_sku=adopt_by_sku
            )

        store_url = integration.store_url
        # A token that cannot be decrypted, or that Shopify refused to refresh, ends the sync
        # as a token the store rejects does, below (2026-12-14): it used to reach
        # _orchestrate_sync's handler ("unexpected error", the integration left ACTIVE).
        try:
            access_token = await _access_token(db, integration)
        except CredentialsInvalidError:
            access_token = None

    if access_token is None:
        return await _stop_on_invalid_credentials(session_maker, integration_id, sync_log_id)

    from services.integration.shopify_products import ProductCursorEnumerationError
    from services.integration.shopify_service import ShopifyService

    shopify = ShopifyService()

    # AP-002: validate token before dispatching chord
    try:
        await shopify.validate_token_or_raise(
            store_url=store_url,
            access_token=access_token,
            integration_id=integration_id,
        )
    except CredentialsInvalidError:
        # A newer sync's "syncing" is left to it (2026-12-11, round 2b): it meets the same
        # credentials and records them itself (_record_invalid_credentials).
        return await _stop_on_invalid_credentials(session_maker, integration_id, sync_log_id)

    # Every page's cursor, or an exception (BUG-467): a list cut short would sync part of the
    # store. ProductCursorEnumerationError is recorded here, with a text for the merchant; any
    # other exception reaches _orchestrate_sync's handler, which records it with a fixed one.
    # Either way the sync ends as failed: no chunk is sent and nothing is unlinked (OQ5,
    # 2026-12-11, round 2b).
    try:
        cursors = await shopify.fetch_product_cursors(
            store_url=store_url,
            access_token=access_token,
            page_size=CHUNK_SIZE,
        )
    except ProductCursorEnumerationError as exc:
        reason = getattr(exc, "reason", "") or ""
        message = (
            TOO_MANY_PAGES_MESSAGE
            if reason == ProductCursorEnumerationError.TOO_MANY_PAGES
            else CURSOR_ENUMERATION_FAILED_MESSAGE
        )
        logger.warning(
            "sync orchestrator: the store's product pages could not be listed — nothing synced, nothing unlinked",
            integration_id=integration_id,
            reason=reason,
            pages_read=getattr(exc, "pages_read", None),
            error=str(exc),
        )
        async with session_maker() as db:
            await _record_sync_failure(
                db,
                integration_id,
                sync_log_id,
                error_message=message,
                error_details=f"{message} ({reason})" if reason else message,
            )
            await db.commit()
        return {"success": False, "error": message, "integration_id": integration_id}

    logger.info(
        "sync orchestrator: cursor enumeration complete",
        integration_id=integration_id,
        chunks=len(cursors),
        chunk_size=CHUNK_SIZE,
    )

    if len(cursors) <= 1:
        async with session_maker() as db:
            stmt = select(Integration).where(Integration.id == UUID(integration_id))
            result = await db.execute(stmt)
            integration = result.scalars().first()
            return await _sync_single_pass(
                db, integration, integration_id, user_id, sync_log_id=sync_log_id, adopt_by_sku=adopt_by_sku
            )

    # adopt_by_sku only when asked: a routine sync's chunks are sent as before, which a worker
    # still running the code from before the argument existed takes too.
    chunk_options = {"adopt_by_sku": True} if adopt_by_sku else {}
    chunk_tasks = group(
        sync_integration_products_chunk.si(
            integration_id=integration_id,
            user_id=user_id,
            cursor=cursor,
            limit=CHUNK_SIZE,
            **chunk_options,
        )
        for cursor in cursors
    )

    # Mutable (.s): once every chunk has reported, the result backend calls the body with
    # their results, callback.delay(results), which become chunk_results.
    # FIXED (2026-12-11): it was immutable (.si), which drops them: Celery's argument check
    # raised TypeError (chunk_results missing), the backend reported "Callback error" to the
    # errback, and every multi-page sync ended as failed, 0 products, although the chunks
    # had stored them.
    callback = sync_integration_products_complete.s(
        integration_id=integration_id,
        user_id=user_id,
        total_chunks=len(cursors),
        sync_log_id=sync_log_id,
    )
    error_callback = sync_integration_products_error.s(
        integration_id=integration_id,
        user_id=user_id,
        sync_log_id=sync_log_id,
    )

    # The errback goes on the chord's body, before the chord is sent: when a chunk fails
    # for good, Celery calls the errbacks linked to the body (chord_error_from_stack), as
    # error_callback(request, exc, traceback, integration_id=..., user_id=..., sync_log_id=...).
    # FIXED (2026-12-10): it was linked afterwards, on what chord(...)(callback) returns:
    # the body's AsyncResult, which has no link_error. Every sync of a store with more than
    # one page of products raised AttributeError once the chunks were queued, so the sync
    # was logged as failed (0 products) and sync_status went to "error" while the chunks
    # ran, and the errback was never attached.
    callback.link_error(error_callback)
    chord(chunk_tasks)(callback)

    return {
        "success": True,
        "mode": "parallel",
        "integration_id": integration_id,
        "chunks_dispatched": len(cursors),
    }


# ==============================================================================
# CHUNK WORKER
# ==============================================================================


@celery_app.task(
    name="workers.tasks.sync_tasks.sync_integration_products_chunk",
    bind=True,
    max_retries=MAX_RETRIES,
    retry_backoff=True,
    retry_backoff_max=120,
    retry_jitter=True,
    soft_time_limit=240,
    time_limit=270,
)
def sync_integration_products_chunk(
    self,
    integration_id: str,
    user_id: str,
    cursor: str | None,
    limit: int,
    adopt_by_sku: bool = False,
) -> dict:
    """Fetch and upsert one page of products starting at `cursor`.

    Not a SyncBaseTask (2026-12-11): a chunk leaves the integration's status to the chord's
    handlers, which know which sync it belongs to. Its own failure hooks set the status
    whatever sync was running by then, and a failed chunk reaches the chord's errback anyway.

    adopt_by_sku: see sync_integration_products. The result's "skipped" counts the store
    products the chunk skipped, by reason (ProductSyncHandler.skipped).
    """
    try:
        return run_async(_sync_chunk(self, integration_id, user_id, cursor, limit, adopt_by_sku))
    except SoftTimeLimitExceeded as err:
        # Raised while the loop waited on the store or the database (the usual case):
        # run_async has cancelled and drained the chunk, so the except clauses inside
        # _sync_chunk never saw it (fixed 2026-12-11: the chunk failed without a retry).
        logger.warning(
            "sync_chunk soft timeout while waiting — retrying",
            integration_id=integration_id,
            cursor=cursor,
        )
        raise self.retry(exc=err, countdown=30) from err


async def _sync_chunk(
    task_self,
    integration_id: str,
    user_id: str,
    cursor: str | None,
    limit: int,
    adopt_by_sku: bool = False,
) -> dict:
    from models.integration import Integration, IntegrationStatus
    from services.integration.handlers.product_sync_handler import ProductSyncHandler
    from services.integration.repositories.link_repo import LinkRepository
    from services.integration.repositories.product_repo import ProductRepository
    from services.integration.shopify_service import ShopifyService

    session_maker = get_task_session_maker()

    async with session_maker() as db:
        stmt = select(Integration).where(
            Integration.id == UUID(integration_id),
            Integration.user_id == UUID(user_id),
            Integration.status.in_([IntegrationStatus.ACTIVE, IntegrationStatus.ERROR]),
        )
        result = await db.execute(stmt)
        integration = result.scalars().first()

        if not integration:
            logger.warning(
                "sync_chunk: integration not found or not active/error",
                integration_id=integration_id,
                cursor=cursor,
            )
            return {
                "success": False,
                "cursor": cursor,
                "error": "Integration not found",
            }

        try:
            access_token = await _access_token(db, integration)
            shopify = ShopifyService()
            sync_result = await shopify.fetch_products(
                store_url=integration.store_url,
                access_token=access_token,
                cursor=cursor,
                limit=limit,
            )

            if not sync_result.success:
                raise RuntimeError(f"fetch_products failed: {sync_result.error}")

            product_repo = ProductRepository(db)
            link_repo = LinkRepository(db)
            handler = ProductSyncHandler(db, product_repo, link_repo, adopt_by_sku=adopt_by_sku)

            created, updated, deleted = await handler.upsert_products(
                integration=integration,
                external_products=sync_result.products,
            )

            # AP-005 BUG 303.02: commit all upserts for this chunk.
            # Without this, the async session exits the `async with` block
            # without a commit → SQLAlchemy implicit ROLLBACK. Every db.add()
            # call inside upsert_products is discarded. Products may get
            # flushed (to get their UUID) but ProductIntegrationLink records
            # are never written to the DB — which is exactly why products
            # appeared in the products table with no linked integration records.
            await db.commit()

        except SoftTimeLimitExceeded as err:
            logger.warning(
                "sync_chunk soft timeout — retrying",
                integration_id=integration_id,
                cursor=cursor,
            )
            raise task_self.retry(countdown=30) from err
        except CredentialsInvalidError:
            # No retry can help (2026-12-14): the token cannot be decrypted, or Shopify refused
            # to refresh it. The integration asks for a reconnect; the sync's status is the
            # chord's handlers' to set, and this chunk counts as failed there.
            logger.warning(
                "sync_chunk: the store's token cannot be used — not retrying",
                integration_id=integration_id,
                cursor=cursor,
            )
            await db.rollback()
            integration_row = await db.get(Integration, UUID(integration_id))
            if integration_row is not None:
                integration_row.status = IntegrationStatus.ERROR
                integration_row.error_message = CredentialsInvalidError.DEFAULT_MESSAGE
                await db.commit()
            return {"success": False, "cursor": cursor, "error": CredentialsInvalidError.DEFAULT_MESSAGE}
        except Exception as exc:
            logger.error(
                "sync_chunk failed",
                integration_id=integration_id,
                cursor=cursor,
                error=str(exc),
            )
            raise task_self.retry(exc=exc) from exc

        result_dict = {
            "success": True,
            "integration_id": integration_id,
            "cursor": cursor,
            "created": created,
            "updated": updated,
            "deleted": deleted,
            "skipped": dict(handler.skipped),
        }
        logger.info("sync_chunk complete", **result_dict)
        return result_dict


# ==============================================================================
# CHORD SUCCESS CALLBACK
# ==============================================================================


@celery_app.task(name="workers.tasks.sync_tasks.sync_integration_products_complete")
def sync_integration_products_complete(
    chunk_results: list,
    integration_id: str,
    user_id: str,
    total_chunks: int,
    sync_log_id: str | None = None,
) -> dict:
    """Aggregate chunk results and mark integration as idle or error."""
    return run_async(_mark_sync_complete(chunk_results, integration_id, user_id, total_chunks, sync_log_id))


async def _mark_sync_complete(
    chunk_results: list,
    integration_id: str,
    user_id: str,
    total_chunks: int,
    sync_log_id: str | None = None,
) -> dict:
    from datetime import UTC, datetime

    from models.integration import Integration

    safe_results = chunk_results or []
    total_created = sum(r.get("created", 0) for r in safe_results if r and r.get("success"))
    total_updated = sum(r.get("updated", 0) for r in safe_results if r and r.get("success"))
    total_deleted = sum(r.get("deleted", 0) for r in safe_results if r and r.get("success"))
    sentinel_fails = [r for r in safe_results if not r or not r.get("success")]
    # The store products the chunks skipped, by reason (2026-12-11, round 2b)
    total_skipped: Counter[str] = Counter()
    for r in safe_results:
        if r and r.get("success"):
            total_skipped.update(r.get("skipped") or {})

    session_maker = get_task_session_maker()
    async with session_maker() as db:
        if await _is_newest_sync_log(db, integration_id, sync_log_id):
            stmt = select(Integration).where(Integration.id == UUID(integration_id))
            result = await db.execute(stmt)
            integration = result.scalars().first()
            if integration:
                integration.sync_status = "error" if sentinel_fails else "idle"
                integration.products_synced = total_created + total_updated
                if not sentinel_fails:
                    integration.last_sync_at = datetime.now(UTC)
                    integration.error_message = None
        else:
            logger.warning(
                "sync complete after a newer sync started — closing its own log only",
                integration_id=integration_id,
                sync_log_id=sync_log_id,
            )

        # AP-005 BUG 303.01: close the sync log created by trigger_sync.
        details = [f"{len(sentinel_fails)} of {total_chunks} chunks failed"] if sentinel_fails else []
        if total_skipped:
            from services.integration.handlers.product_sync_handler import describe_skips

            skips = describe_skips(total_skipped)
            if skips:
                details.append(skips)
        error_details = " ".join(details) or None
        await _close_open_sync_log(
            db,
            integration_id,
            success=not sentinel_fails,
            created=total_created,
            updated=total_updated,
            deleted=total_deleted,
            error_details=error_details,
            sync_log_id=sync_log_id,
        )
        await db.commit()

    summary = {
        "success": not sentinel_fails,
        "integration_id": integration_id,
        "chunks_total": total_chunks,
        "chunks_failed": len(sentinel_fails),
        "total_created": total_created,
        "total_updated": total_updated,
        "total_deleted": total_deleted,
        "total_skipped": sum(total_skipped.values()),
    }
    logger.info("sync complete (all chunks)", **summary)
    return summary


# ==============================================================================
# CHORD ERROR CALLBACK
# ==============================================================================


@celery_app.task(name="workers.tasks.sync_tasks.sync_integration_products_error")
def sync_integration_products_error(
    request,
    exc,
    traceback,
    integration_id: str,
    user_id: str,
    sync_log_id: str | None = None,
) -> None:
    """
    Fires when a chunk exhausts retries and raises (not sentinel returns), or when the
    chord's body fails. link_error only fires on raised exceptions.

    Celery calls it in the process that records the chord's last part: a worker child, or
    the worker's main process when a chunk was killed by its hard time limit. So it only
    queues mark_sync_failed, which does the database work in a worker process (2026-12-11;
    it ran an event loop and a database session right here).
    """
    logger.error(
        "sync chord failed — queueing mark_sync_failed",
        integration_id=integration_id,
        exc_type=type(exc).__name__,
    )
    mark_sync_failed.apply_async(
        kwargs={
            "integration_id": integration_id,
            "user_id": user_id,
            "sync_log_id": sync_log_id,
            "error_type": type(exc).__name__,
            "error_message": str(exc)[:500],
            "chord_id": getattr(request, "id", None),
        },
        queue="sync",
    )


@celery_app.task(
    name="workers.tasks.sync_tasks.mark_sync_failed",
    autoretry_for=(Exception,),
    max_retries=MAX_RETRIES,
    retry_backoff=True,
    retry_backoff_max=120,
)
def mark_sync_failed(
    integration_id: str,
    user_id: str,
    error_type: str,
    error_message: str,
    sync_log_id: str | None = None,
    chord_id: str | None = None,
) -> None:
    """Record a failed chord: its sync log closed as failed, the integration's status "error"."""
    run_async(_handle_sync_error(integration_id, user_id, error_type, error_message, sync_log_id, chord_id))


async def _handle_sync_error(
    integration_id: str,
    user_id: str,
    error_type: str,
    error_message: str,
    sync_log_id: str | None = None,
    chord_id: str | None = None,
) -> None:
    from models.integration import Integration

    logger.error(
        "sync chord failed — marking the sync as failed",
        integration_id=integration_id,
        sync_log_id=sync_log_id,
        chord_id=chord_id,
        error_type=error_type,
        error=error_message,
    )

    session_maker = get_task_session_maker()
    async with session_maker() as db:
        if await _is_newest_sync_log(db, integration_id, sync_log_id):
            stmt = select(Integration).where(Integration.id == UUID(integration_id))
            result = await db.execute(stmt)
            integration = result.scalars().first()
            if integration:
                integration.sync_status = "error"
                integration.error_message = error_message[:500]
        else:
            logger.warning(
                "sync failed after a newer sync started — closing its own log only",
                integration_id=integration_id,
                sync_log_id=sync_log_id,
            )

        # AP-005 BUG 303.01: close the sync log on chord hard failure.
        await _close_open_sync_log(
            db,
            integration_id,
            success=False,
            error_details=f"Chord error: {error_type}: {error_message[:400]}",
            sync_log_id=sync_log_id,
        )
        await db.commit()
        logger.info("sync dead-letter recorded", integration_id=integration_id)


# ==============================================================================
# SINGLE-PASS HELPER
# ==============================================================================


async def _sync_single_pass(
    db,
    integration,
    integration_id: str,
    user_id: str,
    sync_log_id: str | None = None,
    adopt_by_sku: bool = False,
) -> dict:
    """
    Single-pass sync for small Shopify stores or WooCommerce.
    Sets sync_status = "idle" on success, "error" on failure, and closes the sync's log.

    2026-12-11 (round 2b):
    * The status is set only while the sync's own log is still the integration's newest
      (workers-r2-2), as the chord's handlers do; a newer sync's "syncing" is left alone. The
      sync's own log is closed either way.
    * Every product runs in a SAVEPOINT of its own (ProductSyncHandler.sync_all_products,
      OQ4); the store products the sync skipped are counted in its log's error_details, and
      returned as "skipped".
    * A failure is recorded on a rolled-back session (a failed flush leaves the session
      unusable until then: the recording raised, was ignored, and the orchestrator's handler
      recorded the failure, with the exception's text) and returned as {"success": False, ...}.
      What the merchant reads is the sync's own text or a fixed one (_public_failure_text); the
      exception's text is only logged. Only when the recording itself fails is the exception
      re-raised, for the orchestrator's handler and SyncBaseTask's hooks to record.

    2026-12-14: a token that cannot be used (the handler's CredentialsInvalidError: it cannot
    be decrypted, or Shopify refused to refresh it) is recorded as the orchestrator records
    invalid credentials (_record_invalid_credentials): the integration ERROR, asking for a
    reconnect, and {"success": False, "requires_reconnect": True, ...}.
    """
    from datetime import UTC, datetime

    from models.integration import Integration
    from services.integration.handlers.product_sync_handler import ProductSyncHandler, SyncError, describe_skips
    from services.integration.repositories.link_repo import LinkRepository
    from services.integration.repositories.product_repo import ProductRepository

    try:
        product_repo = ProductRepository(db)
        link_repo = LinkRepository(db)
        handler = ProductSyncHandler(db, product_repo, link_repo, adopt_by_sku=adopt_by_sku)

        created, updated, deleted = await handler.sync_all_products(integration, sync_type="full")
        skipped = dict(handler.skipped)

        if await _is_newest_sync_log(db, integration_id, sync_log_id):
            integration.sync_status = "idle"
            integration.last_sync_at = datetime.now(UTC)
            integration.products_synced = created + updated
            integration.error_message = None
        else:
            logger.warning(
                "single-pass sync complete after a newer sync started — closing its own log only",
                integration_id=integration_id,
                sync_log_id=sync_log_id,
            )

        # AP-005 BUG 303.01: close the sync log on success.
        await _close_open_sync_log(
            db,
            integration_id,
            success=True,
            created=created,
            updated=updated,
            deleted=deleted,
            error_details=describe_skips(skipped),
            sync_log_id=sync_log_id,
        )
        await db.commit()

        result_dict = {
            "success": True,
            "mode": "single_pass",
            "integration_id": integration_id,
            "created": created,
            "updated": updated,
            "deleted": deleted,
            "skipped": skipped,
        }
        logger.info("sync_integration_products (single-pass) complete", **result_dict)
        return result_dict

    except Exception as exc:
        message = _public_failure_text(exc)
        logger.error(
            "sync_integration_products (single-pass) failed",
            integration_id=integration_id,
            error_type=type(exc).__name__,
            error=str(exc),
            exc_info=not isinstance(exc, SyncError | CredentialsInvalidError),
        )
        try:
            await db.rollback()
            if isinstance(exc, CredentialsInvalidError):
                result = await _record_invalid_credentials(db, integration_id, sync_log_id)
                await db.commit()
                return {**result, "mode": "single_pass"}
            if await _is_newest_sync_log(db, integration_id, sync_log_id):
                stmt = select(Integration).where(Integration.id == UUID(integration_id))
                result = await db.execute(stmt)
                integration_row = result.scalars().first()
                if integration_row:
                    integration_row.sync_status = "error"
                    integration_row.error_message = message[:500]
            else:
                logger.warning(
                    "single-pass sync failed after a newer sync started — closing its own log only",
                    integration_id=integration_id,
                    sync_log_id=sync_log_id,
                )
            # AP-005 BUG 303.01: close the sync log on failure.
            await _close_open_sync_log(
                db,
                integration_id,
                success=False,
                error_details=message,
                sync_log_id=sync_log_id,
            )
            await db.commit()
        except Exception:
            logger.exception(
                "sync_integration_products (single-pass): the failure could not be recorded",
                integration_id=integration_id,
            )
            raise exc from None
        return {"success": False, "mode": "single_pass", "integration_id": integration_id, "error": message}
