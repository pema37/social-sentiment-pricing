"""
How a product sync ends when the store's token cannot be used, or the soft time limit cuts a
product off (after the round-2b review, 2026-12-14).

Invalid credentials. decrypt_token raises ValueError for a token that is not set or cannot be
decrypted: an ENCRYPTION_KEY that is not the one the token was stored with (Bug 313.01), a
"pending" or "revoked" placeholder. Only a reconnect helps, as for a token the store refuses.
Round 2b sent that ValueError to the generic failure paths, which show the merchant "The sync
stopped because of an unexpected error" and leave the integration ACTIVE, so the integrations
page offered no reconnect button (before round 2b they showed the exception's text). The same
goes for get_access_token's CredentialsInvalidError, raised when Shopify refuses to refresh an
expiring token. Each now ends as the orchestrator's token check (validate_token_or_raise) ends
one: the integration ERROR with CREDENTIALS_INVALID_RECONNECT_REQUIRED (the reconnect button),
sync_status "idle" while the sync is the newest, its log closed as failed, the task returning
{"success": False, "requires_reconnect": True}. A chunk is not retried for it.

The soft time limit. Celery raises SoftTimeLimitExceeded, an Exception, from a signal handler
wherever the task's code is running. Inside a product's upsert, round 2b's per-product SAVEPOINT
loop counted it as a product that could not be saved, and the one-pass sync ran on and reported
success. The sync now ends as failed, "Cancelled (soft time limit)".

The fixtures are those of tests/test_r2b_sync_task_outcomes.py: SQLite in memory (aiosqlite) on
the worker loop, stand-ins for the store clients and celery.chord. They are imported from there,
so the tests' parameters of the same names are no redefinition.
"""

# ruff: noqa: F811

import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from celery.exceptions import SoftTimeLimitExceeded

from models.integration import EcommercePlatform, Integration, IntegrationStatus, IntegrationSyncLog
from tests.test_r2b_sync_task_outcomes import (  # noqa: F401  fixtures and helpers
    RecordedChord,
    database,
    handlers,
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

DECRYPT_TEXT = "Token decryption failed — reconnect required."


def cannot_decrypt(_ciphertext):
    """decrypt_token for a token stored under another ENCRYPTION_KEY."""
    raise ValueError(DECRYPT_TEXT)


def refused_refresh(sync_tasks):
    """get_access_token when Shopify refuses to refresh an expiring token (token_manager)."""
    return AsyncMock(
        side_effect=sync_tasks.CredentialsInvalidError(
            store_url="widgets.myshopify.com", detail="refresh token rejected by Shopify"
        )
    )


def run_the_task(sync_tasks, database, store):
    """What sync_integration_products runs: the orchestrator with its failure handler."""
    return database.run(sync_tasks._orchestrate_sync(SimpleNamespace(), store.integration, store.user, store.log))


def assert_a_reconnect_is_asked_for(sync_tasks, database, store, result, **extra):
    code = sync_tasks.CredentialsInvalidError.DEFAULT_MESSAGE
    assert result == {
        "success": False,
        "error": code,
        "integration_id": store.integration,
        "requires_reconnect": True,
        **extra,
    }
    integration = database.get(Integration, store.integration)
    # ERROR: the integrations page offers "Reconnect this store"
    assert (integration.status, integration.error_message, integration.sync_status) == (
        IntegrationStatus.ERROR,
        code,
        "idle",
    )
    log = database.get(IntegrationSyncLog, store.log)
    assert (log.success, log.error_details) == (False, code)
    assert log.completed_at is not None


class ChunkTask:
    """The chunk task's self: records retry() calls (Celery's retry() returns the Retry to raise)."""

    class Retry(Exception):
        pass

    def __init__(self):
        self.retries = []

    def retry(self, **kwargs):
        self.retries.append(kwargs)
        return ChunkTask.Retry()


def run_a_chunk(sync_tasks, database, store, task):
    return database.run(sync_tasks._sync_chunk(task, store.integration, store.user, "cursor-2", 100))


# =====================================================================
# A token that cannot be used asks for a reconnect
# =====================================================================


class TestATokenThatCannotBeDecrypted:
    def test_a_shopify_sync_asks_for_a_reconnect(self, sync_tasks, shopify, database, tasks_use, monkeypatch):
        store = database.a_store()
        tasks_use(database)
        monkeypatch.setattr(sync_tasks, "decrypt_token", cannot_decrypt)

        result = run_the_task(sync_tasks, database, store)

        assert_a_reconnect_is_asked_for(sync_tasks, database, store, result)
        shopify.validate_token_or_raise.assert_not_awaited()
        shopify.fetch_product_cursors.assert_not_awaited()
        assert RecordedChord.sent == []

    def test_a_woocommerce_sync_asks_for_a_reconnect_and_unlinks_nothing(
        self, sync_tasks, handlers, database, tasks_use, woocommerce, schemas, monkeypatch
    ):
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        database.a_linked_product(store, "MUG-1", "7")
        tasks_use(database)
        client = woocommerce(woocommerce_item(schemas, "8", "B-1"))
        monkeypatch.setattr(handlers, "decrypt_token", cannot_decrypt)

        result = run_the_task(sync_tasks, database, store)

        assert_a_reconnect_is_asked_for(sync_tasks, database, store, result, mode="single_pass")
        client.fetch_products.assert_not_awaited()
        assert [link.sync_enabled for link in database.links(store.integration)] == [True]

    def test_the_merchant_never_reads_the_decryption_error(self, sync_tasks, shopify, database, tasks_use, monkeypatch):
        store = database.a_store()
        tasks_use(database)
        monkeypatch.setattr(sync_tasks, "decrypt_token", cannot_decrypt)

        run_the_task(sync_tasks, database, store)

        integration = database.get(Integration, store.integration)
        log = database.get(IntegrationSyncLog, store.log)
        assert DECRYPT_TEXT not in (integration.error_message or "")
        assert DECRYPT_TEXT not in (log.error_details or "")
        assert integration.error_message != sync_tasks.SYNC_FAILED_MESSAGE


class TestARefreshShopifyRefuses:
    def test_the_sync_asks_for_a_reconnect_without_failing_the_task(
        self, sync_tasks, shopify, database, tasks_use, monkeypatch
    ):
        store = database.a_store()
        tasks_use(database)
        monkeypatch.setattr(sync_tasks, "get_access_token", refused_refresh(sync_tasks))

        result = run_the_task(sync_tasks, database, store)  # returns: no Celery failure, no hooks

        assert_a_reconnect_is_asked_for(sync_tasks, database, store, result)
        assert RecordedChord.sent == []

    def test_after_a_newer_sync_started_its_status_is_left_alone(
        self, sync_tasks, shopify, database, tasks_use, monkeypatch
    ):
        store = database.a_store(started_minutes_ago=20)
        newer_log = database.a_sync_log(store.integration)
        tasks_use(database)
        monkeypatch.setattr(sync_tasks, "get_access_token", refused_refresh(sync_tasks))

        result = run_the_task(sync_tasks, database, store)

        assert result["requires_reconnect"] is True
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.status) == ("syncing", IntegrationStatus.ERROR)
        assert database.get(IntegrationSyncLog, store.log).completed_at is not None
        assert database.get(IntegrationSyncLog, newer_log).completed_at is None


class TestAChunkWithATokenThatCannotBeUsed:
    @pytest.mark.parametrize("cause", ["cannot_decrypt", "refused_refresh"])
    def test_it_is_not_retried(self, sync_tasks, shopify, database, tasks_use, monkeypatch, cause):
        store = database.a_store()
        tasks_use(database)
        if cause == "cannot_decrypt":
            monkeypatch.setattr(sync_tasks, "decrypt_token", cannot_decrypt)
        else:
            monkeypatch.setattr(sync_tasks, "get_access_token", refused_refresh(sync_tasks))
        task = ChunkTask()

        result = run_a_chunk(sync_tasks, database, store, task)

        code = sync_tasks.CredentialsInvalidError.DEFAULT_MESSAGE
        assert result == {"success": False, "cursor": "cursor-2", "error": code}  # a failed chunk for the chord
        assert task.retries == []
        shopify.fetch_products.assert_not_awaited()
        integration = database.get(Integration, store.integration)
        assert (integration.status, integration.error_message) == (IntegrationStatus.ERROR, code)
        assert integration.sync_status == "syncing"  # the chord's handlers set it

    def test_a_refresh_that_is_only_delayed_is_retried(self, sync_tasks, shopify, database, tasks_use, monkeypatch):
        unavailable = importlib.import_module("services.integration.token_manager").TokenRefreshUnavailableError
        store = database.a_store()
        tasks_use(database)
        monkeypatch.setattr(
            sync_tasks, "get_access_token", AsyncMock(side_effect=unavailable(store_url="widgets.myshopify.com"))
        )
        task = ChunkTask()

        with pytest.raises(ChunkTask.Retry):
            run_a_chunk(sync_tasks, database, store, task)

        assert len(task.retries) == 1
        assert database.get(Integration, store.integration).status == IntegrationStatus.ACTIVE


# =====================================================================
# The soft time limit inside a product ends the one-pass sync
# =====================================================================


class TestTheSoftTimeLimitInsideAProduct:
    def test_it_fails_the_one_pass_sync(
        self, sync_tasks, handlers, database, tasks_use, woocommerce, schemas, monkeypatch
    ):
        store = database.a_store(EcommercePlatform.WOOCOMMERCE)
        woocommerce(
            woocommerce_item(schemas, "1", "A-1"),
            woocommerce_item(schemas, "2", "B-1"),
            woocommerce_item(schemas, "3", "C-1"),
        )
        upsert_product = handlers.ProductSyncHandler.upsert_product

        async def cut_off_at_the_second(self, integration, external_product):
            if external_product.id == "2":
                raise SoftTimeLimitExceeded()
            return await upsert_product(self, integration, external_product)

        monkeypatch.setattr(handlers.ProductSyncHandler, "upsert_product", cut_off_at_the_second)

        result = single_pass(sync_tasks, database, store)

        assert result == {
            "success": False,
            "mode": "single_pass",
            "integration_id": store.integration,
            "error": sync_tasks.SOFT_TIME_LIMIT_MESSAGE,
        }
        integration = database.get(Integration, store.integration)
        assert (integration.sync_status, integration.error_message) == ("error", sync_tasks.SOFT_TIME_LIMIT_MESSAGE)
        log = database.get(IntegrationSyncLog, store.log)
        assert (log.success, log.error_details) == (False, sync_tasks.SOFT_TIME_LIMIT_MESSAGE)
        assert "C-1" not in database.products(UUID(str(store.user_id)))
