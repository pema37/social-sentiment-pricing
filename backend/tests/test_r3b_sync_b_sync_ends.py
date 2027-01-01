"""
How a product sync ends (sync-b, 2026-12-21).

* The chord's failure path (BUG-577). When a chunk of the chord fails for good, mark_sync_failed
  stored the chord error's text ("Dependency ... raised ...": a chunk's exception, SQL with its
  parameters, a store's answer) in integration.error_message and the log's error_details, which
  GET /integrations, the sync status and the sync logs return. It now stores SYNC_FAILED_MESSAGE
  and "Chord error: <type>", and logs the type only; the errback queues a fixed text too.
* A sync that saved nothing (decided). When every store product was skipped as "could not be
  saved", the sync ended "idle", 0 products, its only trace a note in the log's error_details.
  A sync that saves no product while at least one could not be saved now ends as failed, with a
  fixed text, and unlinks nothing. Skips of the other kinds alone (a SKU conflict) keep it a
  success.
* A successful sync of a store in ERROR (decided). It cleared the error text and left the
  status ERROR: the card showed neither a reason nor its reconnect button, and price pushes skip
  a store that is not ACTIVE. Now it sets ACTIVE again, only from ERROR (a status the merchant
  chose is kept, also one set while the sync ran), with one INFO line.
* What was written while the sync ran (2026-12-23). The single pass holds the integration as the
  orchestrator loaded it: clearing the error text on that object wrote nothing when the text had
  come since, and the store ended ACTIVE with, for example, the health poll's text. A successful
  sync clears the text in the database, with the status. A store whose token was taken out of use
  meanwhile (the token migration, an app uninstall) keeps its status and the text that says why.
* A token refresh Shopify could not be asked for just now (TokenRefreshUnavailableError):
  transient, so a text of its own, and no reconnect.
* The cursor enumeration's failure is logged by its reason and the pages read, not its text.
* The single pass recognises the CredentialsInvalidError the handler raises, whatever copy of the
  class the task module holds (test files unload services.* after they run, not this module).

The fixtures are those of tests/test_r2b_sync_task_outcomes.py: SQLite in memory (aiosqlite) on
the worker loop, stand-ins for the store clients and celery.chord. They are imported from there,
so the tests' parameters of the same names are no redefinition. Nothing reaches a broker, a store
or Postgres.
"""

# ruff: noqa: F811

import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from celery.app.task import Context
from celery.exceptions import ChordError

from models.integration import EcommercePlatform, Integration, IntegrationStatus, IntegrationSyncLog
from tests.test_r2b_sync_task_outcomes import (  # noqa: F401  fixtures and helpers
    RecordedChord,
    database,
    handlers,
    orchestrate,
    schemas,
    shopify,
    single_pass,
    sync_tasks,
    tasks_use,
    unload_modules_imported_by_tests,
    woocommerce,
    woocommerce_item,
    worker_thread,
)

NOTHING_SAVED = "None of your store's products could be saved. Try again; contact support if it keeps happening."
NOT_RENEWED = "The store's access could not be renewed just now. Try again in a few minutes."
RECONNECT = "CREDENTIALS_INVALID_RECONNECT_REQUIRED"
UNREACHABLE = "Could not reach the store. Check the store URL."
RATE_LIMITED = "Shopify API rate limit hit. Will retry automatically."  # the health poll's
INTERRUPTED = "Sync was interrupted. Please try again."  # recover_stuck_syncs'
UNINSTALLED = "App was uninstalled by the merchant."  # the app/uninstalled webhook's
NOT_CONNECTED = "Could not finish connecting the store. Please try again."  # the OAuth callback's
# What a chord error says: the repr of a chunk's exception (here a database error with its SQL)
CHORD_TEXT = "Dependency 9f1c raised IntegrityError('INSERT INTO products (sku) VALUES (%s)', 'hunter2-SKU')"


def a_logger(sync_tasks, monkeypatch):
    """A fresh stand-in for the task module's logger (the module keeps the one of its first import)."""
    logger = MagicMock()
    monkeypatch.setattr(sync_tasks, "logger", logger)
    return logger


def everything_logged(logger) -> str:
    return " ".join(repr(call) for call in logger.mock_calls)


def back_to_active_lines(logger) -> list:
    return [call for call in logger.info.call_args_list if call.args and "ACTIVE again" in call.args[0]]


async def write(database, store, **columns):
    """Commit `columns` to the integration in a session of its own, as another process does."""
    async with database.sessions() as db:
        integration = await db.get(Integration, UUID(store.integration))
        for name, value in columns.items():
            setattr(integration, name, value)
        await db.commit()


def set_status(database, store, status, error_message=None):
    database.run(write(database, store, status=status, error_message=error_message))


def single_pass_while(sync_tasks, database, store, **written):
    """The single pass, holding the integration as it was before another process committed `written` to it."""

    async def run():
        async with database.sessions() as db:
            integration = await db.get(Integration, UUID(store.integration))
            await db.commit()  # expire_on_commit=False, as the tasks' sessions: it stays loaded as it was
            await write(database, store, **written)
            return await sync_tasks._sync_single_pass(
                db, integration, store.integration, store.user, sync_log_id=store.log
            )

    return database.run(run())


def state_of(database, store):
    """The integration's (status, error_message, sync_status), read from the database."""
    integration = database.get(Integration, store.integration)
    return integration.status, integration.error_message, integration.sync_status


def cannot_decrypt(_ciphertext):
    """decrypt_token for a token stored under another ENCRYPTION_KEY."""
    raise ValueError("Token decryption failed")


# =====================================================================
# BUG-577: the chord's failure path records fixed texts
# =====================================================================


class TestTheChordsFailurePath:
    def test_it_records_fixed_texts_and_logs_the_type_only(self, sync_tasks, database, tasks_use, monkeypatch):
        """A mark_sync_failed queued before 2026-12-21 still carries the chord error's text: none of it is kept."""
        store = database.a_store()
        tasks_use(database)
        logger = a_logger(sync_tasks, monkeypatch)

        database.run(
            sync_tasks._handle_sync_error(
                store.integration, store.user, "ChordError", CHORD_TEXT, sync_log_id=store.log, chord_id="chord-id"
            )
        )

        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.error_message) == ("error", sync_tasks.SYNC_FAILED_MESSAGE)
        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.error_details) == (False, "Chord error: ChordError")
        assert log.completed_at is not None
        assert "hunter2" not in everything_logged(logger)
        assert any(call.kwargs.get("error_type") == "ChordError" for call in logger.error.call_args_list)

    def test_a_chord_overtaken_by_a_newer_sync_closes_its_own_log_with_the_fixed_text(
        self, sync_tasks, database, tasks_use
    ):
        store = database.a_store(started_minutes_ago=20)
        newer_log = database.a_sync_log(store.integration)
        tasks_use(database)

        database.run(sync_tasks._handle_sync_error(store.integration, store.user, "ChordError", CHORD_TEXT, store.log))

        assert database.get(IntegrationSyncLog, store.log).error_details == "Chord error: ChordError"
        assert database.get(IntegrationSyncLog, newer_log).completed_at is None
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.error_message) == ("syncing", None)

    def test_the_errback_queues_a_fixed_text(self, sync_tasks, monkeypatch):
        queued = []
        monkeypatch.setattr(sync_tasks.mark_sync_failed, "apply_async", lambda *a, **kw: queued.append(kw))

        sync_tasks.sync_integration_products_error(
            Context(id="chord-body-id"),
            ChordError(CHORD_TEXT),
            None,
            integration_id=str(uuid4()),
            user_id=str(uuid4()),
            sync_log_id=str(uuid4()),
        )

        [options] = queued
        assert options["kwargs"]["error_message"] == sync_tasks.SYNC_FAILED_MESSAGE
        assert options["kwargs"]["error_type"] == "ChordError"
        assert "hunter2" not in repr(options)


# =====================================================================
# Decided: a sync that saved nothing has failed
# =====================================================================


class TestASyncThatSavedNothing:
    def test_a_single_pass_that_could_save_no_product_fails_and_unlinks_nothing(
        self, sync_tasks, database, tasks_use, woocommerce, schemas
    ):
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        database.run(write(database, store, products_synced=1))  # the last sync's count
        database.a_linked_product(store, "MUG-1", "7")  # gone from the store: a sync that succeeds unlinks it
        # The database fixture's trigger refuses a product named "Refused"
        woocommerce(
            woocommerce_item(schemas, "8", "R-1", title="Refused"),
            woocommerce_item(schemas, "9", "R-2", title="Refused"),
        )

        result = single_pass(sync_tasks, database, store)

        assert result == {
            "success": False,
            "mode": "single_pass",
            "integration_id": store.integration,
            "error": NOTHING_SAVED,
        }
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.error_message) == ("error", NOTHING_SAVED)
        assert (integration.last_sync_at, integration.products_synced) == (None, 1)
        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.products_created, log.products_updated) == (False, 0, 0)
        assert log.completed_at is not None
        assert log.error_details.startswith(NOTHING_SAVED)
        assert "could not be saved: 2" in log.error_details
        assert [link.sync_enabled for link in database.links(store.integration)] == [True]

    def test_a_single_pass_whose_skips_are_only_refusals_succeeds(
        self, sync_tasks, database, tasks_use, woocommerce, schemas
    ):
        """A SKU conflict is the merchant's to settle (link the two, or relink): the sync worked."""
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        database.a_product(store, "MUG-1")
        woocommerce(woocommerce_item(schemas, "7", "MUG-1", title="Mug"))

        result = single_pass(sync_tasks, database, store)

        assert (result["success"], result["created"], result["updated"]) == (True, 0, 0)
        assert result["skipped"] == {"sku_taken": 1}
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.error_message) == ("idle", None)
        assert database.get(IntegrationSyncLog, store.log).success is True

    def test_a_single_pass_that_updated_products_succeeds_although_one_was_not_saved(
        self, sync_tasks, database, tasks_use, woocommerce, schemas
    ):
        """The usual re-sync: every product is there already, so none is created."""
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        database.a_linked_product(store, "MUG-1", "7")
        woocommerce(
            woocommerce_item(schemas, "7", "MUG-1", title="Mug"),
            woocommerce_item(schemas, "8", "R-1", title="Refused"),
        )

        result = single_pass(sync_tasks, database, store)

        assert (result["success"], result["created"], result["updated"]) == (True, 0, 1)
        assert result["skipped"] == {"not_saved": 1}
        assert state_of(database, store) == (IntegrationStatus.ACTIVE, None, "idle")
        assert database.get(IntegrationSyncLog, store.log).success is True

    def test_a_chunked_sync_that_updated_products_succeeds_although_one_was_not_saved(
        self, sync_tasks, database, tasks_use
    ):
        store = database.a_store()
        tasks_use(database)

        summary = database.run(
            sync_tasks._mark_sync_complete(
                [
                    {"success": True, "created": 0, "updated": 100, "skipped": {}},
                    {"success": True, "created": 0, "updated": 6, "skipped": {"not_saved": 1}},
                ],
                store.integration,
                store.user,
                2,
                store.log,
            )
        )

        assert (summary["success"], summary["total_updated"], summary["total_skipped"]) == (True, 106, 1)
        assert state_of(database, store) == (IntegrationStatus.ACTIVE, None, "idle")
        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.error_details) == (True, "Skipped 1 store product. could not be saved: 1.")

    def test_a_failed_chunk_is_the_failure_the_sync_reports_also_when_nothing_was_saved(
        self, sync_tasks, database, tasks_use
    ):
        """The products of the failed chunk are not in the totals: "none could be saved" is not known."""
        store = database.a_store()
        set_status(database, store, IntegrationStatus.ERROR, RECONNECT)  # what the failed chunk recorded
        tasks_use(database)

        summary = database.run(
            sync_tasks._mark_sync_complete(
                [
                    {"success": True, "created": 0, "updated": 0, "skipped": {"not_saved": 2}},
                    {"success": False, "error": RECONNECT},
                ],
                store.integration,
                store.user,
                2,
                store.log,
            )
        )

        assert (summary["success"], summary["chunks_failed"]) == (False, 1)
        assert state_of(database, store) == (IntegrationStatus.ERROR, RECONNECT, "error")
        log = database.get(IntegrationSyncLog, store.log)
        assert log.success is False
        assert log.error_details.startswith("1 of 2 chunks failed")
        assert NOTHING_SAVED not in log.error_details

    def test_a_chunked_sync_that_saved_nothing_fails(self, sync_tasks, database, tasks_use):
        store = database.a_store()
        database.run(write(database, store, products_synced=120))  # the last sync's count
        tasks_use(database)

        summary = database.run(
            sync_tasks._mark_sync_complete(
                [
                    {"success": True, "created": 0, "updated": 0, "skipped": {"not_saved": 2}},
                    {"success": True, "created": 0, "updated": 0, "skipped": {"not_saved": 1, "sku_taken": 1}},
                ],
                store.integration,
                store.user,
                2,
                store.log,
            )
        )

        assert summary["success"] is False
        assert summary["total_skipped"] == 4
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.error_message) == ("error", NOTHING_SAVED)
        assert (integration.last_sync_at, integration.products_synced) == (None, 120)  # as the single pass
        log = database.get(IntegrationSyncLog, store.log)
        assert log.success is False and log.completed_at is not None
        assert log.error_details.startswith(NOTHING_SAVED)
        assert "Skipped 4 store products" in log.error_details

    def test_a_chunked_sync_whose_skips_are_only_refusals_succeeds(self, sync_tasks, database, tasks_use):
        store = database.a_store()
        tasks_use(database)

        summary = database.run(
            sync_tasks._mark_sync_complete(
                [{"success": True, "created": 0, "updated": 0, "skipped": {"sku_taken": 2}}],
                store.integration,
                store.user,
                1,
                store.log,
            )
        )

        assert summary["success"] is True
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.error_message) == ("idle", None)
        assert database.get(IntegrationSyncLog, store.log).success is True


# =====================================================================
# Decided: a successful sync moves a store in ERROR back to ACTIVE
# =====================================================================


class TestASuccessfulSyncOfAStoreInError:
    def test_the_single_pass_makes_it_active_again(
        self, sync_tasks, database, tasks_use, woocommerce, schemas, monkeypatch
    ):
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        set_status(database, store, IntegrationStatus.ERROR, UNREACHABLE)
        woocommerce(woocommerce_item(schemas, "1", "A-1"))
        logger = a_logger(sync_tasks, monkeypatch)

        result = single_pass(sync_tasks, database, store)

        assert result["success"] is True
        integration = database.get(Integration, store.integration)
        assert (integration.status, integration.error_message, integration.sync_status) == (
            IntegrationStatus.ACTIVE,
            None,
            "idle",
        )
        assert len(back_to_active_lines(logger)) == 1

    def test_the_chord_body_makes_it_active_again(self, sync_tasks, database, tasks_use, monkeypatch):
        store = database.a_store()
        set_status(database, store, IntegrationStatus.ERROR, UNREACHABLE)
        tasks_use(database)
        logger = a_logger(sync_tasks, monkeypatch)

        summary = database.run(
            sync_tasks._mark_sync_complete(
                [{"success": True, "created": 3, "updated": 1}], store.integration, store.user, 1, store.log
            )
        )

        assert summary["success"] is True
        integration = database.get(Integration, store.integration)
        assert (integration.status, integration.error_message, integration.sync_status) == (
            IntegrationStatus.ACTIVE,
            None,
            "idle",
        )
        assert len(back_to_active_lines(logger)) == 1

    @pytest.mark.parametrize(
        "status", [IntegrationStatus.ACTIVE, IntegrationStatus.PAUSED, IntegrationStatus.DISCONNECTED]
    )
    def test_any_other_status_stays_as_it_is(self, sync_tasks, database, tasks_use, monkeypatch, status):
        store = database.a_store()
        set_status(database, store, status)
        tasks_use(database)
        logger = a_logger(sync_tasks, monkeypatch)

        database.run(
            sync_tasks._mark_sync_complete(
                [{"success": True, "created": 1, "updated": 0}], store.integration, store.user, 1, store.log
            )
        )

        assert database.get(Integration, store.integration).status == status
        assert back_to_active_lines(logger) == []

    def test_a_pause_made_while_the_single_pass_ran_is_kept(
        self, sync_tasks, database, tasks_use, woocommerce, schemas
    ):
        """The single pass holds the integration the orchestrator loaded, in ERROR; the merchant paused it since."""
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        set_status(database, store, IntegrationStatus.ERROR, UNREACHABLE)
        woocommerce(woocommerce_item(schemas, "1", "A-1"))

        result = single_pass_while(sync_tasks, database, store, status=IntegrationStatus.PAUSED)

        assert result["success"] is True
        assert state_of(database, store) == (IntegrationStatus.PAUSED, None, "idle")

    def test_a_sync_that_did_not_succeed_leaves_it_in_error(self, sync_tasks, database, tasks_use, monkeypatch):
        store = database.a_store()
        set_status(database, store, IntegrationStatus.ERROR, RECONNECT)
        tasks_use(database)

        database.run(
            sync_tasks._mark_sync_complete(
                [{"success": True, "created": 4, "updated": 0}, {"success": False, "error": RECONNECT}],
                store.integration,
                store.user,
                2,
                store.log,
            )
        )

        integration = database.get(Integration, store.integration)
        assert (integration.status, integration.error_message, integration.sync_status) == (
            IntegrationStatus.ERROR,
            RECONNECT,
            "error",
        )
        assert integration.products_synced == 4  # what the other chunk saved

    def test_a_sync_overtaken_by_a_newer_one_leaves_the_status_to_it(self, sync_tasks, database, tasks_use):
        store = database.a_store(started_minutes_ago=20)
        database.a_sync_log(store.integration)
        set_status(database, store, IntegrationStatus.ERROR, RECONNECT)
        tasks_use(database)

        database.run(
            sync_tasks._mark_sync_complete(
                [{"success": True, "created": 1, "updated": 0}], store.integration, store.user, 1, store.log
            )
        )

        assert database.get(Integration, store.integration).status == IntegrationStatus.ERROR

    def test_a_single_pass_overtaken_by_a_newer_sync_leaves_the_status_to_it(
        self, sync_tasks, database, tasks_use, woocommerce, schemas
    ):
        store = database.a_store(EcommercePlatform.WOOCOMMERCE, started_minutes_ago=20)
        database.a_sync_log(store.integration)
        set_status(database, store, IntegrationStatus.ERROR, UNREACHABLE)
        woocommerce(woocommerce_item(schemas, "1", "A-1"))

        result = single_pass(sync_tasks, database, store)

        assert result["success"] is True
        assert state_of(database, store) == (IntegrationStatus.ERROR, UNREACHABLE, "syncing")


# =====================================================================
# What another process wrote to the integration while the sync ran (2026-12-23)
# =====================================================================

# (status, error_message, access_token_encrypted) of a store whose token was taken out of use
OUT_OF_USE = [
    pytest.param(IntegrationStatus.ERROR, RECONNECT, b"revoked", id="token-migration"),
    pytest.param(IntegrationStatus.DISCONNECTED, UNINSTALLED, b"revoked", id="app-uninstalled"),
    pytest.param(IntegrationStatus.ERROR, NOT_CONNECTED, b"pending", id="failed-reconnect"),
]


class TestWhatWasWrittenWhileTheSyncRan:
    def test_an_error_goes_with_its_text(self, sync_tasks, database, tasks_use, woocommerce, schemas):
        """The health poll set ERROR and its text after the orchestrator had loaded the store, ACTIVE, no text."""
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        woocommerce(woocommerce_item(schemas, "1", "A-1"))

        result = single_pass_while(
            sync_tasks, database, store, status=IntegrationStatus.ERROR, error_message=RATE_LIMITED
        )

        assert result["success"] is True
        assert state_of(database, store) == (IntegrationStatus.ACTIVE, None, "idle")

    def test_a_text_on_an_active_store_goes_too(self, sync_tasks, database, tasks_use, woocommerce, schemas):
        """recover_stuck_syncs took a sync that had waited in the queue for stuck; it then succeeded."""
        store = database.a_store(EcommercePlatform.WOOCOMMERCE, started_minutes_ago=16)
        woocommerce(woocommerce_item(schemas, "1", "A-1"))

        result = single_pass_while(sync_tasks, database, store, sync_status="error", error_message=INTERRUPTED)

        assert result["success"] is True
        assert state_of(database, store) == (IntegrationStatus.ACTIVE, None, "idle")

    @pytest.mark.parametrize("text_when_loaded", [None, UNREACHABLE], ids=["loaded-active", "loaded-in-error"])
    @pytest.mark.parametrize(("status", "text", "token"), OUT_OF_USE)
    def test_the_single_pass_leaves_a_store_whose_token_was_taken_out_of_use(
        self, sync_tasks, database, tasks_use, woocommerce, schemas, status, text, token, text_when_loaded
    ):
        """The sync's own copy of the token worked, but the store has none now: ACTIVE would be wrong."""
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        if text_when_loaded:
            set_status(database, store, IntegrationStatus.ERROR, text_when_loaded)
        woocommerce(woocommerce_item(schemas, "1", "A-1"))

        result = single_pass_while(
            sync_tasks, database, store, status=status, error_message=text, access_token_encrypted=token
        )

        assert (result["success"], result["created"]) == (True, 1)
        assert state_of(database, store) == (status, text, "idle")
        assert database.get(IntegrationSyncLog, store.log).success is True

    @pytest.mark.parametrize(("status", "text", "token"), OUT_OF_USE)
    def test_the_chord_body_leaves_a_store_whose_token_was_taken_out_of_use(
        self, sync_tasks, database, tasks_use, monkeypatch, status, text, token
    ):
        store = database.a_store()
        database.run(write(database, store, status=status, error_message=text, access_token_encrypted=token))
        tasks_use(database)
        logger = a_logger(sync_tasks, monkeypatch)

        summary = database.run(
            sync_tasks._mark_sync_complete(
                [{"success": True, "created": 1, "updated": 0}], store.integration, store.user, 1, store.log
            )
        )

        assert summary["success"] is True
        assert state_of(database, store) == (status, text, "idle")
        assert back_to_active_lines(logger) == []


# =====================================================================
# A token refresh that could not be made just now
# =====================================================================


class TestATokenRefreshThatCouldNotBeMadeJustNow:
    def test_it_has_a_text_of_its_own(self, sync_tasks):
        error = sync_tasks.TokenRefreshUnavailableError(store_url="widgets.myshopify.com")

        assert sync_tasks._public_failure_text(error) == NOT_RENEWED

    def test_the_orchestrator_records_it_and_asks_for_no_reconnect(
        self, sync_tasks, shopify, database, tasks_use, monkeypatch
    ):
        store = database.a_store()
        tasks_use(database)
        unavailable = sync_tasks.TokenRefreshUnavailableError(store_url="widgets.myshopify.com")
        monkeypatch.setattr(sync_tasks, "get_access_token", AsyncMock(side_effect=unavailable))

        with pytest.raises(type(unavailable)):
            database.run(sync_tasks._orchestrate_sync(SimpleNamespace(), store.integration, store.user, store.log))

        integration = database.get(Integration, store.integration)
        assert (integration.status, integration.sync_status, integration.error_message) == (
            IntegrationStatus.ACTIVE,
            "error",
            NOT_RENEWED,
        )
        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.error_details) == (False, f"Orchestrator error: {NOT_RENEWED}")
        assert RecordedChord.sent == []

    def test_the_single_pass_records_it_and_asks_for_no_reconnect(
        self, sync_tasks, handlers, database, tasks_use, monkeypatch
    ):
        store = database.a_store()  # a Shopify store of one page: the single pass
        store_client = SimpleNamespace(fetch_products=AsyncMock())
        monkeypatch.setitem(handlers.ProductSyncHandler._services, EcommercePlatform.SHOPIFY, store_client)
        unavailable = sync_tasks.TokenRefreshUnavailableError(store_url="widgets.myshopify.com")
        monkeypatch.setattr(handlers, "get_access_token", AsyncMock(side_effect=unavailable))

        result = single_pass(sync_tasks, database, store)

        assert result == {
            "success": False,
            "mode": "single_pass",
            "integration_id": store.integration,
            "error": NOT_RENEWED,
        }
        store_client.fetch_products.assert_not_awaited()
        integration = database.get(Integration, store.integration)
        assert (integration.status, integration.sync_status, integration.error_message) == (
            IntegrationStatus.ACTIVE,
            "error",
            NOT_RENEWED,
        )


# =====================================================================
# The cursor enumeration's failure in the log
# =====================================================================


class TestTheCursorEnumerationsFailureInTheLog:
    def test_it_logs_the_reason_and_the_pages_read_not_the_text(
        self, sync_tasks, shopify, database, tasks_use, monkeypatch
    ):
        enumeration_error = importlib.import_module(
            "services.integration.shopify_products"
        ).ProductCursorEnumerationError
        store = database.a_store()
        tasks_use(database)
        logger = a_logger(sync_tasks, monkeypatch)
        shopify.fetch_product_cursors = AsyncMock(
            side_effect=enumeration_error(
                "Shopify product pages could not be listed (page 3): GraphQL error: REMOTE-zq7 Access denied",
                reason=enumeration_error.GRAPHQL_ERROR,
                pages_read=2,
            )
        )

        result = orchestrate(sync_tasks, database, store)

        assert result["error"] == sync_tasks.CURSOR_ENUMERATION_FAILED_MESSAGE
        [line] = [call for call in logger.warning.call_args_list if "could not be listed" in call.args[0]]
        assert line.kwargs == {"integration_id": store.integration, "reason": "graphql_error", "pages_read": 2}
        assert "REMOTE-zq7" not in everything_logged(logger)


# =====================================================================
# The single pass and the CredentialsInvalidError the handler raises
# =====================================================================


class TestTheSinglePassRecognisesTheCredentialsErrorTheHandlerRaises:
    def test_whatever_copy_of_the_class_the_task_module_holds(
        self, sync_tasks, handlers, database, tasks_use, woocommerce, schemas, monkeypatch
    ):
        """What an earlier test file leaves: its fixture unloads services.*, and this module keeps the old class.

        tests/test_r2b_sync_task_ends.py's WooCommerce reconnect test failed after
        tests/test_r2b_sync_task_outcomes.py or tests/test_sync_orchestrator_chord.py for that reason.
        """

        class AnotherCopy(Exception):
            DEFAULT_MESSAGE = RECONNECT

        monkeypatch.setattr(sync_tasks, "CredentialsInvalidError", AnotherCopy)
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        database.a_linked_product(store, "MUG-1", "7")
        client = woocommerce(woocommerce_item(schemas, "8", "B-1"))
        monkeypatch.setattr(handlers, "decrypt_token", cannot_decrypt)

        result = single_pass(sync_tasks, database, store)

        assert (result.get("requires_reconnect"), result["error"]) == (True, RECONNECT)
        client.fetch_products.assert_not_awaited()
        integration = database.get(Integration, store.integration)
        assert (integration.status, integration.error_message) == (IntegrationStatus.ERROR, RECONNECT)
        assert [link.sync_enabled for link in database.links(store.integration)] == [True]
