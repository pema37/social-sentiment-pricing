"""
GET /api/v1/integrations/oauth/callback and GET /api/v1/integrations/shopify/install.

The callback has no login. Until 2026-11-30 it accepted any `shop`, ignored `hmac`, and
posted the app's Shopify client secret to https://{shop}/admin/oauth/access_token:
anyone could have the secret sent to a host of their choosing, and what that host
answered came back in the redirect. That secret also signs the install request and
every Shopify webhook.

The tests go through the real router and the real ShopifyService. Only the network
(an httpx.MockTransport that fails the test on a request nothing was prepared for) and
the database are replaced; see conftest.py in this directory.
"""

import importlib
import logging
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx
import pytest
from sqlmodel import select

CALLBACK = "/api/v1/integrations/oauth/callback"
INSTALL = "/api/v1/integrations/shopify/install"

SHOP = "my-store.myshopify.com"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
CODE = "0907a61c0c8d55e99db179b68161bc00"
HOST = "YWRtaW4uc2hvcGlmeS5jb20vc3RvcmUvbXktc3RvcmU"
ACCESS_TOKEN = "shpat_token_issued_by_the_shop"
# Something only the remote host could have said. It must never come back to the caller.
REMOTE_TEXT = "REMOTE-zq7x-<script>alert(1)</script>-internal-10.0.0.5"
# Pieces of it to look for. None of them can turn up by chance in what the application
# itself writes: the logs and redirects carry random integration ids (hex) and words
# such as "description".
REMOTE_MARKERS = ("REMOTE", "zq7x", "<script", "alert(1)", "10.0.0.5")


def callback_params(**changes) -> dict[str, str]:
    """
    What Shopify sends to the callback, before signing. None removes a parameter.

    Signed now: since BUG-361 the callback refuses a timestamp more than ten minutes old
    (test_oauth_callback_replay.py). These tests used a fixed one from November 2023.
    """
    params = {"code": CODE, "shop": SHOP, "timestamp": str(int(time.time())), **changes}
    return {name: value for name, value in params.items() if value is not None}


def token_response() -> httpx.Response:
    return httpx.Response(200, json={"access_token": ACCESS_TOKEN, "scope": "read_products,write_products"})


def webhook_created(_request) -> httpx.Response:
    body = {
        "data": {"webhookSubscriptionCreate": {"webhookSubscription": {"id": "gid://shopify/W/1"}, "userErrors": []}}
    }
    return httpx.Response(200, json=body)


def location(response) -> SimpleNamespace:
    """Where a redirect points: origin, path and the decoded query parameters."""
    parts = urlsplit(response.headers["location"])
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    assert len(pairs) == len(dict(pairs)), f"a parameter occurs twice: {parts.query}"
    return SimpleNamespace(origin=f"{parts.scheme}://{parts.netloc}", path=parts.path, query=dict(pairs))


async def integrations(db, tables) -> list:
    db.expire_all()
    return list((await db.execute(select(tables.Integration))).scalars().all())


async def add_integration(db, tables, **fields):
    defaults = {
        "platform": tables.EcommercePlatform.SHOPIFY,
        "store_url": SHOP,
        "status": tables.IntegrationStatus.DISCONNECTED,
        "access_token_encrypted": b"pending",
    }
    row = tables.Integration(**{**defaults, **fields})
    db.add(row)
    await db.commit()
    return row


def decrypt(ciphertext: bytes) -> str:
    return importlib.import_module("core.encryption").decrypt_token(ciphertext)


# ---------------------------------------------------------------------------
# Requests that must be refused: nothing happens
# ---------------------------------------------------------------------------


class TestRefusedCallbackDoesNothing:
    """No outbound request, and the database session is not used at all (not even for the advisory lock)."""

    @pytest.fixture
    def client(self, make_app, routes, network, untouched_db):
        self.network, self.db = network, untouched_db
        return make_app(routes.oauth, session=untouched_db)

    def assert_nothing_happened(self):
        assert self.network.requests == []
        assert self.network.lookups == []
        assert self.db.used == []

    async def test_the_reported_request_no_longer_sends_the_secret_anywhere(self, client):
        """GET /oauth/callback?code=x&shop=attacker.example used to post the client secret to attacker.example."""
        response = await client.get(CALLBACK, params={"code": "x", "shop": "attacker.example"})

        assert response.status_code == 400
        assert response.json() == {"detail": "Invalid shop domain"}
        self.assert_nothing_happened()

    async def test_unsigned_request_for_a_real_shop(self, client):
        response = await client.get(CALLBACK, params=callback_params())

        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid HMAC signature"}
        self.assert_nothing_happened()

    @pytest.mark.parametrize(
        "hmac_value",
        ["0" * 64, "", "not-a-digest", "\u00e9" * 64, "0" * 63 + "\u0660"],
        ids=["zeros", "empty", "not-a-digest", "non-ascii", "arabic-digit"],
    )
    async def test_wrongly_signed_request(self, client, hmac_value):
        response = await client.get(CALLBACK, params={**callback_params(), "hmac": hmac_value})

        assert response.status_code == 401
        self.assert_nothing_happened()

    async def test_request_signed_with_another_secret(self, client, signed):
        response = await client.get(CALLBACK, params=signed(callback_params(), "not-the-client-secret"))

        assert response.status_code == 401
        self.assert_nothing_happened()

    @pytest.mark.parametrize(
        "shop",
        [
            "attacker.example",
            "my-store.myshopify.com.attacker.example",
            "attacker.example/x?y=.myshopify.com",
            "attacker.example#.myshopify.com",
            "my-store.myshopify.com@attacker.example",
            "my-store.myshopify.com:8443",
            "169.254.169.254",
            "localhost:6379",
            "my-store.myshopify.com\n",
            "my-store",  # the callback gets the full host from Shopify, never a bare name
        ],
    )
    async def test_correctly_signed_request_for_a_host_that_is_not_a_shop(self, client, signed, shop):
        """The signature alone is not enough: the secret is only ever posted to <name>.myshopify.com."""
        response = await client.get(CALLBACK, params=signed(callback_params(shop=shop)))

        assert response.status_code == 400
        assert response.json() == {"detail": "Invalid shop domain"}
        self.assert_nothing_happened()

    @pytest.mark.parametrize("changed", ["code", "shop", "state", "host", "timestamp"])
    async def test_signed_request_with_one_parameter_changed_afterwards(self, client, signed, changed):
        params = signed(callback_params(state="state-1", host=HOST))
        params[changed] = "other-shop.myshopify.com" if changed == "shop" else params[changed] + "0"

        response = await client.get(CALLBACK, params=params)

        assert response.status_code == 401
        self.assert_nothing_happened()

    async def test_signed_request_with_a_parameter_added_afterwards(self, client, signed):
        params = signed(callback_params())

        response = await client.get(CALLBACK, params={**params, "state": "a-state-shopify-never-signed"})

        assert response.status_code == 401
        self.assert_nothing_happened()

    async def test_signed_request_with_a_second_shop_in_front(self, client, signed):
        """Both readers take the last `shop`, which is the signed one. A repeated name is refused all the same."""
        params = signed(callback_params())

        response = await client.get(CALLBACK, params=[("shop", "attacker.example"), *params.items()])

        assert response.status_code == 401
        self.assert_nothing_happened()

    async def test_signed_request_with_a_second_shop_behind(self, client, signed):
        params = signed(callback_params())

        response = await client.get(CALLBACK, params=[*params.items(), ("shop", "attacker.example")])

        assert response.status_code == 400
        self.assert_nothing_happened()

    @pytest.mark.parametrize("configured", [None, ""])
    async def test_without_a_client_secret_every_request_is_refused(
        self, client, signed, settings, monkeypatch, configured
    ):
        """A deployment that lost SHOPIFY_CLIENT_SECRET must not accept signatures made with an empty key."""
        monkeypatch.setattr(settings, "SHOPIFY_CLIENT_SECRET", configured)

        response = await client.get(CALLBACK, params=signed(callback_params(), ""))

        assert response.status_code == 401
        self.assert_nothing_happened()

    async def test_nothing_from_a_refused_request_is_logged(self, client, signed, caplog):
        """Before the signature is checked, every value in the request is the sender's choice."""
        caplog.set_level(logging.DEBUG)
        unsigned = await client.get(
            CALLBACK,
            params={
                **callback_params(shop="attacker-chosen-label-123.myshopify.com", state="attacker-state-xyz"),
                "hmac": "0" * 64,
            },
        )
        not_a_shop = await client.get(CALLBACK, params=signed(callback_params(shop="attacker-host-456.example")))

        assert (unsigned.status_code, not_a_shop.status_code) == (401, 400)
        logged = "\n".join(record.getMessage() for record in caplog.records if record.name != "httpx")
        assert "HMAC verification failed" in logged  # the application's log is being captured
        for marker in ("attacker-chosen-label-123", "attacker-state-xyz", "attacker-host-456"):
            assert marker not in logged
        self.assert_nothing_happened()

    async def test_refused_request_sends_no_statement_to_a_real_database_either(
        self, make_app, routes, network, sqlite, session_factory
    ):
        """The same on a real session: not one statement, so no lock, no lookup and no stub row."""
        client = make_app(routes.oauth, session=session_factory)

        unsigned = await client.get(CALLBACK, params=callback_params())
        wrong_host = await client.get(CALLBACK, params={"code": "x", "shop": "attacker.example"})

        assert (unsigned.status_code, wrong_host.status_code) == (401, 400)
        assert sqlite.statements == []
        assert network.requests == []


# ---------------------------------------------------------------------------
# Requests Shopify signed
# ---------------------------------------------------------------------------


class TestSignedCallback:
    @pytest.fixture
    def client(self, make_app, routes, network, session_factory):
        self.network = network
        return make_app(routes.oauth, session=session_factory)

    async def test_posts_the_code_exactly_once_and_only_to_the_shop(self, client, signed, db, tables, settings):
        self.network.answer("POST", TOKEN_URL, token_response())

        response = await client.get(CALLBACK, params=signed(callback_params()))

        assert response.status_code == 302, response.text
        assert self.network.sent == [("POST", TOKEN_URL)]
        # Form-encoded, as Shopify documents its token endpoint, asking for an expiring
        # offline token (required for public apps from 2027-01-01).
        assert self.network.requests[0].headers["content-type"] == "application/x-www-form-urlencoded"
        assert dict(parse_qsl(self.network.requests[0].content.decode())) == {
            "client_id": settings.SHOPIFY_CLIENT_ID,
            "client_secret": settings.SHOPIFY_CLIENT_SECRET,
            "code": CODE,
            "expiring": "1",
        }
        [row] = await integrations(db, tables)
        assert row.store_url == SHOP
        assert decrypt(row.access_token_encrypted) == ACCESS_TOKEN
        assert row.scopes == ["read_products", "write_products"]
        assert row.oauth_state is None
        assert row.error_message is None

    async def test_shop_in_capitals_is_the_same_shop(self, client, signed, db, tables):
        self.network.answer("POST", TOKEN_URL, token_response())

        response = await client.get(CALLBACK, params=signed(callback_params(shop="My-Store.MyShopify.com")))

        assert response.status_code == 302, response.text
        assert self.network.sent == [("POST", TOKEN_URL)]
        assert [row.store_url for row in await integrations(db, tables)] == [SHOP]

    # -- the three install paths of the route's docstring ------------------

    async def test_path_1_embedded_install_ends_on_the_integrations_page(self, client, signed, db, tables, settings):
        """host present: /integrations?shop=..&host=..&connected=true&integration_id=..&platform=shopify"""
        self.network.answer("POST", TOKEN_URL, token_response())

        response = await client.get(CALLBACK, params=signed(callback_params(host=HOST)))

        [row] = await integrations(db, tables)
        assert response.status_code == 302, response.text
        target = location(response)
        assert (target.origin, target.path) == (settings.FRONTEND_URL, "/integrations")
        assert target.query == {
            "shop": SHOP,
            "host": HOST,
            "connected": "true",
            "integration_id": str(row.id),
            "platform": "shopify",
        }
        # a brand-new App Store install: a stub nobody owns yet, kept DISCONNECTED until it is claimed
        assert (row.user_id, row.status) == (None, tables.IntegrationStatus.DISCONNECTED)

    async def test_path_1_hands_shopifys_host_value_to_the_frontend_unchanged(self, client, signed):
        """`host` is base64 and can hold + / and =. Pasted into the URL as it was, a "+" arrived as a space."""
        host = "YWRt+aW4/c2hvcA=="
        self.network.answer("POST", TOKEN_URL, token_response())

        response = await client.get(CALLBACK, params=signed(callback_params(host=host)))

        assert response.status_code == 302, response.text
        query = location(response).query
        assert (query["host"], query["shop"]) == (host, SHOP)

    async def test_path_2_direct_install_while_logged_in_is_linked_and_active(
        self, client, signed, db, tables, settings
    ):
        """
        state from /oauth/init, user known, no host: /integrations?connected=true&integration_id=..&platform=shopify

        "Logged in" is checked: the browser completing OAuth carries the session of the
        user who started it (test_shopify_account_linking.py has what happens otherwise).
        """
        user = tables.User(email="merchant@example.test", hashed_password="not-used-here")
        db.add(user)
        await db.commit()
        user_id = user.id
        session = importlib.import_module("core.security").create_access_token({"sub": str(user_id)})
        started = await add_integration(db, tables, user_id=user_id, oauth_state="state-from-init")
        self.network.answer("POST", TOKEN_URL, token_response())
        self.network.answer("POST", GRAPHQL_URL, webhook_created)

        response = await client.get(
            CALLBACK,
            params=signed(callback_params(state="state-from-init")),
            headers={"Cookie": f"ssp_access_token={session}"},
        )

        assert response.status_code == 302, response.text
        target = location(response)
        assert (target.origin, target.path) == (settings.FRONTEND_URL, "/integrations")
        assert target.query == {"connected": "true", "integration_id": str(started.id), "platform": "shopify"}
        [row] = await integrations(db, tables)
        assert (row.id, row.user_id, row.status) == (started.id, user_id, tables.IntegrationStatus.ACTIVE)
        assert decrypt(row.access_token_encrypted) == ACCESS_TOKEN
        assert row.oauth_state is None
        # one code exchange; after it the new token goes to the same shop, to register webhooks
        assert self.network.sent[0] == ("POST", TOKEN_URL)
        assert self.network.sent[1:] == [("POST", GRAPHQL_URL)] * 5
        assert {request.headers["X-Shopify-Access-Token"] for request in self.network.requests[1:]} == {ACCESS_TOKEN}
        assert len(row.webhook_ids) == 5

    async def test_path_3_direct_install_while_logged_out_goes_to_login_then_claim(
        self, client, signed, db, tables, settings
    ):
        """no user, no host: /login?redirect=/integrations/claim?integration_id=..&platform=shopify"""
        self.network.answer("POST", TOKEN_URL, token_response())

        response = await client.get(CALLBACK, params=signed(callback_params()))

        [row] = await integrations(db, tables)
        assert response.status_code == 302, response.text
        target = location(response)
        assert (target.origin, target.path) == (settings.FRONTEND_URL, "/login")
        assert list(target.query) == ["redirect"]
        claim = urlsplit(target.query["redirect"])
        assert claim.path == "/integrations/claim"
        assert parse_qs(claim.query) == {"integration_id": [str(row.id)], "platform": ["shopify"]}
        assert (row.user_id, row.status) == (None, tables.IntegrationStatus.DISCONNECTED)

    async def test_reinstall_without_state_reuses_the_row_of_that_shop(self, client, signed, db, tables, user_id):
        """A connection that held a token before (here an old one, now invalid: status ERROR)."""
        old_token = importlib.import_module("core.encryption").encrypt_token("shpat_old_token_now_revoked")
        existing = await add_integration(
            db, tables, user_id=user_id, status=tables.IntegrationStatus.ERROR, access_token_encrypted=old_token
        )
        self.network.answer("POST", TOKEN_URL, token_response())
        self.network.answer("POST", GRAPHQL_URL, webhook_created)

        response = await client.get(CALLBACK, params=signed(callback_params(host=HOST)))

        assert response.status_code == 302, response.text
        [row] = await integrations(db, tables)
        assert (row.id, row.status) == (existing.id, tables.IntegrationStatus.ACTIVE)
        assert location(response).query["integration_id"] == str(existing.id)

    # -- the existing state rule -------------------------------------------

    async def test_signed_callback_with_an_unknown_state_is_still_rejected(self, client, signed, db, tables):
        await add_integration(db, tables, oauth_state="the-real-state")

        response = await client.get(CALLBACK, params=signed(callback_params(state="another-state")))

        assert response.status_code == 400
        assert response.json() == {"detail": "Invalid OAuth state parameter"}
        assert self.network.requests == []
        [row] = await integrations(db, tables)
        assert (row.oauth_state, row.access_token_encrypted) == ("the-real-state", b"pending")

    # -- the state must belong to the shop Shopify signed for ----------------

    @pytest.mark.parametrize(
        "foreign",
        [
            # The verifier's section H: a state read from the install request of one's own shop.
            pytest.param(
                {"store_url": "attacker-store.myshopify.com", "token": "shpat_attackers_own"}, id="another-shop"
            ),
            # Section G: a WooCommerce integration with API keys and a known state.
            pytest.param(
                {"platform": "woocommerce", "store_url": "https://shop.example", "token": "ck_k:cs_s"}, id="woocommerce"
            ),
            # A WooCommerce integration whose store URL happens to be this very shop's host.
            pytest.param(
                {"platform": "woocommerce", "store_url": f"https://{SHOP}", "token": "ck_k:cs_s"},
                id="woocommerce-at-the-shops-host",
            ),
            # A Shopify integration stored before the shop rule existed.
            pytest.param({"store_url": "attacker.example", "token": None}, id="not-a-shop"),
        ],
    )
    async def test_a_state_of_an_integration_of_another_store_is_refused(
        self, client, signed, db, tables, user_id, sqlite, foreign
    ):
        """
        A callback that Shopify signed for my-store, carrying the state of another store's
        integration, used to post my-store's code and the client secret to that store's
        host, and left that integration in ERROR. Now nothing is sent and nothing changes.
        """
        token = foreign["token"]
        row = await add_integration(
            db,
            tables,
            user_id=user_id,
            platform=getattr(tables.EcommercePlatform, foreign.get("platform", "shopify").upper()),
            store_url=foreign["store_url"],
            status=tables.IntegrationStatus.ACTIVE,
            oauth_state="state-of-another-store",
            access_token_encrypted=importlib.import_module("core.encryption").encrypt_token(token)
            if token
            else b"pending",
        )
        before = (
            row.id,
            row.user_id,
            row.platform,
            row.store_url,
            row.status,
            row.oauth_state,
            row.access_token_encrypted,
        )
        sqlite.statements.clear()

        response = await client.get(CALLBACK, params=signed(callback_params(state="state-of-another-store")))

        assert response.status_code == 400
        assert response.json() == {"detail": "Invalid OAuth state parameter"}
        assert self.network.requests == []
        [after] = await integrations(db, tables)
        assert (
            after.id,
            after.user_id,
            after.platform,
            after.store_url,
            after.status,
            after.oauth_state,
            after.access_token_encrypted,
        ) == before
        assert after.error_message is None
        assert [s for s in sqlite.statements if s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))] == []

    @pytest.mark.parametrize("stored", ["my-store", f"https://{SHOP}", "https://My-Store.MyShopify.com/"])
    async def test_a_state_of_the_same_shop_stored_in_another_form_is_continued(
        self, client, signed, db, tables, stored
    ):
        """POST /oauth/init stores the shop as the merchant typed it: that is the same shop."""
        await add_integration(db, tables, store_url=stored, oauth_state="state-from-the-install-route")
        self.network.answer("POST", TOKEN_URL, token_response())

        response = await client.get(CALLBACK, params=signed(callback_params(state="state-from-the-install-route")))

        assert response.status_code == 302, response.text
        assert self.network.sent == [("POST", TOKEN_URL)]
        [row] = await integrations(db, tables)
        assert decrypt(row.access_token_encrypted) == ACCESS_TOKEN


# How the code exchange can fail: (what the shop host answers, the fixed code that results, requests made).
# A code is good for one exchange: the service sends it again only when no connection was made
# (a connection error), never after an answer or a timeout (2026-12-15; until then 5xx answers,
# connection errors and timeouts were each retried three times).
FAILED_EXCHANGES = [
    pytest.param(httpx.Response(400, text=REMOTE_TEXT), "token_exchange_rejected", 1, id="400-text"),
    pytest.param(
        httpx.Response(400, json={"error": "invalid_request", "error_description": REMOTE_TEXT}),
        "token_exchange_rejected",
        1,
        id="400-json",
    ),
    pytest.param(httpx.Response(401, text=REMOTE_TEXT), "token_exchange_rejected", 1, id="401"),
    pytest.param(httpx.Response(503, text=REMOTE_TEXT), "token_exchange_rejected", 1, id="503-sent-once"),
    pytest.param(httpx.ConnectError(REMOTE_TEXT), "token_exchange_unreachable", 2, id="connect-error"),
    pytest.param(httpx.ReadTimeout(REMOTE_TEXT), "token_exchange_unreachable", 1, id="timeout"),
    pytest.param(httpx.RemoteProtocolError(REMOTE_TEXT), "token_exchange_unreachable", 1, id="protocol-error"),
    pytest.param(httpx.Response(200, text=REMOTE_TEXT), "token_exchange_bad_response", 1, id="200-not-json"),
    pytest.param(httpx.Response(200, json={"error": REMOTE_TEXT}), "token_exchange_bad_response", 1, id="200-no-token"),
    pytest.param(httpx.Response(200, json=[REMOTE_TEXT]), "token_exchange_bad_response", 1, id="200-list"),
    pytest.param(
        httpx.Response(200, json={"access_token": {"x": REMOTE_TEXT}}),
        "token_exchange_bad_response",
        1,
        id="200-token-not-text",
    ),
    pytest.param(
        httpx.Response(200, json={"access_token": "", "scope": "read_products"}),
        "token_exchange_bad_response",
        1,
        id="200-empty-token",
    ),
    # Anything else that goes wrong: only the exception's class is logged, never its text.
    pytest.param(ValueError(REMOTE_TEXT), "token_exchange_bad_response", 1, id="unexpected-exception"),
]


class TestFailedExchangeReflectsNothing:
    """
    When the code exchange fails, the redirect, the stored error message and the log
    carry fixed texts: nothing the remote host answered, no exception text, no part of
    the authorization code.
    """

    @pytest.fixture
    def client(self, make_app, routes, network, session_factory, caplog):
        self.network, self.caplog = network, caplog
        # In this order: set_level() also sets the level of the capturing handler.
        caplog.set_level(logging.WARNING, logger="aiosqlite")  # one line per statement otherwise
        caplog.set_level(logging.DEBUG)
        return make_app(routes.oauth, session=session_factory)

    @property
    def log(self) -> str:
        """Everything the application logged. The test's own request (it carries the code) is left out."""
        return "\n".join(
            f"{record.name} {record.levelname} {record.getMessage()}"
            for record in self.caplog.records
            if not (record.name == "httpx" and CALLBACK in record.getMessage())
        )

    def assert_no_remote_text(self, response, row):
        for where, text in [
            ("redirect", response.headers["location"]),
            ("response body", response.text),
            ("integration.error_message", row.error_message),
            ("log", self.log),
        ]:
            for marker in REMOTE_MARKERS:
                assert marker not in text, f"remote text {marker!r} in the {where}: {text}"

    @pytest.mark.parametrize(("answer", "reason", "attempts"), FAILED_EXCHANGES)
    async def test_failed_exchange(self, client, signed, db, tables, settings, answer, reason, attempts):
        self.network.answer("POST", TOKEN_URL, answer)

        response = await client.get(CALLBACK, params=signed(callback_params()))

        assert response.status_code == 302, response.text
        assert self.network.sent == [("POST", TOKEN_URL)] * attempts
        target = location(response)
        assert (target.origin, target.path) == (settings.FRONTEND_URL, "/integrations")
        assert set(target.query) == {"error", "message", "reason", "platform"}
        assert (target.query["error"], target.query["reason"], target.query["platform"]) == (
            "oauth_failed",
            reason,
            "shopify",
        )
        [row] = await integrations(db, tables)
        assert row.status == tables.IntegrationStatus.ERROR
        assert row.error_message == target.query["message"]
        assert row.access_token_encrypted == b"pending"
        self.assert_no_remote_text(response, row)
        assert "OAuth exchange" in self.log  # the application's log is being captured
        assert CODE not in self.log
        assert CODE[:8] not in self.log

    @pytest.mark.parametrize(
        ("service_error", "reason", "message"),
        [
            (
                "token_exchange_rejected",
                "token_exchange_rejected",
                "Shopify did not accept the authorization. Please connect your store again.",
            ),
            (
                "token_exchange_unreachable",
                "token_exchange_unreachable",
                "Could not reach Shopify to finish connecting the store. Please try again.",
            ),
            (
                "token_exchange_bad_response",
                "token_exchange_bad_response",
                "Shopify returned an unexpected answer while connecting the store. Please try again.",
            ),
            (
                "invalid_shop_domain",
                "invalid_shop_domain",
                "This connection was started with a store URL that is not a Shopify shop domain. "
                "Please connect again with your-store.myshopify.com.",
            ),
            (REMOTE_TEXT, "connection_failed", "Could not finish connecting the store. Please try again."),
            (None, "connection_failed", "Could not finish connecting the store. Please try again."),
        ],
        ids=["rejected", "unreachable", "bad-response", "invalid-shop", "any-other-text", "none"],
    )
    async def test_the_route_stores_and_sends_only_its_own_texts(
        self, client, signed, db, tables, routes, monkeypatch, service_error, reason, message
    ):
        """Whatever a service puts into OAuthResult.error, the route answers with its own fixed texts."""
        result = importlib.import_module("services.integration.schemas").OAuthResult(success=False, error=service_error)

        async def failed_exchange(_service, store_url, code, redirect_uri):
            return result

        monkeypatch.setattr(routes.oauth.ShopifyService, "exchange_oauth_code", failed_exchange)

        response = await client.get(CALLBACK, params=signed(callback_params()))

        assert response.status_code == 302, response.text
        target = location(response)
        assert (target.query["error"], target.query["reason"], target.query["message"]) == (
            "oauth_failed",
            reason,
            message,
        )
        [row] = await integrations(db, tables)
        assert (row.status, row.error_message) == (tables.IntegrationStatus.ERROR, message)
        self.assert_no_remote_text(response, row)

    async def test_successful_exchange_does_not_log_the_code_or_the_token(self, client, signed, settings):
        self.network.answer("POST", TOKEN_URL, token_response())

        response = await client.get(CALLBACK, params=signed(callback_params()))

        assert response.status_code == 302, response.text
        assert "OAuth exchange starting" in self.log  # the application's log is being captured
        for secret in (CODE, CODE[:8], ACCESS_TOKEN, settings.SHOPIFY_CLIENT_SECRET):
            assert secret not in self.log


class TestExchangeOAuthCode:
    """
    ShopifyService.exchange_oauth_code() on its own: what it returns is what the route
    stores and redirects with. No database is involved, so these run without aiosqlite.
    """

    @pytest.fixture
    def service(self, network, caplog):
        self.network, self.caplog = network, caplog
        caplog.set_level(logging.DEBUG)
        return importlib.import_module("services.integration.shopify_service").ShopifyService()

    @pytest.mark.parametrize(("answer", "reason", "attempts"), FAILED_EXCHANGES)
    async def test_failure_is_one_of_the_fixed_codes(self, service, answer, reason, attempts):
        self.network.answer("POST", TOKEN_URL, answer)

        result = await service.exchange_oauth_code(SHOP, CODE, "https://api.actualprice.test/callback")

        assert (result.success, result.error, result.access_token) == (False, reason, None)
        assert self.network.sent == [("POST", TOKEN_URL)] * attempts
        assert "OAuth exchange" in self.caplog.text
        for unwanted in (*REMOTE_MARKERS, CODE, CODE[:8]):
            assert unwanted not in self.caplog.text

    async def test_success_returns_the_token_and_logs_no_secret(self, service, settings):
        self.network.answer("POST", TOKEN_URL, token_response())

        result = await service.exchange_oauth_code(f"https://{SHOP}/", CODE, "https://api.actualprice.test/callback")

        assert (result.success, result.access_token, result.scope, result.error) == (
            True,
            ACCESS_TOKEN,
            "read_products,write_products",
            None,
        )
        assert self.network.sent == [("POST", TOKEN_URL)]
        assert "OAuth exchange starting" in self.caplog.text
        for secret in (CODE, CODE[:8], ACCESS_TOKEN, settings.SHOPIFY_CLIENT_SECRET):
            assert secret not in self.caplog.text

    @pytest.mark.parametrize("scope", [["read_products"], {"read": "products"}, 5, None])
    async def test_a_scope_that_is_not_text_is_dropped(self, service, scope):
        """The route splits the scope on commas and stores it; anything but text is left out."""
        self.network.answer("POST", TOKEN_URL, httpx.Response(200, json={"access_token": ACCESS_TOKEN, "scope": scope}))

        result = await service.exchange_oauth_code(SHOP, CODE, "https://api.actualprice.test/callback")

        assert (result.success, result.access_token, result.scope) == (True, ACCESS_TOKEN, None)


# ---------------------------------------------------------------------------
# GET /shopify/install: same verifier, must keep working
# ---------------------------------------------------------------------------


def install_params(**changes) -> dict[str, str]:
    """
    What Shopify sends to the install route, before signing. None removes a parameter.

    Signed now: since BUG-487 the install route refuses a timestamp more than ten minutes
    old, like the callback (test_shopify_install_replay.py). These tests used a fixed one
    from November 2023.
    """
    params = {"shop": SHOP, "host": HOST, "timestamp": str(int(time.time())), **changes}
    return {name: value for name, value in params.items() if value is not None}


class TestInstallRoute:
    @pytest.fixture
    def client(self, make_app, routes, network, session_factory):
        self.network = network
        return make_app(routes.shopify_install, routes.oauth, session=session_factory)

    async def test_signed_install_request_redirects_to_shopifys_consent_screen(
        self, client, signed, db, tables, settings
    ):
        response = await client.get(INSTALL, params=signed(install_params()))

        assert response.status_code == 307, response.text
        parts = urlsplit(response.headers["location"])
        assert (parts.scheme, parts.netloc, parts.path) == (
            "https",
            "admin.shopify.com",
            "/store/my-store/oauth/authorize",
        )
        query = dict(parse_qsl(parts.query))
        assert query["client_id"] == settings.SHOPIFY_CLIENT_ID
        assert query["redirect_uri"] == f"{settings.BACKEND_URL}{CALLBACK}"
        [row] = await integrations(db, tables)
        assert (row.store_url, row.oauth_state, row.access_token_encrypted) == (SHOP, query["state"], b"pending")
        assert self.network.requests == []

    async def test_install_then_callback_completes_the_installation(self, client, signed, db, tables, settings):
        """The whole App Store flow: Shopify's signed install request, then its signed callback with our state."""
        install = await client.get(INSTALL, params=signed(install_params()))
        state = dict(parse_qsl(urlsplit(install.headers["location"]).query))["state"]
        self.network.answer("POST", TOKEN_URL, token_response())

        response = await client.get(CALLBACK, params=signed(callback_params(state=state, host=HOST)))

        assert response.status_code == 302, response.text
        [row] = await integrations(db, tables)
        assert decrypt(row.access_token_encrypted) == ACCESS_TOKEN
        target = location(response)
        assert (target.path, target.query["connected"], target.query["integration_id"]) == (
            "/integrations",
            "true",
            str(row.id),
        )
        assert self.network.sent == [("POST", TOKEN_URL)]

    async def test_bare_store_name_is_completed(self, client, signed, db, tables):
        response = await client.get(INSTALL, params=signed(install_params(shop="my-store")))

        assert response.status_code == 307, response.text
        assert [row.store_url for row in await integrations(db, tables)] == [SHOP]

    @pytest.mark.parametrize(
        "hmac_value", [None, "", "0" * 64, "\u00e9" * 64], ids=["missing", "empty", "zeros", "non-ascii"]
    )
    async def test_unsigned_or_wrongly_signed_install_request_is_refused(self, client, sqlite, hmac_value):
        """A non-ASCII hmac used to end in a 500 (TypeError from hmac.compare_digest)."""
        params = install_params() if hmac_value is None else {**install_params(), "hmac": hmac_value}

        response = await client.get(INSTALL, params=params)

        assert response.status_code == 401
        assert response.json() == {"detail": "Invalid HMAC signature"}
        assert sqlite.statements == []

    async def test_nothing_from_an_unsigned_install_request_is_logged(self, client, sqlite, caplog):
        caplog.set_level(logging.WARNING, logger="aiosqlite")
        caplog.set_level(logging.DEBUG)

        response = await client.get(
            INSTALL, params={**install_params(shop="attacker-chosen-label-789.myshopify.com"), "hmac": "0" * 64}
        )

        assert response.status_code == 401
        logged = "\n".join(record.getMessage() for record in caplog.records if record.name != "httpx")
        assert "HMAC verification failed" in logged
        assert "attacker-chosen-label-789" not in logged
        assert sqlite.statements == []

    async def test_install_request_with_a_repeated_parameter_is_refused(self, client, signed, sqlite):
        params = signed(install_params())

        response = await client.get(INSTALL, params=[("shop", "attacker.example"), *params.items()])

        assert response.status_code == 401
        assert sqlite.statements == []

    @pytest.mark.parametrize(
        "shop", ["attacker.example", "my-store.myshopify.com.attacker.example", "my-store.myshopify.com/x"]
    )
    async def test_signed_install_request_for_a_host_that_is_not_a_shop_stores_nothing(
        self, client, signed, sqlite, shop
    ):
        response = await client.get(INSTALL, params=signed(install_params(shop=shop)))

        assert response.status_code == 400
        assert response.json() == {"detail": "Invalid shop domain"}
        assert sqlite.statements == []
