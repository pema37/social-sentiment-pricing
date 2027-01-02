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
      (mark_sync_failed) still recorded the chord error's text until 2026-12-21 (BUG-577, below).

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

  2026-12-21 (sync-b):
    * BUG-577: the chord's failure path records fixed texts. mark_sync_failed stores
      SYNC_FAILED_MESSAGE in integration.error_message and "Chord error: <type>" in the log's
      error_details, and logs the type only; the errback queues _public_failure_text(exc), not
      str(exc). The chord error's text (a chunk's exception: SQL and its parameters, a store's
      answer) reached the merchant through GET /integrations, the sync status and the sync logs.
    * Decided: a sync that saved no product while at least one could not be saved ends as
      failed, with NOTHING_SAVED_MESSAGE, and unlinks nothing (the handler stops before its
      unlinking; the chord's body applies the same rule to the chunks' totals). Skips of the
      other kinds alone (a SKU conflict) keep it a success. It ended "idle" with 0 products.
    * Decided: a successful sync moves an integration in ERROR back to ACTIVE, only from ERROR
      (_reactivate_after_success). It cleared the error text and left the status, so the store
      showed neither a reason nor its reconnect button, and price pushes, which take ACTIVE
      stores only, skipped it until the health poll found it healthy.
    * TokenRefreshUnavailableError (the expired Shopify token could not be refreshed just now:
      transient) gets a text of its own, TOKEN_REFRESH_UNAVAILABLE_MESSAGE.
    * The cursor enumeration's failure is logged by its reason and the pages read, not its text.
    * The single pass catches the CredentialsInvalidError class it imports with the handler, the
      class the handler raises. In the application the module-level one is the same class; test
      files that unload services.* after they run, but not this module, made them differ.

  2026-12-23 (after the review of sync-b):
    * A successful sync clears the error text in the database, with the status: a text written
      while the single pass ran (it holds the integration as it was loaded) stayed beside
      ACTIVE. A store whose token was taken out of use meanwhile keeps its status and its text
      (_reactivate_after_success).
    * A chunked sync that saved nothing leaves products_synced as it was, as the single pass
      does; it set 0.

  2026-12-23 (sync-c):
    * A chunk whose page the store refuses for its credentials (HTTP 401) ends as the single
      pass does, by the handler's rule for a failed fetch (_raise_fetch_failure): the
      integration ERROR with CREDENTIALS_INVALID_RECONNECT_REQUIRED, no retry, a failed chunk
      for the chord. It raised RuntimeError with the store client's text, was retried three
      times, and the chord ended with SYNC_FAILED_MESSAGE, the store ACTIVE. Any other failed
      fetch is retried as before, with the handler's fixed text.
    * The listing of the store's pages refused with HTTP 401 ends the sync in that state too;
      it ended with CURSOR_ENUMERATION_FAILED_MESSAGE ("... Try again later.").
    * The reconnect state is written in one place, _ask_for_a_reconnect, on the row as it is by
      then. A store that was paused, disconnected or uninstalled while the sync ran keeps that
      state; ERROR ended it. A store that was given another token meanwhile (a reconnect, the
      hourly token migration) is not asked to reconnect: the refusal was the old token's. The
      chunk is retried with the new one; the token check, the listing and the single pass end
      the sync as failed.
    * The chord's end keeps it. Its failure path wrote SYNC_FAILED_MESSAGE over the reconnect
      text of a refused chunk; its body reset products_synced to 0 for a sync whose chunks were
      all refused. The body also names the refusal in the sync's log.

  2026-12-23 (after the review of sync-c):
    * A chunk whose fetch fails for another reason is not retried either while the store asks for
      a reconnect for the token it used (_was_refused_meanwhile). The client's circuit breaker
      counts a refusal as a failure: after five in one worker process it answered the process's
      next chunks as it does for an outage. They were retried, and with nine refused pages the
      chord failed after nine minutes.
    * A reconnect asked for before the sync is taken back once the store has taken its token
      (take_back_an_earlier_reconnect). It would pass for a refusal of this sync, and it outlived a
      chord that failed for any other reason.
    * The health check's two texts for a refused token count as the reconnect state
      (RECONNECT_TEXTS): the chord's failure path wrote SYNC_FAILED_MESSAGE over them.
    * After a refused chunk the chord's body writes the reconnect text again when the store is
      still in ERROR: a health check that cannot reach the store writes that over it. A store that
      is ACTIVE again by then (reconnected, or paused and resumed) reads FETCH_FAILED_MESSAGE; it
      had sync_status "error" without a reason.

  2026-12-23, what the store no longer has:
    * BUG-655: a chunked sync unlinks it too. The listing of the pages names every product of the
      store, and each chunk the variants its products lost. The chord's body turns their links off,
      once every chunk has stored its products, by the one-pass sync's rules (unlink_gone).
    * BUG-574: confirm_missing, the merchant's word that so many linked products are gone
      (ProductSyncHandler.sync_all_products). A chunked sync unlinks those before its chunks, which
      then link the new items in their place.

  2026-12-24, a store that gives no answer:
    * When the token check gets none (_gave_no_answer), such as while the store's circuit breaker is
      open, the sync ends with the single pass's text for a failed fetch, not SYNC_FAILED_MESSAGE.
    * A text that asks for a reconnect stays when a sync fails, whatever the failure, as it does at the
      chord's end: written over it, the failure's text left the store's card with its reconnect button,
      but no longer said that the store had refused its credentials. One from before the store took its
      credentials does not stay: at the token check, for the list of its pages, or for whatever the
      single pass asked (take_back_an_earlier_reconnect).

  2026-12-29, a store that is no longer synced (BUG-1128):
    * A store that was paused, disconnected or uninstalled while its sync ran keeps its text, whatever
      the sync failed for (is_still_synced): only the token's refusal looked at the status.

  2026-12-30, a reconnect asked for while a sync runs:
    * Each page a chunk gets takes it back, as in the single pass: it outlived a chord that failed for
      another reason. After a refused chunk and a page the store gave later on, the sync ends as failed,
      with FETCH_FAILED_MESSAGE and the store ACTIVE.
    * So one that is there when a sync has succeeded is newer than the store's last answer, and stays
      (_reactivate_after_success).
    * The single pass asks for one only when the token it used is still the store's
      (ProductSyncHandler.stored_token). It compared the row as read again on the way: keys saved while
      it ran were taken for the refused ones.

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
import httpx
from celery import chord, group
from celery.exceptions import SoftTimeLimitExceeded
from sqlmodel import select

from core.encryption import decrypt_token
from core.logging import get_logger
from services.integration.circuit_breaker import CircuitOpenError
from services.integration.exceptions import RECONNECT_TEXTS, CredentialsInvalidError, RateLimitedError
from services.integration.shopify_auth import NO_TOKEN_VALUES, holds_token
from services.integration.stored_credentials import (
    asks_for_a_reconnect,
    credential_reader,
    is_still_synced,
    take_back_an_earlier_reconnect,
)
from services.integration.token_manager import TokenRefreshUnavailableError, get_access_token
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
# get_access_token's TokenRefreshUnavailableError: the expired Shopify token could not be refreshed
# just now. Transient (the refresh token is kept), so no reconnect is asked for (2026-12-21).
TOKEN_REFRESH_UNAVAILABLE_MESSAGE = "The store's access could not be renewed just now. Try again in a few minutes."


def _gave_no_answer(exc: BaseException) -> bool:
    """Whether the orchestrator's token check failed without an answer about the token, so that a sync some
    minutes later can work: the store's circuit breaker is open in this process (five calls have just
    failed, so none is made), or it could not be reached, was busy or broken. Any other HTTP status is an
    answer that waiting does not change: a frozen or locked shop, one that is gone.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status in (408, 429) or status >= 500
    return isinstance(exc, CircuitOpenError | RateLimitedError | httpx.RequestError)


def _public_failure_text(exc: BaseException) -> str:
    """What the merchant reads of a sync that ended with `exc`.

    The sync's own texts: the handler's SyncError (written for the merchant: a mass unlink
    refused, a store that kept answering the same page, a failed fetch, nothing saved), the
    credential error's code, the soft time limit, a token refresh that could not be made just
    now (TOKEN_REFRESH_UNAVAILABLE_MESSAGE, 2026-12-21), and for a token check without an answer
    (_gave_no_answer) the handler's text for a failed fetch. Anything else gets SYNC_FAILED_MESSAGE:
    an exception's text can carry SQL and its parameters, hosts, URLs or a store's answer. The log
    names its type.
    """
    if isinstance(exc, asyncio.CancelledError | SoftTimeLimitExceeded):
        return SOFT_TIME_LIMIT_MESSAGE
    if isinstance(exc, CredentialsInvalidError):
        return CredentialsInvalidError.DEFAULT_MESSAGE
    if isinstance(exc, TokenRefreshUnavailableError):
        return TOKEN_REFRESH_UNAVAILABLE_MESSAGE
    try:
        from services.integration.handlers.product_sync_handler import FETCH_FAILED_MESSAGE, SyncError
    except Exception:  # the handler does not import: no text of the sync's own to show
        return SYNC_FAILED_MESSAGE
    if _gave_no_answer(exc):
        return FETCH_FAILED_MESSAGE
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
                # Locked, as in _mark_sync_complete: the text depends on what the store says by now
                stmt = select(Integration).where(Integration.id == UUID(integration_id)).with_for_update(key_share=True)
                result = await db.execute(stmt)
                integration = result.scalars().first()
                if integration and integration.sync_status == "syncing":
                    if await _is_newest_sync_log(db, integration_id, sync_log_id):
                        integration.sync_status = "error"
                        if is_still_synced(integration) and not asks_for_a_reconnect(integration):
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
                error_type=type(e).__name__,
            )

    def on_failure(self, exc, task_id, args, kwargs, einfo):
        """Layer 1: fires on any unhandled exception from the task.

        The merchant reads what it records: a fixed text (_public_failure_text), not the
        exception's (2026-12-11, round 2b).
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
            error_type=type(exc).__name__,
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


async def _reactivate_after_success(db, integration_id: str) -> None:
    """A store that a sync has just synced works: no error text, and ACTIVE if it was in ERROR. Caller commits.

    Decided 2026-12-21 (sync-b): the success paths cleared error_message and left the status
    ERROR, so the store showed neither a reason nor its reconnect button, and price pushes and
    the price verification, which take ACTIVE stores only, skipped it until the health poll
    found it healthy. Only from ERROR: a status the merchant chose (PAUSED, DISCONNECTED) is
    never changed, also one set while the sync ran.

    Text and status are written here, in the database, and not on the loaded row (the text
    since 2026-12-23): the single pass holds the integration as the orchestrator loaded it.
    Clearing the text on that object wrote nothing when it was loaded without one, so a text
    that came while the sync ran (the health poll's, recover_stuck_syncs') stayed beside ACTIVE.

    An integration whose token was taken out of use while the sync ran (NO_TOKEN_VALUES: the
    token migration, an app uninstall, a connection that failed) keeps its status and the text
    that says why. The sync used the token it had read before; the store has none now.

    So does one that asks for a reconnect: the store has given no answer since it was asked for
    (take_back_an_earlier_reconnect).

    The caller calls this only for its own successful sync while that sync is still the
    integration's newest.
    """
    from sqlalchemy import or_, update

    from models.integration import Integration, IntegrationStatus

    works = (
        update(Integration)
        .where(
            Integration.id == UUID(integration_id),
            Integration.access_token_encrypted.not_in(list(NO_TOKEN_VALUES)),
            or_(
                Integration.status != IntegrationStatus.ERROR,
                Integration.error_message.is_(None),
                Integration.error_message.not_in(RECONNECT_TEXTS),
            ),
        )
        .execution_options(synchronize_session=False)
    )
    await db.execute(works.values(error_message=None))
    result = await db.execute(
        works.where(Integration.status == IntegrationStatus.ERROR).values(status=IntegrationStatus.ACTIVE)
    )
    if result.rowcount:
        logger.info("sync succeeded: the integration was in ERROR and is ACTIVE again", integration_id=integration_id)


async def _record_sync_failure(
    db,
    integration_id: str,
    sync_log_id: str | None,
    error_message: str,
    error_details: str,
    keeps_a_reconnect: bool = True,
) -> None:
    """Record a sync the orchestrator could not run to its chord or single pass. Caller commits.

    Only while the integration is "syncing": otherwise the sync recorded its outcome itself,
    or never set the status (a sync queued without trigger_sync). Then the integration gets
    sync_status "error" and `error_message` only while the sync's own log is still its newest
    (2026-12-11, round 2b): a newer sync's "syncing" is left alone. The sync's log is closed as
    failed either way, with `error_details`.

    keeps_a_reconnect: a text that asks for a reconnect stays, and only the log says what failed.
    So does the text of a store that is no longer synced (is_still_synced).
    """
    from models.integration import Integration

    # Locked, as in _mark_sync_complete, and read again though the caller's session may hold the store
    # already: the text depends on what the store says by now
    integration = await db.get(
        Integration, UUID(integration_id), populate_existing=True, with_for_update={"key_share": True}
    )
    if not integration or integration.sync_status != "syncing":
        return
    if await _is_newest_sync_log(db, integration_id, sync_log_id):
        integration.sync_status = "error"
        if is_still_synced(integration) and not (keeps_a_reconnect and asks_for_a_reconnect(integration)):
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
    Any other ValueError of that call stays one (2026-12-29, BUG-012): a store address that is no
    shop says nothing about the token.
    """
    return await get_access_token(db, integration, decrypt=credential_reader(integration, decrypt_token))


async def _ask_for_a_reconnect(db, integration_id: str, refused_token: bytes) -> bool:
    """Write the reconnect state: status ERROR, CREDENTIALS_INVALID_RECONNECT_REQUIRED. Caller commits.

    Two rules since 2026-12-23 (sync-c), for what others wrote while the sync ran:
    * `refused_token` is the stored token a call was refused with. When the store holds another one
      by now, nothing is written and False is returned: a reconnect, or the hourly token migration
      (whose exchange ends the old token at once), replaced it, and the refusal says nothing about
      the new one.
    * Only an ACTIVE or ERROR store, the ones a sync takes, is moved, as in token_manager. One that
      was paused, disconnected or uninstalled keeps that state and its text: ERROR would end the
      merchant's pause, and link a disconnected store again, which still holds its token (BUG-816).

    So the row is read again (populate_existing: a session keeps it as first loaded, also through a
    rollback when no transaction is open) and stays locked until the caller's commit. key_share
    makes that FOR NO KEY UPDATE, an UPDATE's own lock: it does not wait for the links that other
    chunks are inserting.
    """
    from models.integration import Integration, IntegrationStatus

    integration = await db.get(
        Integration, UUID(integration_id), populate_existing=True, with_for_update={"key_share": True}
    )
    if integration is None:
        return True
    if holds_token(integration) and integration.access_token_encrypted != refused_token:
        return False
    if integration.status in (IntegrationStatus.ACTIVE, IntegrationStatus.ERROR):
        integration.status = IntegrationStatus.ERROR
        integration.error_message = CredentialsInvalidError.DEFAULT_MESSAGE
    return True


async def _was_refused_meanwhile(db, integration) -> bool:
    """Whether the store asks for a reconnect by now, for the token this chunk used (the one on `integration`).

    For a chunk whose page could not be fetched (2026-12-23, sync-c). A refusal counts as a failure
    of the store in its circuit breaker, one per worker process: after five, the client answers the
    process's next chunks as it does for an outage, without a request. A retry could only be refused
    too. The state is this sync's: the orchestrator has taken an earlier one back
    (take_back_an_earlier_reconnect).

    Reads the row as it is by now; `integration` stays as the chunk loaded it. When it cannot be
    read, False: the chunk is retried, as for any other failed fetch.
    """
    from models.integration import Integration

    columns = select(Integration.status, Integration.error_message, Integration.access_token_encrypted)
    try:
        now = (await db.execute(columns.where(Integration.id == integration.id))).first()
    except Exception as exc:
        logger.warning(
            "sync_chunk: the store could not be read again after a failed fetch",
            integration_id=str(integration.id),
            error_type=type(exc).__name__,
        )
        return False
    return (
        now is not None
        and asks_for_a_reconnect(now)
        and now.access_token_encrypted == integration.access_token_encrypted
    )


async def _record_invalid_credentials(
    db, integration_id: str, sync_log_id: str | None, refused_token: bytes
) -> dict | None:
    """Record a sync that stopped on invalid credentials, and return the task's result. Caller commits.

    The integration: status ERROR and error_message CREDENTIALS_INVALID_RECONNECT_REQUIRED, the
    reconnect state the integrations page offers a reconnect for (_ask_for_a_reconnect), and
    sync_status "idle" while the sync's own log is still the newest (2026-12-11, round 2b): a
    newer sync meets the same credentials and records them itself. The sync's log is closed as
    failed.

    None, with nothing recorded, when the store holds another token than `refused_token` by now.
    """
    from models.integration import Integration

    if not await _ask_for_a_reconnect(db, integration_id, refused_token):
        return None
    integration = await db.get(Integration, UUID(integration_id))  # as just read
    if integration:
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


async def _stop_on_invalid_credentials(
    session_maker, integration_id: str, sync_log_id: str | None, refused_token: bytes
) -> dict | None:
    """The orchestrator's end for a token that cannot be used: recorded, no chunk sent, nothing unlinked.

    None, with nothing recorded, when the store holds another token than `refused_token` by now.
    """
    async with session_maker() as db:
        result = await _record_invalid_credentials(db, integration_id, sync_log_id, refused_token)
        await db.commit()
    if result is not None:
        logger.warning(
            "sync orchestrator: token invalid — marking ERROR, skipping chord dispatch",
            integration_id=integration_id,
        )
    return result


async def _stop_at_the_token_check(
    session_maker, integration_id: str, sync_log_id: str | None, refused_token: bytes
) -> dict:
    """The orchestrator's end for a token it could not use, before the store's pages are listed.

    The reconnect state (_stop_on_invalid_credentials). When the store holds another token by now (a
    reconnect, the hourly token migration), a failed sync instead, with the single pass's text for the
    same case: FETCH_FAILED_MESSAGE, "... Try again in a few minutes." (2026-12-23, sync-c).
    """
    stopped = await _stop_on_invalid_credentials(session_maker, integration_id, sync_log_id, refused_token)
    if stopped is not None:
        return stopped

    from services.integration.handlers.product_sync_handler import FETCH_FAILED_MESSAGE

    logger.warning(
        "sync orchestrator: the store was given another token meanwhile — nothing synced",
        integration_id=integration_id,
    )
    async with session_maker() as db:
        await _record_sync_failure(
            db,
            integration_id,
            sync_log_id,
            error_message=FETCH_FAILED_MESSAGE,
            error_details=FETCH_FAILED_MESSAGE,
            keeps_a_reconnect=False,  # it was asked for with the refused token
        )
        await db.commit()
    return {"success": False, "error": FETCH_FAILED_MESSAGE, "integration_id": integration_id}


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
    confirm_missing: int | None = None,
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

    confirm_missing (BUG-574): see ProductSyncHandler.sync_all_products.
    """
    result = run_async(
        _orchestrate_sync(
            self,
            integration_id,
            user_id,
            sync_log_id,
            adopt_by_sku=adopt_by_sku,
            confirm_missing=confirm_missing,
        )
    )
    # A sync in chunks ends in sync_integration_products_complete
    if result.get("success") and result.get("mode") == "single_pass":
        _queue_the_costs(integration_id)
    return result


async def _orchestrate_sync(
    task_self,
    integration_id: str,
    user_id: str,
    sync_log_id: str | None = None,
    adopt_by_sku: bool = False,
    confirm_missing: int | None = None,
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
            confirm_missing=confirm_missing,
        )
    except (Exception, asyncio.CancelledError) as exc:
        # CancelledError: the soft time limit cut the sync off while it waited (on the store,
        # on Postgres); run_async cancels the coroutine before SoftTimeLimitExceeded reaches
        # Celery (fixed 2026-12-11: the log stayed open and the status "syncing" until
        # recover_stuck_syncs). The cleanup below still runs: run_async gives it
        # CANCEL_GRACE_SECONDS before it cancels once more.
        # The merchant reads `message`: the sync's own text or a fixed one, never the
        # exception's (2026-12-11, round 2b).
        message = _public_failure_text(exc)
        logger.error(
            "sync orchestrator unhandled error — resetting sync_status",
            integration_id=integration_id,
            error_type=type(exc).__name__,
            error=message,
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
    confirm_missing: int | None = None,
) -> dict:
    from models.integration import Integration, IntegrationStatus
    from services.integration.replaced_products import is_replacing_products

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
                db,
                integration,
                integration_id,
                user_id,
                sync_log_id=sync_log_id,
                adopt_by_sku=adopt_by_sku,
                confirm_missing=confirm_missing,
            )

        store_url = integration.store_url
        # A token that cannot be decrypted, or that Shopify refused to refresh, ends the sync
        # as a token the store rejects does, below (2026-12-14): it used to reach
        # _orchestrate_sync's handler ("unexpected error", the integration left ACTIVE).
        try:
            access_token = await _access_token(db, integration)
        except CredentialsInvalidError:
            access_token = None
        # The stored form of `access_token`: get_access_token leaves a refreshed pair on the row
        stored_token = integration.access_token_encrypted

    if access_token is None:
        return await _stop_at_the_token_check(session_maker, integration_id, sync_log_id, stored_token)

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
        return await _stop_at_the_token_check(session_maker, integration_id, sync_log_id, stored_token)

    async with session_maker() as db:
        await take_back_an_earlier_reconnect(db, UUID(integration_id), stored_token)

    # Every page's cursor, or an exception (BUG-467): a list cut short would sync part of the
    # store. ProductCursorEnumerationError is recorded here, with a text for the merchant; any
    # other exception reaches _orchestrate_sync's handler, which records it with a fixed one.
    # Either way the sync ends as failed: no chunk is sent and nothing is unlinked (OQ5,
    # 2026-12-11, round 2b).
    listed: set[str] = set()  # the id of every product of the store (BUG-655)
    skus: set[str] = set()  # and the SKU of each one's first variant (BUG-676)
    try:
        cursors = await shopify.fetch_product_cursors(
            store_url=store_url,
            access_token=access_token,
            page_size=CHUNK_SIZE,
            product_ids=listed,
            skus=skus,
        )
    except ProductCursorEnumerationError as exc:
        # HTTP 401 for a page, although the store took the token for the check above: the same end
        # as there (2026-12-23, sync-c). Its reason is "http_error", like a 502's; the status is on
        # the client's error it was raised from. When the store holds another token by now, the
        # sync ends as before, below: "Try again later" is then the right advice.
        if getattr(getattr(exc.__cause__, "response", None), "status_code", None) == 401:
            stopped = await _stop_on_invalid_credentials(session_maker, integration_id, sync_log_id, stored_token)
            if stopped is not None:
                return stopped
        reason = getattr(exc, "reason", "") or ""
        message = (
            TOO_MANY_PAGES_MESSAGE
            if reason == ProductCursorEnumerationError.TOO_MANY_PAGES
            else CURSOR_ENUMERATION_FAILED_MESSAGE
        )
        # The reason and the pages read, not the error's text (2026-12-21): it can quote the
        # store's answer (a GraphQL error's messages).
        logger.warning(
            "sync orchestrator: the store's product pages could not be listed — nothing synced, nothing unlinked",
            integration_id=integration_id,
            reason=reason,
            pages_read=getattr(exc, "pages_read", None),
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

    # Again, for one asked for while the pages were listed: from here on the state is the chunks', and an
    # older one would pass for a refusal of theirs (_was_refused_meanwhile)
    async with session_maker() as db:
        await take_back_an_earlier_reconnect(db, UUID(integration_id), stored_token)

    if len(cursors) <= 1:
        async with session_maker() as db:
            stmt = select(Integration).where(Integration.id == UUID(integration_id))
            result = await db.execute(stmt)
            integration = result.scalars().first()
            return await _sync_single_pass(
                db,
                integration,
                integration_id,
                user_id,
                sync_log_id=sync_log_id,
                adopt_by_sku=adopt_by_sku,
                confirm_missing=confirm_missing,
            )

    # adopt_by_sku only when asked: a routine sync's chunks are sent as before, which a worker
    # still running the code from before the argument existed takes too.
    chunk_options: dict[str, bool | list[str]] = {"adopt_by_sku": True} if adopt_by_sku else {}

    # What the chord's body needs to unlink what is gone (BUG-655), sent only when there is something
    body_options: dict[str, list[str] | int] = {} if confirm_missing is None else {"confirm_missing": confirm_missing}
    async with session_maker() as db:
        missing = await _linked_products_not_listed(db, integration_id, listed)
        unlinked = 0
        if missing and confirm_missing is not None:
            # On the merchant's word they go first: the chunks link the new items in their place. More
            # than the merchant said by now: nothing here, and the body refuses with the new number.
            unlinked, _refusal = await _unlink_gone(
                db, integration_id, sync_log_id, missing, [], confirm_missing=confirm_missing
            )
        # Begun just now, or by a sync that did not end (2026-12-24)
        replacing = await is_replacing_products(db, UUID(integration_id))
    if unlinked:
        # What is left of the merchant's number; for more than that the body goes by the usual rule
        # (_refuse_too_many)
        body_options |= {"already_unlinked": unlinked, "confirm_missing": max(confirm_missing - unlinked, 0)}
    elif missing:
        body_options["missing_products"] = missing
    if replacing:
        chunk_options["links_replacements"] = True
        body_options["links_replacements"] = True
    if chunk_options:
        # These chunks give an item the merchant's product with nearly its SKU, and none sees the whole store
        from services.integration.handlers.product_sync_handler import written_in_two_ways

        if in_two_ways := written_in_two_ways(skus):
            chunk_options["twin_skus"] = in_two_ways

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
        **body_options,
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


async def _linked_products_not_listed(db, integration_id: str, listed: set[str]) -> list[str]:
    """The store products that active links lead to and the store did not list. An empty list says nothing: none."""
    from models.integration import ProductIntegrationLink

    if not listed:
        return []
    stmt = (
        select(ProductIntegrationLink.external_product_id)
        .where(ProductIntegrationLink.integration_id == UUID(integration_id), ProductIntegrationLink.sync_enabled)
        .distinct()
    )
    return sorted(set((await db.execute(stmt)).scalars()) - listed)


async def _unlink_gone(
    db,
    integration_id: str,
    sync_log_id: str | None,
    product_ids: list[str],
    link_ids: list[str],
    *,
    confirm_missing: int | None,
) -> tuple[int, str | None]:
    """
    ProductSyncHandler.unlink_gone for a chunked sync: the number unlinked, and what it said when it
    refused (then nothing is). A link written since the sync's log was opened is not missing.
    """
    if not product_ids and not link_ids:
        return 0, None

    from models.integration import IntegrationSyncLog
    from services.integration.handlers.product_sync_handler import ProductSyncHandler, SyncError
    from services.integration.repositories.link_repo import LinkRepository
    from services.integration.repositories.product_repo import ProductRepository

    log = await db.get(IntegrationSyncLog, UUID(sync_log_id)) if sync_log_id else None
    handler = ProductSyncHandler(db, ProductRepository(db), LinkRepository(db))
    try:
        unlinked = await handler.unlink_gone(
            UUID(integration_id),
            set(product_ids),
            set(link_ids),
            since=log.started_at if log else None,
            confirm_missing=confirm_missing,
        )
    except SyncError as refusal:
        return 0, str(refusal)
    return unlinked, None


# ==============================================================================
# CHUNK WORKER
# ==============================================================================


class _ChunkRetry:
    """
    The chunk's task as _sync_chunk gets it: retry() queues the chunk again and keeps what Celery
    raises for that in `queued`.

    run_async holds the soft time limit back until _sync_chunk's next wait. One that comes while a
    failed chunk is being queued, or while its session closes after that, reaches the task instead
    of the Retry: queued a second time (BUG-829), the chunk would report to the chord twice.
    """

    def __init__(self, task):
        self._task = task
        self.queued = None

    def retry(self, **options):
        self.queued = self._task.retry(throw=False, **options)  # raises the error if no retry is left
        return self.queued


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
    links_replacements: bool = False,
    twin_skus: list[str] | None = None,
) -> dict:
    """Fetch and upsert one page of products starting at `cursor`.

    Not a SyncBaseTask (2026-12-11): a chunk leaves the integration's status to the chord's
    handlers, which know which sync it belongs to. Its own failure hooks set the status
    whatever sync was running by then, and a failed chunk reaches the chord's errback anyway.

    adopt_by_sku: see sync_integration_products; links_replacements and twin_skus: see
    ProductSyncHandler. The result's "skipped" counts the store products the chunk skipped, by reason
    (ProductSyncHandler.skipped), and "gone_links" names the links of variants they no longer have.
    """
    chunk = _ChunkRetry(self)
    try:
        return run_async(
            _sync_chunk(
                chunk,
                integration_id,
                user_id,
                cursor,
                limit,
                adopt_by_sku,
                links_replacements=links_replacements,
                twin_skus=twin_skus,
            )
        )
    except SoftTimeLimitExceeded as err:
        if chunk.queued is not None:
            raise chunk.queued from err  # it had failed by itself, and that retry is on its way
        # The chunk was waiting on the store or the database, and run_async has cancelled
        # and drained it, so the except clauses inside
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
    links_replacements: bool = False,
    twin_skus: list[str] | None = None,
) -> dict:
    from models.integration import Integration, IntegrationStatus
    from services.integration.handlers.product_sync_handler import (
        # The class the handler raises for a refused fetch; _access_token raises this module's own.
        # One class in the application, two after a test file that unloads services.* but not this
        # module (see _sync_single_pass), so the chunk catches both.
        CredentialsInvalidError as HandlerCredentialsInvalidError,
    )
    from services.integration.handlers.product_sync_handler import ProductSyncHandler, SyncError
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
                # The single pass's rule (2026-12-23, sync-c): refused credentials raise
                # CredentialsInvalidError, anything else SyncError with a fixed text, retried below.
                ProductSyncHandler._raise_fetch_failure(integration, sync_result.error)
            await take_back_an_earlier_reconnect(db, integration.id, integration.access_token_encrypted)

            product_repo = ProductRepository(db)
            link_repo = LinkRepository(db)
            handler = ProductSyncHandler(
                db,
                product_repo,
                link_repo,
                adopt_by_sku=adopt_by_sku,
                links_replacements=links_replacements,
                twin_skus=twin_skus or (),
            )

            created, updated, deleted = await handler.upsert_products(
                integration=integration,
                external_products=sync_result.products,
            )
            gone = await handler.links_of_missing_variants(integration, sync_result.products)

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
        except (CredentialsInvalidError, HandlerCredentialsInvalidError) as exc:
            # The token cannot be decrypted, Shopify refused to refresh it (2026-12-14), or the
            # store refused it for this page (HTTP 401; 2026-12-23, sync-c).
            refused_token = integration.access_token_encrypted  # before the rollback, which expires it
            await db.rollback()
            if not await _ask_for_a_reconnect(db, integration_id, refused_token):
                logger.warning(
                    "sync_chunk: the store was given another token meanwhile — retrying with it",
                    integration_id=integration_id,
                    cursor=cursor,
                )
                raise task_self.retry(exc=exc) from exc
            await db.commit()
            # No retry can help. The integration asks for a reconnect; the sync's status is the
            # chord's handlers' to set, and this chunk counts as failed there.
            logger.warning(
                "sync_chunk: the store's token cannot be used — not retrying",
                integration_id=integration_id,
                cursor=cursor,
            )
            return {"success": False, "cursor": cursor, "error": CredentialsInvalidError.DEFAULT_MESSAGE}
        except Exception as exc:
            logger.error(
                "sync_chunk failed",
                integration_id=integration_id,
                cursor=cursor,
                error_type=type(exc).__name__,
            )
            # SyncError: a failed fetch that was no refusal, such as the circuit breaker's "Service
            # temporarily unavailable" once five other chunks were refused (2026-12-23, sync-c)
            if isinstance(exc, SyncError) and await _was_refused_meanwhile(db, integration):
                logger.warning(
                    "sync_chunk: the store asks for a reconnect — not retrying",
                    integration_id=integration_id,
                    cursor=cursor,
                )
                return {"success": False, "cursor": cursor, "error": CredentialsInvalidError.DEFAULT_MESSAGE}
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
        logger.info("sync_chunk complete", **result_dict, gone_links=len(gone))
        # Turned off by the chord's body, with what else is gone, once every chunk has been stored
        return {**result_dict, "gone_links": [str(link.id) for link in gone]}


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
    missing_products: list[str] | None = None,
    already_unlinked: int = 0,
    confirm_missing: int | None = None,
    links_replacements: bool = False,
) -> dict:
    """
    Aggregate chunk results, unlink what the store no longer has, and mark integration as idle or error.

    missing_products: the linked products the store did not list. already_unlinked: how many links the
    orchestrator turned off on the merchant's word, and confirm_missing: how many more the merchant has
    said are gone. links_replacements: the chunks linked the new items in their place.
    """
    summary = run_async(
        _mark_sync_complete(
            chunk_results,
            integration_id,
            user_id,
            total_chunks,
            sync_log_id,
            missing_products=missing_products,
            already_unlinked=already_unlinked,
            confirm_missing=confirm_missing,
            links_replacements=links_replacements,
        )
    )
    if summary["success"]:
        _queue_the_costs(integration_id)
    return summary


async def _mark_sync_complete(
    chunk_results: list,
    integration_id: str,
    user_id: str,
    total_chunks: int,
    sync_log_id: str | None = None,
    *,
    missing_products: list[str] | None = None,
    already_unlinked: int = 0,
    confirm_missing: int | None = None,
    links_replacements: bool = False,
) -> dict:
    from datetime import UTC, datetime

    from models.integration import Integration, IntegrationStatus
    from services.integration.replaced_products import note_replacing_products

    safe_results = chunk_results or []
    total_created = sum(r.get("created", 0) for r in safe_results if r and r.get("success"))
    total_updated = sum(r.get("updated", 0) for r in safe_results if r and r.get("success"))
    total_deleted = already_unlinked + sum(r.get("deleted", 0) for r in safe_results if r and r.get("success"))
    sentinel_fails = [r for r in safe_results if not r or not r.get("success")]
    # The store products the chunks skipped, by reason (2026-12-11, round 2b)
    total_skipped: Counter[str] = Counter()
    for r in safe_results:
        if r and r.get("success"):
            total_skipped.update(r.get("skipped") or {})

    # The log's details: the chunks that failed, and what the chunks skipped. Decided 2026-12-21
    # (sync-b), as for the single pass: a sync that saved no product while at least one could not
    # be saved has failed, with NOTHING_SAVED_MESSAGE, and nothing is unlinked.
    # Skips of the other kinds alone keep it a success. With a failed chunk the totals are not
    # the store's, and the sync has failed anyway.
    details = [f"{len(sentinel_fails)} of {total_chunks} chunks failed"] if sentinel_fails else []
    refused = any(r and r.get("error") == CredentialsInvalidError.DEFAULT_MESSAGE for r in sentinel_fails)
    if refused:
        # What a one-pass sync's log says of the same refusal (2026-12-23, sync-c)
        details.append(f"({CredentialsInvalidError.DEFAULT_MESSAGE})")
    failure_text = None
    every_product_saved = True
    if total_skipped:
        from services.integration.handlers.product_sync_handler import (
            NOTHING_SAVED_MESSAGE,
            SKIP_NOT_SAVED,
            describe_skips,
        )

        every_product_saved = not total_skipped[SKIP_NOT_SAVED]
        if not sentinel_fails and total_created + total_updated == 0 and not every_product_saved:
            failure_text = NOTHING_SAVED_MESSAGE
            details.append(NOTHING_SAVED_MESSAGE)
        skips = describe_skips(total_skipped)
        if skips:
            details.append(skips)

    session_maker = get_task_session_maker()
    async with session_maker() as db:
        # What is gone is unlinked only by a sync that stored every page (BUG-655), as the single pass
        # does it. A newer sync finds it out for itself.
        if not sentinel_fails and failure_text is None and await _is_newest_sync_log(db, integration_id, sync_log_id):
            gone_links = [link_id for r in safe_results for link_id in r.get("gone_links") or []]
            unlinked, failure_text = await _unlink_gone(
                db, integration_id, sync_log_id, missing_products or [], gone_links, confirm_missing=confirm_missing
            )
            total_deleted += unlinked
            if failure_text:
                details.insert(0, failure_text)
        failed = bool(sentinel_fails) or failure_text is not None
        error_details = " ".join(details) or None

        if await _is_newest_sync_log(db, integration_id, sync_log_id):
            # Locked, as an UPDATE locks it: the text written below depends on the status by now
            stmt = select(Integration).where(Integration.id == UUID(integration_id)).with_for_update(key_share=True)
            result = await db.execute(stmt)
            integration = result.scalars().first()
            if integration:
                integration.sync_status = "error" if failed else "idle"
                if failure_text and is_still_synced(integration) and not asks_for_a_reconnect(integration):
                    integration.error_message = failure_text
                elif refused and integration.status == IntegrationStatus.ERROR:
                    # The refused chunk wrote the reconnect state itself (_sync_chunk). The code is
                    # written again over what came since: a health check that could not reach the
                    # store says that. A reconnect sets ACTIVE and stays, and so does a page the store
                    # gave after the refusal.
                    integration.error_message = CredentialsInvalidError.DEFAULT_MESSAGE
                elif failed and not integration.error_message and is_still_synced(integration):
                    # The store was reconnected, took its token again, or was paused and resumed, before the
                    # chord ended. A failed sync says so on the store: here with the single pass's text
                    # for the same case.
                    from services.integration.handlers.product_sync_handler import FETCH_FAILED_MESSAGE

                    integration.error_message = FETCH_FAILED_MESSAGE
                # A failed sync that saved nothing leaves the last sync's count, as the single pass does
                if not failed or total_created + total_updated:
                    integration.products_synced = total_created + total_updated
                if not failed:
                    integration.last_sync_at = datetime.now(UTC)
                    await _reactivate_after_success(db, integration_id)
                    if links_replacements and every_product_saved:
                        await note_replacing_products(db, integration.id, False)
        else:
            logger.warning(
                "sync complete after a newer sync started — closing its own log only",
                integration_id=integration_id,
                sync_log_id=sync_log_id,
            )

        # AP-005 BUG 303.01: close the sync log created by trigger_sync.
        await _close_open_sync_log(
            db,
            integration_id,
            success=not failed,
            created=total_created,
            updated=total_updated,
            deleted=total_deleted,
            error_details=error_details,
            sync_log_id=sync_log_id,
        )
        await db.commit()

    summary = {
        "success": not failed,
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
# AFTER A SYNC: WHAT THE PRODUCTS COST
# ==============================================================================


def _queue_the_costs(integration_id: str) -> None:
    """Queue fill_costs_from_store. The sync has ended well by now, so a queue that is down does not raise."""
    try:
        fill_costs_from_store.apply_async(args=[integration_id])
    except Exception as exc:
        logger.warning(
            "the products' costs were not asked for: the job could not be queued",
            integration_id=integration_id,
            error_type=type(exc).__name__,
        )


@celery_app.task(
    name="workers.tasks.sync_tasks.fill_costs_from_store",
    ignore_result=True,
    soft_time_limit=270,
    time_limit=300,
)
def fill_costs_from_store(integration_id: str) -> None:
    """After a sync: a product without a cost takes the one its store has noted (BUG-1171)."""
    run_async(_fill_costs_from_store(integration_id))


async def _fill_costs_from_store(integration_id: str) -> None:
    """
    What goes wrong here is no failure of the sync before it: the store's status and texts stay as they
    are, one line says why it ended, and the job after the next sync asks again.
    """
    from models.integration import Integration, IntegrationStatus
    from services.integration.shopify_orders import documented_error_codes
    from services.integration.store_costs import fill_missing_costs
    from services.integration.sync_service import SyncService

    session_maker = get_task_session_maker()
    async with session_maker() as db:
        integration = await db.get(Integration, UUID(integration_id))
        if integration is None or integration.status != IntegrationStatus.ACTIVE:
            return
        try:
            token = await _access_token(db, integration)
            service = SyncService.get_service(integration.platform)
            filled = await fill_missing_costs(db, integration, token, service)
        except SoftTimeLimitExceeded:
            raise
        except Exception as exc:
            logger.warning(
                "the products' costs could not be read from the store",
                integration_id=integration_id,
                error_type=type(exc).__name__,
                shopify_codes=documented_error_codes(exc) if hasattr(exc, "codes") else None,
            )
        else:
            logger.info("the products' costs were read from the store", integration_id=integration_id, filled=filled)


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

    It queues a fixed text, _public_failure_text(exc), not the chord error's own (2026-12-21,
    BUG-577): a ChordError's text is "Dependency <id> raised <the chunk's exception>", which can
    carry SQL and its parameters or a store's answer, and it travelled through the broker.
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
            "error_message": _public_failure_text(exc),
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
    """Record a failed chord: its sync log closed as failed, the integration's status "error".

    `error_message` is neither stored nor logged (2026-12-21, BUG-577): the errback sends a fixed
    text now, and a task queued before carries the chord error's own. It stays a parameter for
    those tasks.
    """
    run_async(_handle_sync_error(integration_id, user_id, error_type, error_message, sync_log_id, chord_id))


async def _handle_sync_error(
    integration_id: str,
    user_id: str,
    error_type: str,
    error_message: str,
    sync_log_id: str | None = None,
    chord_id: str | None = None,
) -> None:
    """Record a failed chord in a worker process (mark_sync_failed). Commits.

    What the merchant reads is fixed (2026-12-21, BUG-577): SYNC_FAILED_MESSAGE in
    integration.error_message, "Chord error: <error_type>" in the log's error_details, which
    GET /integrations, the sync status and the sync logs return. Both carried the chord error's
    text ("Dependency <id> raised <the chunk's exception>": SQL and its parameters, a store's
    answer). The log line names the type only; `error_message` is not used (mark_sync_failed).

    A store in the reconnect state keeps its text (2026-12-23, sync-c): another chunk of the
    chord was refused for the store's credentials, or the health check met the refused token, and
    SYNC_FAILED_MESSAGE ("Try again") would send the merchant to a sync that fails the same way.
    So does one that is no longer synced (is_still_synced).
    """
    from models.integration import Integration

    logger.error(
        "sync chord failed — marking the sync as failed",
        integration_id=integration_id,
        sync_log_id=sync_log_id,
        chord_id=chord_id,
        error_type=error_type,
    )

    session_maker = get_task_session_maker()
    async with session_maker() as db:
        if await _is_newest_sync_log(db, integration_id, sync_log_id):
            # Locked, as in _mark_sync_complete: the text depends on what the store says by now
            stmt = select(Integration).where(Integration.id == UUID(integration_id)).with_for_update(key_share=True)
            result = await db.execute(stmt)
            integration = result.scalars().first()
            if integration:
                integration.sync_status = "error"
                if is_still_synced(integration) and not asks_for_a_reconnect(integration):
                    integration.error_message = SYNC_FAILED_MESSAGE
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
            error_details=f"Chord error: {error_type}",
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
    confirm_missing: int | None = None,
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
      What the merchant reads is the sync's own text or a fixed one (_public_failure_text).
      Only when the recording itself fails is the exception re-raised, for the orchestrator's
      handler and SyncBaseTask's hooks to record.

    2026-12-14: a token that cannot be used (the handler's CredentialsInvalidError: it cannot
    be decrypted, or Shopify refused to refresh it) is recorded as the orchestrator records
    invalid credentials (_record_invalid_credentials): the integration ERROR, asking for a
    reconnect, and {"success": False, "requires_reconnect": True, ...}.

    2026-12-21 (sync-b):
    * A success moves an integration in ERROR back to ACTIVE and clears its error text, both in
      the database: `integration` is the row as the orchestrator loaded it
      (_reactivate_after_success).
    * A sync that saved no product while at least one could not be saved fails: the handler
      raises SyncError(NOTHING_SAVED_MESSAGE) before it unlinks anything.
    * A failed sync's log also says what the handler skipped before the failure.
    * CredentialsInvalidError is the class imported with the handler, the one it raises.

    2026-12-23 (sync-c): a store that was given another token while the sync ran is not asked to
    reconnect for the old one's refusal; the sync ends with FETCH_FAILED_MESSAGE.

    A failure leaves a text that asks for a reconnect: the store has given no answer since it was
    written (take_back_an_earlier_reconnect).
    """
    from datetime import UTC, datetime

    from models.integration import Integration
    from services.integration.handlers.product_sync_handler import (
        FETCH_FAILED_MESSAGE,
        # The class the handler raises. In the application it is this module's own
        # CredentialsInvalidError; a test file that unloads services.* but not this module
        # leaves this module holding another copy of the class (2026-12-21).
        CredentialsInvalidError,
        ProductSyncHandler,
        SyncError,
        describe_skips,
    )
    from services.integration.repositories.link_repo import LinkRepository
    from services.integration.repositories.product_repo import ProductRepository

    handler = None
    try:
        product_repo = ProductRepository(db)
        link_repo = LinkRepository(db)
        handler = ProductSyncHandler(db, product_repo, link_repo, adopt_by_sku=adopt_by_sku)

        created, updated, deleted = await handler.sync_all_products(
            integration, sync_type="full", confirm_missing=confirm_missing
        )
        skipped = dict(handler.skipped)

        if await _is_newest_sync_log(db, integration_id, sync_log_id):
            integration.sync_status = "idle"
            integration.last_sync_at = datetime.now(UTC)
            integration.products_synced = created + updated
            await _reactivate_after_success(db, integration_id)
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
            error=message,
            exc_info=not isinstance(exc, SyncError | CredentialsInvalidError),
        )
        try:
            refused = isinstance(exc, CredentialsInvalidError)
            # The handler's while it has one, not the row's by now; read before the rollback, which can expire it
            used_token = handler.stored_token if handler is not None else b""
            refused_token = (used_token or integration.access_token_encrypted) if refused else None
            await db.rollback()
            if refused:
                result = await _record_invalid_credentials(db, integration_id, sync_log_id, refused_token)
                if result is not None:
                    await db.commit()
                    return {**result, "mode": "single_pass"}
                # The store holds another token by now: a failed fetch, which a new sync can mend
                message = FETCH_FAILED_MESSAGE
            if await _is_newest_sync_log(db, integration_id, sync_log_id):
                # As it is by now, and locked: what is written depends on it (see _ask_for_a_reconnect)
                integration_row = await db.get(
                    Integration, UUID(integration_id), populate_existing=True, with_for_update={"key_share": True}
                )
                if integration_row:
                    integration_row.sync_status = "error"
                    if is_still_synced(integration_row) and (refused or not asks_for_a_reconnect(integration_row)):
                        integration_row.error_message = message[:500]
            else:
                logger.warning(
                    "single-pass sync failed after a newer sync started — closing its own log only",
                    integration_id=integration_id,
                    sync_log_id=sync_log_id,
                )
            # AP-005 BUG 303.01: close the sync log on failure, with what the handler skipped
            # before it (fixed texts, 2026-12-21: for a sync that saved nothing, why).
            skips = describe_skips(handler.skipped) if handler is not None else None
            await _close_open_sync_log(
                db,
                integration_id,
                success=False,
                error_details=f"{message} {skips}" if skips else message,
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
