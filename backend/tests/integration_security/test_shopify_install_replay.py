"""
GET /api/v1/integrations/shopify/install: a signed install URL cannot be replayed (BUG-487).

The install route is the app's application_url: Shopify sends the merchant's browser there
on every install and every time the app is opened, with a query string it signs
(`timestamp` included). The route checked that signature but not the timestamp, and a
signature never expires. Each request wrote a new oauth_state into the shop's integration
before it redirected to Shopify's consent screen. So whoever kept a signed install URL
(browser history, a proxy or access log) could send it again at any time, and the callback
of a connection in progress then failed with 400 "Invalid OAuth state parameter": the state
it brought back had been overwritten. (Since 2026-12-23 the state is signed and the route
stores nothing: BUG-813.)

Now the install route applies the rule of the OAuth callback (BUG-361), shared in
services/integration/shopify_auth.py (is_fresh_shopify_timestamp): right after the HMAC
check, a timestamp that is missing, not whole seconds, more than 10 minutes old or more
than 90 seconds ahead of the server's clock is refused with 401 "Invalid or expired
timestamp", before anything is read, written or sent.

Real router, real AsyncSession on SQLite; the network is replaced (conftest.py here).
"""

import importlib
import logging
import re
import time
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
from sqlmodel import select

INSTALL = "/api/v1/integrations/shopify/install"
CALLBACK = "/api/v1/integrations/oauth/callback"

SHOP = "my-store.myshopify.com"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
CODE = "0907a61c0c8d55e99db179b68161bc00"
HOST = "YWRtaW4uc2hvcGlmeS5jb20vc3RvcmUvbXktc3RvcmU"
NEW_TOKEN = "shpat_token_from_the_new_authorization"

TIMESTAMP_REFUSED = {"detail": "Invalid or expired timestamp"}

ARABIC_INDIC_DIGITS = str.maketrans("0123456789", "٠١٢٣٤٥٦٧٨٩")


def now() -> int:
    return int(time.time())


def install_params(**changes) -> dict[str, str]:
    """What Shopify sends to the install route right now, before signing. None removes a parameter."""
    params = {"shop": SHOP, "host": HOST, "timestamp": str(now()), **changes}
    return {name: value for name, value in params.items() if value is not None}


def callback_params(**changes) -> dict[str, str]:
    params = {"code": CODE, "shop": SHOP, "timestamp": str(now()), **changes}
    return {name: value for name, value in params.items() if value is not None}


def state_sent_to_shopify(response) -> str:
    """The state the install route put into its redirect to Shopify's consent screen."""
    assert response.status_code == 307, response.text
    return dict(parse_qsl(urlsplit(response.headers["location"]).query))["state"]


def holds_for(state: str, shop: str) -> bool:
    """Whether the callback of `shop` accepts `state` as one of the install routes."""
    return importlib.import_module("services.integration.install_state").is_install_state_for(state, shop)


async def rows(db, tables) -> list:
    db.expire_all()
    return list((await db.execute(select(tables.Integration))).scalars().all())


# A timestamp, from the current time, for each way it can be unusable (as in
# test_oauth_callback_replay.py, which checks the callback against the same rule).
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
# Seconds from now. 1700000000 (2023-11-14) is what the older tests sent to this route.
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
        return make_app(routes.shopify_install, session=untouched_db)

    def assert_nothing_happened(self):
        assert self.network.requests == []
        assert self.network.lookups == []
        assert self.db.used == []

    async def test_missing_timestamp(self, client, signed):
        response = await client.get(INSTALL, params=signed(install_params(timestamp=None)))

        assert (response.status_code, response.json()) == (401, TIMESTAMP_REFUSED)
        self.assert_nothing_happened()

    @pytest.mark.parametrize("make", MALFORMED.values(), ids=MALFORMED.keys())
    async def test_timestamp_that_is_not_a_number_of_seconds(self, client, signed, make):
        response = await client.get(INSTALL, params=signed(install_params(timestamp=make(now()))))

        assert (response.status_code, response.json()) == (401, TIMESTAMP_REFUSED)
        self.assert_nothing_happened()

    @pytest.mark.parametrize("make", OUT_OF_WINDOW.values(), ids=OUT_OF_WINDOW.keys())
    async def test_timestamp_outside_the_window(self, client, signed, make):
        response = await client.get(INSTALL, params=signed(install_params(timestamp=make(now()))))

        assert (response.status_code, response.json()) == (401, TIMESTAMP_REFUSED)
        self.assert_nothing_happened()

    async def test_an_unsigned_request_is_still_answered_as_unsigned(self, client):
        """The signature is checked first: an unsigned request learns nothing about the timestamp rule."""
        response = await client.get(INSTALL, params={**install_params(timestamp="1700000000"), "hmac": "0" * 64})

        assert (response.status_code, response.json()) == (401, {"detail": "Invalid HMAC signature"})
        self.assert_nothing_happened()

    async def test_a_stale_request_for_a_host_that_is_not_a_shop_is_refused_for_its_timestamp(self, client, signed):
        """The timestamp is checked right after the signature, before the shop is looked at."""
        response = await client.get(
            INSTALL, params=signed(install_params(shop="attacker.example", timestamp=str(now() - 3600)))
        )

        assert (response.status_code, response.json()) == (401, TIMESTAMP_REFUSED)
        self.assert_nothing_happened()

    async def test_the_log_tells_a_replay_from_a_clock_that_is_off_and_names_nothing_else(
        self, client, signed, caplog, routes
    ):
        logger_name = routes.shopify_install.logger.name
        caplog.set_level(logging.WARNING, logger=logger_name)
        stale = await client.get(INSTALL, params=signed(install_params(timestamp=str(now() - 3600))))
        malformed = await client.get(INSTALL, params=signed(install_params(timestamp="yesterday")))

        assert (stale.status_code, malformed.status_code) == (401, 401)
        logged = [record.getMessage() for record in caplog.records if record.name == logger_name]
        assert len(logged) == 2, logged
        # -3601 if the clock ticked between the test's reading and the route's
        assert re.search(r"the signed timestamp is -360[01] seconds from the server's clock", logged[0]), logged[0]
        assert "(accepted: -600 to +90)" in logged[0]
        assert "missing or not whole seconds" in logged[1]
        assert all(SHOP not in line and "yesterday" not in line for line in logged)


class TestTheWindowAtTheRoute:
    """The edges, through the route, with the clock the route reads fixed."""

    NOW = 1_800_000_000

    @pytest.fixture
    def client(self, make_app, routes, network, session_factory, monkeypatch):
        monkeypatch.setattr(routes.shopify_install, "time", SimpleNamespace(time=lambda: float(self.NOW)))
        self.network = network
        return make_app(routes.shopify_install, session=session_factory)

    @pytest.mark.parametrize(
        ("offset", "accepted"),
        [(0, True), (-600, True), (-601, False), (90, True), (91, False)],
        ids=["signed-now", "exactly-10-minutes-old", "a-second-more", "90-seconds-ahead", "91-seconds-ahead"],
    )
    async def test_edges(self, client, signed, db, tables, offset, accepted):
        response = await client.get(INSTALL, params=signed(install_params(timestamp=str(self.NOW + offset))))

        if accepted:
            assert holds_for(state_sent_to_shopify(response), SHOP)
        else:
            assert (response.status_code, response.json()) == (401, TIMESTAMP_REFUSED)
        assert await rows(db, tables) == []
        assert self.network.requests == []


class TestTimestampInsideTheWindow:
    @pytest.fixture
    def client(self, make_app, routes, network, session_factory):
        self.network = network
        return make_app(routes.shopify_install, routes.oauth, session=session_factory)

    @pytest.mark.parametrize(
        "offset", [0, -60, -540, 60], ids=["now", "a-minute-old", "9-minutes-old", "a-minute-ahead"]
    )
    async def test_is_accepted(self, client, signed, db, tables, offset):
        response = await client.get(INSTALL, params=signed(install_params(timestamp=str(now() + offset))))

        assert holds_for(state_sent_to_shopify(response), SHOP)
        assert await rows(db, tables) == []
        assert self.network.requests == []

    async def test_an_app_load_from_the_shopify_admin_is_accepted(self, client, signed, db, tables):
        """Opening the embedded app: Shopify signs more parameters than an install; all of them are checked as signed."""
        params = install_params(embedded="1", id_token="eyJhbGciOiJIUzI1NiJ9.e30.c2ln", locale="en", session="abc123")

        response = await client.get(INSTALL, params=signed(params))

        # Accepted: since R10-A the frame is passed on to the frontend and nothing is written
        # (test_shopify_embedded_entry.py has the rest).
        assert response.status_code == 302, response.text
        assert urlsplit(response.headers["location"]).path == "/dashboard"
        assert await rows(db, tables) == []


class TestReplayOfAnInstallUrl:
    """The reported case: a kept install URL, sent while the merchant connects the shop."""

    async def test_leaves_the_connection_in_progress_to_complete(
        self, make_app, routes, network, session_factory, signed, db, tables, sqlite
    ):
        client = make_app(routes.shopify_install, routes.oauth, session=session_factory)
        kept = signed(install_params(timestamp=str(now() - 660)))  # signed 11 minutes ago
        # The merchant opens the app: the install route makes the state Shopify will bring back
        state = state_sent_to_shopify(await client.get(INSTALL, params=signed(install_params())))
        statements_before = len(sqlite.statements)

        replay = await client.get(INSTALL, params=kept)

        assert replay.status_code == 401, f"{replay.status_code}: the replay went through"
        assert len(sqlite.statements) == statements_before  # not one statement
        assert replay.json() == TIMESTAMP_REFUSED

        # ... and Shopify's callback for the merchant's own state still completes the installation
        network.answer(
            "POST", TOKEN_URL, httpx.Response(200, json={"access_token": NEW_TOKEN, "scope": "read_products"})
        )
        completed = await client.get(CALLBACK, params=signed(callback_params(state=state, host=HOST)))

        assert completed.status_code == 302, completed.text
        # the install route's state: back into the app inside the admin (R10-A; conftest.CLIENT_ID)
        assert completed.headers["location"] == "https://admin.shopify.com/store/my-store/apps/test-client-id"
        [row] = await rows(db, tables)
        decrypt = importlib.import_module("core.encryption").decrypt_token
        assert (row.oauth_state, decrypt(row.access_token_encrypted)) == (None, NEW_TOKEN)
        assert network.sent == [("POST", TOKEN_URL)]
