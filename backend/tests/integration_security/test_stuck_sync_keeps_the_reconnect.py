"""
The recovery of a stuck sync leaves a store's request to be reconnected alone (2026-12-24).

A store that refuses its credentials during a sync is in ERROR, with a text that asks for a
reconnect. Its other chunks can keep that sync open for more than 15 minutes. The recovery then wrote
"Sync was interrupted. Please try again." over the text: beside its reconnect button the store's card
no longer said that the store had refused its credentials.

It wrote the same over "App was uninstalled by the merchant." (BUG-1128): a store that was paused,
disconnected or uninstalled while its sync ran keeps its text.

There are two copies of it: the job, every 5 minutes, and the one behind POST
/integrations/{id}/sync/recover. Both are real here, on SQLite.
"""

import importlib
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event
from sqlalchemy.dialects import postgresql

RECONNECT_TEXTS = [
    "CREDENTIALS_INVALID_RECONNECT_REQUIRED",  # the syncs' and token_manager's
    "Shopify access token was revoked. Reconnect your store.",  # the health checks'
    "Stored credentials are invalid. Please reconnect.",
]
INTERRUPTED = "Sync was interrupted. Please try again."
INCONSISTENT = "Sync status was inconsistent. Please try again."


@pytest.fixture(params=["the job", "the route's"])
def recover(request, session_factory, monkeypatch):
    job = importlib.import_module("workers.tasks.sync_verification_tasks")
    service = importlib.import_module("services.integration.sync_service")
    monkeypatch.setattr(job, "get_task_session_maker", lambda: session_factory)

    async def of_the_service():
        async with session_factory() as session:
            await service.SyncService(session).recover_stuck_syncs()

    return job._recover_stuck_syncs if request.param == "the job" else of_the_service


@pytest.fixture
def stuck(db, tables):
    """stuck(status, text, sync_log) -> a store whose sync began 16 minutes ago, with its open log or without one."""

    async def add(status, text, *, sync_log):
        began = datetime.now(UTC) - timedelta(minutes=16)
        store = tables.Integration(
            user_id=uuid4(),
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url="my-store.myshopify.com",
            status=tables.IntegrationStatus[status],
            access_token_encrypted=b"not read here",
            error_message=text,
            sync_status="syncing",
            updated_at=began,
        )
        db.add(store)
        await db.commit()
        if sync_log:
            db.add(tables.IntegrationSyncLog(integration_id=store.id, sync_type="full", started_at=began))
            await db.commit()
        return store

    return add


@pytest.mark.parametrize("sync_log", [True, False], ids=["interrupted", "inconsistent"])
@pytest.mark.parametrize(
    ("status", "text", "stays"),
    [
        *(("ERROR", text, True) for text in RECONNECT_TEXTS),
        ("ERROR", "Could not reach the store. Check the store URL.", False),
        ("ACTIVE", None, False),
        ("ACTIVE", RECONNECT_TEXTS[0], False),  # left by a connection that has worked since
        ("DISCONNECTED", "App was uninstalled by the merchant.", True),
        ("PAUSED", None, True),
    ],
)
async def test_what_the_store_says_after_the_recovery(recover, stuck, db, status, text, stays, sync_log):
    store = await stuck(status, text, sync_log=sync_log)

    await recover()

    await db.refresh(store)
    said = text if stays else INTERRUPTED if sync_log else INCONSISTENT
    assert (store.status.name, store.error_message, store.sync_status) == (status, said, "error")


async def test_the_stores_are_locked_until_the_text_is_written(recover, stuck, sqlite):
    """SQLite has no row locks: the statements as PostgreSQL gets them. The rows in the order of their ids, as
    everything that locks several stores takes them, with the lock an UPDATE takes."""
    await stuck("ACTIVE", None, sync_log=True)
    statements = []

    @event.listens_for(sqlite.engine.sync_engine, "before_execute")
    def _sent(_connection, statement, *_):
        statements.append(" ".join(str(statement.compile(dialect=postgresql.dialect())).split()))

    await recover()

    [locked] = [sql for sql in statements if "FOR " in sql]
    assert locked.endswith("ORDER BY integrations.id FOR NO KEY UPDATE")
