"""
BUG-822, POST /woocommerce/connect: what changes while the store checks the new keys holds.

The route chose the merchant's integration of the store, sent the keys to the store to check
them, and then wrote to the integration it had chosen before the wait. So
  * a pause set in the meantime was written over: the store became ACTIVE, and its syncs and
    price pushes went on;
  * an integration deleted in the meantime made the route answer 500;
  * an error that a health check recorded for the old keys in the meantime stayed;
  * two connects at once (a double click, two tabs) found no integration and made one each
    (finding F16): the store's products were synced twice.

Now it reads the merchant's integrations again once the store has answered, under their row
locks and an advisory lock of this account and this store, and chooses then. No lock is held
while the store answers.

Real routes, real services, a real AsyncSession on SQLite, the network replaced (see
conftest.py). The change is committed by another session, or by a second request, after the
store has answered and before the route goes on. SQLite ignores row locks: the last tests look
at the statements themselves. Application modules are imported inside fixtures and tests
(conftest.py says why).
"""

import importlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, event, update
from sqlalchemy.dialects import postgresql
from sqlmodel import select

CONNECT = "/api/v1/integrations/woocommerce/connect"
STORE = "https://shop.example"
OLD_KEYS = "ck_old0123456789:cs_old0123456789"
FIRST_KEYS = {"consumer_key": "ck_first0123456789", "consumer_secret": "cs_first0123456789"}
SECOND_KEYS = {"consumer_key": "ck_second0123456789", "consumer_secret": "cs_second0123456789"}
ALREADY_CONNECTED = (400, {"detail": "This store is already connected"})


def key_check(store=STORE) -> tuple[str, str]:
    """The request WooCommerceService.verify_credentials makes with the keys."""
    return "GET", f"{store}/wp-json/wc/v3/products?per_page=1"


def write_check(store=STORE) -> tuple[str, str]:
    """The one WooCommerceService.may_write makes after it: a change of no product (BUG-1120)."""
    return "POST", f"{store}/wp-json/wc/v3/products/batch"


def joined(keys) -> str:
    return f"{keys['consumer_key']}:{keys['consumer_secret']}"


async def rows(db, tables) -> dict[UUID, SimpleNamespace]:
    """Every integration as it is now: the columns these tests look at, the keys decrypted (plain values)."""
    decrypt = importlib.import_module("core.encryption").decrypt_token
    db.expire_all()
    found = (await db.execute(select(tables.Integration))).scalars().all()
    return {
        row.id: SimpleNamespace(
            store_url=row.store_url,
            status=row.status,
            keys=decrypt(row.access_token_encrypted),
            error_message=row.error_message,
        )
        for row in found
    }


@pytest.fixture
def happened():
    """What happened, in order: the statements as PostgreSQL would get them, and the store's answers."""
    return []


@pytest.fixture
def merchant(make_app, routes, network, session_factory, user_id, tables, monkeypatch, happened):
    """
    The merchant's browser on the connect route, the store that accepts any keys, and what
    happens in the meantime (meanwhile: an async function, called once, before the route goes on).
    """
    network.resolve("shop.example")
    for store in (STORE, "http://shop.example"):
        network.answer(*key_check(store), httpx.Response(200, json=[]))
        network.answer_webhook_registration(store)
    client = make_app(routes.oauth, session=session_factory, user=SimpleNamespace(id=user_id))
    world = SimpleNamespace(network=network, meanwhile=None)

    verify_credentials = routes.oauth.WooCommerceService.verify_credentials

    async def verify(self, *args, **kwargs):
        accepted = await verify_credentials(self, *args, **kwargs)
        happened.append("the store's answer")
        meanwhile, world.meanwhile = world.meanwhile, None
        if meanwhile is not None:
            await meanwhile()
        return accepted

    monkeypatch.setattr(routes.oauth.WooCommerceService, "verify_credentials", verify)

    async def connect(keys, store_url=STORE):
        return await client.post(CONNECT, json={"store_url": store_url, "store_name": "My shop", **keys})

    def commits(statement):
        async def change():
            async with session_factory() as another_session:
                await another_session.execute(statement)
                await another_session.commit()

        return change

    world.connect = connect
    world.commits = commits
    return world


@pytest.fixture
def integration(db, tables, user_id):
    """integration(status, **fields): the merchant's integration of the store, with the keys it was connected with."""

    async def add(status, **fields) -> UUID:
        values = {
            "user_id": user_id,
            "platform": tables.EcommercePlatform.WOOCOMMERCE,
            "store_url": STORE,
            "status": tables.IntegrationStatus[status],
            "access_token_encrypted": importlib.import_module("core.encryption").encrypt_token(OLD_KEYS),
            **fields,
        }
        row = tables.Integration(**values)
        db.add(row)
        await db.commit()
        return row.id

    return add


class TestTwoConnectsAtOnce:
    """F16: the merchant clicks Connect twice, or in two tabs. Neither request sees the other's integration at first."""

    @pytest.mark.parametrize("second_address", [STORE, "http://shop.example", "shop.example"])
    async def test_make_one_integration(self, merchant, db, tables, second_address):
        answers = []

        async def the_second_request():
            answers.append(await merchant.connect(SECOND_KEYS, second_address))

        merchant.meanwhile = the_second_request
        first = await merchant.connect(FIRST_KEYS)

        [second] = answers
        assert second.status_code == 200, second.text
        assert (first.status_code, first.json()) == ALREADY_CONNECTED
        [only] = (await rows(db, tables)).values()
        assert (only.store_url, only.status, only.keys) == (
            second_address,
            tables.IntegrationStatus.ACTIVE,
            joined(SECOND_KEYS),
        )

    async def test_of_a_store_in_error_connect_it_once(self, merchant, db, tables, integration):
        """Both would write to the same integration: the first to be written stays, with its keys."""
        stores = await integration("ERROR")

        async def the_second_request():
            assert (await merchant.connect(SECOND_KEYS)).status_code == 200

        merchant.meanwhile = the_second_request
        first = await merchant.connect(FIRST_KEYS)

        assert (first.status_code, first.json()) == ALREADY_CONNECTED
        after = await rows(db, tables)
        assert set(after) == {stores}
        assert (after[stores].status, after[stores].keys) == (tables.IntegrationStatus.ACTIVE, joined(SECOND_KEYS))


class TestChangedWhileTheStoreChecksTheKeys:
    async def test_a_pause_holds(self, merchant, db, tables, integration):
        """The integration takes the keys and stays paused, as one paused before (BUG-821's rule)."""
        stores = await integration("ERROR")
        merchant.meanwhile = merchant.commits(update(tables.Integration).values(status=tables.IntegrationStatus.PAUSED))

        response = await merchant.connect(FIRST_KEYS)

        assert response.status_code == 200, response.text
        assert (response.json()["id"], response.json()["status"]) == (str(stores), "paused")
        after = await rows(db, tables)
        assert set(after) == {stores}
        assert (after[stores].status, after[stores].keys) == (tables.IntegrationStatus.PAUSED, joined(FIRST_KEYS))
        assert merchant.network.sent == [key_check(), write_check()]  # no webhooks for a paused store

    async def test_an_error_of_the_old_keys_does_not_stay(self, merchant, db, tables, integration):
        """A health check found them refused meanwhile. The new ones are good, and its text used to stay."""
        stores = await integration("ERROR")
        refused = "Stored credentials are invalid. Please reconnect."
        merchant.meanwhile = merchant.commits(update(tables.Integration).values(error_message=refused))

        response = await merchant.connect(FIRST_KEYS)

        assert response.status_code == 200, response.text
        row = (await rows(db, tables))[stores]
        assert (row.status, row.keys, row.error_message) == (
            tables.IntegrationStatus.ACTIVE,
            joined(FIRST_KEYS),
            None,
        )

    async def test_a_deleted_integration_does_not_come_back(self, merchant, db, tables, integration):
        """It used to be a 500. The keys are good, so the store is connected, as one never connected before."""
        deleted = await integration("ERROR")
        merchant.meanwhile = merchant.commits(delete(tables.Integration))

        response = await merchant.connect(FIRST_KEYS)

        assert response.status_code == 200, response.text
        after = await rows(db, tables)
        assert list(after) == [UUID(response.json()["id"])]
        assert deleted not in after
        [new] = after.values()
        assert (new.status, new.keys) == (tables.IntegrationStatus.ACTIVE, joined(FIRST_KEYS))

    async def test_refused_keys_change_nothing(self, merchant, db, tables, integration, happened):
        stores = await integration("ERROR")
        merchant.network.answer(*key_check(), httpx.Response(401, json={"code": "woocommerce_rest_cannot_view"}))

        response = await merchant.connect(FIRST_KEYS)

        assert (response.status_code, response.json()) == (
            400,
            {"detail": "Invalid API credentials. Please verify your consumer key and secret."},
        )
        after = await rows(db, tables)
        assert (after[stores].status, after[stores].keys) == (tables.IntegrationStatus.ERROR, OLD_KEYS)


# ---------------------------------------------------------------------------
# The locks
# ---------------------------------------------------------------------------


@pytest.fixture
def lock_keys(sqlite, happened):
    """
    The keys of the advisory locks taken, in order (SQLite answers them with a no-op). Every
    statement goes into `happened` as PostgreSQL would get it (SQLite leaves row locks out).
    """
    keys: list[int] = []

    def record_statement(_conn, statement, _multiparams, _params, _options):
        happened.append(" ".join(str(statement.compile(dialect=postgresql.dialect())).split()))

    def record_key(_conn, _cursor, statement, parameters, _context, _executemany):
        if "pg_advisory_xact_lock" in statement:
            keys.extend(value for value in parameters if isinstance(value, int))

    event.listen(sqlite.engine.sync_engine, "before_execute", record_statement)
    event.listen(sqlite.engine.sync_engine, "before_cursor_execute", record_key)
    yield keys
    event.remove(sqlite.engine.sync_engine, "before_execute", record_statement)
    event.remove(sqlite.engine.sync_engine, "before_cursor_execute", record_key)


class TestTheLocks:
    @pytest.mark.parametrize("before", [None, "ERROR"], ids=["a-new-store", "a-store-in-error"])
    async def test_are_taken_after_the_stores_answer_and_before_the_second_reading(
        self, merchant, integration, happened, lock_keys, before
    ):
        """The row lock is the one an UPDATE takes: links a running sync inserts for the store are not waited for."""
        if before is not None:
            await integration(before)
        happened.clear()

        response = await merchant.connect(FIRST_KEYS)

        assert response.status_code == 200, response.text
        answer = happened.index("the store's answer")
        readings = [i for i, what in enumerate(happened) if what.startswith("SELECT") and "FROM integrations" in what]
        [advisory] = [i for i, what in enumerate(happened) if "pg_advisory_xact_lock" in what]
        written = next(i for i, what in enumerate(happened) if what.startswith(("INSERT INTO", "UPDATE integrations")))
        assert readings[0] < answer < advisory < readings[1] < written
        assert "FOR NO KEY UPDATE" not in happened[readings[0]]
        assert happened[readings[1]].endswith("ORDER BY integrations.id FOR NO KEY UPDATE")

    async def test_the_older_of_two_is_chosen_whatever_their_ids(self, merchant, integration):
        """The rows are read in the order of their ids, to be locked in it. The oldest still gets the keys."""
        made = datetime(2026, 11, 1, tzinfo=UTC)
        older = await integration("ERROR", id=UUID(int=2), store_url="http://shop.example", created_at=made)
        await integration("ERROR", id=UUID(int=1), store_url="shop.example", created_at=made + timedelta(days=1))

        response = await merchant.connect(FIRST_KEYS)

        assert (response.status_code, response.json()["id"]) == (200, str(older))

    @pytest.mark.parametrize("second_address", ["http://shop.example", "shop.example", "https://SHOP.example/"])
    async def test_two_spellings_of_one_store_wait_for_each_other(self, merchant, lock_keys, second_address):
        async def the_second_request():
            await merchant.connect(SECOND_KEYS, second_address)

        merchant.meanwhile = the_second_request
        await merchant.connect(FIRST_KEYS)

        [second, first] = lock_keys
        assert second == first

    async def test_another_store_or_account_does_not_wait(
        self, merchant, make_app, routes, network, session_factory, lock_keys
    ):
        other_store = "https://shop.example/fr"
        network.answer(*key_check(other_store), httpx.Response(200, json=[]))
        network.answer_webhook_registration(other_store)
        other_merchant = make_app(routes.oauth, session=session_factory, user=SimpleNamespace(id=uuid4()))

        await merchant.connect(FIRST_KEYS)
        await merchant.connect(FIRST_KEYS, other_store)
        response = await other_merchant.post(CONNECT, json={"store_url": STORE, **FIRST_KEYS})

        assert response.status_code == 200, response.text
        assert len(lock_keys) == len(set(lock_keys)) == 3
