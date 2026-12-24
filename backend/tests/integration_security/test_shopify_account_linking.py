"""
Who gets a shop's Shopify access token.

Until 2026-11-30 any signed-in user could take over another merchant's Shopify connection
without any help from that merchant. POST /oauth/init with the merchant's shop name stored
an integration owned by the caller, with no token. When the merchant then installed or
opened the app, requests that Shopify really signed delivered the merchant's offline token
into that row and set it ACTIVE:

  A. the install route (the app's application_url, called on every install and every time
     the app is opened) found the row by its shop and wrote a new state into it, and the
     callback found the row by that state;
  B. a callback without a state found the row by its shop;
  C. the merchant followed an authorize link carrying the state /oauth/init had returned
     to the caller.

The caller could then use the merchant's store with the merchant's token and cancel or
replace the merchant's app subscription. Shopify's HMAC does not help here: every request
involved really is signed by Shopify.

Now an integration that a user started and that has never held a token receives the token
only when the browser completing the callback is signed in as that user. Otherwise the
token goes into a new integration that nobody owns, and only the browser that completed
OAuth is sent its id (the claim page). Claiming needs a signed-in user; a claimer who
already has an integration for that shop gets the token there.

Real routes, real services, a real AsyncSession on SQLite, the network replaced (see
conftest.py). Being signed in is real too: the session cookie get_current_user reads.
"""

import importlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlmodel import select

CALLBACK = "/api/v1/integrations/oauth/callback"
INSTALL = "/api/v1/integrations/shopify/install"
INIT = "/api/v1/integrations/oauth/init"

SHOP = "victim-store.myshopify.com"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
CODE = "c0de4the5hop1ssued8y5hopify"
HOST = "YWRtaW4uc2hvcGlmeS5jb20vc3RvcmUvdmljdGltLXN0b3Jl"
MERCHANTS_TOKEN = "shpat_the_merchants_real_offline_token"
OLD_TOKEN = "shpat_an_older_token_of_the_same_shop"
# Where a flow Shopify started (an install route's state, or none) ends since R10-A: the app
# inside the merchant's admin (conftest.CLIENT_ID). test_shopify_embedded_entry.py has the rule.
APP_IN_THE_ADMIN = "https://admin.shopify.com/store/victim-store/apps/test-client-id"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def signed_in(user, expires_delta=None) -> dict[str, str]:
    """The request headers of a browser signed in as `user`: the httpOnly cookie login sets."""
    token = importlib.import_module("core.security").create_access_token({"sub": str(user.id)}, expires_delta)
    return {"Cookie": f"ssp_access_token={token}"}


def as_bearer(user) -> dict[str, str]:
    token = importlib.import_module("core.security").create_access_token({"sub": str(user.id)})
    return {"Authorization": f"Bearer {token}"}


def decrypt(ciphertext: bytes) -> str:
    return importlib.import_module("core.encryption").decrypt_token(ciphertext)


def encrypt(plaintext: str) -> bytes:
    return importlib.import_module("core.encryption").encrypt_token(plaintext)


def location(response) -> SimpleNamespace:
    parts = urlsplit(response.headers["location"])
    return SimpleNamespace(
        origin=f"{parts.scheme}://{parts.netloc}", path=parts.path, query=dict(parse_qsl(parts.query))
    )


def snapshot(row) -> SimpleNamespace:
    """The values of a row now: the ORM object itself always shows what was loaded last."""
    return SimpleNamespace(
        id=row.id,
        user_id=row.user_id,
        status=row.status,
        store_url=row.store_url,
        access_token_encrypted=row.access_token_encrypted,
        oauth_state=row.oauth_state,
    )


async def integrations(db, tables) -> list:
    db.expire_all()
    return list((await db.execute(select(tables.Integration))).scalars().all())


async def integration(db, tables, integration_id):
    [row] = [row for row in await integrations(db, tables) if row.id == integration_id]
    return row


async def add_integration(db, tables, **fields) -> SimpleNamespace:
    defaults = {
        "platform": tables.EcommercePlatform.SHOPIFY,
        "store_url": SHOP,
        "status": tables.IntegrationStatus.DISCONNECTED,
        "access_token_encrypted": b"pending",
    }
    row = tables.Integration(**{**defaults, **fields})
    db.add(row)
    await db.commit()
    return snapshot(row)


def webhook_created(_request) -> httpx.Response:
    body = {
        "data": {"webhookSubscriptionCreate": {"webhookSubscription": {"id": "gid://shopify/W/1"}, "userErrors": []}}
    }
    return httpx.Response(200, json=body)


@pytest_asyncio.fixture
async def people(db, tables):
    """
    Two accounts: the merchant who owns the shop, and another signed-in user. Plain
    values, not the rows: the helpers above expire everything the test session holds.
    """

    async def account(name):
        user = tables.User(email=f"{name}@example.test", hashed_password="not-used-here", is_active=True)
        db.add(user)
        await db.commit()
        return SimpleNamespace(id=user.id)

    return SimpleNamespace(merchant=await account("merchant"), attacker=await account("attacker"))


@pytest.fixture
def app(make_app, routes, network, session_factory, signed):
    """
    The install, OAuth and claim routes, with the shop answering the code exchange with
    the merchant's token. Nobody is signed in unless a request carries the cookie.
    """
    network.answer(
        "POST", TOKEN_URL, httpx.Response(200, json={"access_token": MERCHANTS_TOKEN, "scope": "read_products"})
    )
    network.answer("POST", GRAPHQL_URL, webhook_created)
    client = make_app(routes.shopify_install, routes.oauth, session=session_factory)

    async def start(user, store_url=SHOP):
        """POST /oauth/init as `user`: what anyone signed in can do with any shop name."""
        response = await client.post(
            INIT, json={"platform": "shopify", "store_url": store_url}, headers=signed_in(user)
        )
        assert response.status_code == 200, response.text
        return response.json()["state"]

    async def install(headers=None):
        """
        Shopify's signed request to the app's application_url; returns the state handed to
        Shopify. Signed now: since BUG-487 the install route refuses an old timestamp.
        """
        timestamp = str(int(datetime.now(UTC).timestamp()))
        response = await client.get(
            INSTALL, params=signed({"shop": SHOP, "host": HOST, "timestamp": timestamp}), headers=headers or {}
        )
        assert response.status_code == 307, response.text
        return dict(parse_qsl(urlsplit(response.headers["location"]).query))["state"]

    async def complete(headers=None, **params):
        """Shopify's signed redirect to the callback, in the browser of whoever completed OAuth (signed now: BUG-361)."""
        query = {"code": CODE, "shop": SHOP, "timestamp": str(int(datetime.now(UTC).timestamp())), **params}
        query = {name: value for name, value in query.items() if value is not None}
        return await client.get(CALLBACK, params=signed(query), headers=headers or {})

    async def claim(integration_id, user):
        return await client.post(f"/api/v1/integrations/{integration_id}/claim", headers=signed_in(user))

    return SimpleNamespace(client=client, start=start, install=install, complete=complete, claim=claim, network=network)


async def assert_kept_for_a_claim(response, db, tables, settings, before, *, into_the_admin=False) -> SimpleNamespace:
    """
    The token went into a new integration nobody owns, the browser was sent to the claim
    page with that integration's id, and the integration that had been started (`before`,
    a snapshot) is as it was except that its state is used up. Returns the new one.

    into_the_admin: Shopify started the flow (an install route's state, or none). Since
    R10-A the browser goes back into the app inside the admin, and there the exchange
    offers that integration's claim (ShopifySessionService.link_for_shop, which the
    embedded session uses).
    """
    assert response.status_code == 302, response.text
    if into_the_admin:
        assert response.headers["location"] == APP_IN_THE_ADMIN
        session_service = importlib.import_module("services.integration.shopify_session_service")
        link = await session_service.ShopifySessionService(db).link_for_shop(SHOP)
        claim_id = link.claim_integration_id
        assert claim_id is not None
    else:
        target = location(response)
        assert (target.origin, target.path) == (settings.FRONTEND_URL, "/integrations/claim")
        assert target.query == {"platform": "shopify", "integration_id": target.query.get("integration_id")}
        claim_id = UUID(target.query["integration_id"])

    unclaimed = snapshot(await integration(db, tables, claim_id))
    assert unclaimed.id != before.id
    assert (unclaimed.user_id, unclaimed.status, unclaimed.store_url, unclaimed.oauth_state) == (
        None,
        tables.IntegrationStatus.DISCONNECTED,
        SHOP,
        None,
    )
    assert decrypt(unclaimed.access_token_encrypted) == MERCHANTS_TOKEN

    after = snapshot(await integration(db, tables, before.id))
    assert (after.user_id, after.access_token_encrypted, after.status, after.store_url) == (
        before.user_id,
        before.access_token_encrypted,
        before.status,
        before.store_url,
    )
    assert after.oauth_state is None
    return unclaimed


# ---------------------------------------------------------------------------
# A shop name typed by someone else: the three ways in
# ---------------------------------------------------------------------------


class TestShopRegisteredInAdvanceBySomeoneElse:
    async def test_a_install_then_signed_callback(self, app, db, tables, people, settings):
        await app.start(people.attacker)
        [started] = map(snapshot, await integrations(db, tables))
        state = await app.install()  # the merchant installs (or opens) the app

        response = await app.complete(state=state, host=HOST)

        await assert_kept_for_a_claim(response, db, tables, settings, started, into_the_admin=True)
        assert app.network.sent == [("POST", TOKEN_URL)]  # and no webhooks registered with the merchant's token

    async def test_b_signed_callback_without_state(self, app, db, tables, people, settings):
        await app.start(people.attacker)
        [started] = map(snapshot, await integrations(db, tables))

        response = await app.complete(host=HOST)

        await assert_kept_for_a_claim(response, db, tables, settings, started, into_the_admin=True)
        assert app.network.sent == [("POST", TOKEN_URL)]

    @pytest.mark.parametrize("merchant_signed_in", [False, True], ids=["merchant-signed-out", "merchant-signed-in"])
    async def test_c_merchant_follows_a_link_with_the_attackers_state(
        self, app, db, tables, people, settings, merchant_signed_in
    ):
        attackers_state = await app.start(people.attacker)
        [started] = map(snapshot, await integrations(db, tables))

        response = await app.complete(
            state=attackers_state, headers=signed_in(people.merchant) if merchant_signed_in else None
        )

        await assert_kept_for_a_claim(response, db, tables, settings, started)
        assert app.network.sent == [("POST", TOKEN_URL)]

    async def test_the_merchant_claims_the_token_and_the_attacker_has_nothing(self, app, db, tables, people, settings):
        await app.start(people.attacker)
        [started] = map(snapshot, await integrations(db, tables))
        response = await app.complete(state=await app.install(), host=HOST)
        unclaimed = await assert_kept_for_a_claim(response, db, tables, settings, started, into_the_admin=True)

        attackers_own = await app.claim(started.id, people.attacker)
        merchants = await app.claim(unclaimed.id, people.merchant)

        assert attackers_own.status_code == 404  # it is the attacker's row already, and holds no token
        assert merchants.status_code == 200, merchants.text
        assert merchants.json() == {"ok": True, "integration_id": str(unclaimed.id), "status": "active"}
        claimed = await integration(db, tables, unclaimed.id)
        assert (claimed.user_id, claimed.status) == (people.merchant.id, tables.IntegrationStatus.ACTIVE)
        assert decrypt(claimed.access_token_encrypted) == MERCHANTS_TOKEN
        attackers = [row for row in await integrations(db, tables) if row.user_id == people.attacker.id]
        assert [row.access_token_encrypted for row in attackers] == [b"pending"]

    async def test_whatever_the_attacker_does_with_the_row_carries_no_token(
        self, app, make_app, routes, session_factory, db, tables, people
    ):
        """The verifier's probe went on to cancel the merchant's subscription; the row now gives nothing to use."""
        await app.start(people.attacker)
        [started] = map(snapshot, await integrations(db, tables))
        await app.complete(state=await app.install(), host=HOST)
        attacker = make_app(routes.crud, routes.shopify_billing, session=session_factory)
        app.network.requests.clear()

        forced = await attacker.patch(
            f"/api/v1/integrations/{started.id}", json={"status": "active"}, headers=signed_in(people.attacker)
        )
        await attacker.post(
            "/api/v1/integrations/shopify/billing/cancel",
            json={"shop_domain": SHOP},
            headers=signed_in(people.attacker),
        )

        assert forced.status_code == 409, forced.text  # it stays DISCONNECTED (BUG-816)
        assert app.network.requests == []
        assert (await integration(db, tables, started.id)).access_token_encrypted == b"pending"


# ---------------------------------------------------------------------------
# The merchant's own connection, started in the app (Path 2 of the callback)
# ---------------------------------------------------------------------------


class TestConnectionStartedInTheApp:
    @pytest.mark.parametrize("signed_in_by", ["cookie", "bearer"])
    async def test_signed_in_as_the_user_who_started_it_links_directly(
        self, app, db, tables, people, settings, signed_in_by
    ):
        state = await app.start(people.merchant)
        [started] = map(snapshot, await integrations(db, tables))
        headers = signed_in(people.merchant) if signed_in_by == "cookie" else as_bearer(people.merchant)

        response = await app.complete(state=state, headers=headers)

        assert response.status_code == 302, response.text
        target = location(response)
        assert (target.origin, target.path) == (settings.FRONTEND_URL, "/integrations")
        assert target.query == {"connected": "true", "integration_id": str(started.id), "platform": "shopify"}
        [row] = await integrations(db, tables)
        assert (row.id, row.user_id, row.status) == (started.id, people.merchant.id, tables.IntegrationStatus.ACTIVE)
        assert decrypt(row.access_token_encrypted) == MERCHANTS_TOKEN
        assert app.network.sent == [("POST", TOKEN_URL)] + [("POST", GRAPHQL_URL)] * 5  # webhooks registered

    async def test_embedded_completion_signed_in_ends_on_the_integrations_page(self, app, db, tables, people):
        state = await app.start(people.merchant)
        [started] = map(snapshot, await integrations(db, tables))

        response = await app.complete(state=state, host=HOST, headers=signed_in(people.merchant))

        # started in the app: Path 2; `host` selects nothing and is not passed on (R10-A)
        assert location(response).query == {
            "connected": "true",
            "integration_id": str(started.id),
            "platform": "shopify",
        }
        assert (await integration(db, tables, started.id)).status == tables.IntegrationStatus.ACTIVE

    async def test_through_the_install_route_while_signed_in(self, app, db, tables, people):
        """Connect pressed in the app, then Shopify loads the app's install URL: its callback finds the merchant's row."""
        await app.start(people.merchant)
        [started] = map(snapshot, await integrations(db, tables))
        state = await app.install()

        response = await app.complete(state=state, host=HOST, headers=signed_in(people.merchant))

        assert response.headers["location"] == APP_IN_THE_ADMIN  # the install route's state (R10-A)
        [row] = await integrations(db, tables)
        assert (row.id, row.user_id, row.status) == (started.id, people.merchant.id, tables.IntegrationStatus.ACTIVE)

    @pytest.mark.parametrize(
        "headers",
        [
            pytest.param(lambda people: {}, id="no-session"),
            pytest.param(lambda people: signed_in(people.attacker), id="someone-else"),
            pytest.param(lambda people: signed_in(people.merchant, timedelta(minutes=-1)), id="expired"),
            pytest.param(lambda people: {"Cookie": "ssp_access_token=not-a-jwt"}, id="garbage"),
            pytest.param(lambda people: signed_in(SimpleNamespace(id=uuid4())), id="unknown-user"),
        ],
    )
    async def test_without_the_starters_session_the_token_waits_for_a_claim(
        self, app, db, tables, people, settings, headers
    ):
        state = await app.start(people.merchant)
        [started] = map(snapshot, await integrations(db, tables))

        response = await app.complete(state=state, headers=headers(people))

        await assert_kept_for_a_claim(response, db, tables, settings, started)

    async def test_a_deactivated_account_does_not_count_as_signed_in(self, app, db, tables, people, settings):
        state = await app.start(people.merchant)
        [started] = map(snapshot, await integrations(db, tables))
        merchant = (await db.execute(select(tables.User).where(tables.User.id == people.merchant.id))).scalars().one()
        merchant.is_active = False
        await db.commit()

        response = await app.complete(state=state, headers=signed_in(people.merchant))

        await assert_kept_for_a_claim(response, db, tables, settings, started)

    async def test_claiming_it_afterwards_puts_the_token_into_the_merchants_own_row(
        self, app, db, tables, people, settings
    ):
        """The browser did not send the session to the callback (third-party cookies blocked): one more step."""
        state = await app.start(people.merchant, store_url=f"https://{SHOP}")  # stored as typed
        [started] = map(snapshot, await integrations(db, tables))
        unclaimed = await assert_kept_for_a_claim(await app.complete(state=state), db, tables, settings, started)

        response = await app.claim(unclaimed.id, people.merchant)

        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True, "integration_id": str(started.id), "status": "active"}
        [row] = await integrations(db, tables)  # the unclaimed one is gone: no duplicate
        assert (row.id, row.user_id, row.status, row.store_url) == (
            started.id,
            people.merchant.id,
            tables.IntegrationStatus.ACTIVE,
            f"https://{SHOP}",
        )
        assert decrypt(row.access_token_encrypted) == MERCHANTS_TOKEN
        assert row.scopes == ["read_products"]
        assert (row.oauth_state, row.error_message) == (None, None)

    async def test_reconnect_keeps_the_integration_and_what_hangs_on_it(self, app, db, tables, people, settings):
        """
        Reconnect from ERROR leaves the token in place until the new one arrives (until
        2026-12-21 it was emptied, and with it the record of whose connection of the shop is
        the current one). The integration links the shop, so the new token goes into it
        without a claim, even when the callback sees no session; the links stay.
        """
        existing = await add_integration(
            db,
            tables,
            user_id=people.merchant.id,
            status=tables.IntegrationStatus.ERROR,
            access_token_encrypted=encrypt(OLD_TOKEN),
        )
        product = tables.Product(user_id=people.merchant.id, name="Widget", sku="W-1")
        db.add(product)
        await db.commit()
        db.add(
            tables.ProductIntegrationLink(product_id=product.id, integration_id=existing.id, external_product_id="1")
        )
        await db.commit()
        state = await app.start(people.merchant)  # Reconnect
        started = snapshot(await integration(db, tables, existing.id))
        assert (decrypt(started.access_token_encrypted), started.status) == (OLD_TOKEN, tables.IntegrationStatus.ERROR)

        response = await app.complete(state=state)

        assert location(response).query["integration_id"] == str(existing.id)
        [row] = await integrations(db, tables)
        assert (row.id, row.status) == (existing.id, tables.IntegrationStatus.ACTIVE)
        assert decrypt(row.access_token_encrypted) == MERCHANTS_TOKEN
        db.expire_all()
        [kept] = (await db.execute(select(tables.ProductIntegrationLink))).scalars().all()
        assert kept.integration_id == existing.id


# ---------------------------------------------------------------------------
# Reinstalls, and which row an install continues
# ---------------------------------------------------------------------------


class TestReinstall:
    async def test_a_row_that_holds_a_token_gets_the_new_one_without_a_session(self, app, db, tables, people):
        """Its owner completed OAuth for this shop before: the app opened again, or reinstalled."""
        existing = await add_integration(
            db,
            tables,
            user_id=people.merchant.id,
            status=tables.IntegrationStatus.ERROR,
            access_token_encrypted=encrypt(OLD_TOKEN),
        )

        response = await app.complete(state=await app.install(), host=HOST)

        assert response.headers["location"] == APP_IN_THE_ADMIN  # the install route's state (R10-A)
        [row] = await integrations(db, tables)
        assert (row.id, row.status) == (existing.id, tables.IntegrationStatus.ACTIVE)
        assert decrypt(row.access_token_encrypted) == MERCHANTS_TOKEN

    async def test_a_row_marked_revoked_by_the_uninstall_webhook_is_not_trusted(
        self, app, db, tables, people, settings
    ):
        """
        app/uninstalled writes b"revoked" into whichever row of the shop it finds, which
        can be a row registered in advance by someone else: the placeholder proves nothing.
        """
        started = await add_integration(db, tables, user_id=people.attacker.id, access_token_encrypted=b"revoked")

        response = await app.complete(state=await app.install(), host=HOST)

        await assert_kept_for_a_claim(response, db, tables, settings, started, into_the_admin=True)


# ---------------------------------------------------------------------------
# POST /oauth/init and integrations nobody owns
# ---------------------------------------------------------------------------


class TestOAuthInitLeavesUnownedIntegrationsAlone:
    """
    Until 2026-11-30 /oauth/init adopted an unowned integration of the shop it was given
    (an App Store install not claimed yet) and emptied its token: anyone signed in could
    undo a merchant's install by typing the shop's name, and the merchant had to install
    again. A claim now merges into the claimer's own integration of the shop, so nothing
    needs adopting.
    """

    async def test_typing_the_shops_name_does_not_undo_an_unclaimed_install(self, app, db, tables, people):
        first = await app.complete(state=await app.install(), host=HOST)  # App Store install, nobody signed in
        [installed] = map(snapshot, await integrations(db, tables))
        assert first.headers["location"] == APP_IN_THE_ADMIN  # the install route's state (R10-A)
        assert decrypt(installed.access_token_encrypted) == MERCHANTS_TOKEN

        await app.start(people.attacker)  # someone else types the shop's name

        after = snapshot(await integration(db, tables, installed.id))
        assert (after.user_id, after.access_token_encrypted, after.oauth_state) == (
            None,
            installed.access_token_encrypted,
            None,
        )
        attackers = [row for row in await integrations(db, tables) if row.user_id == people.attacker.id]
        assert [(row.access_token_encrypted, row.status) for row in attackers] == [
            (b"pending", tables.IntegrationStatus.DISCONNECTED)
        ]

        # The merchant opens the app again: that exchange retires the install's token, so the
        # new one waits in an integration of its own, and the browser goes back into the admin
        # (R10-A), where the exchange offers that integration's claim.
        reopened = await app.complete(state=await app.install(), host=HOST)
        session_service = importlib.import_module("services.integration.shopify_session_service")
        kept = (await session_service.ShopifySessionService(db).link_for_shop(SHOP)).claim_integration_id
        claimed = await app.claim(kept, people.merchant)

        assert reopened.headers["location"] == APP_IN_THE_ADMIN
        assert kept is not None and kept != installed.id
        assert claimed.json() == {"ok": True, "integration_id": str(kept), "status": "active"}
        row = await integration(db, tables, kept)
        assert (row.user_id, row.status) == (people.merchant.id, tables.IntegrationStatus.ACTIVE)
        assert decrypt(row.access_token_encrypted) == MERCHANTS_TOKEN
        assert [
            row.access_token_encrypted for row in await integrations(db, tables) if row.user_id == people.attacker.id
        ] == [b"pending"]

    async def test_someone_elses_init_during_an_install_leaves_the_install_to_complete(
        self, app, db, tables, people, settings
    ):
        """
        The merchant is on Shopify's page. Before Shopify's redirect comes back, someone else
        types the shop's name into /oauth/init: the only integration of the shop is theirs. The
        merchant's install completes all the same, and they get nothing of it. (Until 2026-12-23
        the install waited in an integration of its own, whose state /oauth/init must not replace.)
        """
        state = await app.install()

        await app.start(people.attacker)
        [started] = map(snapshot, await integrations(db, tables))
        response = await app.complete(state=state, host=HOST)

        await assert_kept_for_a_claim(response, db, tables, settings, started, into_the_admin=True)
        assert (started.user_id, started.access_token_encrypted) == (people.attacker.id, b"pending")

    async def test_the_merchant_connecting_in_the_app_next_to_an_unclaimed_install(self, app, db, tables, people):
        """
        In-app connect, session on the redirect: an integration of the merchant's own. That
        exchange retired the install's token, so the install is deleted with it and can no
        longer be claimed (until 2026-12-21 its claim put the retired token into the
        merchant's integration).
        """
        await app.complete(state=await app.install(), host=HOST)
        [installed] = map(snapshot, await integrations(db, tables))
        state = await app.start(people.merchant)
        [started] = [snapshot(row) for row in await integrations(db, tables) if row.id != installed.id]

        response = await app.complete(state=state, headers=signed_in(people.merchant))

        assert location(response).query["integration_id"] == str(started.id)
        assert (await app.claim(installed.id, people.merchant)).status_code == 404
        [row] = await integrations(db, tables)  # one integration for the shop
        assert (row.id, row.user_id, row.status) == (started.id, people.merchant.id, tables.IntegrationStatus.ACTIVE)
        assert decrypt(row.access_token_encrypted) == MERCHANTS_TOKEN


class TestAppStoreInstallWhileSignedIn:
    @pytest.mark.parametrize("host", [HOST, None], ids=["embedded", "direct"])
    async def test_a_new_install_completed_while_signed_in_is_continued_as_before(
        self, app, db, tables, people, settings, host
    ):
        """
        An integration nobody owns is not kept for a claim because the browser happens to
        be signed in to some account: Path 1 or Path 3 as before, one integration.
        (The regression verifier's test.)
        """
        state = await app.install()

        response = await app.complete(state=state, host=host, headers=signed_in(people.merchant))

        [row] = await integrations(db, tables)  # no second integration
        assert row.user_id is None
        assert decrypt(row.access_token_encrypted) == MERCHANTS_TOKEN
        assert response.headers["location"] == APP_IN_THE_ADMIN  # with a host or without (R10-A)


class TestTheRowAnInstallContinues:
    """
    The row registered in advance is stored first (the database returns it first) and
    changed last: neither "the first row" nor "the latest row" may decide. (The callback chooses;
    until 2026-12-23 the install route did, and wrote its state into the row.)
    """

    @pytest_asyncio.fixture
    async def registered_first_and_touched_last(self, db, tables, people):
        registered = await add_integration(db, tables, user_id=people.attacker.id)

        async def touch():
            row = await integration(db, tables, registered.id)
            row.updated_at = datetime.now(UTC) + timedelta(minutes=5)
            await db.commit()

        return SimpleNamespace(row=registered, touch=touch)

    async def test_a_row_holding_a_token_before_one_registered_in_advance(
        self, app, db, tables, people, registered_first_and_touched_last
    ):
        registered = registered_first_and_touched_last
        merchants = await add_integration(
            db, tables, user_id=people.merchant.id, access_token_encrypted=encrypt(OLD_TOKEN)
        )
        await registered.touch()

        await app.complete(state=await app.install(), headers=signed_in(people.merchant))  # its row is DISCONNECTED

        assert decrypt((await integration(db, tables, merchants.id)).access_token_encrypted) == MERCHANTS_TOKEN
        assert (await integration(db, tables, registered.row.id)).access_token_encrypted == b"pending"
        assert len(await integrations(db, tables)) == 2

    async def test_an_unowned_row_before_one_registered_in_advance(
        self, app, db, tables, registered_first_and_touched_last
    ):
        registered = registered_first_and_touched_last
        unowned = await add_integration(db, tables)
        await registered.touch()

        await app.complete(state=await app.install())

        assert decrypt((await integration(db, tables, unowned.id)).access_token_encrypted) == MERCHANTS_TOKEN
        assert (await integration(db, tables, registered.row.id)).access_token_encrypted == b"pending"
        assert len(await integrations(db, tables)) == 2

    async def test_a_callback_without_state_uses_the_same_order(
        self, app, db, tables, people, registered_first_and_touched_last
    ):
        """
        The merchant's connection is in ERROR, not DISCONNECTED: since 2026-12-16 a
        disconnected one gets a token without its owner's session no more
        (test_shopify_shop_lookup.py).
        """
        registered = registered_first_and_touched_last
        merchants = await add_integration(
            db,
            tables,
            user_id=people.merchant.id,
            status=tables.IntegrationStatus.ERROR,
            access_token_encrypted=encrypt(OLD_TOKEN),
        )
        await registered.touch()

        response = await app.complete(host=HOST)

        assert response.headers["location"] == APP_IN_THE_ADMIN  # no state: Shopify started it (R10-A)
        assert decrypt((await integration(db, tables, merchants.id)).access_token_encrypted) == MERCHANTS_TOKEN
        assert (await integration(db, tables, registered.row.id)).access_token_encrypted == b"pending"


# ---------------------------------------------------------------------------
# Claiming
# ---------------------------------------------------------------------------


class TestClaim:
    @pytest.mark.parametrize("placeholder", [b"pending", b"revoked", b""])
    async def test_an_unowned_integration_without_a_real_token_cannot_be_claimed(
        self, app, db, tables, people, placeholder
    ):
        row = await add_integration(db, tables, access_token_encrypted=placeholder)

        response = await app.claim(row.id, people.merchant)

        assert response.status_code == 400
        assert (await integration(db, tables, row.id)).user_id is None

    async def test_without_an_integration_for_that_shop_the_claimer_gets_this_one(self, app, db, tables, people):
        other_shop = await add_integration(
            db, tables, user_id=people.merchant.id, store_url="another-store.myshopify.com"
        )
        unowned = await add_integration(db, tables, access_token_encrypted=encrypt(MERCHANTS_TOKEN))

        response = await app.claim(unowned.id, people.merchant)

        assert response.json() == {"ok": True, "integration_id": str(unowned.id), "status": "active"}
        claimed = await integration(db, tables, unowned.id)
        assert (claimed.user_id, claimed.status) == (people.merchant.id, tables.IntegrationStatus.ACTIVE)
        assert (await integration(db, tables, other_shop.id)).access_token_encrypted == b"pending"

    @pytest.mark.parametrize("typed", ["victim-store", f"https://{SHOP}", SHOP.upper()])
    async def test_the_claimers_own_row_for_the_shop_gets_the_token_however_it_was_typed(
        self, app, db, tables, people, typed
    ):
        own = await add_integration(db, tables, user_id=people.merchant.id, store_url=typed)
        unowned = await add_integration(db, tables, access_token_encrypted=encrypt(MERCHANTS_TOKEN))

        response = await app.claim(unowned.id, people.merchant)

        assert response.json() == {"ok": True, "integration_id": str(own.id), "status": "active"}
        [row] = await integrations(db, tables)
        assert (row.id, row.user_id, row.status) == (own.id, people.merchant.id, tables.IntegrationStatus.ACTIVE)
        assert decrypt(row.access_token_encrypted) == MERCHANTS_TOKEN

    async def test_a_claim_by_someone_else_leaves_the_other_accounts_row_alone(self, app, db, tables, people):
        others = await add_integration(db, tables, user_id=people.attacker.id)
        unowned = await add_integration(db, tables, access_token_encrypted=encrypt(MERCHANTS_TOKEN))

        response = await app.claim(unowned.id, people.merchant)

        assert response.json()["integration_id"] == str(unowned.id)
        assert (await integration(db, tables, others.id)).access_token_encrypted == b"pending"
        assert (await integration(db, tables, unowned.id)).user_id == people.merchant.id

    async def test_claiming_needs_a_signed_in_user(self, app, db, tables):
        unowned = await add_integration(db, tables, access_token_encrypted=encrypt(MERCHANTS_TOKEN))

        response = await app.client.post(f"/api/v1/integrations/{unowned.id}/claim")

        assert response.status_code == 401
        assert (await integration(db, tables, unowned.id)).user_id is None

    async def test_the_claim_prefers_the_row_that_links_the_shop(self, app, db, tables, people):
        """
        Of the claimer's rows for the shop, the one choose_shop_integration ranks first, as
        when the app is opened: here the working connection, not the older row that never got
        a token. Until 2026-12-21 a row waiting for a token came first; with two rows of one
        account, that made the row without the product links the ACTIVE one.
        """
        waiting = await add_integration(
            db,
            tables,
            user_id=people.merchant.id,
            store_url="victim-store",
            status=tables.IntegrationStatus.ERROR,
            error_message="Shopify did not accept the authorization. Please connect your store again.",
        )
        holding = await add_integration(
            db,
            tables,
            user_id=people.merchant.id,
            status=tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=encrypt(OLD_TOKEN),
        )
        unowned = await add_integration(db, tables, access_token_encrypted=encrypt(MERCHANTS_TOKEN))

        response = await app.claim(unowned.id, people.merchant)

        assert response.json()["integration_id"] == str(holding.id)
        assert decrypt((await integration(db, tables, holding.id)).access_token_encrypted) == MERCHANTS_TOKEN
        assert (await integration(db, tables, waiting.id)).access_token_encrypted == b"pending"

    async def test_the_claimed_row_is_active_without_its_old_error(self, app, db, tables, people):
        """(The regression verifier's test.)"""
        waiting = await add_integration(
            db,
            tables,
            user_id=people.merchant.id,
            store_url="victim-store",
            status=tables.IntegrationStatus.ERROR,
            error_message="Shopify did not accept the authorization. Please connect your store again.",
        )
        unowned = await add_integration(db, tables, access_token_encrypted=encrypt(MERCHANTS_TOKEN))

        response = await app.claim(unowned.id, people.merchant)

        assert response.json()["integration_id"] == str(waiting.id)
        row = await integration(db, tables, waiting.id)
        assert decrypt(row.access_token_encrypted) == MERCHANTS_TOKEN
        assert (row.status, row.error_message) == (tables.IntegrationStatus.ACTIVE, None)

    @pytest.mark.parametrize("newer_stored", ["first", "last"])
    async def test_of_two_rows_waiting_for_a_token_the_claim_takes_the_more_recently_changed(
        self, app, db, tables, people, newer_stored
    ):
        """The same rule within a group: the most recently changed first, whatever order the rows were stored in."""
        now = datetime.now(UTC)
        changed = {"newer": now - timedelta(minutes=1), "older": now - timedelta(days=2)}
        rows = {}
        for name in ["newer", "older"] if newer_stored == "first" else ["older", "newer"]:
            rows[name] = await add_integration(db, tables, user_id=people.merchant.id, updated_at=changed[name])
        unowned = await add_integration(db, tables, access_token_encrypted=encrypt(MERCHANTS_TOKEN))

        response = await app.claim(unowned.id, people.merchant)

        assert response.json()["integration_id"] == str(rows["newer"].id)
        assert decrypt((await integration(db, tables, rows["newer"].id)).access_token_encrypted) == MERCHANTS_TOKEN
        assert (await integration(db, tables, rows["older"].id)).access_token_encrypted == b"pending"


# ---------------------------------------------------------------------------
# Webhooks of a connection completed through the claim page
# ---------------------------------------------------------------------------


WEBHOOK_TOPICS = [
    "PRODUCTS_CREATE",
    "PRODUCTS_UPDATE",
    "PRODUCTS_DELETE",
    "APP_SUBSCRIPTIONS_UPDATE",
    "APP_UNINSTALLED",
]


class TestWebhooksAfterAClaim:
    """
    The callback registers the shop's five webhooks for an integration it links directly
    (Path 2). A connection completed through the claim page had none: the callback
    registers nothing for a token it keeps for a claim or for an integration nobody owns,
    and the claim registered nothing either. Now the claim registers them, best effort.
    """

    def assert_registered(self, app, settings, integration_id) -> None:
        assert app.network.sent == [("POST", GRAPHQL_URL)] * 5
        assert {request.headers["X-Shopify-Access-Token"] for request in app.network.requests} == {MERCHANTS_TOKEN}
        variables = [json.loads(request.content)["variables"] for request in app.network.requests]
        assert [v["topic"] for v in variables] == WEBHOOK_TOPICS
        # Until 2026-12-01 every topic went to the integration's route, which handles products
        # only; the two app topics now go to the billing webhook routes
        # (test_shopify_app_webhooks.py).
        product_route = f"{settings.BACKEND_URL}/api/v1/webhooks/shopify/{integration_id}"
        billing = f"{settings.BACKEND_URL}/api/v1/integrations/shopify/billing/webhook"
        assert [v["url"] for v in variables] == [
            product_route,
            product_route,
            product_route,
            f"{billing}/subscriptions-update",
            f"{billing}/app-uninstalled",
        ]

    async def test_a_claim_into_the_claimers_own_integration(self, app, db, tables, people, settings):
        """In-app connect whose redirect did not carry the session: the token is merged into the started integration."""
        state = await app.start(people.merchant)
        [started] = map(snapshot, await integrations(db, tables))
        unclaimed = await assert_kept_for_a_claim(await app.complete(state=state), db, tables, settings, started)
        assert app.network.sent == [("POST", TOKEN_URL)]  # nothing registered by the callback
        app.network.requests.clear()

        response = await app.claim(unclaimed.id, people.merchant)

        assert response.json() == {"ok": True, "integration_id": str(started.id), "status": "active"}
        self.assert_registered(app, settings, started.id)
        assert len((await integration(db, tables, started.id)).webhook_ids) == 5

    async def test_a_claim_of_an_app_store_install(self, app, db, tables, people, settings):
        """No state, nobody signed in: the integration nobody owns becomes the claimer's."""
        response = await app.complete()
        [installed] = map(snapshot, await integrations(db, tables))
        assert response.headers["location"] == APP_IN_THE_ADMIN  # Shopify started it (R10-A)
        assert app.network.sent == [("POST", TOKEN_URL)]  # nothing registered for an integration nobody owns
        app.network.requests.clear()

        claimed = await app.claim(installed.id, people.merchant)

        assert claimed.json() == {"ok": True, "integration_id": str(installed.id), "status": "active"}
        self.assert_registered(app, settings, installed.id)
        assert len((await integration(db, tables, installed.id)).webhook_ids) == 5

    @pytest.mark.parametrize("failure", ["service-raises", "shopify-unreachable"])
    async def test_the_claim_stands_when_registration_fails(
        self, app, routes, db, tables, people, monkeypatch, failure
    ):
        unowned = await add_integration(db, tables, access_token_encrypted=encrypt(MERCHANTS_TOKEN))
        if failure == "service-raises":

            async def broken(_service, _integration_id):
                raise RuntimeError("registration broke")

            monkeypatch.setattr(routes.oauth.WebhookRegistrationService, "register_webhooks", broken)
        else:
            app.network.answer("POST", GRAPHQL_URL, httpx.ConnectError("shop unreachable"))

        response = await app.claim(unowned.id, people.merchant)

        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True, "integration_id": str(unowned.id), "status": "active"}
        row = await integration(db, tables, unowned.id)
        assert (row.user_id, row.status) == (people.merchant.id, tables.IntegrationStatus.ACTIVE)
        assert decrypt(row.access_token_encrypted) == MERCHANTS_TOKEN


# ---------------------------------------------------------------------------
# The rule itself
# ---------------------------------------------------------------------------


class TestTheRule:
    @pytest.fixture
    def auth(self):
        return importlib.import_module("services.integration.shopify_auth")

    def test_the_placeholders_are_the_ones_decrypt_token_refuses(self, auth):
        assert importlib.import_module("core.encryption")._SENTINEL_BYTES == set(auth.NO_TOKEN_VALUES)

    @pytest.mark.parametrize(
        ("stored", "expected"),
        [
            (None, False),
            (b"", False),
            (b"pending", False),
            (b"revoked", False),
            ("pending", False),
            (memoryview(b"pending"), False),
            (b"gAAAAABlciphertext", True),
            ("gAAAAABlciphertext", True),
            (bytearray(b"gAAAAABlciphertext"), True),
            (42, False),
        ],
    )
    def test_holds_token(self, auth, stored, expected):
        assert auth.holds_token(SimpleNamespace(access_token_encrypted=stored)) is expected

    def test_choice_order(self, auth):
        """
        Since 2026-12-16 (BUG-807 review) the rows holding a token are no longer ranked
        alike: first the ones that link the shop to their owner (the newest pair first),
        then unowned ones, then ones their owner disconnected. Until then "holding-new", an
        unowned row, came first because it was changed last.
        """
        now = datetime.now(UTC)

        def row(name, user_id, token, minutes_ago, **fields):
            changed = now - timedelta(minutes=minutes_ago)
            return SimpleNamespace(
                name=name,
                user_id=user_id,
                access_token_encrypted=token,
                updated_at=changed,
                created_at=changed,
                **fields,
            )

        remaining = [
            row("registered-old", uuid4(), b"pending", 9),  # listed first: only the last change puts it second
            row("registered-new", uuid4(), b"pending", 0),
            row("unowned", None, b"pending", 5),
            row("holding-old", uuid4(), b"token", 8),
            row("holding-new", None, b"token", 7),
            row("disconnected", uuid4(), b"token", 1, status="disconnected"),
            row("newest-pair", uuid4(), b"token", 10, status="error", token_expires_at=now + timedelta(minutes=30)),
        ]
        order = []
        while remaining:
            chosen = auth.choose_shop_integration(remaining)
            order.append(chosen.name)
            remaining.remove(chosen)

        assert order == [
            "newest-pair",
            "holding-old",
            "holding-new",
            "disconnected",
            "unowned",
            "registered-new",
            "registered-old",
        ]
        assert auth.choose_shop_integration([]) is None

    @pytest.mark.parametrize(
        ("mine", "theirs", "expected"),
        [
            (30, 10, True),
            (10, 30, False),
            (30, 30, False),
            (30, None, True),  # theirs does not expire: a token from before expiring tokens
            (None, 30, False),
            (None, None, False),  # two such tokens cannot be told apart
            (30, "no token", True),
            ("no token", 30, False),
        ],
    )
    def test_holds_newer_pair(self, auth, mine, theirs, expected):
        now = datetime.now(UTC)

        def row(minutes):
            if minutes == "no token":
                return SimpleNamespace(access_token_encrypted=b"pending", token_expires_at=now)
            expires = None if minutes is None else (now + timedelta(minutes=minutes)).replace(tzinfo=None)
            return SimpleNamespace(access_token_encrypted=b"token", token_expires_at=expires)

        assert auth.holds_newer_pair(row(mine), row(theirs)) is expected

    def test_rows_without_timestamps_can_still_be_chosen(self, auth):
        bare = SimpleNamespace(user_id=None, access_token_encrypted=b"pending")
        naive = SimpleNamespace(
            user_id=None, access_token_encrypted=b"pending", updated_at=datetime(2026, 1, 1), created_at=None
        )

        assert auth.choose_shop_integration([bare, naive]) is naive
