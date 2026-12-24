"""
GET /api/v1/integrations/oauth/callback: a signed callback URL cannot be replayed (BUG-361).

Shopify signs the callback's whole query string, `timestamp` included, and a signature
never expires. Whoever held a signed callback URL (browser history, a proxy or access
log, a shared screen) could send it again at any later time. A replay without `state`
reached the code exchange with a code Shopify had already used up; the exchange failed,
and the callback set the shop's integration (the ACTIVE one, which holds the token) to
ERROR. It also cleared the state of whatever connection was in progress on that row.

Now:
  * the callback refuses a `timestamp` that is missing, not a whole number of seconds,
    older than OAUTH_CALLBACK_MAX_AGE_SECONDS (10 minutes) or more than
    OAUTH_CALLBACK_MAX_SKEW_SECONDS (90 seconds, the tolerance of Shopify's own library)
    ahead of the server's clock. It does so right after the HMAC check: no advisory lock,
    no database, no outbound request;
  * a failed code exchange leaves an integration that already held a token as it was
    (status, token, error message): the failure is about the code in this request, not
    about the token the row holds. Only the state this callback brought is used up.
    A row without a token is set to ERROR with the fixed message, as before.

Real router, real ShopifyService, real AsyncSession on SQLite; the network is replaced
(see conftest.py in this directory).
"""

import importlib
import time
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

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
OLD_TOKEN = "shpat_the_token_the_merchant_has_been_using"
NEW_TOKEN = "shpat_token_from_the_new_authorization"
# Where a flow Shopify started (no state, or an install route's) ends since R10-A, success or
# failure: the app inside the merchant's admin (conftest.CLIENT_ID). test_shopify_embedded_entry.py has the rule.
APP_IN_THE_ADMIN = "https://admin.shopify.com/store/my-store/apps/test-client-id"

# What Shopify answers to a code that was already exchanged (or expired).
CODE_ALREADY_USED = httpx.Response(
    400,
    json={
        "error": "invalid_request",
        "error_description": "The authorization code was not found or was already used",
    },
)

TIMESTAMP_REFUSED = {"detail": "Invalid or expired OAuth timestamp"}

ARABIC_INDIC_DIGITS = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")


def now() -> int:
    return int(time.time())


def callback_params(**changes) -> dict[str, str]:
    """What Shopify sends to the callback right now, before signing. None removes a parameter."""
    params = {"code": CODE, "shop": SHOP, "timestamp": str(now()), **changes}
    return {name: value for name, value in params.items() if value is not None}


def install_params() -> dict[str, str]:
    return {"shop": SHOP, "host": HOST, "timestamp": str(now())}


def token_response(token: str = NEW_TOKEN) -> httpx.Response:
    return httpx.Response(200, json={"access_token": token, "scope": "read_products,write_products"})


def webhook_created(_request) -> httpx.Response:
    body = {
        "data": {"webhookSubscriptionCreate": {"webhookSubscription": {"id": "gid://shopify/W/1"}, "userErrors": []}}
    }
    return httpx.Response(200, json=body)


def location(response) -> SimpleNamespace:
    parts = urlsplit(response.headers["location"])
    return SimpleNamespace(path=parts.path, query=dict(parse_qsl(parts.query, keep_blank_values=True)))


def encrypt(token: str) -> bytes:
    return importlib.import_module("core.encryption").encrypt_token(token)


def decrypt(ciphertext: bytes) -> str:
    return importlib.import_module("core.encryption").decrypt_token(ciphertext)


async def rows(db, tables) -> list:
    db.expire_all()
    return list((await db.execute(select(tables.Integration))).scalars().all())


# A timestamp, from the current time, for each way it can be unusable.
MALFORMED = {
    "empty": lambda t: "",
    "letters": lambda t: "yesterday",
    "fraction": lambda t: f"{t}.5",
    "leading-space": lambda t: f" {t}",
    "trailing-newline": lambda t: f"{t}\n",
    "plus-sign": lambda t: f"+{t}",
    "negative": lambda t: "-1",
    "exponent": lambda t: "1.7e9",
    "hex": lambda t: hex(t),
    # int() reads these as the current time; they are not what Shopify sends.
    "arabic-indic-digits": lambda t: str(t).translate(ARABIC_INDIC_DIGITS),
    "too-long": lambda t: "9" * 13,
}
# Seconds from now. 1700000000 (2023-11-14) is what the older tests here sent.
OUT_OF_WINDOW = {
    "11-minutes-old": lambda t: str(t - 660),
    "a-day-old": lambda t: str(t - 86_400),
    "november-2023": lambda t: "1700000000",
    "2-minutes-ahead": lambda t: str(t + 120),
    "a-day-ahead": lambda t: str(t + 86_400),
}


class TestUnusableTimestampIsRefusedBeforeAnything:
    """Correctly signed by Shopify, so the HMAC check passes; nothing else may happen."""

    @pytest.fixture
    def client(self, make_app, routes, network, untouched_db):
        self.network, self.db = network, untouched_db
        return make_app(routes.oauth, session=untouched_db)

    def assert_nothing_happened(self):
        assert self.network.requests == []
        assert self.network.lookups == []
        assert self.db.used == []

    async def test_missing_timestamp(self, client, signed):
        response = await client.get(CALLBACK, params=signed(callback_params(timestamp=None, state="s", host=HOST)))

        assert (response.status_code, response.json()) == (401, TIMESTAMP_REFUSED)
        self.assert_nothing_happened()

    @pytest.mark.parametrize("make", MALFORMED.values(), ids=MALFORMED.keys())
    async def test_timestamp_that_is_not_whole_seconds(self, client, signed, make):
        response = await client.get(CALLBACK, params=signed(callback_params(timestamp=make(now()))))

        assert (response.status_code, response.json()) == (401, TIMESTAMP_REFUSED)
        self.assert_nothing_happened()

    @pytest.mark.parametrize("make", OUT_OF_WINDOW.values(), ids=OUT_OF_WINDOW.keys())
    async def test_timestamp_outside_the_window(self, client, signed, make):
        response = await client.get(CALLBACK, params=signed(callback_params(timestamp=make(now()), host=HOST)))

        assert (response.status_code, response.json()) == (401, TIMESTAMP_REFUSED)
        self.assert_nothing_happened()

    async def test_an_unsigned_request_is_still_answered_as_unsigned(self, client):
        """The signature is checked first: an unsigned request learns nothing about the timestamp rule."""
        response = await client.get(CALLBACK, params={**callback_params(timestamp="1700000000"), "hmac": "0" * 64})

        assert (response.status_code, response.json()) == (401, {"detail": "Invalid HMAC signature"})
        self.assert_nothing_happened()

    async def test_not_one_statement_on_a_real_database_either(
        self, make_app, routes, network, sqlite, session_factory, signed
    ):
        client = make_app(routes.oauth, session=session_factory)

        stale = await client.get(CALLBACK, params=signed(callback_params(timestamp=str(now() - 3600))))
        missing = await client.get(CALLBACK, params=signed(callback_params(timestamp=None)))

        assert (stale.status_code, missing.status_code) == (401, 401)
        assert sqlite.statements == []
        assert network.requests == []


class TestTimestampInsideTheWindow:
    @pytest.fixture
    def client(self, make_app, routes, network, session_factory):
        self.network = network
        return make_app(routes.oauth, session=session_factory)

    @pytest.mark.parametrize(
        "offset", [0, -60, -540, 60], ids=["now", "a-minute-old", "9-minutes-old", "a-minute-ahead"]
    )
    async def test_is_accepted(self, client, signed, db, tables, offset):
        self.network.answer("POST", TOKEN_URL, token_response())

        response = await client.get(CALLBACK, params=signed(callback_params(timestamp=str(now() + offset), host=HOST)))

        assert response.status_code == 302, response.text
        assert response.headers["location"] == APP_IN_THE_ADMIN  # no state: Shopify started it (R10-A)
        assert self.network.sent == [("POST", TOKEN_URL)]
        [row] = await rows(db, tables)
        assert decrypt(row.access_token_encrypted) == NEW_TOKEN

    async def test_install_then_callback_still_completes(
        self, make_app, routes, network, session_factory, signed, db, tables
    ):
        """The App Store flow: Shopify's signed install request, then its signed callback with our state."""
        client = make_app(routes.shopify_install, routes.oauth, session=session_factory)
        install = await client.get(INSTALL, params=signed(install_params()))
        state = dict(parse_qsl(urlsplit(install.headers["location"]).query))["state"]
        network.answer("POST", TOKEN_URL, token_response())

        response = await client.get(CALLBACK, params=signed(callback_params(state=state, host=HOST)))

        assert response.status_code == 302, response.text
        assert network.sent == [("POST", TOKEN_URL)]
        [row] = await rows(db, tables)
        assert (row.oauth_state, decrypt(row.access_token_encrypted)) == (None, NEW_TOKEN)


class TestTheWindow:
    """
    The rule itself, at its edges, with a fixed clock. Since BUG-487 it lives in
    services/integration/shopify_auth.py (is_fresh_shopify_timestamp), shared with the
    install route; until then it was routes.oauth._callback_is_fresh. Same cases, same
    answers: moving it changed nothing for the callback.
    """

    @pytest.fixture
    def auth(self, routes):
        return importlib.import_module("services.integration.shopify_auth")

    def test_the_documented_window(self, routes, auth):
        assert (auth.OAUTH_CALLBACK_MAX_AGE_SECONDS, auth.OAUTH_CALLBACK_MAX_SKEW_SECONDS) == (600, 90)
        assert (routes.oauth.OAUTH_CALLBACK_MAX_AGE_SECONDS, routes.oauth.OAUTH_CALLBACK_MAX_SKEW_SECONDS) == (600, 90)

    def test_the_callback_uses_the_shared_rule(self, routes, auth):
        """No copy of its own: the callback and the install route apply one rule."""
        assert routes.oauth.is_fresh_shopify_timestamp is auth.is_fresh_shopify_timestamp
        assert routes.shopify_install.is_fresh_shopify_timestamp is auth.is_fresh_shopify_timestamp
        assert not hasattr(routes.oauth, "_callback_is_fresh")

    @pytest.mark.parametrize(
        ("timestamp", "fresh"),
        [
            ("1000000", True),  # signed this very second
            ("999400", True),  # exactly 10 minutes old
            ("999399", False),  # one second more
            ("1000090", True),  # 90 seconds ahead of our clock
            ("1000091", False),
            ("0999400", True),  # leading zeros are still whole seconds
        ],
    )
    def test_edges(self, auth, timestamp, fresh):
        assert auth.is_fresh_shopify_timestamp(timestamp, now=1_000_000.0) is fresh

    @pytest.mark.parametrize("value", [None, 1_000_000, b"1000000", ["1000000"]])
    def test_anything_but_text_is_refused(self, auth, value):
        assert auth.is_fresh_shopify_timestamp(value, now=1_000_000.0) is False


# ---------------------------------------------------------------------------
# A replay inside the window: the code is used up, the integration stays as it was
# ---------------------------------------------------------------------------


class TestReplayAgainstAnActiveIntegration:
    @pytest.fixture
    async def merchant(self, make_app, routes, network, session_factory, db, tables, user_id):
        """The merchant's connected shop: owned, ACTIVE, holding the token in use."""
        row = tables.Integration(
            user_id=user_id,
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url=SHOP,
            store_name="my-store",
            status=tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=encrypt(OLD_TOKEN),
        )
        db.add(row)
        await db.commit()
        client = make_app(routes.shopify_install, routes.oauth, session=session_factory)
        return SimpleNamespace(id=row.id, user_id=user_id, client=client, network=network)

    async def start_in_the_app(self, db, tables) -> str:
        """The state that POST /oauth/init stored in the merchant's integration, waiting for its callback."""
        [row] = await rows(db, tables)
        row.oauth_state = "the-state-of-a-connection-in-progress"
        await db.commit()
        return row.oauth_state

    async def assert_untouched(self, db, tables, merchant, *, oauth_state=None):
        [row] = await rows(db, tables)
        assert (row.id, row.user_id, row.status) == (merchant.id, merchant.user_id, tables.IntegrationStatus.ACTIVE)
        assert decrypt(row.access_token_encrypted) == OLD_TOKEN
        assert (row.error_message, row.oauth_state) == (None, oauth_state)

    async def test_replayed_callback_without_state_does_not_downgrade_it(self, merchant, signed, db, tables, settings):
        """The reported case: the used code is rejected, and the ACTIVE row is no longer set to ERROR."""
        merchant.network.answer("POST", TOKEN_URL, CODE_ALREADY_USED)

        response = await merchant.client.get(CALLBACK, params=signed(callback_params(host=HOST)))

        assert response.status_code == 302, response.text
        assert response.headers["location"] == APP_IN_THE_ADMIN  # no state: Shopify started it (R10-A)
        assert merchant.network.sent == [("POST", TOKEN_URL)]
        await self.assert_untouched(db, tables, merchant)

    async def test_replay_after_the_window_reaches_nothing(self, merchant, signed, db, tables, sqlite):
        sqlite.statements.clear()

        response = await merchant.client.get(CALLBACK, params=signed(callback_params(timestamp=str(now() - 3600))))

        assert (response.status_code, response.json()) == (401, TIMESTAMP_REFUSED)
        assert sqlite.statements == []
        assert merchant.network.requests == []
        await self.assert_untouched(db, tables, merchant)

    async def test_replay_does_not_use_up_the_state_of_a_connection_in_progress(self, merchant, signed, db, tables):
        """
        The merchant connects the store in the app: POST /oauth/init writes a state into the row.
        A replay arriving before Shopify's callback used to clear that state, and the merchant's
        own callback was then refused as an unknown state.
        """
        state = await self.start_in_the_app(db, tables)
        merchant.network.answer("POST", TOKEN_URL, CODE_ALREADY_USED)

        replay = await merchant.client.get(CALLBACK, params=signed(callback_params()))

        assert replay.headers["location"] == APP_IN_THE_ADMIN  # no state: Shopify started it (R10-A)
        await self.assert_untouched(db, tables, merchant, oauth_state=state)

        merchant.network.answer("POST", TOKEN_URL, token_response())
        merchant.network.answer("POST", GRAPHQL_URL, webhook_created)
        completed = await merchant.client.get(CALLBACK, params=signed(callback_params(state=state, host=HOST)))

        assert completed.status_code == 302, completed.text
        where = location(completed)
        assert (where.path, where.query["connected"]) == ("/integrations", "true")  # started in the app (R10-A)
        [row] = await rows(db, tables)
        assert (row.id, row.status, row.oauth_state) == (merchant.id, tables.IntegrationStatus.ACTIVE, None)
        assert decrypt(row.access_token_encrypted) == NEW_TOKEN

    async def test_a_failed_exchange_with_the_rows_own_state_keeps_it_active(self, merchant, signed, db, tables):
        """
        Not a replay: Shopify's callback for the state that POST /oauth/init wrote, but Shopify
        cannot be reached. The token the row holds still works; the state is used up, so the
        same URL sent again is refused before anything is sent.
        """
        state = await self.start_in_the_app(db, tables)
        merchant.network.answer("POST", TOKEN_URL, httpx.ConnectError("unreachable"))
        params = signed(callback_params(state=state, host=HOST))

        response = await merchant.client.get(CALLBACK, params=params)

        where = location(response)
        assert (where.path, where.query["error"]) == ("/integrations", "oauth_failed")  # started in the app (R10-A)
        await self.assert_untouched(db, tables, merchant)
        sent = len(merchant.network.requests)

        again = await merchant.client.get(CALLBACK, params=params)

        assert (again.status_code, again.json()) == (400, {"detail": "Invalid OAuth state parameter"})
        assert len(merchant.network.requests) == sent
        await self.assert_untouched(db, tables, merchant)

    async def test_a_replay_with_an_install_routes_state_changes_nothing(self, merchant, signed, db, tables):
        """
        That state is signed and stored nowhere, so it is not used up (BUG-813): inside the window
        the URL is taken as often as one without a state. Shopify refuses the code, the merchant's
        integration keeps the token that code brought, and a connection started in the app
        meanwhile keeps its state.
        """
        merchant.network.answer("POST", TOKEN_URL, token_response())
        merchant.network.answer("POST", GRAPHQL_URL, webhook_created)
        install = await merchant.client.get(INSTALL, params=signed(install_params()))
        state = dict(parse_qsl(urlsplit(install.headers["location"]).query))["state"]
        params = signed(callback_params(state=state, host=HOST))
        completed = await merchant.client.get(CALLBACK, params=params)
        in_progress = await self.start_in_the_app(db, tables)
        merchant.network.answer("POST", TOKEN_URL, CODE_ALREADY_USED)

        replay = await merchant.client.get(CALLBACK, params=params)

        assert completed.headers["location"] == APP_IN_THE_ADMIN  # the install route's state (R10-A)
        assert (replay.status_code, replay.headers["location"]) == (302, APP_IN_THE_ADMIN)
        [row] = await rows(db, tables)
        assert (row.id, row.status, row.error_message) == (merchant.id, tables.IntegrationStatus.ACTIVE, None)
        assert row.oauth_state == in_progress
        assert decrypt(row.access_token_encrypted) == NEW_TOKEN

    async def test_a_row_without_a_token_still_records_the_failure(
        self, make_app, routes, network, session_factory, signed, db, tables
    ):
        """
        A first install, nothing connected yet: the failure is recorded on the integration the
        callback makes, and Shopify's callback for the install in progress still completes it there.
        """
        client = make_app(routes.shopify_install, routes.oauth, session=session_factory)
        install = await client.get(INSTALL, params=signed(install_params()))
        state = dict(parse_qsl(urlsplit(install.headers["location"]).query))["state"]
        network.answer("POST", TOKEN_URL, CODE_ALREADY_USED)

        replay = await client.get(CALLBACK, params=signed(callback_params()))

        assert replay.headers["location"] == APP_IN_THE_ADMIN  # no state: Shopify started it (R10-A)
        [row] = await rows(db, tables)
        assert (row.status, row.access_token_encrypted, row.oauth_state) == (
            tables.IntegrationStatus.ERROR,
            b"pending",
            None,
        )
        assert row.error_message == "Shopify did not accept the authorization. Please connect your store again."

        network.answer("POST", TOKEN_URL, token_response())
        completed = await client.get(CALLBACK, params=signed(callback_params(state=state, host=HOST)))

        assert completed.headers["location"] == APP_IN_THE_ADMIN  # the install route's state (R10-A)
        [row] = await rows(db, tables)
        assert (row.user_id, row.status, row.error_message, row.oauth_state) == (
            None,
            tables.IntegrationStatus.DISCONNECTED,
            None,
            None,
        )
        assert decrypt(row.access_token_encrypted) == NEW_TOKEN
