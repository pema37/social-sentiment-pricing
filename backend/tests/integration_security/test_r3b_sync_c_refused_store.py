"""
A chunked sync of a shop that refuses its token, with the real Shopify client (sync-c, 2026-12-23).

tests/test_r3b_sync_c_chunk_credentials.py has the sync's rules, with stand-ins for the store. These
tests are about what the real parts do to each other while the chunks run:

* RetryableClient has a circuit breaker for each store, one per worker process, which counts a 401 as
  it counts an outage. After five refused pages it sends nothing for 30 seconds, and the client answers
  "Service temporarily unavailable", as for a store that cannot be reached. The chunks that met it were
  retried, three times with three minutes between them; with nine refused pages in one process one of
  them ran out of retries, and the chord failed with the general text.
* check_all_integration_health (every 30 minutes) and recover_stuck_syncs (every 5) write the same row.
  The health check asks for a reconnect in words of its own, which the sync has to know: a change of
  them, there or in GET /integrations/{id}/health, fails here.

Real: the coroutines of the sync, of the health checks and of recover_stuck_syncs, ShopifyService,
RetryableClient and its breaker, get_access_token, an AsyncSession (SQLite). Stand-ins: the network
(conftest.py), celery.chord and the chunk task's self. "Another process" is a fresh breaker.
"""

import importlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
RECONNECT = "CREDENTIALS_INVALID_RECONNECT_REQUIRED"
INTERRUPTED = "Sync was interrupted. Please try again."  # recover_stuck_syncs'
PAGES = 9
FAILURES_THAT_OPEN_THE_BREAKER = 5


class Shop:
    """Shopify's GraphQL API for a shop with PAGES pages of products, until it refuses the token (HTTP 401)."""

    def __init__(self):
        self.refuses_the_token = False
        self.refusals = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.refuses_the_token:
            self.refusals += 1
            return httpx.Response(401, json={"errors": "[API] Invalid API key or access token"})
        asked = json.loads(request.content)
        if "ProductCursors" not in asked["query"]:  # the token check
            return httpx.Response(200, json={"data": {"shop": {"id": "gid://shopify/Shop/1"}}})
        after = (asked.get("variables") or {}).get("after")
        page = int(after.removeprefix("cursor-")) if after else 1
        products = {"edges": [{"cursor": f"cursor-{page + 1}"}], "pageInfo": {"hasNextPage": page < PAGES}}
        return httpx.Response(200, json={"data": {"products": products}})


class Retried(Exception):
    """What Celery's retry() returns for the chunk to raise."""


class ChunkTask:
    """The chunk task's self."""

    def retry(self, exc=None, countdown=None):
        return Retried(exc)


class Sync:
    """One sync of one store, as the worker processes run it, and what the merchant reads of it."""

    def __init__(self, tasks, verification, tables, session_factory, store, log):
        self.tasks = tasks
        self.verification = verification
        self._tables = tables
        self._sessions = session_factory
        self._store = store
        self._log = log
        self._ids = {"integration_id": str(store.id), "user_id": str(store.user_id)}

    async def list_the_pages(self) -> list[str | None]:
        """The orchestrator: the token check and the listing. The cursors of the chunks it sends."""
        headers = []
        self.tasks.chord = lambda header: lambda body: headers.append(header)
        await self.tasks._orchestrate_sync_inner(
            ChunkTask(), **self._ids, session_maker=self._sessions, sync_log_id=str(self._log.id)
        )
        [header] = headers
        return [chunk.kwargs["cursor"] for chunk in header.tasks]

    async def chunk(self, cursor) -> dict:
        """One chunk. Raises Retried when it asks for a retry."""
        return await self.tasks._sync_chunk(ChunkTask(), **self._ids, cursor=cursor, limit=100)

    async def chord_ends(self, results) -> None:
        await self.tasks._mark_sync_complete(
            results, **self._ids, total_chunks=len(results), sync_log_id=str(self._log.id)
        )

    async def chord_fails(self) -> None:
        """A chunk ran out of retries."""
        await self.tasks._handle_sync_error(
            **self._ids, error_type="ChordError", error_message="", sync_log_id=str(self._log.id)
        )

    async def merchant_asks_for_the_health(self, operations) -> None:
        """GET /integrations/{id}/health."""
        merchant = SimpleNamespace(id=self._store.user_id)
        async with self._sessions() as session:
            await operations.check_integration_health(None, self._store.id, db=session, current_user=merchant)

    async def state(self) -> tuple:
        """(status, error_message, sync_status), as GET /integrations returns them."""
        async with self._sessions() as session:
            store = await session.get(self._tables.Integration, self._store.id)
            return store.status.value, store.error_message, store.sync_status

    async def log(self):
        async with self._sessions() as session:
            return await session.get(self._tables.IntegrationSyncLog, self._log.id)


def in_another_process() -> None:
    """The circuit breakers belong to the process: another one has met no refusal yet."""
    importlib.import_module("services.integration.circuit_breaker").circuit_breaker_registry._breakers.clear()


async def in_a_process_whose_breaker_is_open() -> None:
    registry = importlib.import_module("services.integration.circuit_breaker").circuit_breaker_registry
    breaker = await registry.get(SHOP)
    for _ in range(FAILURES_THAT_OPEN_THE_BREAKER):
        await breaker.record_failure()
    assert breaker.is_open


def cannot_decrypt(_ciphertext):
    raise ValueError("Token decryption failed")


@pytest.fixture
def shop(network) -> Shop:
    shop = Shop()
    network.answer("POST", GRAPHQL_URL, shop)
    return shop


@pytest_asyncio.fixture
async def sync(shop, session_factory, db, tables, monkeypatch) -> Sync:
    """A full sync of a store that has been synced before, open for longer than recover_stuck_syncs allows."""
    tasks = importlib.import_module("workers.tasks.sync_tasks")
    verification = importlib.import_module("workers.tasks.sync_verification_tasks")
    for module in (tasks, verification):
        monkeypatch.setattr(module, "get_task_session_maker", lambda: session_factory)
    monkeypatch.setattr(tasks, "chord", None)  # list_the_pages puts its own; this one puts celery's back

    now = datetime.now(UTC)
    store = tables.Integration(
        user_id=uuid4(),
        platform=tables.EcommercePlatform.SHOPIFY,
        store_url=SHOP,
        status=tables.IntegrationStatus.ACTIVE,
        access_token_encrypted=importlib.import_module("core.encryption").encrypt_token("shpat_the_merchants_token"),
        sync_status="syncing",
        last_sync_at=now - timedelta(days=1),
    )
    db.add(store)
    await db.commit()
    log = tables.IntegrationSyncLog(integration_id=store.id, sync_type="full", started_at=now - timedelta(minutes=16))
    db.add(log)
    await db.commit()
    return Sync(tasks, verification, tables, session_factory, store, log)


async def test_refused_pages_are_not_retried_however_many_there_are(sync, shop):
    """All in one worker process: five are refused, and for the others the open breaker sends nothing."""
    cursors = await sync.list_the_pages()
    assert len(cursors) == PAGES
    shop.refuses_the_token = True

    results = [await sync.chunk(cursor) for cursor in cursors]  # a chunk that asks for a retry raises Retried

    assert [result["error"] for result in results] == [RECONNECT] * PAGES
    assert shop.refusals == FAILURES_THAT_OPEN_THE_BREAKER
    await sync.chord_ends(results)
    assert await sync.state() == ("error", RECONNECT, "error")
    assert (await sync.log()).error_details == f"{PAGES} of {PAGES} chunks failed ({RECONNECT})"


async def test_a_store_that_cannot_be_reached_is_still_retried(sync):
    """The breaker opens for an outage too, and then a retry can help."""
    cursors = await sync.list_the_pages()
    await in_a_process_whose_breaker_is_open()

    with pytest.raises(Retried):
        await sync.chunk(cursors[1])

    assert await sync.state() == ("active", None, "syncing")


@pytest.mark.parametrize("finds", ["a-refused-token", "a-token-it-cannot-decrypt"])
@pytest.mark.parametrize("check", ["the-scheduled-one", "the-merchants"])
async def test_the_sync_knows_the_health_checks_words_for_a_reconnect(sync, shop, routes, monkeypatch, check, finds):
    """A health check meets the store after a chunk was refused, and writes its own text over the sync's."""
    cursors = await sync.list_the_pages()
    shop.refuses_the_token = True
    assert (await sync.chunk(cursors[0]))["error"] == RECONNECT
    if finds == "a-token-it-cannot-decrypt":
        for module in (sync.verification, routes.operations):
            monkeypatch.setattr(module, "decrypt_token", cannot_decrypt)

    in_another_process()
    if check == "the-scheduled-one":
        await sync.verification._check_all_integration_health()
    else:
        await sync.merchant_asks_for_the_health(routes.operations)
    status, words, _ = await sync.state()
    assert (status, words == RECONNECT) == ("error", False)

    # The next chunk of the sync is not retried, and a chord that fails keeps the health check's text
    await in_a_process_whose_breaker_is_open()
    assert (await sync.chunk(cursors[1]))["error"] == RECONNECT
    await sync.chord_fails()
    assert await sync.state() == ("error", words, "error")


async def test_a_reconnect_the_health_check_asked_for_is_taken_back_by_a_store_that_takes_its_token(sync, shop):
    shop.refuses_the_token = True
    await sync.verification._check_all_integration_health()
    assert (await sync.state())[0] == "error"
    shop.refuses_the_token = False

    await sync.list_the_pages()

    assert await sync.state() == ("active", None, "syncing")


async def test_the_reconnect_text_outlives_recover_stuck_syncs(sync, shop):
    """It ends a sync that has been open for more than 15 minutes; the chunks still running end after it."""
    cursors = await sync.list_the_pages()
    shop.refuses_the_token = True
    refused = await sync.chunk(cursors[1])

    await sync.verification._recover_stuck_syncs()
    assert await sync.state() == ("error", INTERRUPTED, "error")

    await sync.chord_ends([{"success": True, "created": 100, "updated": 0}, refused])
    assert await sync.state() == ("error", RECONNECT, "error")
