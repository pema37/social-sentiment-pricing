"""
A chunked sync whose store refuses the credentials (sync-c, 2026-12-23).

A Shopify store with more than one page of products is synced by a chord, one chunk task per page
(a WooCommerce store always by the one-pass sync). Since 2026-12-21 (sync-a) the one-pass sync ends
in the reconnect state when the store refuses a fetch for its credentials (HTTP 401): status ERROR
with CREDENTIALS_INVALID_RECONNECT_REQUIRED, which the integrations page turns into its reconnect
sentence and button. The chunked sync did not:

* A chunk raised RuntimeError("fetch_products failed: <the store client's error>") for any failed
  fetch and was retried, three times with three minutes between them. The chord then failed with the
  general text ("The sync stopped because of an unexpected error. ..."), and the store stayed ACTIVE.
  A chunk now follows the handler's rule for a failed fetch (_raise_fetch_failure): refused
  credentials ask for a reconnect, without a retry; any other failure is retried as before, with a
  fixed text.
* The listing of the store's pages, before the chunks are made: a 401 there ended the sync with "The
  store's product list could not be read in full ...", the store ACTIVE. It now ends as the token
  check just before it ends one.
* A chord in which another chunk failed for good wrote the general text over the reconnect code.
* A refused chunk no longer fails the chord, so the chord's body records the sync's end. For a sync
  that saved nothing it set products_synced to 0; the last sync's count now stays, as after a failed
  chord and a failed one-pass sync.

A refusal is no reason to ask for a reconnect when the store holds another token by then (a reconnect,
the hourly token migration): the chunk is retried with it. A store that was paused, disconnected or
uninstalled while the sync ran keeps that state. One function writes the reconnect state by these
rules (_ask_for_a_reconnect), for the one-pass sync too.

After the review of the above (the same day):

* Five refusals open the store's circuit breaker in a worker process, and its next chunks fail without
  a request, as for a store that cannot be reached: they were retried, and with many pages the chord
  failed after nine minutes. A failed fetch is not retried while the store asks for a reconnect for the
  token the chunk used. So that this cannot be a reconnect asked for before the sync, the orchestrator
  takes that back once the store took its token for the check and for every page listed.
* The token check before the listing compares the tokens too.
* A failed sync always says why: a store reconnected before the chord ended read nothing at all.
* The reconnect text stays, or is written again, whoever wrote over it or wrote it: the health check
  has two texts of its own for it, and recover_stuck_syncs writes "Sync was interrupted".
* A page the store gives takes back a reconnect asked for before it, as in the one-pass sync, so one
  that is there when the sync has succeeded is newer, and stays (2026-12-30).
tests/integration_security/test_r3b_sync_c_refused_store.py runs the same with the real Shopify client,
circuit breaker, health check and recover_stuck_syncs.

The fixtures are those of tests/test_r2b_sync_task_outcomes.py: SQLite in memory (aiosqlite) on the
worker loop, stand-ins for the store clients and celery.chord. They are imported from there, so the
tests' parameters of the same names are no redefinition. Nothing reaches a broker, a store or Postgres.
"""

# ruff: noqa: F811

import contextlib
import importlib
import json
import logging
import sys
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm.attributes import set_committed_value

from models.integration import EcommercePlatform, Integration, IntegrationStatus, IntegrationSyncLog
from tests.test_r2b_sync_task_ends import (
    ChunkTask,
    assert_a_reconnect_is_asked_for,
    cannot_decrypt,
    run_a_chunk,
)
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
from tests.test_r3b_sync_b_sync_ends import (
    INTERRUPTED,
    RECONNECT,
    UNINSTALLED,
    UNREACHABLE,
    a_logger,
    everything_logged,
    set_status,
    single_pass_while,
    state_of,
    write,
)

FETCH_FAILED = "Could not fetch products from your store. Try again in a few minutes."
UNAUTHORIZED = "Unauthorized"  # what both store clients answer for a fetch refused with HTTP 401
# What the Shopify client answers, without a request, while the store's circuit breaker is open
BREAKER_OPEN = "Service temporarily unavailable"
# A text no log may keep and no merchant may read: what a store client's error could say
REMOTE_TEXT = "REMOTE-qx9k GraphQL error: Access denied for products field"

# A store in ERROR asks for a reconnect with the syncs' code, or with one of the health check's two texts
# (test_r3b_sync_c_refused_store.py runs the real check)
REVOKED = "Shopify access token was revoked. Reconnect your store."
UNREADABLE = "Stored credentials are invalid. Please reconnect."
ASKS_FOR_A_RECONNECT = pytest.mark.parametrize(
    "text", [RECONNECT, REVOKED, UNREADABLE], ids=["the-syncs-code", "health-check-refused", "health-check-unreadable"]
)

# What the chunks of a sync return to the chord's body
NOT_FOUND = "Integration not found"  # the store was paused or disconnected when the chunk ran
SAVED = {"success": True, "created": 4, "updated": 0}
REFUSED = {"success": False, "cursor": "cursor-2", "error": RECONNECT}

# (status, error_message, access_token_encrypted) another process gave the store while the sync ran
SET_MEANWHILE = [
    pytest.param(IntegrationStatus.PAUSED, None, b"ciphertext", id="paused"),
    pytest.param(IntegrationStatus.DISCONNECTED, None, b"ciphertext", id="disconnected"),  # keeps its token
    pytest.param(IntegrationStatus.DISCONNECTED, UNINSTALLED, b"revoked", id="app-uninstalled"),
]


def a_page(schemas, *skus):
    products = [woocommerce_item(schemas, f"gid-{sku}", sku) for sku in skus]
    return schemas.ProductSyncResult(success=True, products=products, has_more=False)


def a_failed_fetch(schemas, error=UNAUTHORIZED):
    return schemas.ProductSyncResult(success=False, error=error)


def another_process_writes(sync_tasks, database, monkeypatch, store, **columns):
    """An async function that commits `columns` to the integration while a task's session is open.

    The database has one connection: the task's own transaction, which has only read so far, is
    ended first (on Postgres each has its own, and the task's next statement sees the commit).
    """
    opened = []

    def a_session():
        opened.append(database.sessions())
        return opened[-1]

    monkeypatch.setattr(sync_tasks, "get_task_session_maker", lambda: a_session)

    async def commit_it():
        await opened[-1].commit()
        await write(database, store, **columns)

    return commit_it


def that_refreshes_the_token(database, store):
    """get_access_token for a token that has expired: the new one is stored in a session of its own and
    copied onto the caller's row (token_manager._copy_columns)."""

    async def get_access_token(db, integration, *, decrypt):
        await db.commit()  # one connection: see another_process_writes
        await write(database, store, access_token_encrypted=b"the refreshed token")
        set_committed_value(integration, "access_token_encrypted", b"the refreshed token")
        return "the refreshed token"

    return get_access_token


def the_chord_ends(sync_tasks, database, store, results):
    """The chord's body, with the chunks' results as the result backend gives them back: JSON."""
    results = json.loads(json.dumps(results))
    return database.run(sync_tasks._mark_sync_complete(results, store.integration, store.user, len(results), store.log))


def the_chord_fails(sync_tasks, database, store):
    """mark_sync_failed: a chunk of the chord raised for good."""
    database.run(
        sync_tasks._handle_sync_error(
            store.integration, store.user, "ChordError", sync_tasks.SYNC_FAILED_MESSAGE, sync_log_id=store.log
        )
    )


def the_hook_records_it(sync_tasks, store):
    """SyncBaseTask.on_failure, for an orchestrator that failed without recording it."""
    sync_tasks.sync_integration_products.on_failure(
        RuntimeError(REMOTE_TEXT), "task-id", (store.integration, store.user), {"sync_log_id": store.log}, None
    )


def sync_enabled(database, store) -> list[bool]:
    return [link.sync_enabled for link in database.links(store.integration)]


@pytest.fixture
def shopify_answers(shopify, monkeypatch):
    """ShopifyService with the real client's product methods; `answer(after)` stands for one GraphQL request."""
    products = importlib.import_module("services.integration.shopify_products")

    def use(answer):
        class ShopifyService(products.ShopifyProductsMixin):
            retry_config = None
            validate_token_or_raise = AsyncMock(return_value=None)

            @staticmethod
            def _get_shop_domain(store_url):
                return store_url

            async def _graphql(self, rc, shop_domain, access_token, query, variables=None):
                return await answer((variables or {}).get("after"))

        monkeypatch.setattr(sys.modules["services.integration.shopify_service"], "ShopifyService", ShopifyService)
        return ShopifyService

    return use


def http_error(status_code):
    """What the client raises for an HTTP error status (RetryableClient's raise_for_status)."""
    request = httpx.Request("POST", "https://widgets.myshopify.com/admin/api/2025-10/graphql.json")
    return httpx.HTTPStatusError(
        f"HTTP {status_code}", request=request, response=httpx.Response(status_code, request=request)
    )


def refused_at(page, status_code=401, before=None):
    """`answer` for shopify_answers: pages without end, except that the one after `page` gets an HTTP error status."""

    async def answer(after):
        if after == page:
            if before is not None:
                await before()
            raise http_error(status_code)
        return {"products": {"edges": [{"cursor": "cursor-2"}], "pageInfo": {"hasNextPage": True}}}

    return answer


# =====================================================================
# A chunk the store refuses for its credentials
# =====================================================================


class TestAChunkRefusedForTheStoresCredentials:
    @pytest.mark.parametrize("refusal", ["http-401", "woocommerce-keys-that-cannot-be-read"])
    def test_it_asks_for_a_reconnect_and_is_not_retried(
        self, sync_tasks, shopify, handlers, schemas, database, tasks_use, refusal
    ):
        """The handler's rule for both store clients, although only Shopify stores are synced in chunks today."""
        error = UNAUTHORIZED if refusal == "http-401" else handlers.ERROR_CREDENTIALS_UNREADABLE
        store = database.a_store()
        database.a_linked_product(store, "MUG-1", "gid-mug")
        tasks_use(database)
        shopify.fetch_products = AsyncMock(return_value=a_failed_fetch(schemas, error))
        task = ChunkTask()

        result = run_a_chunk(sync_tasks, database, store, task)

        assert result == {"success": False, "cursor": "cursor-2", "error": RECONNECT}  # a failed chunk for the chord
        assert task.retries == []
        # The chord's end sets sync_status and closes the log
        assert state_of(database, store) == (IntegrationStatus.ERROR, RECONNECT, "syncing")
        assert database.get(IntegrationSyncLog, store.log).completed_at is None
        assert sync_enabled(database, store) == [True]

    def test_a_401_from_the_real_client_is_such_a_refusal(
        self, sync_tasks, shopify_answers, handlers, database, tasks_use
    ):
        store = database.a_store()
        tasks_use(database)
        shopify_answers(refused_at("cursor-2"))
        task = ChunkTask()

        result = run_a_chunk(sync_tasks, database, store, task)

        assert (result["error"], task.retries) == (RECONNECT, [])
        assert state_of(database, store) == (IntegrationStatus.ERROR, RECONNECT, "syncing")

    def test_a_token_refreshed_for_this_chunk_is_the_one_refused(
        self, sync_tasks, shopify, handlers, schemas, database, tasks_use, monkeypatch
    ):
        """Not "another token than the one refused": the store holds the token this chunk just stored."""
        store = database.a_store()
        tasks_use(database)
        monkeypatch.setattr(sync_tasks, "get_access_token", that_refreshes_the_token(database, store))
        shopify.fetch_products = AsyncMock(return_value=a_failed_fetch(schemas))
        task = ChunkTask()

        result = run_a_chunk(sync_tasks, database, store, task)

        assert (result["error"], task.retries) == (RECONNECT, [])
        assert state_of(database, store) == (IntegrationStatus.ERROR, RECONNECT, "syncing")

    @pytest.mark.parametrize("refused_by", ["the-store", "decrypt_token"])
    def test_whatever_copy_of_the_error_class_the_task_module_holds(
        self, sync_tasks, shopify, handlers, schemas, database, tasks_use, monkeypatch, refused_by
    ):
        """The handler raises its own class for the store's refusal, this module its own for a token it cannot
        decrypt. One class in the application; two after a test file that unloads services.* only."""

        class AnotherCopy(Exception):
            DEFAULT_MESSAGE = RECONNECT

            def __init__(self, store_url, integration_id=None, detail=None):
                super().__init__(detail)

        monkeypatch.setattr(sync_tasks, "CredentialsInvalidError", AnotherCopy)
        # The reader this module imported was loaded with it, and holds the same copy
        monkeypatch.setitem(sync_tasks.credential_reader.__globals__, "CredentialsInvalidError", AnotherCopy)
        store = database.a_store()
        tasks_use(database)
        shopify.fetch_products = AsyncMock(return_value=a_failed_fetch(schemas))
        if refused_by == "decrypt_token":
            monkeypatch.setattr(sync_tasks, "decrypt_token", cannot_decrypt)
        task = ChunkTask()

        result = run_a_chunk(sync_tasks, database, store, task)

        assert (result["error"], task.retries) == (RECONNECT, [])
        assert state_of(database, store) == (IntegrationStatus.ERROR, RECONNECT, "syncing")


class TestAnyOtherFailedFetchOfAChunk:
    @pytest.mark.parametrize(
        ("error", "code"),
        [
            (REMOTE_TEXT, "store_client_error"),
            ("HTTP 403", "http_403"),
            ("HTTP 502", "http_502"),
            ("Rate limited", "rate_limited"),
            ("Service temporarily unavailable", "circuit_open"),
            (None, "no_error_text"),
        ],
    )
    def test_it_is_retried_with_a_fixed_text_and_logged_by_a_code(
        self, sync_tasks, shopify, handlers, schemas, database, tasks_use, monkeypatch, caplog, error, code
    ):
        store = database.a_store()
        tasks_use(database)
        logger = a_logger(sync_tasks, monkeypatch)
        shopify.fetch_products = AsyncMock(return_value=a_failed_fetch(schemas, error))
        task = ChunkTask()

        with caplog.at_level(logging.INFO), pytest.raises(ChunkTask.Retry):
            run_a_chunk(sync_tasks, database, store, task)

        [retry] = task.retries
        assert isinstance(retry["exc"], handlers.SyncError)  # what the chunk ends with after its last retry
        assert str(retry["exc"]) == FETCH_FAILED
        assert f"({code})" in caplog.text
        assert "REMOTE-qx9k" not in caplog.text + everything_logged(logger)
        assert state_of(database, store) == (IntegrationStatus.ACTIVE, None, "syncing")


class TestAFailedFetchWhileTheStoreAsksForAReconnect:
    """Other chunks of the sync were refused. After five refusals in one worker process the store's circuit
    breaker is open there: a chunk's fetch fails without a request, and a retry could only be refused too."""

    @staticmethod
    def a_chunk_whose_fetch_fails_after(sync_tasks, shopify, schemas, database, monkeypatch, store, task, **written):
        """A chunk whose page cannot be fetched, once another process has committed `written` to the store."""
        write_it = another_process_writes(sync_tasks, database, monkeypatch, store, **written)

        async def fetch_products(**_):
            if written:
                await write_it()
            return a_failed_fetch(schemas, BREAKER_OPEN)

        shopify.fetch_products = AsyncMock(side_effect=fetch_products)
        return run_a_chunk(sync_tasks, database, store, task)

    @ASKS_FOR_A_RECONNECT
    def test_it_counts_as_refused_and_is_not_retried(
        self, sync_tasks, shopify, handlers, schemas, database, monkeypatch, text
    ):
        store = database.a_store()
        task = ChunkTask()

        result = self.a_chunk_whose_fetch_fails_after(
            sync_tasks,
            shopify,
            schemas,
            database,
            monkeypatch,
            store,
            task,
            status=IntegrationStatus.ERROR,
            error_message=text,
        )

        assert result == {"success": False, "cursor": "cursor-2", "error": RECONNECT}
        assert task.retries == []
        assert state_of(database, store) == (IntegrationStatus.ERROR, text, "syncing")

    @pytest.mark.parametrize(
        "written",
        [
            pytest.param({}, id="nobody-was-refused"),
            pytest.param({"status": IntegrationStatus.ERROR, "error_message": UNREACHABLE}, id="another-error"),
            # The next attempt finds a store that is not synced any more, and returns "Integration not found"
            pytest.param({"status": IntegrationStatus.PAUSED, "error_message": RECONNECT}, id="paused-since"),
            pytest.param(
                {
                    "status": IntegrationStatus.ERROR,
                    "error_message": RECONNECT,
                    "access_token_encrypted": b"the new token",
                },
                id="asked-for-with-another-token",
            ),
            pytest.param(
                {
                    "status": IntegrationStatus.ACTIVE,
                    "error_message": None,
                    "access_token_encrypted": b"the new token",
                },
                id="reconnected",
            ),
        ],
    )
    def test_in_any_other_state_it_is_retried(
        self, sync_tasks, shopify, handlers, schemas, database, monkeypatch, written
    ):
        store = database.a_store()
        task = ChunkTask()

        with pytest.raises(ChunkTask.Retry):
            self.a_chunk_whose_fetch_fails_after(
                sync_tasks, shopify, schemas, database, monkeypatch, store, task, **written
            )

        [retry] = task.retries
        assert isinstance(retry["exc"], handlers.SyncError)

    def test_it_is_retried_when_the_store_cannot_be_read_again(
        self, sync_tasks, shopify, handlers, schemas, database, monkeypatch
    ):
        """Without an answer from the database the chunk is retried as before, for the fetch that failed."""
        store = database.a_store()
        set_status(database, store, IntegrationStatus.ERROR, RECONNECT)
        sessions = []

        def a_session():
            sessions.append(database.sessions())
            return sessions[-1]

        async def the_connection_is_lost(**_):
            lost = OperationalError("SELECT", {}, Exception("connection lost"))
            sessions[-1].execute = AsyncMock(side_effect=lost)
            return a_failed_fetch(schemas, BREAKER_OPEN)

        monkeypatch.setattr(sync_tasks, "get_task_session_maker", lambda: a_session)
        shopify.fetch_products = AsyncMock(side_effect=the_connection_is_lost)
        task = ChunkTask()

        with pytest.raises(ChunkTask.Retry):
            run_a_chunk(sync_tasks, database, store, task)

        [retry] = task.retries
        assert isinstance(retry["exc"], handlers.SyncError)

    def test_a_token_that_could_not_be_refreshed_just_now_is_still_tried_again(
        self, sync_tasks, shopify, handlers, database, tasks_use, monkeypatch
    ):
        """The refusal was the expired token's: the refresh, once Shopify can be asked again, brings another one."""
        store = database.a_store()
        set_status(database, store, IntegrationStatus.ERROR, RECONNECT)
        tasks_use(database)
        not_just_now = sync_tasks.TokenRefreshUnavailableError(store_url="widgets.myshopify.com")
        monkeypatch.setattr(sync_tasks, "get_access_token", AsyncMock(side_effect=not_just_now))
        task = ChunkTask()

        with pytest.raises(ChunkTask.Retry):
            run_a_chunk(sync_tasks, database, store, task)

        assert task.retries == [{"exc": not_just_now}]


class TestWhatAnotherProcessWroteWhileAChunkRan:
    def test_a_chunk_refused_with_a_token_the_store_no_longer_has_is_retried_with_the_new_one(
        self, sync_tasks, shopify, handlers, schemas, database, monkeypatch
    ):
        """The merchant reconnected the store, or the hourly migration exchanged its token (which ends the old one)."""
        store = database.a_store()
        reconnect = another_process_writes(
            sync_tasks, database, monkeypatch, store, access_token_encrypted=b"the new token"
        )
        monkeypatch.setattr(sync_tasks, "decrypt_token", lambda ciphertext: ciphertext.decode())

        async def fetch_products(*, access_token, **_):
            if access_token == "the new token":
                return a_page(schemas, "A-1")
            await reconnect()
            return a_failed_fetch(schemas)

        shopify.fetch_products = AsyncMock(side_effect=fetch_products)
        task = ChunkTask()

        with pytest.raises(ChunkTask.Retry):
            run_a_chunk(sync_tasks, database, store, task)

        assert len(task.retries) == 1
        assert state_of(database, store) == (IntegrationStatus.ACTIVE, None, "syncing")
        assert run_a_chunk(sync_tasks, database, store, task)["created"] == 1  # the next attempt

    @pytest.mark.parametrize(("status", "text", "token"), SET_MEANWHILE)
    def test_a_store_paused_disconnected_or_uninstalled_meanwhile_stays_so(
        self, sync_tasks, shopify, handlers, schemas, database, monkeypatch, status, text, token
    ):
        """ERROR would end the pause: a store in ERROR is synced and health-checked again, one the merchant paused is not."""
        store = database.a_store()
        written = {"status": status, "error_message": text, "access_token_encrypted": token}
        write_it = another_process_writes(sync_tasks, database, monkeypatch, store, **written)

        async def fetch_products(**_):
            await write_it()
            return a_failed_fetch(schemas)

        shopify.fetch_products = AsyncMock(side_effect=fetch_products)
        task = ChunkTask()

        result = run_a_chunk(sync_tasks, database, store, task)

        assert (result["success"], result["error"], task.retries) == (False, RECONNECT, [])
        assert state_of(database, store) == (status, text, "syncing")


class TestWhatAnotherProcessWroteWhileTheOnePassSyncRan:
    """The one-pass sync commits each page it saved and holds the integration as it was loaded before the first."""

    def test_a_pause_stays(self, sync_tasks, handlers, database, tasks_use, woocommerce):
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        woocommerce(success=False, error=UNAUTHORIZED)

        result = single_pass_while(sync_tasks, database, store, status=IntegrationStatus.PAUSED)

        assert result["requires_reconnect"] is True
        assert state_of(database, store) == (IntegrationStatus.PAUSED, None, "idle")
        assert database.get(IntegrationSyncLog, store.log).error_details == RECONNECT

    @pytest.mark.parametrize(
        ("status", "text"),
        [(IntegrationStatus.ACTIVE, None), (IntegrationStatus.ERROR, RECONNECT)],
        ids=["was-active", "asked-for-a-reconnect"],
    )
    def test_a_store_given_new_credentials_is_not_asked_to_reconnect(
        self, sync_tasks, handlers, database, tasks_use, woocommerce, status, text
    ):
        """The merchant saved new API keys, which sets the store ACTIVE; the sync was refused with the old ones."""
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        set_status(database, store, status, text)
        woocommerce(success=False, error=UNAUTHORIZED)

        result = single_pass_while(
            sync_tasks,
            database,
            store,
            status=IntegrationStatus.ACTIVE,
            error_message=None,
            access_token_encrypted=b"the new keys",
        )

        assert result == {
            "success": False,
            "mode": "single_pass",
            "integration_id": store.integration,
            "error": FETCH_FAILED,
        }
        assert state_of(database, store) == (IntegrationStatus.ACTIVE, FETCH_FAILED, "error")
        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.error_details) == (False, FETCH_FAILED)


# =====================================================================
# The end of a chord with a refused chunk
# =====================================================================


class TestTheEndOfASyncWithARefusedChunk:
    def test_the_store_asks_for_a_reconnect_and_what_the_other_chunks_saved_stays(
        self, sync_tasks, shopify, handlers, schemas, database, tasks_use
    ):
        store = database.a_store()
        database.a_linked_product(store, "OLD-1", "gid-old")  # in none of the pages: a chunked sync unlinks nothing
        tasks_use(database)
        pages = {
            None: a_page(schemas, "A-1", "A-2"),
            "cursor-3": a_page(schemas, "C-1"),
            "cursor-2": a_failed_fetch(schemas),
        }
        shopify.fetch_products = AsyncMock(side_effect=lambda **call: pages[call["cursor"]])
        task = ChunkTask()

        results = [
            database.run(sync_tasks._sync_chunk(task, store.integration, store.user, cursor, 100)) for cursor in pages
        ]
        summary = the_chord_ends(sync_tasks, database, store, results)

        assert task.retries == []
        assert (summary["success"], summary["chunks_failed"], summary["total_created"]) == (False, 1, 3)
        assert state_of(database, store) == (IntegrationStatus.ERROR, RECONNECT, "error")
        integration = database.get(Integration, store.integration)
        assert (integration.products_synced, integration.last_sync_at) == (3, None)
        assert sorted(database.products(UUID(store.user))) == ["A-1", "A-2", "C-1", "OLD-1"]
        assert sync_enabled(database, store) == [True] * 4
        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.products_created, log.products_deleted) == (False, 3, 0)
        assert log.completed_at is not None
        assert log.error_details == f"1 of 3 chunks failed ({RECONNECT})"

    def test_it_asks_for_none_when_the_store_took_its_token_after_the_refusal(
        self, sync_tasks, shopify, handlers, schemas, database, tasks_use
    ):
        """The sync has failed all the same: it lacks a page."""
        store = database.a_store()
        tasks_use(database)
        pages = {None: a_failed_fetch(schemas), "cursor-2": a_page(schemas, "B-1")}
        shopify.fetch_products = AsyncMock(side_effect=lambda **call: pages[call["cursor"]])

        results = [
            database.run(sync_tasks._sync_chunk(ChunkTask(), store.integration, store.user, cursor, 100))
            for cursor in pages
        ]
        summary = the_chord_ends(sync_tasks, database, store, results)

        assert (summary["success"], summary["chunks_failed"], summary["total_created"]) == (False, 1, 1)
        assert state_of(database, store) == (IntegrationStatus.ACTIVE, FETCH_FAILED, "error")
        assert database.get(IntegrationSyncLog, store.log).error_details == f"1 of 2 chunks failed ({RECONNECT})"

    def test_a_sync_refused_from_its_first_chunk_leaves_the_last_syncs_count(self, sync_tasks, database, tasks_use):
        """As a chord that fails and a one-pass sync that is refused: products_synced went to 0."""
        store = database.a_store()
        set_status(database, store, IntegrationStatus.ERROR, RECONNECT)  # what the chunks recorded
        database.run(write(database, store, products_synced=490))
        tasks_use(database)
        refused = {"success": False, "cursor": None, "error": RECONNECT}

        summary = the_chord_ends(sync_tasks, database, store, [refused, refused])

        assert (summary["success"], summary["chunks_failed"]) == (False, 2)
        assert state_of(database, store) == (IntegrationStatus.ERROR, RECONNECT, "error")
        assert database.get(Integration, store.integration).products_synced == 490

    def test_a_chunk_that_failed_for_good_leaves_the_reconnect_text(
        self, sync_tasks, shopify, handlers, schemas, database, tasks_use
    ):
        """One chunk refused, another that failed after its last retry: Celery calls the chord's errback, not its body."""
        store = database.a_store()
        tasks_use(database)
        shopify.fetch_products = AsyncMock(return_value=a_failed_fetch(schemas))
        run_a_chunk(sync_tasks, database, store, ChunkTask())

        the_chord_fails(sync_tasks, database, store)

        assert state_of(database, store) == (IntegrationStatus.ERROR, RECONNECT, "error")
        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.error_details) == (False, "Chord error: ChordError")

    @ASKS_FOR_A_RECONNECT
    def test_a_failed_chord_leaves_the_reconnect_text_whoever_wrote_it(self, sync_tasks, database, tasks_use, text):
        """The health check met the refused token too, while the last chunks were retried, and wrote its own text."""
        store = database.a_store()
        set_status(database, store, IntegrationStatus.ERROR, text)
        tasks_use(database)

        the_chord_fails(sync_tasks, database, store)

        assert state_of(database, store) == (IntegrationStatus.ERROR, text, "error")

    @pytest.mark.parametrize(
        ("status", "text"), [(IntegrationStatus.ERROR, UNREACHABLE), (IntegrationStatus.ACTIVE, None)]
    )
    def test_a_failed_chord_of_any_other_store_gets_the_general_text(
        self, sync_tasks, database, tasks_use, status, text
    ):
        store = database.a_store()
        set_status(database, store, status, text)
        tasks_use(database)

        the_chord_fails(sync_tasks, database, store)

        assert state_of(database, store) == (status, sync_tasks.SYNC_FAILED_MESSAGE, "error")

    @pytest.mark.parametrize(
        ("error", "status"),
        [
            pytest.param(RECONNECT, IntegrationStatus.ACTIVE, id="reconnected"),
            pytest.param(NOT_FOUND, IntegrationStatus.ACTIVE, id="paused-and-resumed"),
            # Syncs that succeeded before 2026-12-21 cleared the text and left the status
            pytest.param(NOT_FOUND, IntegrationStatus.ERROR, id="in-error-without-a-text"),
        ],
    )
    def test_a_failed_sync_of_a_store_that_says_nothing_says_that_it_failed(
        self, sync_tasks, database, tasks_use, error, status
    ):
        """The chunk recorded its refusal when it met it; by the time the chord ends the merchant may have reconnected.

        The store keeps its status, and reads what it reads after a one-pass sync that ended so. Without a text
        the failure showed nowhere, and the integrations page says "Sync complete!" when a sync ends.
        """
        store = database.a_store()
        set_status(database, store, status, None)
        tasks_use(database)

        the_chord_ends(sync_tasks, database, store, [SAVED, {"success": False, "error": error}])

        assert state_of(database, store) == (status, FETCH_FAILED, "error")

    @pytest.mark.parametrize(
        ("text", "token"),
        [
            # recover_stuck_syncs ends a sync open for more than 15 minutes, whose chunks may still be running
            pytest.param(INTERRUPTED, b"ciphertext", id="cleaned-up"),
            # Another account's connection holds the shop's newer token: the hourly migration ended this one
            pytest.param(INTERRUPTED, b"revoked", id="token-taken-out-of-use-then-cleaned-up"),
            pytest.param(UNREACHABLE, b"ciphertext", id="health-check-could-not-reach-the-store"),
        ],
    )
    def test_the_reconnect_text_is_written_again_over_what_came_since(
        self, sync_tasks, database, tasks_use, text, token
    ):
        store = database.a_store(started_minutes_ago=16)
        # ERROR: from the refused chunk
        written = {"status": IntegrationStatus.ERROR, "error_message": text, "access_token_encrypted": token}
        database.run(write(database, store, **written))
        tasks_use(database)

        the_chord_ends(sync_tasks, database, store, [SAVED, REFUSED])

        assert state_of(database, store) == (IntegrationStatus.ERROR, RECONNECT, "error")

    @pytest.mark.parametrize(
        ("chunk", "status", "text", "token"),
        [
            pytest.param(
                REFUSED, IntegrationStatus.ACTIVE, INTERRUPTED, b"new token", id="reconnected-then-cleaned-up"
            ),
            pytest.param(REFUSED, IntegrationStatus.PAUSED, None, b"ciphertext", id="paused"),
            pytest.param(REFUSED, IntegrationStatus.DISCONNECTED, UNINSTALLED, b"revoked", id="app-uninstalled"),
            pytest.param(
                {"success": False, "error": NOT_FOUND},
                IntegrationStatus.ERROR,
                INTERRUPTED,
                b"ciphertext",
                id="no-chunk-was-refused",
            ),
        ],
    )
    def test_what_the_store_says_by_then_stays_otherwise(
        self, sync_tasks, database, tasks_use, chunk, status, text, token
    ):
        store = database.a_store()
        database.run(write(database, store, status=status, error_message=text, access_token_encrypted=token))
        tasks_use(database)

        the_chord_ends(sync_tasks, database, store, [SAVED, chunk])

        assert state_of(database, store) == (status, text, "error")

    def test_a_reconnect_asked_for_after_the_last_answer_stays(self, sync_tasks, handlers, database, tasks_use):
        """A health check found the token revoked. The sync had every page by then, and could save no product."""
        store = database.a_store()
        set_status(database, store, IntegrationStatus.ERROR, RECONNECT)
        tasks_use(database)

        the_chord_ends(
            sync_tasks,
            database,
            store,
            [{"success": True, "created": 0, "updated": 0, "skipped": {handlers.SKIP_NOT_SAVED: 2}}],
        )

        assert state_of(database, store) == (IntegrationStatus.ERROR, RECONNECT, "error")

    @ASKS_FOR_A_RECONNECT
    def test_also_when_the_sync_has_succeeded(self, sync_tasks, database, tasks_use, text):
        """The closing task is queued after the last chunk. It made the store ACTIVE and cleared the text."""
        store = database.a_store()
        set_status(database, store, IntegrationStatus.ERROR, text)
        tasks_use(database)

        summary = the_chord_ends(sync_tasks, database, store, [SAVED, SAVED])

        assert summary["success"] is True
        assert state_of(database, store) == (IntegrationStatus.ERROR, text, "idle")


class TestTheStoresRowIsLockedForTheEnd:
    """What is written depends on what the store says at that moment, so a reconnect that is just being committed
    has to be waited for. SQLite has no row locks and leaves them out of its SQL: this reads the statements as
    Postgres gets them. The lock is an UPDATE's own, which does not wait for the links other chunks insert."""

    @pytest.mark.parametrize(
        "end",
        [
            "a-refused-chunk",
            "the-chords-body",
            "a-failed-chord",
            "a-failed-listing",
            "a-failed-one-page-sync",
            "a-hook",
        ],
    )
    def test_it_is_read_for_no_key_update(
        self, sync_tasks, shopify, handlers, schemas, database, tasks_use, monkeypatch, end
    ):
        monkeypatch.setitem(handlers.ProductSyncHandler._services, EcommercePlatform.SHOPIFY, shopify())
        store = database.a_store()
        tasks_use(database)
        shopify.fetch_products = AsyncMock(return_value=a_failed_fetch(schemas))
        statements = []

        @event.listens_for(database.engine.sync_engine, "before_execute")
        def remember(_connection, statement, *_):
            statements.append(str(statement.compile(dialect=postgresql.dialect())))

        if end == "a-refused-chunk":
            run_a_chunk(sync_tasks, database, store, ChunkTask())
        elif end == "the-chords-body":
            the_chord_ends(sync_tasks, database, store, [SAVED, REFUSED])
        elif end == "a-failed-chord":
            the_chord_fails(sync_tasks, database, store)
        elif end == "a-failed-listing":
            failure = importlib.import_module("services.integration.shopify_products").ProductCursorEnumerationError
            shopify.fetch_product_cursors = AsyncMock(side_effect=failure("no answer", reason="http_error"))
            orchestrate(sync_tasks, database, store)
        elif end == "a-failed-one-page-sync":
            shopify.fetch_products = AsyncMock(return_value=a_failed_fetch(schemas, "HTTP 502"))
            single_pass(sync_tasks, database, store)
        else:
            sync_tasks.sync_integration_products._reset_sync_status(store.integration, "boom", store.log)

        [locked] = [sql for sql in statements if "FOR " in sql]
        assert "FROM integrations" in locked
        assert locked.endswith("FOR NO KEY UPDATE")


# =====================================================================
# A failed sync of a store that is no longer synced (BUG-1128)
# =====================================================================


class TestAStorePausedDisconnectedOrUninstalledKeepsItsText:
    """A sync that failed for another reason than the store's credentials wrote its own text over "App was
    uninstalled by the merchant.": "... Try again", for a store that no sync takes."""

    @pytest.mark.parametrize(("status", "text", "token"), SET_MEANWHILE)
    @pytest.mark.parametrize("cause", ["the-list-cannot-be-read", "any-other"])
    def test_while_the_pages_were_listed(
        self, sync_tasks, shopify, handlers, database, tasks_use, cause, status, text, token
    ):
        store = database.a_store()
        tasks_use(database)
        list_error = importlib.import_module("services.integration.shopify_products").ProductCursorEnumerationError
        known = cause == "the-list-cannot-be-read"

        async def listed(**_):
            await write(database, store, status=status, error_message=text, access_token_encrypted=token)
            raise list_error("HTTP 502", reason="http_error", pages_read=1) if known else RuntimeError(REMOTE_TEXT)

        shopify.fetch_product_cursors = AsyncMock(side_effect=listed)

        with contextlib.nullcontext() if known else pytest.raises(RuntimeError):
            database.run(sync_tasks._orchestrate_sync(None, store.integration, store.user, store.log))

        assert state_of(database, store) == (status, text, "error")

    @pytest.mark.parametrize(("status", "text", "token"), SET_MEANWHILE)
    def test_while_a_one_pass_sync_fetched(
        self, sync_tasks, handlers, woocommerce, database, tasks_use, status, text, token
    ):
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        woocommerce(success=False, error="HTTP 502")

        result = single_pass_while(
            sync_tasks, database, store, status=status, error_message=text, access_token_encrypted=token
        )

        assert result["error"] == FETCH_FAILED
        assert state_of(database, store) == (status, text, "error")

    @pytest.mark.parametrize(("status", "text", "token"), SET_MEANWHILE)
    @pytest.mark.parametrize(
        "end", ["a-chunk-failed-for-good", "nothing-was-saved", "the-tasks-hook", "it-has-not-begun"]
    )
    def test_before_the_failure_is_recorded(
        self, sync_tasks, shopify, handlers, database, tasks_use, end, status, text, token
    ):
        store = database.a_store()
        tasks_use(database)
        database.run(write(database, store, status=status, error_message=text, access_token_encrypted=token))

        if end == "a-chunk-failed-for-good":
            the_chord_fails(sync_tasks, database, store)
        elif end == "nothing-was-saved":
            the_chord_ends(sync_tasks, database, store, [{**SAVED, "created": 0, "skipped": {"not_saved": 4}}])
        elif end == "the-tasks-hook":
            the_hook_records_it(sync_tasks, store)
        else:
            orchestrate(sync_tasks, database, store)

        assert state_of(database, store) == (status, text, "error")
        log = database.get(IntegrationSyncLog, store.log)
        assert log.success is False
        assert log.error_details  # the sync's own log still says why


# =====================================================================
# The token check, before the listing
# =====================================================================


class TestATokenReplacedBeforeTheListing:
    @pytest.mark.parametrize(
        ("status", "text"),
        [
            pytest.param(IntegrationStatus.ACTIVE, None, id="active"),
            pytest.param(IntegrationStatus.ERROR, RECONNECT, id="had-asked-for-one"),  # with the old token
        ],
    )
    @pytest.mark.parametrize("old_token", ["refused-by-the-store", "cannot-be-decrypted"])
    def test_it_asks_for_no_reconnect_and_ends_as_a_failed_fetch(
        self, sync_tasks, shopify, handlers, database, tasks_use, monkeypatch, old_token, status, text
    ):
        """The token the sync had read was replaced (a reconnect, the hourly migration) before its check was answered."""
        store = database.a_store()
        set_status(database, store, status, text)
        tasks_use(database)

        if old_token == "refused-by-the-store":

            async def refused(**_):
                await write(database, store, access_token_encrypted=b"the new token")
                raise sync_tasks.CredentialsInvalidError(store_url="widgets.myshopify.com")

            shopify.validate_token_or_raise = AsyncMock(side_effect=refused)
        else:

            async def unreadable(db, integration, *, decrypt):
                await db.commit()  # one connection: see another_process_writes
                saved = integration.access_token_encrypted
                await write(database, store, access_token_encrypted=b"the new token")
                decrypt(saved)

            monkeypatch.setattr(sync_tasks, "get_access_token", unreadable)
            monkeypatch.setattr(sync_tasks, "decrypt_token", cannot_decrypt)

        result = orchestrate(sync_tasks, database, store)

        assert result == {"success": False, "error": FETCH_FAILED, "integration_id": store.integration}
        assert state_of(database, store) == (status, FETCH_FAILED, "error")
        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.error_details) == (False, FETCH_FAILED)
        assert log.completed_at is not None
        shopify.fetch_product_cursors.assert_not_awaited()
        assert RecordedChord.sent == []


# =====================================================================
# A reconnect asked for before the sync
# =====================================================================


class TestAReconnectAskedForBeforeTheSync:
    """The store has taken its token for the check and for every page listed: it needs no reconnect. Left in
    place, the state would pass for a refusal of this sync's chunks."""

    @ASKS_FOR_A_RECONNECT
    def test_it_is_taken_back_before_the_chunks_are_sent(
        self, sync_tasks, shopify, database, tasks_use, monkeypatch, text
    ):
        store = database.a_store()
        set_status(database, store, IntegrationStatus.ERROR, text)
        tasks_use(database)

        def the_broker_is_gone(_header):
            raise ConnectionError("no broker")

        monkeypatch.setattr(sync_tasks, "chord", the_broker_is_gone)

        with pytest.raises(ConnectionError):
            orchestrate(sync_tasks, database, store)

        # Before: a chunk can be refused as soon as it is sent, and what it writes stays
        assert state_of(database, store) == (IntegrationStatus.ACTIVE, None, "syncing")

    def test_so_is_one_asked_for_while_its_pages_were_listed(self, sync_tasks, shopify, database, tasks_use):
        store = database.a_store()
        tasks_use(database)

        async def listed(**_):
            await write(database, store, status=IntegrationStatus.ERROR, error_message=RECONNECT)
            return [None, "cursor-2"]

        shopify.fetch_product_cursors = AsyncMock(side_effect=listed)

        assert orchestrate(sync_tasks, database, store)["chunks_dispatched"] == 2
        assert state_of(database, store) == (IntegrationStatus.ACTIVE, None, "syncing")

    def test_a_page_that_fails_for_another_reason_is_retried_and_ends_with_the_general_text(
        self, sync_tasks, shopify, handlers, schemas, database, tasks_use
    ):
        store = database.a_store()
        set_status(database, store, IntegrationStatus.ERROR, RECONNECT)
        tasks_use(database)
        shopify.fetch_products = AsyncMock(return_value=a_failed_fetch(schemas, "HTTP 502"))
        task = ChunkTask()

        assert orchestrate(sync_tasks, database, store)["success"] is True
        with pytest.raises(ChunkTask.Retry):
            run_a_chunk(sync_tasks, database, store, task)
        the_chord_fails(sync_tasks, database, store)  # after the last retry

        assert len(task.retries) == 1
        assert state_of(database, store) == (IntegrationStatus.ACTIVE, sync_tasks.SYNC_FAILED_MESSAGE, "error")

    @pytest.mark.parametrize(
        ("status", "text", "token"),
        [
            pytest.param(IntegrationStatus.ERROR, UNREACHABLE, b"ciphertext", id="another-error"),
            pytest.param(IntegrationStatus.ERROR, RECONNECT, b"the new token", id="asked-for-with-another-token"),
            pytest.param(IntegrationStatus.PAUSED, RECONNECT, b"ciphertext", id="paused-while-it-asked-for-one"),
            *SET_MEANWHILE,
        ],
    )
    def test_any_other_state_is_left_alone(self, sync_tasks, shopify, database, tasks_use, status, text, token):
        """As the store is when its pages have been listed, not as it was when the sync began."""
        store = database.a_store()
        tasks_use(database)

        async def listed(**_):
            await write(database, store, status=status, error_message=text, access_token_encrypted=token)
            return [None, "cursor-2"]

        shopify.fetch_product_cursors = AsyncMock(side_effect=listed)

        assert orchestrate(sync_tasks, database, store)["chunks_dispatched"] == 2
        assert state_of(database, store) == (status, text, "syncing")


class TestAReconnectAskedForWhileTheChunksRan:
    """By a health check, or by a chunk that was refused."""

    @ASKS_FOR_A_RECONNECT
    def test_the_next_page_the_store_gives_takes_it_back(
        self, sync_tasks, shopify, handlers, schemas, database, tasks_use, text
    ):
        store = database.a_store()
        set_status(database, store, IntegrationStatus.ERROR, text)
        tasks_use(database)
        shopify.fetch_products = AsyncMock(return_value=a_page(schemas, "A-1"))

        assert run_a_chunk(sync_tasks, database, store, ChunkTask())["created"] == 1
        assert state_of(database, store) == (IntegrationStatus.ACTIVE, None, "syncing")

        the_chord_fails(sync_tasks, database, store)  # another chunk failed for good, for another reason
        assert state_of(database, store) == (IntegrationStatus.ACTIVE, sync_tasks.SYNC_FAILED_MESSAGE, "error")

    @pytest.mark.parametrize(
        ("text", "token"),
        [
            pytest.param(UNREACHABLE, b"ciphertext", id="another-error"),
            pytest.param(RECONNECT, b"the new token", id="asked-for-with-another-token"),
        ],
    )
    def test_a_page_takes_back_nothing_else(
        self, sync_tasks, shopify, handlers, schemas, database, monkeypatch, text, token
    ):
        """The store was given another token while the chunk waited for its page, and that one was refused."""
        store = database.a_store()
        written = {"status": IntegrationStatus.ERROR, "error_message": text, "access_token_encrypted": token}
        write_it = another_process_writes(sync_tasks, database, monkeypatch, store, **written)

        async def fetch_products(**_):
            await write_it()
            return a_page(schemas, "A-1")

        shopify.fetch_products = AsyncMock(side_effect=fetch_products)

        assert run_a_chunk(sync_tasks, database, store, ChunkTask())["created"] == 1
        assert state_of(database, store) == (IntegrationStatus.ERROR, text, "syncing")


# =====================================================================
# The listing of the store's pages, before the chunks are made
# =====================================================================


class TestAListingRefusedForTheStoresCredentials:
    @pytest.mark.parametrize("page", [None, "cursor-2"], ids=["first-page", "later-page"])
    def test_it_asks_for_a_reconnect_and_sends_no_chunk(
        self, sync_tasks, shopify_answers, handlers, database, tasks_use, page
    ):
        store = database.a_store()
        database.a_linked_product(store, "MUG-1", "gid-mug")
        tasks_use(database)
        client = shopify_answers(refused_at(page))

        result = orchestrate(sync_tasks, database, store)

        assert_a_reconnect_is_asked_for(sync_tasks, database, store, result)
        client.validate_token_or_raise.assert_awaited_once()  # the token was still good then
        assert RecordedChord.sent == []
        assert sync_enabled(database, store) == [True]

    def test_a_token_refreshed_for_this_sync_is_the_one_refused(
        self, sync_tasks, shopify_answers, handlers, database, tasks_use, monkeypatch
    ):
        store = database.a_store()
        tasks_use(database)
        monkeypatch.setattr(sync_tasks, "get_access_token", that_refreshes_the_token(database, store))
        shopify_answers(refused_at("cursor-2"))

        result = orchestrate(sync_tasks, database, store)

        assert_a_reconnect_is_asked_for(sync_tasks, database, store, result)

    @pytest.mark.parametrize("status_code", [403, 502])
    def test_any_other_answer_is_a_list_that_could_not_be_read(
        self, sync_tasks, shopify_answers, handlers, database, tasks_use, status_code
    ):
        store = database.a_store()
        tasks_use(database)
        shopify_answers(refused_at("cursor-2", status_code))

        result = orchestrate(sync_tasks, database, store)

        text = sync_tasks.CURSOR_ENUMERATION_FAILED_MESSAGE
        assert result == {"success": False, "error": text, "integration_id": store.integration}
        assert state_of(database, store) == (IntegrationStatus.ACTIVE, text, "error")
        assert database.get(IntegrationSyncLog, store.log).error_details == f"{text} (http_error)"

    def test_a_token_replaced_while_the_pages_were_listed_asks_for_no_reconnect(
        self, sync_tasks, shopify_answers, handlers, database, tasks_use
    ):
        store = database.a_store()
        tasks_use(database)

        async def reconnect():
            await write(database, store, access_token_encrypted=b"the new token")

        shopify_answers(refused_at("cursor-2", before=reconnect))

        result = orchestrate(sync_tasks, database, store)

        assert result["error"] == sync_tasks.CURSOR_ENUMERATION_FAILED_MESSAGE  # "... Try again later."
        assert state_of(database, store) == (IntegrationStatus.ACTIVE, result["error"], "error")
        assert RecordedChord.sent == []

    @pytest.mark.parametrize(("status", "text", "token"), SET_MEANWHILE)
    def test_a_store_paused_disconnected_or_uninstalled_meanwhile_stays_so(
        self, sync_tasks, shopify_answers, handlers, database, tasks_use, status, text, token
    ):
        store = database.a_store()
        tasks_use(database)

        async def write_it():
            await write(database, store, status=status, error_message=text, access_token_encrypted=token)

        shopify_answers(refused_at("cursor-2", before=write_it))

        result = orchestrate(sync_tasks, database, store)

        assert result["requires_reconnect"] is True
        assert state_of(database, store) == (status, text, "idle")
        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.error_details) == (False, RECONNECT)

    def test_after_a_newer_sync_started_its_status_is_left_alone(
        self, sync_tasks, shopify_answers, handlers, database, tasks_use
    ):
        store = database.a_store(started_minutes_ago=20)
        newer_log = database.a_sync_log(store.integration)
        tasks_use(database)
        shopify_answers(refused_at(None))

        result = orchestrate(sync_tasks, database, store)

        assert result["requires_reconnect"] is True
        assert state_of(database, store) == (IntegrationStatus.ERROR, RECONNECT, "syncing")
        assert database.get(IntegrationSyncLog, store.log).completed_at is not None
        assert database.get(IntegrationSyncLog, newer_log).completed_at is None
