"""
BUG-817 (2026-12-23): an uninstall that arrives after the app was installed again.

Shopify sends a delivery that failed again, for four hours. An app/uninstalled that arrived after
the merchant had installed the app again revoked the token of the new connection, disconnected
it and ended the plan: the store the merchant had just connected asked to be connected again.

Shopify says when the event happened (X-Shopify-Triggered-At). A token issued after it is of a
later installation, and is left alone, with its integration and its owner's plan. The rows keep
when an expiring token expires, an hour after it was issued, and when they were made. A token
whose time is not known, and any uninstall without a readable time, is handled as before.

Both routes that app/uninstalled arrives at are tested: the billing route, and the integration's
own route, where a shop whose webhooks were registered before 2026-12-01 sends it (BUG-815,
test_shopify_app_webhooks.py). Which connections and plans an uninstall ends otherwise is in
test_billing_webhooks.py, whose helpers and rows are used here.

Real routes, real services, a real AsyncSession on SQLite, the network replaced (conftest.py).
"""

# The imported fixtures are the tests' parameters of the same names:
# ruff: noqa: F811

import importlib
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from slowapi.errors import RateLimitExceeded
from sqlmodel import select

from tests.integration_security.conftest import BACKEND_URL
from tests.integration_security.test_billing_webhooks import (  # noqa: F401  fixtures and helpers
    SCOPES,
    SHOP,
    UNINSTALLED,
    UNINSTALLED_TEXT,
    charge,
    encrypt,
    webhook,
    world,
)
from tests.integration_security.test_shopify_app_webhooks import webhook_routes  # noqa: F401  a fixture

TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"

# When the merchant uninstalled the app, and how Shopify writes it.
EVENT = datetime(2026, 12, 23, 22, 10, 5, 123456, tzinfo=UTC)
TRIGGERED_AT = "2026-12-23T22:10:05.123456789Z"
LONG_BEFORE = EVENT - timedelta(days=30)
SINCE = EVENT + timedelta(minutes=2)

# The class itself, kept before `network` replaces httpx.AsyncClient (as conftest.py does).
_REAL_ASYNC_CLIENT = httpx.AsyncClient


def decrypt(token: bytes) -> str:
    return importlib.import_module("core.encryption").decrypt_token(token)


def written(moment: datetime) -> str:
    """The moment as Shopify writes it in X-Shopify-Triggered-At."""
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f000Z")


def token_issued(at: datetime) -> dict:
    """What token_manager.store_token_pair keeps of an expiring token that Shopify issued then, for an hour."""
    return {
        "access_token_encrypted": encrypt("shpat_expiring"),
        "refresh_token_encrypted": encrypt("shprt_expiring"),
        "token_expires_at": at + timedelta(hours=1),
        "scopes": SCOPES,
    }


@pytest_asyncio.fixture
async def client(routes, webhook_routes, network, session_factory):
    """
    The two routes app/uninstalled arrives at, and the OAuth callback, mounted where main.py
    mounts them. network: a request the test prepared no answer for fails it.
    """
    rate_limit = importlib.import_module("core.rate_limit")
    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)

    async def _get_session():
        async with session_factory() as request_session:
            yield request_session

    for module, prefix in (
        (routes.shopify_billing_webhooks, "/api/v1/integrations"),
        (routes.oauth, "/api/v1/integrations"),
        (webhook_routes, "/api/v1"),
    ):
        app.include_router(module.router, prefix=prefix)
        app.dependency_overrides[module.get_session] = _get_session
    rate_limit.limiter.reset()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with _REAL_ASYNC_CLIENT(transport=transport, base_url=BACKEND_URL) as http:
        yield http
    rate_limit.limiter.reset()


@pytest.fixture(params=["billing-route", "integrations-route"])
def uninstall(request, client, settings):
    """
    `await uninstall(integration_id)`: Shopify's app/uninstalled for SHOP arrives, at each of the
    two addresses. integration_id: the integration whose own route it is sent to (the billing
    route's address names none); triggered_at: the header, None for a delivery without it.
    """

    async def deliver(integration_id, triggered_at=TRIGGERED_AT):
        body, headers = webhook({"id": 1, "myshopify_domain": SHOP}, settings.SHOPIFY_CLIENT_SECRET)
        headers["X-Shopify-Topic"] = "app/uninstalled"
        if triggered_at is not None:
            headers["X-Shopify-Triggered-At"] = triggered_at.encode("latin-1")
        address = UNINSTALLED if request.param == "billing-route" else f"/api/v1/webhooks/shopify/{integration_id}"
        response = await client.post(address, content=body, headers=headers)
        assert (response.status_code, response.json()) == (200, {"status": "acknowledged"})

    return deliver


@pytest.fixture
def reinstall(client, signed, network):
    """
    `await reinstall()`: the app is installed again from Shopify, in a browser that is not signed
    in to ActualPrice, and the callback gets a new token ("shpat_new").
    """

    async def through_the_callback():
        pair = {"access_token": "shpat_new", "refresh_token": "shprt_new", "expires_in": 3600, "scope": "read_products"}
        created = {"webhookSubscription": {"id": "gid://shopify/WebhookSubscription/1"}, "userErrors": []}
        network.answer("POST", TOKEN_URL, httpx.Response(200, json=pair))
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"data": {"webhookSubscriptionCreate": created}}))
        query = signed({"code": "c0de", "shop": SHOP, "timestamp": str(int(datetime.now(UTC).timestamp()))})
        response = await client.get("/api/v1/integrations/oauth/callback", params=query)
        assert response.status_code == 302

    return through_the_callback


@pytest.fixture
def ended(tables):
    """ended(row): whether an uninstall ended this integration (a row of `world.state()`)."""
    after_an_uninstall = (tables.IntegrationStatus.DISCONNECTED, b"revoked", UNINSTALLED_TEXT)
    return lambda row: (row.status, row.token, row.error) == after_an_uninstall


@pytest.fixture
def everything(db, tables):
    """`await everything()`: every column of every integration and subscription."""

    async def read():
        db.expire_all()
        return {
            (model.__tablename__, row.id): row.model_dump()
            for model in (tables.Integration, tables.Subscription)
            for row in (await db.execute(select(model))).scalars().all()
        }

    return read


@pytest.fixture
def service(real_application_modules):
    return importlib.import_module("services.integration.shopify_uninstall")


# ---------------------------------------------------------------------------
# What a late uninstall leaves alone
# ---------------------------------------------------------------------------


class TestTheAppIsInstalledAgain:
    @pytest.mark.parametrize(
        ("status", "message"),
        [("ACTIVE", None), ("PAUSED", None), ("ERROR", "The store did not answer.")],
        ids=["active", "paused", "in-error"],
    )
    async def test_the_new_connection_its_message_and_the_plan_stay(
        self, uninstall, world, everything, tables, status, message
    ):
        """The new token is in the merchant's own integration, which is older than the uninstall."""
        merchant = await world.account("merchant", charge=charge(1))
        connected = await world.integration(
            user_id=merchant,
            status=tables.IntegrationStatus[status],
            error_message=message,
            created_at=LONG_BEFORE,
            **token_issued(SINCE),
        )
        before = await everything()

        await uninstall(connected)

        assert await everything() == before

    async def test_a_new_token_that_waits_for_its_claim_stays(self, uninstall, world, everything, tables):
        """Installed again by a browser that was not signed in: the integration belongs to nobody yet."""
        waiting = await world.integration(
            status=tables.IntegrationStatus.DISCONNECTED, created_at=LONG_BEFORE, **token_issued(SINCE)
        )
        before = await everything()

        await uninstall(waiting)

        assert await everything() == before

    async def test_an_integration_made_since_stays_whatever_token_it_holds(self, uninstall, world, everything):
        """A token without an expiry does not tell when it was issued. Its integration does: not before it was made."""
        merchant = await world.account("merchant", charge=charge(1))
        connected = await world.integration(
            user_id=merchant, created_at=SINCE, access_token_encrypted=encrypt("shpat_without_expiry")
        )
        before = await everything()

        await uninstall(connected)

        assert await everything() == before

    async def test_a_reinstall_through_the_callback_stays_until_the_next_uninstall(
        self, uninstall, reinstall, world, everything, tables, ended
    ):
        """
        The whole way: the shop is connected, it uninstalls the app, the delivery fails, the
        merchant opens the app again and the callback stores the new token. Then the delivery
        is sent again; later the app is uninstalled a second time.
        """
        now = datetime.now(UTC)
        merchant = await world.account("merchant", charge=charge(1))
        connected = await world.integration(
            user_id=merchant, created_at=now - timedelta(days=30), **token_issued(now - timedelta(minutes=50))
        )
        uninstalled_at = datetime.now(UTC)
        await reinstall()
        state, before = await world.state(), await everything()
        assert decrypt(state.integrations[connected].token) == "shpat_new"
        assert state.integrations[connected].status == tables.IntegrationStatus.ACTIVE
        assert state.subscriptions[merchant] == ("professional", "active")

        await uninstall(connected, written(uninstalled_at))

        assert await everything() == before

        await uninstall(connected, written(datetime.now(UTC)))

        after = await world.state()
        assert ended(after.integrations[connected])
        assert after.subscriptions[merchant] == ("free", "active")

    async def test_the_same_uninstall_sent_twice_ends_only_what_was_there(
        self, uninstall, world, everything, db, tables, ended
    ):
        """
        Shopify can send an event more than once, and a shop whose webhooks were registered before
        and after 2026-12-01 sends it to both addresses. In between, the merchant installed the
        app again and took another plan.
        """
        merchant = await world.account("merchant", charge=charge(1))
        connected = await world.integration(
            user_id=merchant, created_at=LONG_BEFORE, **token_issued(EVENT - timedelta(minutes=20))
        )
        await uninstall(connected)
        assert ended((await world.state()).integrations[connected])
        row = await db.get(tables.Integration, connected)
        row.status, row.error_message = tables.IntegrationStatus.ACTIVE, None
        for column, value in token_issued(SINCE).items():
            setattr(row, column, value)
        plan = (await db.execute(select(tables.Subscription))).scalars().one()
        plan.tier, plan.shopify_charge_id = "starter", charge(2)
        await db.commit()
        before = await everything()

        await uninstall(connected)

        assert await everything() == before


# ---------------------------------------------------------------------------
# What it still ends
# ---------------------------------------------------------------------------


class TestTheInstallationThatEnded:
    @pytest.mark.parametrize(
        ("seconds", "stays"),
        [(-3600, False), (-1, False), (0, False), (1, True)],
        ids=["an-hour-before", "a-second-before", "the-same-moment", "a-second-after"],
    )
    async def test_a_token_issued_before_the_uninstall_is_revoked(self, uninstall, world, ended, seconds, stays):
        """Told apart to the second, without a margin on either side."""
        merchant = await world.account("merchant", charge=charge(1))
        connected = await world.integration(
            user_id=merchant, created_at=LONG_BEFORE, **token_issued(EVENT + timedelta(seconds=seconds))
        )

        await uninstall(connected, written(EVENT))

        after = await world.state()
        assert ended(after.integrations[connected]) is not stays
        assert after.subscriptions[merchant] == (("professional", "active") if stays else ("free", "active"))

    async def test_a_token_from_before_that_was_claimed_since_is_revoked(self, uninstall, world, ended):
        """
        A token that waited for its claim, which the merchant claimed after the uninstall: it is in the
        integration they had started in the app by then (review of 2026-12-24).
        """
        merchant = await world.account("merchant", charge=charge(1))
        claimed = await world.integration(
            user_id=merchant, created_at=SINCE, **token_issued(EVENT - timedelta(minutes=20))
        )

        await uninstall(claimed, written(EVENT))

        after = await world.state()
        assert ended(after.integrations[claimed])
        assert after.subscriptions[merchant] == ("free", "active")

    @pytest.mark.parametrize("created_at", [LONG_BEFORE, EVENT], ids=["long-before", "the-same-moment"])
    async def test_a_token_without_an_expiry_on_an_older_integration_is_revoked(
        self, uninstall, world, ended, created_at
    ):
        """Nothing tells when it was issued: as before."""
        merchant = await world.account("merchant", charge=charge(1))
        connected = await world.integration(
            user_id=merchant, created_at=created_at, access_token_encrypted=encrypt("shpat_without_expiry")
        )

        await uninstall(connected)

        after = await world.state()
        assert ended(after.integrations[connected])
        assert after.subscriptions[merchant] == ("free", "active")

    @pytest.mark.parametrize("triggered_at", [None, "", "yesterday", "2026-12-23T22:10:05", "é"])
    async def test_without_a_time_that_can_be_read_every_connection_ends(self, uninstall, world, ended, triggered_at):
        """As before, also the connection made this minute."""
        merchant = await world.account("merchant", charge=charge(1))
        connected = await world.integration(user_id=merchant, **token_issued(datetime.now(UTC)))

        await uninstall(connected, triggered_at)

        after = await world.state()
        assert ended(after.integrations[connected])
        assert after.subscriptions[merchant] == ("free", "active")

    async def test_an_old_token_is_revoked_beside_a_new_one_of_the_same_account(self, uninstall, world, ended):
        """The shop's address typed two ways. The reinstall renewed one of the two connections: the plan stays."""
        merchant = await world.account("merchant", charge=charge(1))
        old = await world.integration(
            user_id=merchant,
            store_url="victim-store",
            created_at=LONG_BEFORE,
            **token_issued(EVENT - timedelta(minutes=20)),
        )
        new = await world.integration(user_id=merchant, created_at=LONG_BEFORE, **token_issued(SINCE))
        before = await world.state()

        await uninstall(old)

        after = await world.state()
        assert ended(after.integrations[old])
        assert after.integrations[new] == before.integrations[new]
        assert after.subscriptions[merchant] == ("professional", "active")

    async def test_a_reinstall_by_somebody_else_does_not_reach_the_connection_that_ended(
        self, uninstall, reinstall, world, ended
    ):
        """
        What an uninstall that nobody recorded led to (BUG-815): the old connection still linked
        the shop, and the callback gave it the shop's new token, whoever had installed the app.
        That token waits for the claim of whoever did.
        """
        now = datetime.now(UTC)
        former = await world.account("former", charge=charge(1))
        old = await world.integration(
            user_id=former, created_at=now - timedelta(days=30), **token_issued(now - timedelta(minutes=20))
        )

        await uninstall(old, written(datetime.now(UTC)))
        await reinstall()

        after = await world.state()
        assert ended(after.integrations.pop(old))
        assert [(row.user_id, decrypt(row.token)) for row in after.integrations.values()] == [(None, "shpat_new")]

    async def test_a_connection_only_started_since_keeps_no_plan(self, uninstall, world, tables, ended):
        """It holds no token: anyone signed in starts one for any shop name (POST /oauth/init)."""
        merchant = await world.account("merchant", charge=charge(1))
        old = await world.integration(
            user_id=merchant, created_at=LONG_BEFORE, **token_issued(EVENT - timedelta(minutes=20))
        )
        started = await world.integration(
            user_id=merchant,
            store_url="victim-store",
            status=tables.IntegrationStatus.DISCONNECTED,
            created_at=SINCE,
        )
        before = await world.state()

        await uninstall(old)

        after = await world.state()
        assert ended(after.integrations[old])
        assert after.integrations[started] == before.integrations[started]
        assert after.subscriptions[merchant] == ("free", "active")

    @pytest.mark.parametrize("token", ["old", "taken-out-of-use"])
    async def test_another_accounts_connection_from_before_ends_with_its_plan(
        self, uninstall, world, tables, ended, token
    ):
        """
        taken-out-of-use: the token migration wrote b"revoked" over it, because the merchant's
        connection holds the shop's newer token (BUG-811). No token, no time: as before.
        """
        merchant = await world.account("merchant", charge=charge(1))
        former = await world.account("former", charge=charge(2))
        new = await world.integration(user_id=merchant, created_at=LONG_BEFORE, **token_issued(SINCE))
        held = token_issued(EVENT - timedelta(minutes=20))
        if token == "taken-out-of-use":
            held = {"access_token_encrypted": b"revoked", "status": tables.IntegrationStatus.ERROR, "scopes": SCOPES}
        old = await world.integration(user_id=former, created_at=LONG_BEFORE, **held)
        before = await world.state()

        await uninstall(new)

        after = await world.state()
        assert ended(after.integrations[old])
        assert after.integrations[new] == before.integrations[new]
        assert after.subscriptions == {merchant: ("professional", "active"), former: ("free", "active")}


# ---------------------------------------------------------------------------
# The service
# ---------------------------------------------------------------------------


class TestTheService:
    async def test_it_answers_how_many_integrations_it_ended(self, service, session_factory, world):
        old = token_issued(EVENT - timedelta(minutes=20))
        await world.integration(created_at=LONG_BEFORE, **old)
        await world.integration(created_at=LONG_BEFORE, store_url="victim-store", **old)
        await world.integration(created_at=LONG_BEFORE, **token_issued(SINCE))
        await world.integration(created_at=LONG_BEFORE)  # never connected: b"pending"

        answers = []
        for shop in (SHOP, SHOP, "another-store.myshopify.com", "not a shop"):
            async with session_factory() as session:
                answers.append(await service.record_uninstall(session, shop, triggered_at=EVENT))

        assert answers == [2, 0, 0, 0]

    async def test_a_token_that_is_being_stored_when_it_arrives_stays(self, service, session_factory, world, tables):
        """The merchant installs the app again: the OAuth callback holds the shop's lock until it has stored the token."""
        merchant = await world.account("merchant", charge=charge(1))
        connected = await world.integration(
            user_id=merchant, created_at=LONG_BEFORE, **token_issued(EVENT - timedelta(minutes=20))
        )

        async with session_factory() as session:
            await session.get(tables.Integration, connected)  # as the integration's own route does
            execute = session.execute

            async def wait_for_the_callback(statement, *args, **kwargs):
                answer = await execute(statement, *args, **kwargs)
                if "pg_advisory_xact_lock" in str(statement):
                    async with session_factory() as callback:
                        row = await callback.get(tables.Integration, connected)
                        for column, value in token_issued(SINCE).items():
                            setattr(row, column, value)
                        await callback.commit()
                return answer

            session.execute = wait_for_the_callback
            assert await service.record_uninstall(session, SHOP, triggered_at=EVENT) == 0

        state = await world.state()
        assert decrypt(state.integrations[connected].token) == "shpat_expiring"
        assert state.integrations[connected].status == tables.IntegrationStatus.ACTIVE
        assert state.subscriptions == {merchant: ("professional", "active")}

    @pytest.mark.parametrize(
        ("header", "moment"),
        [
            ("2026-12-23T22:10:05.123456789Z", EVENT),
            ("2026-12-23T22:10:05.123456Z", EVENT),
            ("2026-12-23T22:10:05.5Z", EVENT.replace(microsecond=500000)),
            ("2026-12-23T22:10:05Z", EVENT.replace(microsecond=0)),
            ("2026-12-24T00:10:05.123456789+02:00", EVENT),
            (None, None),
            ("", None),
            ("now", None),
            ("1766527805", None),
            ("2026-13-23T22:10:05Z", None),
            ("2026-12-23", None),
            ("2026-12-23T22:10:05.123456789", None),
            ("0001-01-01T00:00:00+23:59", None),
            ("9999-12-31T23:59:59-23:59", None),
            ("é", None),
            ("9" * 5000, None),
        ],
    )
    def test_the_time_in_the_header(self, service, header, moment):
        """In UTC, or None. A time without an offset names no moment; the two at the ends of the calendar overflow."""
        read = service.parse_triggered_at(header)

        assert read == moment
        assert read is None or read.utcoffset() == timedelta(0)
