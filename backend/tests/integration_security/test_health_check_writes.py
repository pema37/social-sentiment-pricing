"""
What a health check may write about a store (BUG-809, 816, 826, 827 and 952, 2026-12-23).

Two checks ask a store whether it takes its token, and write the answer as the store's status:
check_all_integration_health, every 30 minutes for each store that is ACTIVE or in ERROR, and
GET /integrations/{id}/health. Both wrote over whatever the row held by the time they had it.

  * The scheduled check loads every store, asks them one after another, and kept all results for
    one commit at the end. A store paused or disconnected while it ran was ACTIVE or in ERROR
    again. One that was reconnected asked for a reconnect. One that was deleted made the commit
    fail, and the results of that run were lost for every store (BUG-809).
  * A refresh token Shopify refuses is recorded by token_manager. The scheduled check took it for
    a token that cannot be read, logged that, and wrote its own text over the code.
  * The merchant's check ended a pause and a disconnection (BUG-816).
  * A Shopify store that answered "too many requests" was put in ERROR (BUG-826), and one whose token
    could not be had because of an error of ours was asked to reconnect (BUG-827). A store in ERROR
    gets no prices.
  * A healthy answer removed the text that says why the last sync failed (BUG-952).

Now a result is written at once, and only to a store that is ACTIVE or in ERROR at that moment and
still holds the token that was checked (services/integration/connection_health.py). A check that
learned nothing about the connection writes nothing.

Real: both checks, token_manager, both store clients, an AsyncSession (SQLite). The network is replaced
(conftest.py). "Meanwhile" is a change another session commits after the store has answered and
before the check has the answer.
"""

import importlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import delete, event, update
from sqlalchemy.dialects import postgresql

SHOP = "my-store.myshopify.com"
OTHER_SHOP = "other-store.myshopify.com"
WOO_STORE = "https://shop.example"
MERCHANT = uuid4()
TOKEN = "shpat_the_token_that_is_checked"
NEW_TOKEN = "shpat_the_token_of_a_reconnect"
REFRESH_TOKEN = "shprt_the_refresh_token"

REVOKED = "Shopify access token was revoked. Reconnect your store."
UNREADABLE = "Stored credentials are invalid. Please reconnect."
UNREACHABLE = "Could not reach the store. Check the store URL."
HOST_LIMITS = (
    "Your store's host is limiting requests from ActualPrice. We will try again soon; "
    "if this keeps happening, ask your host to allow them."
)
RECONNECT = "CREDENTIALS_INVALID_RECONNECT_REQUIRED"  # token_manager's and the syncs'
RATE_LIMIT = "Shopify API rate limit hit. Will retry automatically."  # the checks', until 2026-12-23
SYNC_FAILED = "None of your store's products could be saved. Try again; contact support if it keeps happening."

TAKES_THE_TOKEN = httpx.Response(200, json={"data": {"shop": {"name": "My Store"}}})
REFUSES_THE_TOKEN = httpx.Response(401, json={"errors": "[API] Invalid API key or access token"})
TOO_MANY_REQUESTS = httpx.Response(429, headers={"Retry-After": "0"}, text="slow down")
THROTTLED = httpx.Response(200, json={"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}]})
REFUSES_THE_REFRESH = httpx.Response(401, json={"error": "invalid_grant"})


def graphql_url(shop: str = SHOP) -> str:
    return f"https://{shop}/admin/api/2025-10/graphql.json"


def token_url(shop: str = SHOP) -> str:
    return f"https://{shop}/admin/oauth/access_token"


def encrypt(token: str) -> bytes:
    return importlib.import_module("core.encryption").encrypt_token(token)


def expired() -> dict:
    """An expiring Shopify token that has to be refreshed before the store can be asked."""
    return {
        "refresh_token_encrypted": encrypt(REFRESH_TOKEN),
        "token_expires_at": datetime.now(UTC) - timedelta(minutes=1),
    }


@pytest.fixture(autouse=True)
def no_failed_refreshes_remembered():
    """token_manager remembers failed refreshes per process for a minute."""
    remembered = importlib.import_module("services.integration.token_manager")._failed_refreshes
    remembered.clear()
    yield
    remembered.clear()


@pytest.fixture
def tasks(session_factory, monkeypatch):
    module = importlib.import_module("workers.tasks.sync_verification_tasks")
    monkeypatch.setattr(module, "get_task_session_maker", lambda: session_factory)
    monkeypatch.setattr(module, "logger", MagicMock())  # structlog's: caplog does not see it
    return module


@pytest.fixture
def merchant(make_app, routes, session_factory):
    """The merchant's browser, talking to the health route."""
    return make_app(routes.operations, session=session_factory, user=SimpleNamespace(id=MERCHANT))


@pytest.fixture
def add_store(db, tables):
    """A Shopify store of the merchant that has been synced before; returns its id."""

    async def add(shop: str = SHOP, status: str = "active", error_message: str | None = None, **fields):
        store = tables.Integration(
            **{
                "user_id": MERCHANT,
                "platform": tables.EcommercePlatform.SHOPIFY,
                "store_url": shop,
                "status": tables.IntegrationStatus(status),
                "error_message": error_message,
                "access_token_encrypted": encrypt(TOKEN),
                "last_sync_at": datetime.now(UTC) - timedelta(days=1),  # past the check's grace period
                "settings": {"store_currency": "USD"},  # else the scheduled check asks for it
                **fields,
            }
        )
        db.add(store)
        await db.commit()
        return store.id

    return add


@pytest.fixture
def state(session_factory, tables):
    """(status, error_message) as GET /integrations returns them; None for a store that is gone."""

    async def read(store_id):
        async with session_factory() as session:
            store = await session.get(tables.Integration, store_id)
            return None if store is None else (store.status.value, store.error_message)

    return read


@pytest.fixture
def change(tables):
    """change(store, status=...): sets these columns of the store; change(store): deletes it."""

    def of(store_id, **values):
        this_store = tables.Integration.id == store_id
        if "status" in values:
            values["status"] = tables.IntegrationStatus(values["status"])
        return (
            update(tables.Integration).where(this_store).values(**values)
            if values
            else delete(tables.Integration).where(this_store)
        )

    return of


@pytest.fixture
def meanwhile(monkeypatch, session_factory):
    """
    meanwhile(statement, shop=..., during=...): another session commits `statement` once `shop` has
    answered this request of ShopifyService, before the caller has the answer.
    """

    def play(statement, *, shop: str = SHOP, during: str = "health_check") -> None:
        service = importlib.import_module("services.integration.shopify_service").ShopifyService
        ask = getattr(service, during)

        async def ask_and_change(self, store_url, *args, **kwargs):
            answer = await ask(self, store_url, *args, **kwargs)
            if store_url == shop:
                async with session_factory() as other:
                    await other.execute(statement)
                    await other.commit()
            return answer

        monkeypatch.setattr(service, during, ask_and_change)

    return play


@pytest.fixture(params=["the-scheduled-one", "the-merchants"])
def check(request, tasks, merchant):
    """check(store): one of the two checks, the scheduled one or GET /integrations/{id}/health."""

    async def run(store_id):
        if request.param == "the-scheduled-one":
            await tasks._check_all_integration_health()
        else:
            response = await merchant.get(f"/api/v1/integrations/{store_id}/health")
            assert response.status_code == 200, response.text

    return run


@pytest.fixture
def before_the_refresh(monkeypatch):
    """before_the_refresh(act): `await act(session)` with the session a refresh opens, where it takes the lock."""
    manager = importlib.import_module("services.integration.token_manager")

    def play(act) -> None:
        async def lock_shop(session, _store_url):
            await act(session)

        monkeypatch.setattr(manager, "_lock_shop", lock_shop)

    return play


def outcomes(report: dict) -> list[str]:
    return [detail["result"] for detail in report["details"]]


# What a check finds that changes the state it met: (status before, text before, the store's answer)
FINDS_A_REVOKED_TOKEN = pytest.param("active", None, REFUSES_THE_TOKEN, id="finds-a-revoked-token")
FINDS_IT_WELL_AGAIN = pytest.param("error", REVOKED, TAKES_THE_TOKEN, id="finds-it-well-again")


class TestTheScheduledCheck:
    @pytest.mark.parametrize("chosen", ["paused", "disconnected"])
    @pytest.mark.parametrize(("status", "text", "answer"), [FINDS_A_REVOKED_TOKEN, FINDS_IT_WELL_AGAIN])
    async def test_a_state_the_merchant_chose_meanwhile_stays(
        self, tasks, network, add_store, change, meanwhile, state, status, text, answer, chosen
    ):
        store = await add_store(status=status, error_message=text)
        network.answer("POST", graphql_url(), answer)
        meanwhile(change(store, status=chosen, error_message=None))

        report = await tasks._check_all_integration_health()

        assert await state(store) == (chosen, None)
        assert outcomes(report) == ["changed_meanwhile"]
        assert (report["checked"], report["healthy"], report["unhealthy"], report["recovered"]) == (1, 0, 0, 0)

    async def test_a_store_reconnected_meanwhile_is_not_asked_to_reconnect(
        self, tasks, network, add_store, change, meanwhile, state
    ):
        store = await add_store()
        network.answer("POST", graphql_url(), REFUSES_THE_TOKEN)
        meanwhile(change(store, access_token_encrypted=encrypt(NEW_TOKEN)))

        report = await tasks._check_all_integration_health()

        assert await state(store) == ("active", None)
        assert outcomes(report) == ["changed_meanwhile"]

    async def test_a_store_deleted_meanwhile_costs_no_other_store_its_result(
        self, tasks, network, add_store, change, meanwhile, state
    ):
        before = await add_store("before.myshopify.com", "error", REVOKED)
        deleted = await add_store()
        after = await add_store("after.myshopify.com", "error", REVOKED)
        for shop in ("before.myshopify.com", SHOP, "after.myshopify.com"):
            network.answer("POST", graphql_url(shop), TAKES_THE_TOKEN)
        meanwhile(change(deleted))

        report = await tasks._check_all_integration_health()

        assert [await state(store) for store in (before, deleted, after)] == [("active", None), None, ("active", None)]
        assert (report["checked"], report["recovered"]) == (3, 2)

    async def test_an_error_of_ours_is_told_by_its_type(self, tasks, add_store, state, monkeypatch):
        """Its text can hold a statement's values (BUG-711)."""
        store = await add_store()

        async def health_check(self, **_):
            raise RuntimeError("[parameters: ('merchant@shop.example',)]")

        monkeypatch.setattr(tasks.ShopifyService, "health_check", health_check)

        report = await tasks._check_all_integration_health()

        assert [(told["result"], told["error"]) for told in report["details"]] == [("exception", "RuntimeError")]
        [line] = [call.args[0] for call in tasks.logger.error.call_args_list]
        assert line.endswith("RuntimeError")
        assert await state(store) == ("active", None)

    async def test_a_store_disconnected_before_its_turn_stays_disconnected(
        self, tasks, network, add_store, change, meanwhile, state
    ):
        """All stores are read at the start. The token of the second cannot be read: nothing is asked for it."""
        first = await add_store(OTHER_SHOP)
        second = await add_store(access_token_encrypted=b"not a token")
        network.answer("POST", graphql_url(OTHER_SHOP), TAKES_THE_TOKEN)
        meanwhile(change(second, status="disconnected"), shop=OTHER_SHOP)

        await tasks._check_all_integration_health()

        assert (await state(first), await state(second)) == (("active", None), ("disconnected", None))

    async def test_the_results_so_far_are_kept_when_the_time_is_up(self, tasks, network, add_store, state):
        stores = {shop: await add_store(shop, "error", REVOKED) for shop in (SHOP, OTHER_SHOP)}
        asked = []

        def answer(request):
            asked.append(request.url.host)
            if len(asked) == 2:
                raise SoftTimeLimitExceeded
            return TAKES_THE_TOKEN

        for shop in stores:
            network.answer("POST", graphql_url(shop), answer)

        with pytest.raises(SoftTimeLimitExceeded):
            await tasks._check_all_integration_health()

        first, second = (stores[shop] for shop in asked)
        assert (await state(first), await state(second)) == (("active", None), ("error", REVOKED))

    @pytest.mark.parametrize(
        ("status", "text", "answer", "found"),
        [
            pytest.param("active", None, REFUSES_THE_TOKEN, ("error", REVOKED), id="revoked"),
            pytest.param("error", REVOKED, TAKES_THE_TOKEN, ("active", None), id="well-again"),
            pytest.param("active", None, TAKES_THE_TOKEN, ("active", None), id="well"),
            pytest.param("active", None, httpx.ConnectError("no route"), ("error", UNREACHABLE), id="unreachable"),
        ],
    )
    async def test_what_it_finds_is_written_when_nothing_changed(
        self, tasks, network, add_store, state, session_factory, tables, status, text, answer, found
    ):
        long_ago = datetime.now(UTC) - timedelta(days=1)
        store = await add_store(status=status, error_message=text, updated_at=long_ago)
        network.answer("POST", graphql_url(), answer)

        report = await tasks._check_all_integration_health()

        assert await state(store) == found
        async with session_factory() as session:
            assert (await session.get(tables.Integration, store)).updated_at > long_ago
        [detail] = report["details"]
        assert (detail["previous_status"], detail["new_status"]) == (status, found[0])

    async def test_a_token_that_cannot_be_read_asks_for_a_reconnect(self, tasks, network, add_store, state):
        store = await add_store(access_token_encrypted=b"not a token")

        report = await tasks._check_all_integration_health()

        assert await state(store) == ("error", UNREADABLE)
        assert (outcomes(report), report["errors"]) == (["decrypt_failed"], 1)
        assert network.requests == []

    async def test_a_store_that_limits_requests_counts_as_not_checked(self, tasks, network, add_store):
        await add_store()
        network.answer("POST", graphql_url(), TOO_MANY_REQUESTS)

        report = await tasks._check_all_integration_health()

        assert outcomes(report) == ["rate_limited"]
        assert (report["healthy"], report["unhealthy"], report["errors"]) == (0, 0, 1)

    async def test_an_error_of_ours_asks_no_merchant_to_reconnect(
        self, tasks, network, add_store, state, before_the_refresh
    ):
        """No second connection for the refresh: asyncpg's own errors are not SQLAlchemy's."""
        store = await add_store(**expired())
        other = await add_store(OTHER_SHOP, "error", REVOKED)
        network.answer("POST", graphql_url(OTHER_SHOP), TAKES_THE_TOKEN)

        async def no_connection(_session):
            raise ConnectionRefusedError("too many connections, password=secret")

        before_the_refresh(no_connection)

        report = await tasks._check_all_integration_health()

        assert (await state(store), await state(other)) == (("active", None), ("active", None))
        assert report["errors"] == 1
        assert [detail.get("error") for detail in report["details"]] in (
            ["ConnectionRefusedError", None],
            [None, "ConnectionRefusedError"],
        )
        assert "secret" not in str(tasks.logger.mock_calls)


class TestWhatACheckSaysNothingAbout:
    """Both checks."""

    @pytest.mark.parametrize("answer", [TOO_MANY_REQUESTS, THROTTLED], ids=["http-429", "throttled"])
    @pytest.mark.parametrize(("status", "text"), [("active", None), ("error", UNREACHABLE)])
    async def test_too_many_requests_change_nothing(self, check, network, add_store, state, status, text, answer):
        store = await add_store(status=status, error_message=text)
        network.answer("POST", graphql_url(), answer)

        await check(store)

        assert await state(store) == (status, text)

    async def test_but_from_a_woocommerce_store_they_do(self, check, network, add_store, state, tables):
        """
        WooCommerce has no limit of its own: the host or a firewall refuses, and that can last. Left
        ACTIVE, such a store cost each price verification and each hourly recommendation run minutes
        of waiting, up to the time limit that stops the run for all merchants.
        """
        store = await add_store(
            WOO_STORE, platform=tables.EcommercePlatform.WOOCOMMERCE, access_token_encrypted=encrypt("ck_key:cs_secret")
        )
        network.resolve("shop.example")
        network.answer("GET", f"{WOO_STORE}/wp-json/wc/v3/products?per_page=1", TOO_MANY_REQUESTS)

        await check(store)
        refused = await state(store)
        network.answer("GET", f"{WOO_STORE}/wp-json/wc/v3/products?per_page=1", httpx.Response(200, json=[]))
        await check(store)

        assert (refused, await state(store)) == (("error", HOST_LIMITS), ("active", None))

    @pytest.mark.parametrize("status", ["active", "error"])
    async def test_why_the_last_sync_failed_stays_readable(self, check, network, add_store, state, status):
        """BUG-952. In ERROR: the sync failed after a check had found the store unreachable."""
        store = await add_store(status=status, sync_status="error", error_message=SYNC_FAILED)
        network.answer("POST", graphql_url(), TAKES_THE_TOKEN)

        await check(store)

        assert await state(store) == ("active", SYNC_FAILED)

    @pytest.mark.parametrize(
        ("sync_status", "text"),
        [
            *(
                pytest.param("error", text, id=text[:24])
                for text in (REVOKED, UNREADABLE, UNREACHABLE, HOST_LIMITS, RECONNECT)
            ),
            pytest.param("error", RATE_LIMIT, id="written-before-this-version"),
            pytest.param("idle", SYNC_FAILED, id="a-later-sync-went-well"),
            pytest.param("syncing", SYNC_FAILED, id="a-new-sync-runs"),
            pytest.param("error", None, id="no-text"),
        ],
    )
    @pytest.mark.parametrize("status", ["active", "error"])
    async def test_any_other_text_goes(self, check, network, add_store, state, status, sync_status, text):
        """Also from an ACTIVE store: one in ERROR that was paused and resumed keeps the text."""
        store = await add_store(status=status, sync_status=sync_status, error_message=text)
        network.answer("POST", graphql_url(), TAKES_THE_TOKEN)

        await check(store)

        assert await state(store) == ("active", None)

    async def test_a_sync_that_fails_during_the_check_keeps_its_text(
        self, check, network, add_store, change, meanwhile, state
    ):
        store = await add_store()
        network.answer("POST", graphql_url(), TAKES_THE_TOKEN)
        meanwhile(change(store, sync_status="error", error_message=SYNC_FAILED))

        await check(store)

        assert await state(store) == ("active", SYNC_FAILED)


class TestARefreshTokenShopifyRefuses:
    """token_manager records it, under the shop's lock; a check adds nothing."""

    async def test_the_scheduled_check_keeps_the_code(self, tasks, network, add_store, state):
        store = await add_store(**expired())
        network.answer("POST", token_url(), REFUSES_THE_REFRESH)

        report = await tasks._check_all_integration_health()

        assert await state(store) == ("error", RECONNECT)
        assert (outcomes(report), report["errors"]) == (["credentials_invalid"], 1)
        # The log line of a wrong ENCRYPTION_KEY
        assert "decrypt" not in str(tasks.logger.mock_calls)

    async def test_the_merchants_check_keeps_the_code(self, merchant, network, add_store, state, caplog):
        store = await add_store(**expired())
        network.answer("POST", token_url(), REFUSES_THE_REFRESH)

        response = await merchant.get(f"/api/v1/integrations/{store}/health")

        assert (response.status_code, response.json()["status"]) == (200, "unhealthy")
        assert await state(store) == ("error", RECONNECT)
        assert "decrypt" not in caplog.text

    @pytest.mark.parametrize("chosen", ["paused", "disconnected"])
    async def test_a_state_the_merchant_chose_meanwhile_stays(
        self, check, network, add_store, change, meanwhile, state, chosen
    ):
        store = await add_store(**expired())
        network.answer("POST", token_url(), REFUSES_THE_REFRESH)
        meanwhile(change(store, status=chosen), during="refresh_access_token")

        await check(store)

        assert await state(store) == (chosen, None)

    async def test_nor_does_the_shops_other_store_lose_its_pause(
        self, check, network, add_store, change, meanwhile, state
    ):
        """An account can hold a shop twice, under two spellings of its address: both share the token pair."""
        store = await add_store(**expired())
        other = await add_store(f"https://{SHOP}/", **expired())
        network.answer("POST", token_url(), REFUSES_THE_REFRESH)
        paused = change(other, status="paused")
        for spelling in (SHOP, f"https://{SHOP}/"):  # the pair of either is the one sent
            meanwhile(paused, shop=spelling, during="refresh_access_token")

        await check(store)

        assert (await state(store), await state(other)) == (("error", RECONNECT), ("paused", None))

    async def test_the_rows_are_locked_as_an_update_locks_them_and_in_one_order(
        self, tasks, network, add_store, session_factory, tables
    ):
        """
        SQLite has no row locks: this reads the statements as Postgres gets them. FOR UPDATE would wait
        for each transaction that has inserted a product link of the store. And two transactions that
        lock the rows of a shop in different orders can deadlock: an uninstall takes them by id.
        """
        ids = sorted([await add_store(shop, **expired()) for shop in (SHOP, f"https://{SHOP}/", f"http://{SHOP}")])
        network.answer("POST", token_url(), REFUSES_THE_REFRESH)
        locks = []

        def remember(_connection, statement, _multiparams, params, _options):
            sql = str(statement.compile(dialect=postgresql.dialect()))
            if " FOR " in sql:
                locks.append((sql.partition(" FOR ")[2], *params.values()))

        manager = importlib.import_module("services.integration.token_manager")
        async with session_factory() as session:
            last = await session.get(tables.Integration, ids[-1])
            event.listen(session.get_bind(), "before_execute", remember)
            with pytest.raises(manager.CredentialsInvalidError):
                await manager.get_access_token(session, last)

        assert locks == [("NO KEY UPDATE", store) for store in ids]

    async def test_a_store_reconnected_while_the_next_one_is_asked_shows_no_text(
        self, tasks, network, add_store, change, meanwhile, state
    ):
        store = await add_store(**expired())
        await add_store(OTHER_SHOP)
        network.answer("POST", token_url(), REFUSES_THE_REFRESH)
        network.answer("POST", graphql_url(OTHER_SHOP), TAKES_THE_TOKEN)
        reconnected = change(store, status="active", error_message=None, access_token_encrypted=encrypt(NEW_TOKEN))
        meanwhile(reconnected, shop=OTHER_SHOP)

        await tasks._check_all_integration_health()

        assert network.sent == [("POST", token_url()), ("POST", graphql_url(OTHER_SHOP))]
        assert await state(store) == ("active", None)

    async def test_a_store_deleted_while_shopify_is_asked_is_no_server_error(
        self, merchant, network, add_store, change, meanwhile, state
    ):
        store = await add_store(**expired())
        network.answer("POST", token_url(), REFUSES_THE_REFRESH)
        meanwhile(change(store), during="refresh_access_token")

        response = await merchant.get(f"/api/v1/integrations/{store}/health")

        assert (response.status_code, response.json()["status"]) == (200, "unhealthy")
        assert await state(store) is None

    async def test_nor_does_it_cost_another_store_its_result(self, tasks, network, add_store, change, meanwhile, state):
        deleted = await add_store(**expired())
        others = [await add_store(shop, "error", REVOKED) for shop in (OTHER_SHOP, "third.myshopify.com")]
        network.answer("POST", token_url(), REFUSES_THE_REFRESH)
        for shop in (OTHER_SHOP, "third.myshopify.com"):
            network.answer("POST", graphql_url(shop), TAKES_THE_TOKEN)
        meanwhile(change(deleted), during="refresh_access_token")

        report = await tasks._check_all_integration_health()

        assert [await state(store) for store in (deleted, *others)] == [None, ("active", None), ("active", None)]
        assert (report["checked"], report["recovered"]) == (3, 2)

    async def test_a_store_deleted_before_its_refresh_costs_no_other_store_its_result(
        self, tasks, network, add_store, change, meanwhile, state
    ):
        other = await add_store(OTHER_SHOP, "error", REVOKED)
        deleted = await add_store(status="error", **expired())
        network.answer("POST", graphql_url(OTHER_SHOP), TAKES_THE_TOKEN)
        meanwhile(change(deleted), shop=OTHER_SHOP)

        await tasks._check_all_integration_health()

        assert (await state(other), await state(deleted)) == (("active", None), None)
        assert network.sent == [("POST", graphql_url(OTHER_SHOP))]


class TestTheMerchantsCheck:
    """GET /integrations/{id}/health."""

    async def test_a_disconnected_store_is_not_asked(self, merchant, network, add_store, state):
        """Its expired token is not refreshed either: that would replace the token pair of a store in no use."""
        store = await add_store(status="disconnected", **expired())

        response = await merchant.get(f"/api/v1/integrations/{store}/health")

        assert (response.status_code, response.json()["status"]) == (200, "unhealthy")
        assert network.requests == []
        assert await state(store) == ("disconnected", None)

    @pytest.mark.parametrize(
        ("answer", "health"),
        [
            pytest.param(TAKES_THE_TOKEN, "healthy", id="well"),
            pytest.param(REFUSES_THE_TOKEN, "unauthorized", id="revoked"),
            pytest.param(TOO_MANY_REQUESTS, "rate_limited", id="rate-limited"),
            pytest.param(httpx.ConnectError("no route"), "unhealthy", id="unreachable"),
        ],
    )
    async def test_a_paused_store_is_asked_and_stays_paused(self, merchant, network, add_store, state, answer, health):
        store = await add_store(status="paused")
        network.answer("POST", graphql_url(), answer)

        response = await merchant.get(f"/api/v1/integrations/{store}/health")

        assert (response.status_code, response.json()["status"]) == (200, health)
        assert await state(store) == ("paused", None)

    async def test_a_paused_store_whose_token_cannot_be_read_stays_paused(self, merchant, network, add_store, state):
        store = await add_store(status="paused", access_token_encrypted=b"not a token")

        response = await merchant.get(f"/api/v1/integrations/{store}/health")

        assert (response.status_code, response.json()["status"]) == (200, "unhealthy")
        assert await state(store) == ("paused", None)

    async def test_a_paused_store_whose_refresh_token_is_refused_stays_paused(
        self, merchant, network, add_store, state
    ):
        store = await add_store(status="paused", **expired())
        network.answer("POST", token_url(), REFUSES_THE_REFRESH)

        response = await merchant.get(f"/api/v1/integrations/{store}/health")

        assert (response.status_code, response.json()["status"]) == (200, "unhealthy")
        assert await state(store) == ("paused", None)

    @pytest.mark.parametrize(
        ("status", "text", "answer", "health", "found"),
        [
            pytest.param("active", None, REFUSES_THE_TOKEN, "unauthorized", ("error", REVOKED), id="revoked"),
            pytest.param("error", REVOKED, TAKES_THE_TOKEN, "healthy", ("active", None), id="well-again"),
        ],
    )
    async def test_what_it_finds_is_written_for_a_store_in_use(
        self, merchant, network, add_store, state, status, text, answer, health, found
    ):
        store = await add_store(status=status, error_message=text)
        network.answer("POST", graphql_url(), answer)

        response = await merchant.get(f"/api/v1/integrations/{store}/health")

        assert (response.status_code, response.json()["status"]) == (200, health)
        assert await state(store) == found

    @pytest.mark.parametrize("chosen", ["paused", "disconnected"])
    @pytest.mark.parametrize(("status", "text", "answer"), [FINDS_A_REVOKED_TOKEN, FINDS_IT_WELL_AGAIN])
    async def test_a_state_the_merchant_chose_meanwhile_stays(
        self, merchant, network, add_store, change, meanwhile, state, status, text, answer, chosen
    ):
        store = await add_store(status=status, error_message=text)
        network.answer("POST", graphql_url(), answer)
        meanwhile(change(store, status=chosen, error_message=None))

        response = await merchant.get(f"/api/v1/integrations/{store}/health")

        assert response.status_code == 200, response.text
        assert await state(store) == (chosen, None)

    async def test_a_store_deleted_meanwhile_is_no_server_error(
        self, merchant, network, add_store, change, meanwhile, state
    ):
        store = await add_store(status="error", error_message=REVOKED)
        network.answer("POST", graphql_url(), TAKES_THE_TOKEN)
        meanwhile(change(store))

        response = await merchant.get(f"/api/v1/integrations/{store}/health")

        assert (response.status_code, response.json()["status"]) == (200, "healthy")
        assert await state(store) is None

    async def test_an_error_of_ours_is_answered_as_one(self, merchant, add_store, state, before_the_refresh):
        """It was "unhealthy", and the store in ERROR with "Stored credentials are invalid"."""
        store = await add_store(**expired())

        async def no_connection(_session):
            raise ConnectionRefusedError("too many connections")

        before_the_refresh(no_connection)

        response = await merchant.get(f"/api/v1/integrations/{store}/health")

        assert response.status_code == 500
        assert await state(store) == ("active", None)
