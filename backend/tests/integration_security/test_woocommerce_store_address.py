"""
BUG-621: one WooCommerce store, however its address is spelled, is one integration.

POST /woocommerce/connect looked for the merchant's existing integration with
`Integration.store_url == data.store_url`, after lower-casing only. "http://shop.example",
"https://shop.example" and "shop.example" (rows stored before 2025-12 hold no scheme) were
three stores to it, so connecting the same store again with another spelling made a second
integration, and its products were synced twice.

Decisions these tests pin down:
  * a store address's identity is its host (lower case), its port without the scheme's
    default, and its path without trailing slashes; the scheme is ignored. An address
    without a scheme has the one the WooCommerce client gives it (https://, http:// for
    localhost: services/integration/base.py normalize_store_url). An address that cannot
    be read has no identity and is compared exactly, as before;
  * the connect route looks among the merchant's own WooCommerce integrations only. When
    several share the identity: the one stored exactly as sent comes first (the card's
    Reconnect sends its integration's own address), then a connected (ACTIVE) one, which
    makes the answer "already connected", then a PAUSED one, which stays paused, then the
    oldest (created_at, then id): the same one every time. Rows are neither merged nor
    deleted;
  * the address stored is the one the client sent: the new keys were checked there, and
    requests go there;
  * POST /oauth/init refuses WooCommerce (400, fixed text) before it reads or writes
    anything: no screen calls it for WooCommerce (BUG-503), and it set the merchant's
    integration to DISCONNECTED and emptied its keys.

Nothing leaves the process: see conftest.py in this directory.
"""

import importlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from sqlmodel import select

CONNECT = "/api/v1/integrations/woocommerce/connect"
INIT = "/api/v1/integrations/oauth/init"
OLD_KEYS = "ck_old0123456789:cs_old0123456789"
NEW_KEY, NEW_SECRET = "ck_new0123456789", "cs_new0123456789"
ALREADY_CONNECTED = {"detail": "This store is already connected"}
NOT_THROUGH_OAUTH = {
    "detail": "WooCommerce stores are connected with API keys. Enter your store's consumer key and secret instead."
}
T0 = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def addresses():
    return importlib.import_module("services.integration.store_address")


# ---------------------------------------------------------------------------
# The identity of a store address
# ---------------------------------------------------------------------------

ONE_STORE = [
    "shop.example.com",
    "http://shop.example.com",
    "https://shop.example.com",
    "https://SHOP.example.com/",
    "HTTPS://Shop.Example.com",
    "https://shop.example.com:443",
    "http://shop.example.com:80",
    "shop.example.com:443",  # no scheme: https://, as the client sends it
    "  https://shop.example.com//  ",
]
OTHER_STORES = [
    "https://shop.example.com/fr",  # WordPress in a sub-directory
    "https://shop.example.com:8443",
    "http://shop.example.com:443",  # 443 is not http's default port
    "shop.example.com:80",  # no scheme is https://, and 80 is not its default port
    "https://www.shop.example.com",
    "https://shop.example.org",
    "https://shop.example.com.",
]
UNREADABLE = [
    None,
    5,
    b"https://shop.example.com",
    "",
    "   ",
    "ftp://shop.example.com",
    "javascript:alert(1)",
    "https://",
    "https:///fr",
    "https://user:pw@shop.example.com",
    "https://shop.example.com?x=1",
    "https://shop.example.com/#x",
    "https://shop.example.com:0",
    "https://shop.example.com:99999",
    "https://shop.example.com:",
    "https://shop.example.com:80a",
    "https://shop example.com",
    "https://shop.example.com\\@other.example",
    "https://café.example",
    "https://[::1",
]


class TestStoreAddressIdentity:
    @pytest.mark.parametrize("address", ONE_STORE)
    def test_spellings_of_one_store_have_one_identity(self, addresses, address):
        assert addresses.store_address_identity(address) == ("shop.example.com", None, "")
        assert addresses.same_store_address(address, "https://shop.example.com")

    @pytest.mark.parametrize("address", OTHER_STORES)
    def test_other_stores_have_other_identities(self, addresses, address):
        assert addresses.store_address_identity(address) is not None
        assert not addresses.same_store_address(address, "https://shop.example.com")

    def test_a_path_is_kept_without_its_trailing_slashes(self, addresses):
        assert addresses.store_address_identity("https://shop.example.com/fr/") == ("shop.example.com", None, "/fr")
        assert addresses.same_store_address("http://shop.example.com/fr", "shop.example.com/fr//")
        assert not addresses.same_store_address("https://shop.example.com/fr", "https://shop.example.com/de")

    def test_a_port_other_than_the_default_is_kept(self, addresses):
        assert addresses.store_address_identity("http://shop.example.com:8080/") == ("shop.example.com", 8080, "")
        assert addresses.same_store_address("http://shop.example.com:8080", "https://shop.example.com:8080")

    def test_an_ip_literal_is_a_host(self, addresses):
        assert addresses.store_address_identity("https://[2606:2800:220:1::1]:443/x") == (
            "[2606:2800:220:1::1]",
            None,
            "/x",
        )
        assert addresses.store_address_identity("http://93.184.216.34") == ("93.184.216.34", None, "")

    @pytest.mark.parametrize("address", UNREADABLE)
    def test_an_address_that_cannot_be_read_has_no_identity(self, addresses, address):
        assert addresses.store_address_identity(address) is None

    @pytest.mark.parametrize("address", [a for a in UNREADABLE if isinstance(a, str) and a.strip()])
    def test_an_address_without_identity_is_compared_exactly(self, addresses, address):
        assert addresses.same_store_address(address, address)
        assert not addresses.same_store_address(
            address, address.upper() if address != address.upper() else address + "/"
        )
        assert not addresses.same_store_address(address, "https://shop.example.com")
        assert not addresses.same_store_address("https://shop.example.com", address)

    @pytest.mark.parametrize(
        "address",
        [
            # Not "HTTPS://...": the client reads only a lower-case scheme, and both request schemas
            # lower-case the address before it is stored.
            *[address for address in ONE_STORE if not address.startswith("HTTPS")],
            *OTHER_STORES,
            "localhost:8888",
            "localhost:80",
            "127.0.0.1:443",
            "shop.example.com/fr",
        ],
    )
    def test_no_scheme_means_the_scheme_the_client_sends_with(self, addresses, address):
        """The identity of an address is the identity of the address the WooCommerce client sends requests to."""
        client = importlib.import_module("services.integration.woocommerce_service").WooCommerceService()

        assert addresses.store_address_identity(address) == addresses.store_address_identity(
            client.normalize_store_url(address)
        )


# ---------------------------------------------------------------------------
# POST /woocommerce/connect
# ---------------------------------------------------------------------------


def connect_body(store_url, store_name="My shop"):
    return {"store_url": store_url, "store_name": store_name, "consumer_key": NEW_KEY, "consumer_secret": NEW_SECRET}


@pytest.fixture
def network_for(network):
    """Answers the requests a successful connect sends to the store at `base`: the key check, then the webhooks."""
    network.resolve("shop.example")

    def prepare(base):
        network.answer("GET", f"{base}/wp-json/wc/v3/products?per_page=1", httpx.Response(200, json=[]))
        network.answer_webhook_registration(base)
        return network

    return prepare


@pytest.fixture
def add_row(db, tables, user_id):
    encrypt = importlib.import_module("core.encryption").encrypt_token

    async def add(store_url, *, status="ERROR", owner="me", platform="WOOCOMMERCE", created_at=T0, **fields):
        row = tables.Integration(
            user_id={"me": user_id, "nobody": None}.get(owner, owner),
            platform=getattr(tables.EcommercePlatform, platform),
            store_url=store_url,
            store_name="Old name",
            status=getattr(tables.IntegrationStatus, status),
            error_message=None if status == "ACTIVE" else "Invalid credentials",
            access_token_encrypted=encrypt(OLD_KEYS),
            created_at=created_at,
            **fields,
        )
        db.add(row)
        await db.commit()
        return row

    return add


async def all_rows(db, tables):
    db.expire_all()
    return (await db.execute(select(tables.Integration).order_by(tables.Integration.created_at))).scalars().all()


def keys_of(row):
    return importlib.import_module("core.encryption").decrypt_token(row.access_token_encrypted)


class TestConnectFindsTheStoreHoweverItIsSpelled:
    @pytest.mark.parametrize("stored", ["shop.example", "http://shop.example", "https://shop.example"])
    @pytest.mark.parametrize(
        ("sent", "kept"),
        [
            ("https://shop.example", "https://shop.example"),
            ("http://shop.example", "http://shop.example"),
            ("shop.example", "shop.example"),
            ("https://SHOP.example/", "https://shop.example"),  # the schema lower-cases and cuts the slash
        ],
    )
    async def test_the_merchants_integration_of_the_store_is_updated(
        self, make_app, routes, network_for, session_factory, db, tables, user_id, add_row, stored, sent, kept
    ):
        row = await add_row(stored)
        woocommerce = importlib.import_module("services.integration.woocommerce_service")
        network = network_for(woocommerce.WooCommerceService().normalize_store_url(kept))
        client = make_app(routes.oauth, session=session_factory, user=SimpleNamespace(id=user_id))

        response = await client.post(CONNECT, json=connect_body(sent))

        assert response.status_code == 200, response.text
        assert response.json()["id"] == str(row.id)
        [after] = await all_rows(db, tables)
        assert (after.id, after.user_id, after.status, after.error_message) == (
            row.id,
            user_id,
            tables.IntegrationStatus.ACTIVE,
            None,
        )
        # What the client sent is stored: the new keys were checked there, and requests go there.
        assert (after.store_url, after.store_name, keys_of(after)) == (kept, "My shop", f"{NEW_KEY}:{NEW_SECRET}")
        assert {request.url.host for request in network.requests} == {"shop.example"}

    @pytest.mark.parametrize("stored", ["shop.example", "http://shop.example", "https://shop.example/"])
    async def test_a_connected_store_spelled_another_way_is_already_connected(
        self, make_app, routes, network, session_factory, db, tables, user_id, add_row, stored
    ):
        row = await add_row(stored, status="ACTIVE")
        network.resolve("shop.example")
        client = make_app(routes.oauth, session=session_factory, user=SimpleNamespace(id=user_id))

        response = await client.post(CONNECT, json=connect_body("https://shop.example"))

        assert (response.status_code, response.json()) == (400, ALREADY_CONNECTED)
        [after] = await all_rows(db, tables)
        assert (after.id, after.store_url, after.status, keys_of(after)) == (
            row.id,
            stored,
            tables.IntegrationStatus.ACTIVE,
            OLD_KEYS,
        )
        assert network.requests == []

    @pytest.mark.parametrize(
        "other",
        [
            "https://shop.example/fr",
            "https://shop.example:8443",
            "https://www.shop.example",
            "https://shop.example/?rest_route=",  # stored before the URL check; no identity, compared exactly
        ],
    )
    async def test_another_store_is_another_integration(
        self, make_app, routes, network_for, session_factory, db, tables, user_id, add_row, other
    ):
        row = await add_row(other)
        network_for("https://shop.example")
        client = make_app(routes.oauth, session=session_factory, user=SimpleNamespace(id=user_id))

        response = await client.post(CONNECT, json=connect_body("https://shop.example"))

        assert response.status_code == 200, response.text
        rows = await all_rows(db, tables)
        assert len(rows) == 2
        old = next(r for r in rows if r.id == row.id)
        new = next(r for r in rows if r.id != row.id)
        assert (old.store_url, old.status, keys_of(old)) == (other, tables.IntegrationStatus.ERROR, OLD_KEYS)
        assert (new.store_url, new.user_id, new.status) == (
            "https://shop.example",
            user_id,
            tables.IntegrationStatus.ACTIVE,
        )

    @pytest.mark.parametrize(
        ("owner", "platform", "status"),
        [
            pytest.param("someone", "WOOCOMMERCE", "ERROR", id="another-account"),
            pytest.param("someone", "WOOCOMMERCE", "ACTIVE", id="another-account-connected"),
            pytest.param("nobody", "WOOCOMMERCE", "ERROR", id="nobody"),
            pytest.param("me", "SHOPIFY", "ERROR", id="my-shopify-row"),
        ],
    )
    async def test_only_the_merchants_own_woocommerce_integrations_count(
        self, make_app, routes, network_for, session_factory, db, tables, user_id, add_row, owner, platform, status
    ):
        row = await add_row(
            "http://shop.example", owner=uuid4() if owner == "someone" else owner, platform=platform, status=status
        )
        network_for("https://shop.example")
        client = make_app(routes.oauth, session=session_factory, user=SimpleNamespace(id=user_id))

        response = await client.post(CONNECT, json=connect_body("https://shop.example"))

        assert response.status_code == 200, response.text
        rows = await all_rows(db, tables)
        assert len(rows) == 2
        old = next(r for r in rows if r.id == row.id)
        assert (old.user_id, old.store_url, old.status, keys_of(old)) == (
            row.user_id,
            "http://shop.example",
            getattr(tables.IntegrationStatus, status),
            OLD_KEYS,
        )
        [new] = [r for r in rows if r.id != row.id]
        assert (new.user_id, new.platform) == (user_id, tables.EcommercePlatform.WOOCOMMERCE)


class TestConnectWhenTwoIntegrationsShareTheStore:
    """Rows made by the old exact match. One is chosen, the same one every time; none is merged or deleted."""

    async def connect(self, make_app, routes, session_factory, user_id, sent):
        client = make_app(routes.oauth, session=session_factory, user=SimpleNamespace(id=user_id))
        return await client.post(CONNECT, json=connect_body(sent))

    @pytest.mark.parametrize("older_first", [True, False], ids=["older-added-first", "older-added-last"])
    async def test_the_oldest_is_updated_when_none_is_spelled_as_sent(
        self, make_app, routes, network_for, session_factory, db, tables, user_id, add_row, older_first
    ):
        specs = [("http://shop.example", T0), ("shop.example", T0 + timedelta(days=30))]
        if not older_first:
            specs.reverse()
        made = {url: await add_row(url, created_at=created) for url, created in specs}
        network_for("https://shop.example")

        response = await self.connect(make_app, routes, session_factory, user_id, "https://shop.example")
        assert response.status_code == 200, response.text
        assert response.json()["id"] == str(made["http://shop.example"].id)
        # The next time, the same one: it is now connected, so the store is.
        response = await self.connect(make_app, routes, session_factory, user_id, "http://shop.example/")
        assert (response.status_code, response.json()) == (400, ALREADY_CONNECTED)

        rows = await all_rows(db, tables)
        assert len(rows) == 2
        older = next(r for r in rows if r.id == made["http://shop.example"].id)
        newer = next(r for r in rows if r.id == made["shop.example"].id)
        assert (older.store_url, older.status, keys_of(older)) == (
            "https://shop.example",
            tables.IntegrationStatus.ACTIVE,
            f"{NEW_KEY}:{NEW_SECRET}",
        )
        assert (newer.store_url, newer.status, keys_of(newer)) == (
            "shop.example",
            tables.IntegrationStatus.ERROR,
            OLD_KEYS,
        )

    async def test_the_one_spelled_as_sent_comes_first(
        self, make_app, routes, network_for, session_factory, db, tables, user_id, add_row
    ):
        """The card's Reconnect sends its integration's own address: that integration is reconnected, even if another is connected."""
        older = await add_row("http://shop.example", status="ACTIVE", created_at=T0)
        newer = await add_row("shop.example", created_at=T0 + timedelta(days=30))
        network_for("https://shop.example")

        response = await self.connect(make_app, routes, session_factory, user_id, "shop.example")

        assert response.status_code == 200, response.text
        assert response.json()["id"] == str(newer.id)
        rows = {r.id: r for r in await all_rows(db, tables)}
        assert (rows[newer.id].status, keys_of(rows[newer.id])) == (
            tables.IntegrationStatus.ACTIVE,
            f"{NEW_KEY}:{NEW_SECRET}",
        )
        assert (rows[older.id].store_url, keys_of(rows[older.id])) == ("http://shop.example", OLD_KEYS)

    async def test_a_connected_one_makes_the_store_connected(
        self, make_app, routes, network, session_factory, db, tables, user_id, add_row
    ):
        older = await add_row("http://shop.example", created_at=T0)
        newer = await add_row("shop.example", status="ACTIVE", created_at=T0 + timedelta(days=30))
        network.resolve("shop.example")

        response = await self.connect(make_app, routes, session_factory, user_id, "https://shop.example")

        assert (response.status_code, response.json()) == (400, ALREADY_CONNECTED)
        rows = {r.id: r for r in await all_rows(db, tables)}
        assert (rows[older.id].status, keys_of(rows[older.id])) == (tables.IntegrationStatus.ERROR, OLD_KEYS)
        assert (rows[newer.id].status, keys_of(rows[newer.id])) == (tables.IntegrationStatus.ACTIVE, OLD_KEYS)
        assert network.requests == []

    async def test_a_paused_one_gets_the_keys_before_an_older_one_in_error(
        self, make_app, routes, network_for, session_factory, db, tables, user_id, add_row
    ):
        """
        The store is paused: made active again beside the paused integration, the older one
        would start the syncs and price pushes the merchant stopped (review of R10-G).
        """
        older = await add_row("http://shop.example", status="ERROR", created_at=T0)
        paused = await add_row("shop.example", status="PAUSED", created_at=T0 + timedelta(days=30))
        network_for("https://shop.example")

        response = await self.connect(make_app, routes, session_factory, user_id, "https://shop.example")

        assert response.status_code == 200, response.text
        assert response.json()["id"] == str(paused.id)
        rows = {r.id: r for r in await all_rows(db, tables)}
        assert (rows[paused.id].status, keys_of(rows[paused.id])) == (
            tables.IntegrationStatus.PAUSED,
            f"{NEW_KEY}:{NEW_SECRET}",
        )
        assert (rows[older.id].status, keys_of(rows[older.id])) == (tables.IntegrationStatus.ERROR, OLD_KEYS)


# ---------------------------------------------------------------------------
# POST /oauth/init with WooCommerce
# ---------------------------------------------------------------------------


class TestOAuthInitRefusesWooCommerce:
    @pytest.mark.parametrize(
        "store_url", ["https://shop.example", "shop.example", "http://127.0.0.1:8888", "https://shop.example/?x="]
    )
    async def test_refused_before_anything_is_read_written_or_looked_up(
        self, make_app, routes, network, untouched_db, user_id, store_url
    ):
        client = make_app(routes.oauth, session=untouched_db, user=SimpleNamespace(id=user_id))

        response = await client.post(INIT, json={"platform": "woocommerce", "store_url": store_url})

        assert (response.status_code, response.json()) == (400, NOT_THROUGH_OAUTH)
        assert untouched_db.used == []
        assert (network.requests, network.lookups) == ([], [])

    async def test_the_merchants_integration_is_left_as_it_was(
        self, make_app, routes, network, session_factory, db, tables, user_id, add_row
    ):
        """It used to be set to DISCONNECTED, its error message cleared and its keys replaced by b"pending"."""
        row = await add_row("https://shop.example")
        client = make_app(routes.oauth, session=session_factory, user=SimpleNamespace(id=user_id))

        response = await client.post(INIT, json={"platform": "woocommerce", "store_url": "https://shop.example"})

        assert (response.status_code, response.json()) == (400, NOT_THROUGH_OAUTH)
        [after] = await all_rows(db, tables)
        assert (after.id, after.status, after.error_message, after.oauth_state, keys_of(after)) == (
            row.id,
            tables.IntegrationStatus.ERROR,
            "Invalid credentials",
            None,
            OLD_KEYS,
        )
