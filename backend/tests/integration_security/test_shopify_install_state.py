"""
BUG-813 and BUG-818: the state of an install is signed for the shop, not stored in a row.

The install routes (GET /shopify/install, POST /shopify/install/session) used to write the
state they hand to Shopify into the integration of the shop that the callback would continue.
Whatever wrote to that integration while the merchant was on Shopify's page ended the install
on 400 "Invalid OAuth state parameter":
  * BUG-813: it can be another account's integration (typing a shop's name into POST
    /oauth/init makes one). That account replaced the state with its next POST /oauth/init, or
    deleted the integration;
  * BUG-818: the app opened in a second window replaced the state of the first one, which then
    showed the 400 as JSON.

Now the state is signed for one shop and holds for 24 hours (services/integration/
install_state.py). The install routes write nothing. The callback checks the signature and
then does what it does for a callback without a state: it chooses among the shop's
integrations as they are by then, or creates one. A state of POST /oauth/init is still matched
with the integration that holds it, and so is one an install route stored before this change.

Real routes, real services, a real AsyncSession on SQLite, the network replaced (see
conftest.py). Application modules are imported inside fixtures and tests (conftest.py says why).
"""

import base64
import hashlib
import hmac
import importlib
import json
import secrets
import time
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
START = "/api/v1/integrations/shopify/install/session"
INIT = "/api/v1/integrations/oauth/init"

CLIENT_ID = "test-client-id"  # conftest.CLIENT_ID
CLIENT_SECRET = "test-client-secret-for-hmac"  # conftest.CLIENT_SECRET

SHOP = "victim-store.myshopify.com"
OTHER_SHOP = "victim-store-2.myshopify.com"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
CODE = "c0de4the5hop1ssued8y5hopify"
APP_IN_THE_ADMIN = f"https://admin.shopify.com/store/victim-store/apps/{CLIENT_ID}"
REFUSED = (400, {"detail": "Invalid OAuth state parameter"})

WAYS_IN = ["install-route", "embedded-start"]

NOW = 1_800_000_000
DAY = 24 * 60 * 60


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def install_state():
    return importlib.import_module("services.integration.install_state")


# ---------------------------------------------------------------------------
# The state on its own (services/integration/install_state.py)
# ---------------------------------------------------------------------------


def make(shop=SHOP, now=NOW) -> str:
    return install_state().make_install_state(shop, now=now)


def holds(state, shop=SHOP, now=NOW) -> bool:
    return install_state().is_install_state_for(state, shop, now=now)


def spelled_otherwise(text: str) -> str:
    """
    `text`, 16 bytes in base64url, with another last character that decodes to the same bytes:
    22 characters hold 132 bits, and a decoder ignores the last four.
    """
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    other = text[:-1] + alphabet[alphabet.index(text[-1]) ^ 1]
    assert base64.urlsafe_b64decode(other + "==") == base64.urlsafe_b64decode(text + "==")
    return other


def signed_by_hand(secret: bytes, shop: str = SHOP, expires: int = NOW + DAY, nonce: str = "A" * 22) -> str:
    """The recipe of a state, written out here independently of the code under test."""
    key = hmac.new(secret, b"ActualPrice: Shopify install state key, v1", hashlib.sha256).digest()
    message = f"shopify-install\n{shop}\n{expires}\n{nonce}".encode()
    return f"s.{expires}.{nonce}.{b64(hmac.new(key, message, hashlib.sha256).digest()[:16])}"


class TestTheState:
    def test_it_holds_for_the_shop_it_was_made_for(self):
        state = make()

        assert holds(state) is True
        assert holds(state, OTHER_SHOP) is False

    def test_its_form(self, tables):
        """Prefix, expiry, nonce, signature: 58 characters, which an address and the oauth_state column take."""
        state = make()

        prefix, expires, nonce, mac = state.split(".")
        assert (prefix + ".", expires, len(nonce), len(mac)) == (
            install_state().INSTALL_STATE_PREFIX,
            str(NOW + DAY),
            22,
            22,
        )
        assert install_state().INSTALL_STATE_PREFIX == "s."
        assert len(state) == 58 <= tables.Integration.__table__.c.oauth_state.type.length

    def test_two_states_of_one_moment_differ(self):
        assert make() != make()

    def test_its_recipe(self, settings):
        """
        Another label, message or length refuses every state on its way when it is deployed:
        merchants who are on Shopify's page at that moment. So it is changed on purpose only.
        """
        assert holds(signed_by_hand(settings.JWT_SECRET_KEY.encode()))

    @pytest.mark.parametrize(
        ("seconds_later", "held"), [(0, True), (DAY - 1, True), (DAY, False), (30 * DAY, False), (-60, True)]
    )
    def test_it_holds_for_24_hours(self, seconds_later, held):
        """And for a server whose clock is up to a minute behind the one that made it."""
        assert holds(make(), now=NOW + seconds_later) is held

    def test_one_that_claims_to_live_longer_is_refused(self):
        """Whatever its signature: made by a clock far ahead, it would hold for longer than a day."""
        assert holds(make(now=NOW + 61)) is False
        assert holds(make(now=NOW + 3600)) is False

    def test_a_changed_expiry_is_refused(self):
        prefix, expires, nonce, mac = make().split(".")

        assert holds(f"{prefix}.{int(expires) + 30}.{nonce}.{mac}") is False
        assert holds(f"{prefix}.{int(expires) - 30}.{nonce}.{mac}") is False

    def test_it_has_one_spelling(self):
        state = make()
        prefix, expires, nonce, mac = state.split(".")

        others = [
            f"{prefix}.0{expires}.{nonce}.{mac}",
            f"{prefix}.{expires}.{spelled_otherwise(nonce)}.{mac}",
            f"{prefix}.{expires}.{nonce}.{spelled_otherwise(mac)}",
            f"S.{expires}.{nonce}.{mac}",
            f"{state}==",
            f"{state}\n",
            f" {state}",
            f"{state}.",
            state[2:],
        ]

        assert holds(state)
        assert [other for other in others if holds(other)] == []

    @pytest.mark.parametrize(
        "state",
        [
            None,
            b"s.1800086400",
            5,
            "",
            "s.",
            "s....",
            "s.not-the-state-we-handed-out",
            "s." + "A" * 43,  # what the install routes stored before 2026-12-23
            f"s.{'9' * 400}.{'A' * 22}.{'A' * 22}",
            "s." + "\u0661" * 10 + f".{'A' * 22}.{'A' * 22}",  # digits of another script, which int() reads
            f"s.{NOW + DAY}.{'é' * 22}.{'é' * 22}",
            f"s.{NOW + DAY}.{'A' * 22}.{'A' * 22}",
            "\ud800",
        ],
    )
    def test_anything_else_is_no_state(self, state):
        assert holds(state) is False

    @pytest.mark.parametrize(
        "shop", [None, 5, "", "victim-store", f"https://{SHOP}", SHOP.upper(), f"{SHOP}\n", "shop.example", "\ud800"]
    )
    def test_no_state_holds_for_what_is_no_shop_host(self, settings, shop):
        assert holds(make(), shop) is False
        if isinstance(shop, str) and shop != "\ud800":
            assert holds(signed_by_hand(settings.JWT_SECRET_KEY.encode(), shop), shop) is False

    def test_a_state_of_oauth_init_is_none(self):
        assert [state for state in (secrets.token_urlsafe(32) for _ in range(20)) if holds(state)] == []

    def test_a_billing_return_state_is_none(self):
        """
        Signed with a key derived from the same secret, for the same shop, and made of the same
        three parts: 16 bytes, an expiry, 16 bytes of signature. Neither passes for the other.
        """
        billing = importlib.import_module("services.integration.shopify_billing")
        user, expires, mac = billing.make_billing_return_state(uuid4(), SHOP, now=NOW).split(".")
        assert holds(f"s.{expires}.{user}.{mac}") is False

        _prefix, expires, nonce, mac = make().split(".")
        assert billing.read_billing_return_state(f"{nonce}.{expires}.{mac}", SHOP, now=NOW) is None

    def test_another_servers_state_is_refused(self, settings, monkeypatch):
        """A changed JWT_SECRET_KEY refuses every state, as it ends every session."""
        state = make()
        monkeypatch.setattr(settings, "JWT_SECRET_KEY", "the-key-after-a-rotation-0123456789abcdef")

        assert holds(state) is False
        assert holds(make()) is True

    def test_without_a_key_no_state_is_made_or_accepted(self, settings, monkeypatch):
        """Not even one signed with the empty key. (core/config.py refuses to start without a key.)"""
        state = make()
        monkeypatch.setattr(settings, "JWT_SECRET_KEY", "")

        assert holds(state) is False
        assert holds(signed_by_hand(b"")) is False
        with pytest.raises(RuntimeError):
            make()

    def test_it_is_not_a_session(self):
        security = importlib.import_module("core.security")

        assert security.decode_access_token(make()) is None
        assert security.decode_refresh_token(make()) is None


# ---------------------------------------------------------------------------
# Helpers for the routes
# ---------------------------------------------------------------------------


def id_token() -> str:
    """A Shopify ID token for SHOP, issued now and good for a minute (as test_shopify_embedded_entry.py makes them)."""
    issued = int(time.time())
    claims = {
        "iss": f"https://{SHOP}/admin",
        "dest": f"https://{SHOP}",
        "aud": CLIENT_ID,
        "sub": "73410295550001",
        "exp": issued + 60,
        "nbf": issued - 1,
        "iat": issued - 1,
        "jti": "0d6f3a52-8c1e-4b7d-9f2a-5e4c3b2a1d0f",
        "sid": "c1d3e5f7a9b1c3d5e7f9a1b3c5d7e9f1a3b5c7d9e1f3a5b7c9d1e3f5a7b9c1d3",
    }
    signing_input = f"{b64(json.dumps({'alg': 'HS256', 'typ': 'JWT'}).encode())}.{b64(json.dumps(claims).encode())}"
    signature = hmac.new(CLIENT_SECRET.encode(), signing_input.encode(), hashlib.sha256).digest()
    return f"{signing_input}.{b64(signature)}"


def signed_in(user) -> dict[str, str]:
    """The request headers of a browser signed in as `user`: the httpOnly cookie login sets."""
    token = importlib.import_module("core.security").create_access_token({"sub": str(user.id)})
    return {"Cookie": f"ssp_access_token={token}"}


def encrypt(plaintext: str) -> bytes:
    return importlib.import_module("core.encryption").encrypt_token(plaintext)


async def rows(db, tables) -> dict[UUID, SimpleNamespace]:
    """Every integration as it is now: all its columns, the tokens decrypted (plain values, not ORM objects)."""
    decrypt = importlib.import_module("core.encryption").decrypt_token

    def plain(value):
        return decrypt(value) if isinstance(value, bytes) and value not in (b"", b"pending", b"revoked") else value

    db.expire_all()
    found = (await db.execute(select(tables.Integration))).scalars().all()
    names = tables.Integration.__table__.c.keys()
    return {row.id: SimpleNamespace(**{name: plain(getattr(row, name)) for name in names}) for row in found}


async def add_connection(db, tables, user, *, token="the_merchants", **fields) -> UUID:
    """A connection that completed OAuth once: an expiring pair named `token`, ACTIVE unless `fields` say otherwise."""
    values = {
        "user_id": None if user is None else user.id,
        "platform": tables.EcommercePlatform.SHOPIFY,
        "store_url": SHOP,
        "status": tables.IntegrationStatus.ACTIVE,
        "access_token_encrypted": encrypt(f"shpat_{token}"),
        "refresh_token_encrypted": encrypt(f"shprt_{token}"),
        "token_expires_at": datetime.now(UTC) + timedelta(minutes=40),
        "scopes": ["read_products"],
        **fields,
    }
    row = tables.Integration(**values)
    db.add(row)
    await db.commit()
    return row.id


@pytest.fixture(scope="module", autouse=True)
def exchange_routes(real_application_modules):
    """
    The module of require_shopify_identity, which the embedded start route imports when it
    runs. Imported before any test's `network` replaces httpx.AsyncClient: importing it runs
    api/v1/__init__.py, which imports every router of the application, and one of them
    subclasses httpx.AsyncClient at import (as test_shopify_embedded_entry.py does).
    """
    return importlib.import_module("api.v1.routes.auth_shopify")


@pytest_asyncio.fixture
async def people(db, tables):
    """The merchant who owns the shop, and another signed-in account (plain values, not rows)."""

    async def account(name):
        user = tables.User(email=f"{name}@example.test", hashed_password="not-used-here", is_active=True)
        db.add(user)
        await db.commit()
        return SimpleNamespace(id=user.id)

    return SimpleNamespace(merchant=await account("merchant"), other=await account("other"))


@pytest.fixture
def app(make_app, routes, network, session_factory, signed):
    """The install and OAuth routes in one application; each code exchange answers with a pair of its own."""
    pairs = []

    def exchange(_request):
        pairs.append(None)
        n = len(pairs)
        body = {"access_token": f"shpat_pair_{n}", "scope": "read_products", "expires_in": 3600}
        body.update(refresh_token=f"shprt_pair_{n}", refresh_token_expires_in=7776000)
        return httpx.Response(200, json=body)

    webhook = {"webhookSubscription": {"id": "gid://shopify/W/1"}, "userErrors": []}
    network.answer("POST", TOKEN_URL, exchange)
    network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"data": {"webhookSubscriptionCreate": webhook}}))
    client = make_app(routes.shopify_install, routes.oauth, session=session_factory)

    async def init(user, store_url="victim-store") -> str:
        """POST /oauth/init as `user`; returns the state."""
        response = await client.post(
            INIT, json={"platform": "shopify", "store_url": store_url}, headers=signed_in(user)
        )
        assert response.status_code == 200, response.text
        return response.json()["state"]

    async def open_app(way_in="install-route") -> str:
        """The app opened from Shopify, as far as Shopify's consent page; returns the state handed to Shopify."""
        if way_in == "install-route":
            params = signed({"shop": SHOP, "timestamp": str(int(time.time()))})
            response = await client.get(INSTALL, params=params)
            assert response.status_code == 307, response.text
            url = response.headers["location"]
        else:
            # retry=1: the loop guard refuses a start right after the shop's integration was written.
            headers = {"Authorization": f"Bearer {id_token()}"}
            response = await client.post(START, params={"retry": "1"}, headers=headers)
            assert response.status_code == 200, response.text
            url = response.json()["authorization_url"]
        return dict(parse_qsl(urlsplit(url).query))["state"]

    async def complete(state, headers=None, **params):
        """Shopify's signed redirect to the callback; nobody signed in unless `headers` say so."""
        query = {"code": CODE, "shop": SHOP, "timestamp": str(int(time.time())), "state": state, **params}
        return await client.get(CALLBACK, params=signed(query), headers=headers or {})

    return SimpleNamespace(client=client, init=init, open_app=open_app, complete=complete, network=network)


def assert_back_in_the_admin(response) -> None:
    assert (response.status_code, response.headers.get("location")) == (302, APP_IN_THE_ADMIN), response.text


# ---------------------------------------------------------------------------
# What the merchant sees
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("way_in", WAYS_IN)
class TestTheMerchantsInstallCompletes:
    """
    BUG-813: another account once typed the shop's name into POST /oauth/init, so the shop's
    only integration is that account's. Whatever it does with it while the merchant is on
    Shopify's page, the merchant's install completes, and the token waits for the merchant's
    claim: that account never gets it.
    """

    async def assert_the_token_waits_for_a_claim(self, db, tables, *, others):
        after = await rows(db, tables)
        [waiting] = [row for row_id, row in after.items() if row_id != others]
        assert (waiting.user_id, waiting.store_url, waiting.access_token_encrypted) == (None, SHOP, "shpat_pair_1")
        if others in after:
            assert after[others].access_token_encrypted == b"pending"

    async def test_when_another_account_starts_its_connection_again_meanwhile(self, app, db, tables, people, way_in):
        await app.init(people.other)
        [others] = await rows(db, tables)

        state = await app.open_app(way_in)
        await app.init(people.other)  # used to replace the state the install had stored there
        response = await app.complete(state)

        assert_back_in_the_admin(response)
        await self.assert_the_token_waits_for_a_claim(db, tables, others=others)

    async def test_when_another_account_deletes_its_integration_meanwhile(self, app, db, tables, people, way_in):
        await app.init(people.other)
        [others] = await rows(db, tables)

        state = await app.open_app(way_in)
        await db.delete(await db.get(tables.Integration, others))
        await db.commit()
        response = await app.complete(state)

        assert_back_in_the_admin(response)
        await self.assert_the_token_waits_for_a_claim(db, tables, others=others)


@pytest.mark.parametrize("way_in", WAYS_IN)
class TestAConnectionStartedInTheApp:
    async def test_completes_when_the_app_is_opened_in_the_admin_meanwhile(self, app, db, tables, people, way_in):
        """
        The opening used to replace the state of the merchant's own connection, whose callback
        then ended on the 400.
        """
        started = await app.init(people.merchant)
        [merchants] = await rows(db, tables)

        opened = await app.open_app(way_in)
        connected = await app.complete(started, headers=signed_in(people.merchant))
        response = await app.complete(opened)

        assert connected.status_code == 302, connected.text
        where = urlsplit(connected.headers["location"])
        assert (where.path, dict(parse_qsl(where.query))["connected"]) == ("/integrations", "true")
        assert_back_in_the_admin(response)
        after = await rows(db, tables)
        assert set(after) == {merchants}  # the opening then renewed that connection
        assert (after[merchants].status, after[merchants].access_token_encrypted) == (
            tables.IntegrationStatus.ACTIVE,
            "shpat_pair_2",
        )


class TestTheAppOpenedInTwoWindows:
    """BUG-818: both windows reach Shopify's page before either comes back. Both end in the app."""

    @pytest.mark.parametrize("way_in", WAYS_IN)
    @pytest.mark.parametrize("first_back", [0, 1], ids=["first-window-back-first", "second-window-back-first"])
    async def test_a_first_install(self, app, db, tables, way_in, first_back):
        """Nothing is connected yet: the pair of the later callback is the shop's current one, and it waits alone."""
        states = [await app.open_app(way_in), await app.open_app(way_in)]

        assert_back_in_the_admin(await app.complete(states[first_back]))
        assert_back_in_the_admin(await app.complete(states[1 - first_back]))

        [waiting] = (await rows(db, tables)).values()
        assert (waiting.user_id, waiting.access_token_encrypted, waiting.refresh_token_encrypted) == (
            None,
            "shpat_pair_2",
            "shprt_pair_2",
        )

    async def test_a_store_that_is_connected(self, app, db, tables, people):
        """Each callback puts its pair into the merchant's connection."""
        merchants = await add_connection(db, tables, people.merchant)
        states = [await app.open_app(), await app.open_app()]

        assert_back_in_the_admin(await app.complete(states[0]))
        assert_back_in_the_admin(await app.complete(states[1]))

        after = await rows(db, tables)
        assert set(after) == {merchants}
        assert (after[merchants].user_id, after[merchants].status, after[merchants].refresh_token_encrypted) == (
            people.merchant.id,
            tables.IntegrationStatus.ACTIVE,
            "shprt_pair_2",
        )


# ---------------------------------------------------------------------------
# What a start leaves behind
# ---------------------------------------------------------------------------


class TestAnInstallThatIsNeverCompleted:
    async def test_the_top_level_install_does_not_touch_the_database(self, make_app, routes, signed, untouched_db):
        client = make_app(routes.shopify_install, session=untouched_db)

        response = await client.get(INSTALL, params=signed({"shop": SHOP, "timestamp": str(int(time.time()))}))

        assert response.status_code == 307, response.text
        state = dict(parse_qsl(urlsplit(response.headers["location"]).query))["state"]
        assert install_state().is_install_state_for(state, SHOP)
        assert untouched_db.used == []

    @pytest.mark.parametrize("way_in", WAYS_IN)
    async def test_it_leaves_no_integration(self, app, db, tables, way_in):
        await app.open_app(way_in)

        assert await rows(db, tables) == {}

    @pytest.mark.parametrize("way_in", WAYS_IN)
    async def test_it_changes_none_of_the_shops_integrations(self, app, db, tables, people, sqlite, way_in):
        """Not the merchant's, not one waiting for a claim, not the state of a connection in progress."""
        await add_connection(db, tables, people.merchant)
        await add_connection(db, tables, None, token="waiting", status=tables.IntegrationStatus.DISCONNECTED)
        await app.init(people.other)
        before = await rows(db, tables)
        sqlite.statements.clear()

        await app.open_app(way_in)

        written = [s for s in sqlite.statements if not s.lstrip().upper().startswith("SELECT")]
        assert written == []
        assert await rows(db, tables) == before


# ---------------------------------------------------------------------------
# States the callback refuses
# ---------------------------------------------------------------------------


def with_another_key(settings, monkeypatch) -> str:
    with monkeypatch.context() as patched:
        patched.setattr(settings, "JWT_SECRET_KEY", "another-deployments-secret-key-0123456789")
        return make(now=time.time())


STATES_THAT_DO_NOT_HOLD = {
    "of-another-shop": lambda settings, monkeypatch: make(OTHER_SHOP, now=time.time()),
    "of-another-shop-and-old": lambda settings, monkeypatch: make(OTHER_SHOP, now=time.time() - DAY - 5),
    "of-another-key": with_another_key,
    "changed": lambda settings, monkeypatch: make(now=time.time())[:-22] + "A" * 22,
    "made-up": lambda settings, monkeypatch: "s." + "A" * 43,
}


class TestAStateThatDoesNotHold:
    @pytest.mark.parametrize("state", STATES_THAT_DO_NOT_HOLD.values(), ids=STATES_THAT_DO_NOT_HOLD.keys())
    async def test_is_refused_and_nothing_happens(self, app, db, tables, people, settings, monkeypatch, state):
        await add_connection(db, tables, people.merchant)
        before = await rows(db, tables)

        response = await app.complete(state(settings, monkeypatch))

        assert (response.status_code, response.json()) == REFUSED
        assert app.network.requests == []
        assert await rows(db, tables) == before

    async def test_one_that_is_only_too_old_starts_again_in_the_admin(self, app, db, tables, people):
        """
        The merchant approved the app a day later. They were left on a page with the refusal as JSON
        (2026-12-24). A new state will hold, since this one's signature does: no loop.
        """
        await add_connection(db, tables, people.merchant)
        before = await rows(db, tables)

        response = await app.complete(make(now=time.time() - DAY - 5))

        assert_back_in_the_admin(response)
        assert app.network.requests == []
        assert await rows(db, tables) == before

    async def test_a_signed_state_is_no_key_to_another_shops_callback(self, app, db, tables, signed):
        """The state holds for SHOP; the callback Shopify signed is another shop's."""
        state = await app.open_app()

        response = await app.complete(state, shop=OTHER_SHOP)

        assert (response.status_code, response.json()) == REFUSED
        assert app.network.requests == []
        assert await rows(db, tables) == {}


class TestAnInstallStartedBeforeTheChange:
    """Its state is stored in an integration nobody owns, "s." and 43 characters: it completes as it would have."""

    async def test_completes(self, app, db, tables):
        stored = "s." + secrets.token_urlsafe(32)
        stub = await add_connection(
            db,
            tables,
            None,
            status=tables.IntegrationStatus.DISCONNECTED,
            access_token_encrypted=b"pending",
            refresh_token_encrypted=None,
            token_expires_at=None,
            scopes=[],
            oauth_state=stored,
        )

        response = await app.complete(stored)

        assert_back_in_the_admin(response)
        after = await rows(db, tables)
        assert set(after) == {stub}
        assert (after[stub].access_token_encrypted, after[stub].oauth_state) == ("shpat_pair_1", None)
        assert (await app.complete(stored)).status_code == 400  # used up
