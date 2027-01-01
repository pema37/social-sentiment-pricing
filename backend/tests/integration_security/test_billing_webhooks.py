"""
Shopify's app/uninstalled and app_subscriptions/update webhooks act on the shop's
connected integrations, and on no integration someone else registered in advance.

Both webhooks used to take whichever integration of the shop the database returned
first. Anyone signed in can create an integration for any shop name (POST /oauth/init:
it never receives a token, but it exists). Stored before the merchant's, such a row was
the one revoked when the merchant uninstalled the app, its owner was the one downgraded,
and its owner's pending subscription was the one activated, while the merchant's
integration stayed ACTIVE with a dead token (the security verifier's v3_billing_webhooks).

Now they act only on integrations of the shop that hold a token, in every stored spelling
of the shop and of no other shop, not even one whose address contains the shop's name.
Also: the signature is compared as bytes, so a non-ASCII header is a 401, not a 500; the
signature is still checked before the body is read as JSON.

Since 2026-12-01 (work package B3, K4/K5) an account can hold a token of a shop that does not
pay for its plan (a claim attaches another shop), so:
  - app_subscriptions/update acts on the subscription it names and no other: the account
    whose Subscription.shopify_charge_id is the payload's AppSubscription id;
  - app/uninstalled revokes every token of the shop as before, and downgrades an owner only
    when Shopify bills that owner's plan and the owner has no integration of another shop
    that holds or once held a token (a shop name typed into /oauth/init does not count);
  - app/uninstalled takes the shop from the signed body, the header only when the body has
    none;
  - the address prefilter reads no scheme-prefixed address of another shop for a shop name
    such as "http".
The accounts below whose plan Shopify bills hold their AppSubscription id and plan name, as
/verify stores them, and integrations that completed OAuth hold the scopes Shopify granted, as
the callback stores them (that is the input the tests from before this change were given).

Real route module, real AsyncSession on SQLite (conftest.py); no request leaves the test.
"""

import base64
import hashlib
import hmac
import importlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlmodel import select

UNINSTALLED = "/api/v1/integrations/shopify/billing/webhook/app-uninstalled"
SUBSCRIPTION = "/api/v1/integrations/shopify/billing/webhook/subscriptions-update"

SHOP = "victim-store.myshopify.com"
OTHER_SHOP = "other-store.myshopify.com"
UNINSTALLED_TEXT = "App was uninstalled by the merchant."

# Other shops whose stored address contains the name of the shop the webhook is for, or
# starts with it: a comparison by substring or by prefix would take them for that shop.
NEIGHBOURS = {
    SHOP: [
        "victim-store-2.myshopify.com",
        "victim-store-2",
        "my-victim-store.myshopify.com",
        "https://victim-store-old.myshopify.com/",
    ],
    # A name that is part of ".myshopify.com" itself.
    "shop.myshopify.com": [
        "shop-2.myshopify.com",
        "my-shop.myshopify.com",
        "https://shopping.myshopify.com",
        SHOP,
    ],
}

# For a shop name: the stored addresses that start with it (read by the prefilter), and the
# others (never read).
ROWS_READ = {
    "shop": (
        ["shop.myshopify.com", "shop-2.myshopify.com", "https://shopping.myshopify.com", " HTTP://Shop-3"],
        [f"merchant-{number:02}.myshopify.com" for number in range(20)]
        + ["my-shop.myshopify.com", "https://myshop.myshopify.com", "victim-store", "http://my.shop.example"],
    ),
    "http": (
        [
            "http.myshopify.com",
            "http-2.myshopify.com",
            "https.myshopify.com",
            "HTTP://Http-3.myshopify.com",
            " https://http.myshopify.com/ ",
        ],
        [f"https://merchant-{number:02}.myshopify.com" for number in range(10)]
        + [f"http://merchant-{number:02}.myshopify.com" for number in range(10, 15)]
        + ["HTTPS://MERCHANT-20.MYSHOPIFY.COM/", "  http://merchant-21  ", "shop.myshopify.com", "victim-store"],
    ),
}

# Spellings of SHOP that /oauth/init, the install route or older code may have stored.
SPELLINGS = [
    "victim-store",
    f"https://{SHOP}/",
    f"http://{SHOP}",
    "Victim-Store.MyShopify.com",
    "HTTPS://VICTIM-STORE.MYSHOPIFY.COM",
    f"  {SHOP}  ",
]


def encrypt(plaintext: str) -> bytes:
    return importlib.import_module("core.encryption").encrypt_token(plaintext)


def webhook(payload: dict, secret: str, shop: str = SHOP) -> tuple[bytes, dict]:
    """The body and headers of a webhook Shopify signed with `secret`."""
    body = json.dumps(payload).encode()
    digest = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()
    return body, {"X-Shopify-Hmac-Sha256": digest, "X-Shopify-Shop-Domain": shop, "Content-Type": "application/json"}


def charge(number: int) -> str:
    """An AppSubscription id, as Shopify names it and /verify stores it (Subscription.shopify_charge_id)."""
    return f"gid://shopify/AppSubscription/{number}"


# The AppSubscription that subscription_update() is about.
CHARGE = charge(1)

# What the OAuth callback records for an integration whose code exchange completed.
SCOPES = ["read_products", "write_products"]


def subscription_update(status: str, app_subscription_id: str = CHARGE) -> dict:
    return {
        "app_subscription": {
            "admin_graphql_api_id": app_subscription_id,
            "name": "Professional",
            "status": status,
        }
    }


@pytest.fixture
def client(make_app, routes, network, session_factory):
    """network: nothing may be sent anywhere (the fixture fails the test otherwise)."""
    return make_app(routes.shopify_billing_webhooks, session=session_factory)


@pytest_asyncio.fixture
async def world(db, tables):
    """
    `world.account(name)` and `world.integration(**fields)` store rows; `world.state()`
    reads back every integration and subscription as plain values, `world.subscription(user)`
    one account's whole subscription row.
    """

    async def account(name, tier="professional", status="active", charge=None):
        """`charge`: the AppSubscription id of a plan Shopify bills; None for a plan paid otherwise."""
        user = tables.User(email=f"{name}@example.test", hashed_password="not-used-here", is_active=True)
        db.add(user)
        await db.commit()
        if tier is not None:
            db.add(
                tables.Subscription(
                    user_id=user.id,
                    tier=tier,
                    status=status,
                    monthly_price="99.00",
                    shopify_charge_id=charge,
                    shopify_plan_name="Professional" if charge else None,
                )
            )
            await db.commit()
        return user.id

    async def integration(**fields):
        defaults = {
            "platform": tables.EcommercePlatform.SHOPIFY,
            "store_url": SHOP,
            "status": tables.IntegrationStatus.ACTIVE,
            "access_token_encrypted": b"pending",
        }
        row = tables.Integration(**{**defaults, **fields})
        db.add(row)
        await db.commit()
        return row.id

    async def state():
        db.expire_all()
        integrations = {
            row.id: SimpleNamespace(
                status=row.status, token=row.access_token_encrypted, error=row.error_message, user_id=row.user_id
            )
            for row in (await db.execute(select(tables.Integration))).scalars().all()
        }
        subscriptions = {
            row.user_id: (row.tier, row.status)
            for row in (await db.execute(select(tables.Subscription))).scalars().all()
        }
        return SimpleNamespace(integrations=integrations, subscriptions=subscriptions)

    async def subscription(user_id):
        db.expire_all()
        row = (await db.execute(select(tables.Subscription).where(tables.Subscription.user_id == user_id))).scalar_one()
        return SimpleNamespace(
            tier=row.tier,
            status=row.status,
            monthly_price=row.monthly_price,
            shopify_charge_id=row.shopify_charge_id,
            shopify_plan_name=row.shopify_plan_name,
            cancelled_at=row.cancelled_at,
        )

    return SimpleNamespace(account=account, integration=integration, state=state, subscription=subscription)


@pytest_asyncio.fixture
async def case_sensitive_like(db):
    """
    LIKE compares letter case, as on PostgreSQL. SQLite's LIKE ignores the case of ASCII
    letters by default, so without this a query that relies on LIKE to fold case passes
    here and misses rows in production. One connection holds the database (StaticPool):
    the setting applies to the route's session as well.
    """
    await db.execute(text("PRAGMA case_sensitive_like = ON"))
    assert (await db.execute(text("SELECT 'A' LIKE 'a'"))).scalar() == 0
    await db.commit()


# ---------------------------------------------------------------------------
# app/uninstalled
# ---------------------------------------------------------------------------


class TestAppUninstalled:
    async def test_the_merchants_integration_is_revoked_not_one_registered_in_advance(
        self, client, world, tables, settings
    ):
        """The verifier's case: the other account's row is stored first, and the database returns it first."""
        attacker = await world.account("attacker")
        merchant = await world.account("merchant", charge=CHARGE)
        registered = await world.integration(user_id=attacker, status=tables.IntegrationStatus.DISCONNECTED)
        merchants = await world.integration(user_id=merchant, access_token_encrypted=encrypt("shpat_merchant"))
        before = await world.state()
        body, headers = webhook({"id": 1, "myshopify_domain": SHOP}, settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(UNINSTALLED, content=body, headers=headers)

        assert (response.status_code, response.json()) == (200, {"status": "acknowledged"})
        after = await world.state()
        assert (after.integrations[merchants].status, after.integrations[merchants].token) == (
            tables.IntegrationStatus.DISCONNECTED,
            b"revoked",
        )
        assert after.integrations[merchants].error == UNINSTALLED_TEXT
        assert after.subscriptions[merchant] == ("free", "active")
        assert after.integrations[registered] == before.integrations[registered]
        assert after.subscriptions[attacker] == ("professional", "active")

    async def test_every_integration_of_the_shop_that_holds_a_token_is_revoked(self, client, world, tables, settings):
        """
        Several can hold one: two accounts that each connected the shop, a connection
        waiting for a claim, a connection completed without the session and never
        claimed. Uninstalling ends the app's access to the shop: every one of those tokens
        is dead. Rows that hold no token are left alone, and so are other shops.
        """
        first, second, bystander = (
            await world.account("first", charge=charge(1)),
            await world.account("second", charge=charge(2)),
            await world.account("bystander", charge=charge(3)),
        )
        revoked_now = [
            await world.integration(user_id=first, access_token_encrypted=encrypt("shpat_1")),
            await world.integration(
                user_id=second, store_url="victim-store", access_token_encrypted=encrypt("shpat_2")
            ),
            await world.integration(
                user_id=None, status=tables.IntegrationStatus.DISCONNECTED, access_token_encrypted=encrypt("shpat_3")
            ),
        ]
        untouched = [
            await world.integration(user_id=bystander, status=tables.IntegrationStatus.DISCONNECTED),  # b"pending"
            await world.integration(
                user_id=bystander,
                status=tables.IntegrationStatus.DISCONNECTED,
                access_token_encrypted=b"revoked",
                error_message="earlier",
            ),
            await world.integration(user_id=bystander, store_url=OTHER_SHOP, access_token_encrypted=encrypt("shpat_o")),
            await world.integration(
                user_id=bystander,
                platform=tables.EcommercePlatform.WOOCOMMERCE,
                store_url=f"https://{SHOP}",
                access_token_encrypted=encrypt("ck_k:cs_s"),
            ),
        ]
        before = await world.state()
        body, headers = webhook({"myshopify_domain": SHOP}, settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(UNINSTALLED, content=body, headers=headers)

        assert response.status_code == 200
        after = await world.state()
        for integration_id in revoked_now:
            row = after.integrations[integration_id]
            assert (row.status, row.token, row.error) == (
                tables.IntegrationStatus.DISCONNECTED,
                b"revoked",
                UNINSTALLED_TEXT,
            )
        for integration_id in untouched:
            assert after.integrations[integration_id] == before.integrations[integration_id]
        assert (after.subscriptions[first], after.subscriptions[second]) == (("free", "active"), ("free", "active"))
        assert after.subscriptions[bystander] == ("professional", "active")

    @pytest.mark.parametrize("stored", SPELLINGS)
    async def test_the_shop_is_found_however_its_integration_was_stored(
        self, client, world, tables, settings, case_sensitive_like, stored
    ):
        """
        /oauth/init stores what the merchant typed; an exact comparison left the integration
        ACTIVE with a dead token. Letter case with LIKE as PostgreSQL compares it.
        """
        merchant = await world.account("merchant", charge=CHARGE)
        merchants = await world.integration(
            user_id=merchant, store_url=stored, access_token_encrypted=encrypt("shpat_m")
        )
        body, headers = webhook({"myshopify_domain": SHOP}, settings.SHOPIFY_CLIENT_SECRET)

        await client.post(UNINSTALLED, content=body, headers=headers)

        after = await world.state()
        assert after.integrations[merchants].token == b"revoked"
        assert after.subscriptions[merchant] == ("free", "active")

    @pytest.mark.parametrize(
        "shop", list(NEIGHBOURS), ids=["names-containing-the-shops", "a-name-inside-myshopify-com"]
    )
    async def test_other_shops_whose_address_contains_the_name_are_left_alone(
        self, client, world, tables, settings, shop
    ):
        """Each neighbour holds a token and has a paying owner: none of them is revoked or downgraded."""
        merchant = await world.account("merchant", charge=CHARGE)
        merchants = await world.integration(user_id=merchant, store_url=shop, access_token_encrypted=encrypt("shpat_m"))
        neighbours = {}
        for number, store_url in enumerate(NEIGHBOURS[shop]):
            owner = await world.account(f"neighbour-{number}", charge=charge(10 + number))
            stored = await world.integration(
                user_id=owner, store_url=store_url, access_token_encrypted=encrypt(f"shpat_{number}")
            )
            neighbours[stored] = owner
        before = await world.state()
        body, headers = webhook({"myshopify_domain": shop}, settings.SHOPIFY_CLIENT_SECRET, shop=shop)

        response = await client.post(UNINSTALLED, content=body, headers=headers)

        assert (response.status_code, response.json()) == (200, {"status": "acknowledged"})
        after = await world.state()
        assert (after.integrations[merchants].token, after.subscriptions[merchant]) == (b"revoked", ("free", "active"))
        for integration_id, owner in neighbours.items():
            assert after.integrations[integration_id] == before.integrations[integration_id]
            assert after.subscriptions[owner] == ("professional", "active")

    @pytest.mark.parametrize("name", ["shop", "http"])
    async def test_only_addresses_that_start_with_the_name_are_read(
        self, client, world, settings, monkeypatch, case_sensitive_like, name
    ):
        """
        "shop" is part of every shop address (".myshopify.com"): a pattern that looked for
        the name anywhere read every Shopify integration, and each one was normalised while
        Shopify waited for the answer. Read now: addresses that start with the name, after
        http:// or https:// or nothing, in any letter case.

        "http" (like h, ht, htt, https) begins "http://": the bare-name pattern read every
        address stored with a scheme. The bare pattern now leaves those to the scheme ones.
        """
        shop = f"{name}.myshopify.com"
        starting_with_the_name, others = ROWS_READ[name]
        for store_url in starting_with_the_name + others:
            await world.integration(store_url=store_url, access_token_encrypted=encrypt("shpat_any"))
        # Where the addresses read are compared (until 2026-12-23: _is_shop of the route module).
        module = importlib.import_module("services.integration.shop_integrations")
        read = []

        def is_shop(store_url, shop_host, real=module.is_store_url_of_shop):
            read.append(store_url)
            return real(store_url, shop_host)

        monkeypatch.setattr(module, "is_store_url_of_shop", is_shop)
        body, headers = webhook({"myshopify_domain": shop}, settings.SHOPIFY_CLIENT_SECRET, shop=shop)

        response = await client.post(UNINSTALLED, content=body, headers=headers)

        assert response.status_code == 200
        assert sorted(read) == sorted(starting_with_the_name)

    async def test_the_merchants_integration_waiting_for_a_new_token_is_left_as_it_is(
        self, client, world, tables, settings
    ):
        """
        The merchant's own integration in the middle of a reconnect: /oauth/init has put
        the placeholder in place of its token (it held one before: scopes, webhooks). It
        holds no token, so it is not acted on and the merchant keeps their plan here.
        Before 2026-11-30 it was revoked and its owner downgraded. Whether an integration
        that once held a token should count is an open decision for the owner; this is
        the behaviour until then. (The plan is Shopify's: its own cancellation reaches it,
        see TestOnlyTheShopsOwnPlan.)
        """
        merchant = await world.account("merchant", charge=CHARGE)
        reconnecting = await world.integration(
            user_id=merchant,
            status=tables.IntegrationStatus.DISCONNECTED,
            oauth_state="state-of-the-reconnect",
            scopes=["read_products", "write_products"],
            webhook_ids=["gid://shopify/WebhookSubscription/1"],
        )
        before = await world.state()
        body, headers = webhook({"myshopify_domain": SHOP}, settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(UNINSTALLED, content=body, headers=headers)

        assert (response.status_code, response.json()) == (200, {"status": "acknowledged"})
        after = await world.state()
        assert after.integrations[reconnecting] == before.integrations[reconnecting]
        assert after.subscriptions[merchant] == ("professional", "active")

    async def test_without_an_integration_holding_a_token_nothing_changes(self, client, world, tables, settings):
        """Before, the first row of the shop was revoked and its owner downgraded, or given a free subscription."""
        attacker = await world.account("attacker", tier=None)
        registered = await world.integration(user_id=attacker, status=tables.IntegrationStatus.DISCONNECTED)
        before = await world.state()
        body, headers = webhook({"myshopify_domain": SHOP}, settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(UNINSTALLED, content=body, headers=headers)

        assert (response.status_code, response.json()) == (200, {"status": "acknowledged"})
        after = await world.state()
        assert after.integrations[registered] == before.integrations[registered]
        assert after.subscriptions == {}


# ---------------------------------------------------------------------------
# app_subscriptions/update
# ---------------------------------------------------------------------------


class TestSubscriptionUpdate:
    @pytest_asyncio.fixture
    async def shop(self, world, tables):
        """
        The verifier's setup: the other account's integration first, both accounts with a
        pending subscription; the merchant's is the AppSubscription the updates are about.
        """
        attacker = await world.account("attacker", status="pending")
        merchant = await world.account("merchant", status="pending", charge=CHARGE)
        await world.integration(user_id=attacker, status=tables.IntegrationStatus.DISCONNECTED)
        await world.integration(user_id=merchant, access_token_encrypted=encrypt("shpat_merchant"))
        return SimpleNamespace(attacker=attacker, merchant=merchant)

    @pytest.mark.parametrize(
        ("status", "merchants_subscription"),
        [
            ("ACTIVE", ("professional", "active")),
            ("CANCELLED", ("free", "active")),
            ("DECLINED", ("free", "active")),
            ("EXPIRED", ("free", "active")),
            ("FROZEN", ("professional", "frozen")),
        ],
    )
    async def test_it_is_the_merchants_subscription_that_changes(
        self, client, world, shop, settings, status, merchants_subscription
    ):
        body, headers = webhook(subscription_update(status), settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(SUBSCRIPTION, content=body, headers=headers)

        assert (response.status_code, response.json()) == (200, {"status": "acknowledged"})
        after = await world.state()
        assert after.subscriptions[shop.merchant] == merchants_subscription
        assert after.subscriptions[shop.attacker] == ("professional", "pending")

    async def test_an_account_whose_integration_holds_no_token_is_never_changed(self, client, world, tables, settings):
        attacker = await world.account("attacker", status="pending")
        await world.integration(user_id=attacker, status=tables.IntegrationStatus.DISCONNECTED)
        body, headers = webhook(subscription_update("ACTIVE"), settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(SUBSCRIPTION, content=body, headers=headers)

        # "Integration not found" before 2026-12-01: the update is now matched to the
        # subscription it names, and no subscription holds that AppSubscription id.
        assert response.json() == {"status": "acknowledged", "message": "Subscription not found"}
        assert (await world.state()).subscriptions[attacker] == ("professional", "pending")

    async def test_an_integration_without_a_token_activates_no_charge_it_started(self, client, world, tables, settings):
        """An uninstall leaves the started charge in the settings, but no token to ask Shopify about it with."""
        merchant = await world.account("merchant", tier="free")
        await world.integration(
            user_id=merchant,
            status=tables.IntegrationStatus.DISCONNECTED,
            access_token_encrypted=b"revoked",
            settings={"pending_shopify_subscription_id": CHARGE, "pending_tier": "professional"},
        )
        body, headers = webhook(subscription_update("ACTIVE"), settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(SUBSCRIPTION, content=body, headers=headers)

        assert response.json() == {"status": "acknowledged", "message": "Subscription not found"}
        assert (await world.state()).subscriptions[merchant] == ("free", "active")

    async def test_an_unowned_connection_does_not_hide_the_merchants(self, client, world, db, tables, settings):
        """A connection waiting for a claim, changed more recently, has no subscription: the merchant's is updated."""
        merchant = await world.account("merchant", status="pending", charge=CHARGE)
        await world.integration(user_id=merchant, access_token_encrypted=encrypt("shpat_merchant"))
        await world.integration(
            user_id=None,
            status=tables.IntegrationStatus.DISCONNECTED,
            access_token_encrypted=encrypt("shpat_new"),
            updated_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        body, headers = webhook(subscription_update("ACTIVE"), settings.SHOPIFY_CLIENT_SECRET)

        await client.post(SUBSCRIPTION, content=body, headers=headers)

        assert (await world.state()).subscriptions[merchant] == ("professional", "active")

    @pytest.mark.parametrize("billed", ["recent", "earlier"])
    @pytest.mark.parametrize("newest_stored", ["first", "last"])
    async def test_of_two_accounts_holding_a_token_the_one_whose_subscription_it_is(
        self, client, world, tables, settings, newest_stored, billed
    ):
        """
        Two accounts that each completed OAuth for the shop with their own session. Stored
        in both orders: neither the first nor the last row the database returns decides.
        Until 2026-12-01 the owner of the most recently changed row was the one updated
        (billed="recent" is that case, with the same expectations); now it is the account
        whose subscription is the AppSubscription the update names, whichever row is newer.
        """
        now = datetime.now(UTC)
        changed = {"recent": now, "earlier": now - timedelta(days=3)}
        names = ["recent", "earlier"] if newest_stored == "first" else ["earlier", "recent"]
        accounts = {}
        for name in names:
            accounts[name] = await world.account(name, status="pending", charge=CHARGE if name == billed else charge(2))
            await world.integration(
                user_id=accounts[name], access_token_encrypted=encrypt(f"shpat_{name}"), updated_at=changed[name]
            )
        body, headers = webhook(subscription_update("ACTIVE"), settings.SHOPIFY_CLIENT_SECRET)

        await client.post(SUBSCRIPTION, content=body, headers=headers)

        after = await world.state()
        other = "earlier" if billed == "recent" else "recent"
        assert after.subscriptions[accounts[billed]] == ("professional", "active")
        assert after.subscriptions[accounts[other]] == ("professional", "pending")

    async def test_another_shop_whose_address_contains_the_name_is_not_the_shop(self, client, world, tables, settings):
        """The other shop's owned token row is the most recently changed one that the address pattern reads."""
        merchant = await world.account("merchant", status="pending", charge=CHARGE)
        neighbour = await world.account("neighbour", status="pending", charge=charge(2))
        await world.integration(user_id=merchant, access_token_encrypted=encrypt("shpat_m"))
        await world.integration(
            user_id=neighbour,
            store_url="victim-store-2.myshopify.com",
            access_token_encrypted=encrypt("shpat_n"),
            updated_at=datetime.now(UTC) + timedelta(minutes=5),
        )
        body, headers = webhook(subscription_update("CANCELLED"), settings.SHOPIFY_CLIENT_SECRET)

        await client.post(SUBSCRIPTION, content=body, headers=headers)

        after = await world.state()
        assert after.subscriptions[merchant] == ("free", "active")
        assert after.subscriptions[neighbour] == ("professional", "pending")

    @pytest.mark.parametrize("stored", SPELLINGS)
    async def test_the_shop_is_found_however_its_integration_was_stored(
        self, client, world, tables, settings, case_sensitive_like, stored
    ):
        merchant = await world.account("merchant", status="pending", charge=CHARGE)
        await world.integration(user_id=merchant, store_url=stored, access_token_encrypted=encrypt("shpat_m"))
        body, headers = webhook(subscription_update("ACTIVE"), settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(SUBSCRIPTION, content=body, headers=headers)

        assert response.json() == {"status": "acknowledged"}
        assert (await world.state()).subscriptions[merchant] == ("professional", "active")

    async def test_an_update_needs_no_shop_header(self, client, world, settings):
        """The signed body names the AppSubscription; X-Shopify-Shop-Domain (not signed) is only logged."""
        merchant = await world.account("merchant", charge=CHARGE)
        body, headers = webhook(subscription_update("CANCELLED"), settings.SHOPIFY_CLIENT_SECRET)
        del headers["X-Shopify-Shop-Domain"]

        response = await client.post(SUBSCRIPTION, content=body, headers=headers)

        assert (response.status_code, response.json()) == (200, {"status": "acknowledged"})
        assert (await world.state()).subscriptions[merchant] == ("free", "active")

    async def test_a_repeated_cancellation_changes_nothing_once_the_account_is_on_another_plan(
        self, client, world, db, tables, settings
    ):
        """
        Shopify delivers a webhook at least once. The downgrade forgets the charge, so the same
        CANCELLED again finds no subscription, also after the merchant subscribed anew (/verify
        stores the new AppSubscription).
        """
        merchant = await world.account("merchant", charge=charge(100))
        body, headers = webhook(subscription_update("CANCELLED", charge(100)), settings.SHOPIFY_CLIENT_SECRET)

        first = await client.post(SUBSCRIPTION, content=body, headers=headers)
        again = await client.post(SUBSCRIPTION, content=body, headers=headers)

        assert (first.json(), again.json()) == (
            {"status": "acknowledged"},
            {"status": "acknowledged", "message": "Subscription not found"},
        )
        row = (
            await db.execute(select(tables.Subscription).where(tables.Subscription.user_id == merchant))
        ).scalar_one()
        row.tier, row.monthly_price, row.shopify_charge_id, row.shopify_plan_name, row.cancelled_at = (
            "professional",
            "99.00",
            charge(101),
            "Professional",
            None,
        )
        await db.commit()

        late = await client.post(SUBSCRIPTION, content=body, headers=headers)

        assert late.json() == {"status": "acknowledged", "message": "Subscription not found"}
        after = await world.subscription(merchant)
        assert (after.tier, after.status, after.shopify_charge_id) == ("professional", "active", charge(101))


# ---------------------------------------------------------------------------
# What a downgrade does
# ---------------------------------------------------------------------------


class TestADowngrade:
    @pytest.mark.parametrize("delivery", ["CANCELLED", "DECLINED", "EXPIRED", "app/uninstalled"])
    async def test_the_whole_subscription_goes_back_to_free_and_its_charge_is_forgotten(
        self, client, world, settings, delivery
    ):
        """
        The account's plan ends: tier, price, the Shopify charge and plan name, and when it
        ended. The uninstall and the subscription update rely on the charge being forgotten:
        both read shopify_charge_id to decide whose plan an event is about.
        """
        merchant = await world.account("merchant", charge=CHARGE)
        await world.integration(user_id=merchant, access_token_encrypted=encrypt("shpat_m"), scopes=SCOPES)
        before = await world.subscription(merchant)
        if delivery == "app/uninstalled":
            path, payload = UNINSTALLED, {"id": 1, "myshopify_domain": SHOP}
        else:
            path, payload = SUBSCRIPTION, subscription_update(delivery)
        body, headers = webhook(payload, settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(path, content=body, headers=headers)

        assert (response.status_code, response.json()) == (200, {"status": "acknowledged"})
        after = await world.subscription(merchant)
        assert (before.tier, before.monthly_price, before.shopify_charge_id, before.shopify_plan_name) == (
            "professional",
            "99.00",
            CHARGE,
            "Professional",
        )
        assert before.cancelled_at is None
        assert (after.tier, after.status, after.monthly_price, after.shopify_charge_id, after.shopify_plan_name) == (
            "free",
            "active",
            "0.00",
            None,
            None,
        )
        assert after.cancelled_at is not None


# ---------------------------------------------------------------------------
# A merchant whose account holds a second shop
# ---------------------------------------------------------------------------

OWN_SHOP = "merchants-own-store.myshopify.com"


class TestOnlyTheShopsOwnPlan:
    """
    The security verifier's major (work package B2): once a merchant's account holds another
    shop (a claim of a link to the claim page is one way in), that shop's genuine
    app_subscriptions/update CANCELLED or app/uninstalled downgraded the merchant. Now:

      - the merchant M connected their own shop (OWN_SHOP), whose AppSubscription 100 pays for
        M's plan, and also holds a token of SHOP;
      - R is SHOP's real owner, whose plan is AppSubscription 200, billed through SHOP.

    SHOP's events end R's plan and leave M's alone; M's own subscription still ends M's.
    """

    @pytest_asyncio.fixture
    async def accounts(self, world, tables):
        merchant = await world.account("merchant", charge=charge(100))
        owner = await world.account("owner", charge=charge(200))
        rows = SimpleNamespace(
            merchants_own=await world.integration(
                user_id=merchant, store_url=OWN_SHOP, access_token_encrypted=encrypt("shpat_own"), scopes=SCOPES
            ),
            merchants_second=await world.integration(
                user_id=merchant, access_token_encrypted=encrypt("shpat_2nd"), scopes=SCOPES
            ),
            owners=await world.integration(
                user_id=owner,
                access_token_encrypted=encrypt("shpat_owner"),
                scopes=SCOPES,
                updated_at=datetime.now(UTC) + timedelta(minutes=5),
            ),
        )
        return SimpleNamespace(merchant=merchant, owner=owner, rows=rows)

    async def test_the_second_shops_cancellation_ends_its_owners_plan_not_the_merchants(
        self, client, world, accounts, settings
    ):
        body, headers = webhook(subscription_update("CANCELLED", charge(200)), settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(SUBSCRIPTION, content=body, headers=headers)

        assert (response.status_code, response.json()) == (200, {"status": "acknowledged"})
        after = await world.state()
        assert after.subscriptions[accounts.owner] == ("free", "active")
        assert after.subscriptions[accounts.merchant] == ("professional", "active")

    @pytest.mark.parametrize("own_row", ["connected", "reconnecting", "revoked", "in-error"])
    async def test_the_second_shops_uninstall_ends_its_owners_plan_not_the_merchants(
        self, client, world, accounts, db, tables, settings, own_row
    ):
        """
        Both tokens of SHOP are dead and revoked; only the plan billed through SHOP alone ends.
        The merchant's own shop counts in whatever state its integration is, since it held a
        token: in the middle of a reconnect (the placeholder in place of the token, the scopes
        still recorded), revoked by an earlier uninstall (the placeholder alone tells: here
        without scopes), or in error.
        """
        if own_row != "connected":
            row = await db.get(tables.Integration, accounts.rows.merchants_own)
            row.access_token_encrypted = {"reconnecting": b"pending", "revoked": b"revoked"}.get(
                own_row, row.access_token_encrypted
            )
            row.status = (
                tables.IntegrationStatus.ERROR if own_row == "in-error" else tables.IntegrationStatus.DISCONNECTED
            )
            if own_row == "revoked":
                row.scopes = []
            await db.commit()
        before = await world.state()
        body, headers = webhook({"id": 1, "myshopify_domain": SHOP}, settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(UNINSTALLED, content=body, headers=headers)

        assert (response.status_code, response.json()) == (200, {"status": "acknowledged"})
        after = await world.state()
        for row in (accounts.rows.merchants_second, accounts.rows.owners):
            assert (after.integrations[row].status, after.integrations[row].token) == (
                tables.IntegrationStatus.DISCONNECTED,
                b"revoked",
            )
        assert after.integrations[accounts.rows.merchants_own] == before.integrations[accounts.rows.merchants_own]
        assert after.subscriptions[accounts.owner] == ("free", "active")
        assert after.subscriptions[accounts.merchant] == ("professional", "active")

    @pytest.mark.parametrize("status", ["error", "paused"])
    async def test_an_uninstall_ends_the_plan_of_an_account_whose_token_the_migration_took_out_of_use(
        self, client, world, accounts, db, tables, settings, status
    ):
        """
        BUG-811 (2026-12-21): the hourly token migration takes an account's old token out of
        use when another account holds a newer pair of the shop (b"revoked", and ERROR with the
        reconnect message unless paused). R's plan is still billed through SHOP: its uninstall
        ends that plan, and disconnects the integration, as for one that holds a token.
        """
        row = await db.get(tables.Integration, accounts.rows.owners)
        row.access_token_encrypted = b"revoked"
        row.status = tables.IntegrationStatus(status)
        row.error_message = "CREDENTIALS_INVALID_RECONNECT_REQUIRED" if status == "error" else None
        await db.commit()
        body, headers = webhook({"id": 1, "myshopify_domain": SHOP}, settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(UNINSTALLED, content=body, headers=headers)

        assert (response.status_code, response.json()) == (200, {"status": "acknowledged"})
        after = await world.state()
        for disconnected in (accounts.rows.merchants_second, accounts.rows.owners):
            assert (after.integrations[disconnected].status, after.integrations[disconnected].token) == (
                tables.IntegrationStatus.DISCONNECTED,
                b"revoked",
            )
        assert after.subscriptions[accounts.owner] == ("free", "active")
        assert after.subscriptions[accounts.merchant] == ("professional", "active")

    async def test_the_merchants_own_cancellation_still_ends_the_merchants_plan(
        self, client, world, accounts, settings
    ):
        body, headers = webhook(
            subscription_update("CANCELLED", charge(100)), settings.SHOPIFY_CLIENT_SECRET, shop=OWN_SHOP
        )

        await client.post(SUBSCRIPTION, content=body, headers=headers)

        after = await world.state()
        assert after.subscriptions[accounts.merchant] == ("free", "active")
        assert after.subscriptions[accounts.owner] == ("professional", "active")

    async def test_an_account_with_two_shops_is_left_to_its_own_subscriptions_update(
        self, client, world, accounts, tables, settings
    ):
        """
        The trade-off: uninstalling from OWN_SHOP revokes its token, but which shop pays for M's
        plan is not recorded, and M holds SHOP too, so the uninstall does not end the plan. The
        CANCELLED update of M's AppSubscription does, even after the token was revoked.
        """
        body, headers = webhook({"id": 2, "myshopify_domain": OWN_SHOP}, settings.SHOPIFY_CLIENT_SECRET, shop=OWN_SHOP)

        await client.post(UNINSTALLED, content=body, headers=headers)

        after = await world.state()
        assert after.integrations[accounts.rows.merchants_own].token == b"revoked"
        assert after.subscriptions[accounts.merchant] == ("professional", "active")

        body, headers = webhook(
            subscription_update("CANCELLED", charge(100)), settings.SHOPIFY_CLIENT_SECRET, shop=OWN_SHOP
        )
        await client.post(SUBSCRIPTION, content=body, headers=headers)

        assert (await world.state()).subscriptions[accounts.merchant] == ("free", "active")

    @pytest.mark.parametrize(
        "typed",
        ["any-other-name.myshopify.com", "victim-stor.myshopify.com", "victim-stor", OWN_SHOP],
        ids=["another-name", "a-typo", "a-bare-typo", "a-real-shop-never-connected"],
    )
    async def test_a_shop_name_typed_into_oauth_init_does_not_keep_the_plan(
        self, client, world, tables, settings, typed
    ):
        """
        The verifiers' minor (work package B3): another shop's integration counted in any state,
        so a merchant kept a plan that the uninstalled shop alone paid for by typing any other
        shop name into /oauth/init first (one API call, or an old typo). Such a row never held a
        token (b"pending", no scopes): no charge can have been verified through it.
        """
        merchant = await world.account("merchant", charge=CHARGE)
        merchants = await world.integration(user_id=merchant, access_token_encrypted=encrypt("shpat_m"), scopes=SCOPES)
        typed_only = await world.integration(
            user_id=merchant,
            store_url=typed,
            status=tables.IntegrationStatus.DISCONNECTED,
            oauth_state="the-state-of-an-authorization-never-completed",
        )
        before = await world.state()
        body, headers = webhook({"id": 1, "myshopify_domain": SHOP}, settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(UNINSTALLED, content=body, headers=headers)

        assert (response.status_code, response.json()) == (200, {"status": "acknowledged"})
        after = await world.state()
        assert after.integrations[merchants].token == b"revoked"
        assert after.integrations[typed_only] == before.integrations[typed_only]
        assert after.subscriptions[merchant] == ("free", "active")

    async def test_a_woocommerce_store_is_not_another_shop(self, client, world, tables, settings):
        """Shopify bills through a Shopify shop only: the owner's WooCommerce store does not keep the plan."""
        merchant = await world.account("merchant", charge=CHARGE)
        await world.integration(user_id=merchant, access_token_encrypted=encrypt("shpat_m"), scopes=SCOPES)
        woocommerce = await world.integration(
            user_id=merchant,
            platform=tables.EcommercePlatform.WOOCOMMERCE,
            store_url="https://woo.example.com",
            access_token_encrypted=encrypt("ck_k:cs_s"),
            scopes=SCOPES,
        )
        before = await world.state()
        body, headers = webhook({"id": 1, "myshopify_domain": SHOP}, settings.SHOPIFY_CLIENT_SECRET)

        await client.post(UNINSTALLED, content=body, headers=headers)

        after = await world.state()
        assert after.subscriptions[merchant] == ("free", "active")
        assert after.integrations[woocommerce] == before.integrations[woocommerce]

    async def test_a_plan_shopify_does_not_bill_is_not_ended_by_an_uninstall(self, client, world, tables, settings):
        """A plan paid another way (no AppSubscription id) is not Shopify's to end; the token is still revoked."""
        merchant = await world.account("merchant")
        merchants = await world.integration(user_id=merchant, access_token_encrypted=encrypt("shpat_m"))
        body, headers = webhook({"myshopify_domain": SHOP}, settings.SHOPIFY_CLIENT_SECRET)

        await client.post(UNINSTALLED, content=body, headers=headers)

        after = await world.state()
        assert after.integrations[merchants].token == b"revoked"
        assert after.subscriptions[merchant] == ("professional", "active")

    async def test_an_owner_without_a_subscription_is_not_given_one(self, client, world, tables, settings):
        merchant = await world.account("merchant", tier=None)
        await world.integration(user_id=merchant, access_token_encrypted=encrypt("shpat_m"))
        body, headers = webhook({"myshopify_domain": SHOP}, settings.SHOPIFY_CLIENT_SECRET)

        await client.post(UNINSTALLED, content=body, headers=headers)

        assert (await world.state()).subscriptions == {}

    async def test_the_cancellation_of_a_subscription_a_plan_change_replaced_changes_nothing(
        self, client, world, settings
    ):
        """
        A plan change creates a new AppSubscription (replacementBehavior APPLY_IMMEDIATELY) and
        Shopify cancels the old one: the account, already on the new one, keeps its plan.
        """
        merchant = await world.account("merchant", charge=charge(101))
        await world.integration(user_id=merchant, access_token_encrypted=encrypt("shpat_m"))
        body, headers = webhook(subscription_update("CANCELLED", charge(100)), settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(SUBSCRIPTION, content=body, headers=headers)

        assert response.json() == {"status": "acknowledged", "message": "Subscription not found"}
        assert (await world.state()).subscriptions[merchant] == ("professional", "active")

    @pytest.mark.parametrize("status", ["DECLINED", "EXPIRED"])
    async def test_a_charge_that_was_never_approved_ends_no_plan(self, client, world, settings, status):
        merchant = await world.account("merchant", charge=charge(100))
        await world.integration(user_id=merchant, access_token_encrypted=encrypt("shpat_m"))
        body, headers = webhook(subscription_update(status, charge(999)), settings.SHOPIFY_CLIENT_SECRET)

        await client.post(SUBSCRIPTION, content=body, headers=headers)

        assert (await world.state()).subscriptions[merchant] == ("professional", "active")

    async def test_a_charge_stored_as_a_bare_number_is_the_same_subscription(self, client, world, settings):
        merchant = await world.account("merchant", charge="100")
        body, headers = webhook(subscription_update("CANCELLED", charge(100)), settings.SHOPIFY_CLIENT_SECRET)

        await client.post(SUBSCRIPTION, content=body, headers=headers)

        assert (await world.state()).subscriptions[merchant] == ("free", "active")

    @pytest.mark.parametrize(
        "named",
        [None, 100, "", "gid://shopify/Shop/100", "gid://shopify/AppSubscription/", "100 OR 1=1", "gid://x/100"],
    )
    async def test_an_update_that_names_no_appsubscription_changes_nothing(self, client, world, settings, named):
        await world.account("merchant", charge=charge(100))
        before = await world.state()
        payload = {"app_subscription": {"admin_graphql_api_id": named, "status": "CANCELLED"}}
        body, headers = webhook(payload, settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(SUBSCRIPTION, content=body, headers=headers)

        assert (response.status_code, response.json()) == (
            200,
            {"status": "acknowledged", "message": "Subscription not found"},
        )
        assert await world.state() == before

    @pytest.mark.parametrize(
        ("path", "payload"),
        [
            (UNINSTALLED, []),
            (UNINSTALLED, "text"),
            (SUBSCRIPTION, []),
            (SUBSCRIPTION, "text"),
            (SUBSCRIPTION, {"app_subscription": "x"}),
            (SUBSCRIPTION, {"app_subscription": None}),
        ],
        ids=["uninstalled-list", "uninstalled-text", "update-list", "update-text", "update-text-object", "update-null"],
    )
    async def test_a_signed_body_of_the_wrong_shape_is_acknowledged(self, client, world, settings, path, payload):
        """Not a 500 (Shopify would send it again and again); nothing changes."""
        merchant = await world.account("merchant", charge=CHARGE)
        await world.integration(user_id=merchant, access_token_encrypted=encrypt("shpat_m"))
        before = await world.state()
        body, headers = webhook(payload, settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(path, content=body, headers=headers)

        assert response.status_code == 200
        assert await world.state() == before

    @pytest.mark.parametrize("header", [OTHER_SHOP, None])
    async def test_app_uninstalled_acts_on_the_shop_the_signed_body_names(
        self, client, world, tables, settings, header
    ):
        """X-Shopify-Shop-Domain is not signed; myshopify_domain in the body is."""
        merchant = await world.account("merchant", charge=CHARGE)
        bystander = await world.account("bystander", charge=charge(2))
        merchants = await world.integration(user_id=merchant, access_token_encrypted=encrypt("shpat_m"))
        bystanders = await world.integration(
            user_id=bystander, store_url=OTHER_SHOP, access_token_encrypted=encrypt("shpat_b")
        )
        before = await world.state()
        body, headers = webhook({"id": 1, "myshopify_domain": SHOP}, settings.SHOPIFY_CLIENT_SECRET)
        if header is None:
            del headers["X-Shopify-Shop-Domain"]
        else:
            headers["X-Shopify-Shop-Domain"] = header

        await client.post(UNINSTALLED, content=body, headers=headers)

        after = await world.state()
        assert (after.integrations[merchants].token, after.subscriptions[merchant]) == (b"revoked", ("free", "active"))
        assert after.integrations[bystanders] == before.integrations[bystanders]
        assert after.subscriptions[bystander] == ("professional", "active")

    async def test_without_a_shop_in_the_body_the_header_names_it(self, client, world, tables, settings):
        merchant = await world.account("merchant", charge=CHARGE)
        merchants = await world.integration(user_id=merchant, access_token_encrypted=encrypt("shpat_m"))
        body, headers = webhook({"id": 1}, settings.SHOPIFY_CLIENT_SECRET, shop=SHOP)

        await client.post(UNINSTALLED, content=body, headers=headers)

        after = await world.state()
        assert (after.integrations[merchants].token, after.subscriptions[merchant]) == (b"revoked", ("free", "active"))


# ---------------------------------------------------------------------------
# A shop header that names no shop
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "answer"),
    [
        (UNINSTALLED, {"status": "acknowledged"}),
        # "Integration not found" before 2026-12-01; the update now names its subscription.
        (SUBSCRIPTION, {"status": "acknowledged", "message": "Subscription not found"}),
    ],
    ids=["app-uninstalled", "subscriptions-update"],
)
@pytest.mark.parametrize(
    "shop_header",
    ["attacker.example", f"{SHOP}.attacker.example", f"{SHOP}:443", "https://attacker.example/victim-store"],
)
async def test_a_signed_delivery_whose_shop_header_is_not_a_shop_changes_nothing(
    client, world, tables, settings, path, answer, shop_header
):
    """
    X-Shopify-Shop-Domain is not covered by the signature. A value that is not a shop host
    is acknowledged (a 500 would make Shopify send it again and again) and nothing changes.

    The body names no shop here: since 2026-12-01 the shop a signed body names
    (myshopify_domain) is the one app/uninstalled acts on, whatever the header says
    (TestOnlyTheShopsOwnPlan), and the header counts only when the body names none.
    """
    merchant = await world.account("merchant", status="pending")
    await world.integration(user_id=merchant, access_token_encrypted=encrypt("shpat_m"))
    before = await world.state()
    payload = subscription_update("CANCELLED")
    body, headers = webhook(payload, settings.SHOPIFY_CLIENT_SECRET, shop=shop_header)

    response = await client.post(path, content=body, headers=headers)

    assert (response.status_code, response.json()) == (200, answer)
    assert await world.state() == before


# ---------------------------------------------------------------------------
# The signature
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", [UNINSTALLED, SUBSCRIPTION], ids=["app-uninstalled", "subscriptions-update"])
class TestSignature:
    @pytest.mark.parametrize(
        "digest",
        [None, "", "bm90LXRoZS1yaWdodC1kaWdlc3Q=", "é", "é" * 44, "ÿþ"],
        ids=["missing", "empty", "wrong", "non-ascii", "non-ascii-long", "latin-1"],
    )
    async def test_a_missing_wrong_or_non_ascii_signature_is_a_401_and_changes_nothing(
        self, client, world, tables, path, digest, caplog
    ):
        """A non-ASCII header made hmac.compare_digest raise TypeError: a 500 instead of a 401."""
        merchant = await world.account("merchant")
        await world.integration(user_id=merchant, access_token_encrypted=encrypt("shpat_merchant"))
        before = await world.state()
        headers = {"X-Shopify-Shop-Domain": SHOP, "Content-Type": "application/json"}
        if digest is not None:
            headers["X-Shopify-Hmac-Sha256"] = digest.encode("latin-1")
        body = json.dumps({"myshopify_domain": SHOP, **subscription_update("CANCELLED")}).encode()

        response = await client.post(path, content=body, headers=headers)

        assert response.status_code == 401
        assert await world.state() == before
        # No address: the connection's is that of Railway's edge, the same for every sender (BUG-729).
        assert "HMAC" in caplog.text and "127.0.0.1" not in caplog.text

    async def test_signed_with_another_secret_is_a_401(self, client, world, path):
        body, headers = webhook({"myshopify_domain": SHOP}, "not-the-client-secret")

        response = await client.post(path, content=body, headers=headers)

        assert response.status_code == 401

    async def test_the_signature_is_checked_before_the_body_is_read(self, client, path, settings):
        """A body that is not JSON: 401 unsigned, 200 (acknowledged, nothing done) signed."""
        body = b"{not json"
        digest = base64.b64encode(hmac.new(settings.SHOPIFY_CLIENT_SECRET.encode(), body, hashlib.sha256).digest())
        headers = {"X-Shopify-Shop-Domain": SHOP, "Content-Type": "application/json"}

        unsigned = await client.post(path, content=body, headers={**headers, "X-Shopify-Hmac-Sha256": "AAAA"})
        signed = await client.post(path, content=body, headers={**headers, "X-Shopify-Hmac-Sha256": digest})

        assert (unsigned.status_code, signed.status_code) == (401, 200)
        assert signed.json() == {"status": "acknowledged", "message": "Invalid payload"}
