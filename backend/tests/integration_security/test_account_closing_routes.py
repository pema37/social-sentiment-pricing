"""
The two routes that close an account end its stores' connections with it (BUG-812, 2026-12-23).

DELETE /users/me (the owner, with the password) and PATCH /users/{id}/deactivate (an administrator)
set is_active and nothing else: the account's stores stayed connected, with their tokens. What
happens to the stores is tested in test_account_closing.py; here, that both routes do it, in one
transaction with the account, and that neither fails because of what a store answers.

The real routes and services, get_current_user included, on a real AsyncSession (SQLite), the
network replaced (conftest.py here).
"""

import importlib
import json
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from slowapi.errors import RateLimitExceeded
from sqlalchemy import update

# The class itself, kept before any test replaces httpx.AsyncClient (see conftest.network).
_REAL_ASYNC_CLIENT = httpx.AsyncClient

BACKEND = "https://api.actualprice.test"  # conftest.BACKEND_URL
USERS = "/api/v1/users"
PASSWORD = "the-merchants-own-passphrase"

SHOP = "my-store.myshopify.com"
GRAPHQL = ("POST", f"https://{SHOP}/admin/api/2025-10/graphql.json")
WOO = "https://shop.example"
WOO_DELETION = ("DELETE", f"{WOO}/wp-json/wc/v3/webhooks/71?force=true")
CREDENTIALS = {"shopify": "shpat_the_token", "woocommerce": "ck_0123456789:cs_0123456789"}


@pytest.fixture(scope="module")
def users_routes(real_application_modules):
    return importlib.import_module("api.v1.routes.users")


@pytest.fixture(scope="module")
def password_hash(real_application_modules) -> str:
    return importlib.import_module("core.security").hash_password(PASSWORD)


@pytest_asyncio.fixture
async def browser(users_routes, session_factory):
    """browser(user_id): a client signed in as that account."""
    rate_limit = importlib.import_module("core.rate_limit")
    create_access_token = importlib.import_module("core.security").create_access_token
    app = FastAPI()
    app.state.limiter = rate_limit.limiter
    app.add_exception_handler(RateLimitExceeded, rate_limit.rate_limit_exceeded_handler)
    app.include_router(users_routes.router, prefix="/api/v1")

    async def _get_session():
        async with session_factory() as session:
            yield session

    app.dependency_overrides[users_routes.get_session] = _get_session
    clients = []

    def signed_in_as(user_id) -> httpx.AsyncClient:
        client = _REAL_ASYNC_CLIENT(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url=BACKEND,
            headers={"Authorization": f"Bearer {create_access_token({'sub': str(user_id)})}"},
        )
        clients.append(client)
        return client

    rate_limit.limiter.reset()
    yield signed_in_as
    for client in clients:
        await client.aclose()
    rate_limit.limiter.reset()


@pytest_asyncio.fixture
async def people(db, tables, password_hash):
    """The merchant, another merchant and an administrator, each with a Shopify and a WooCommerce store."""
    encrypt = importlib.import_module("core.encryption").encrypt_token

    async def account(name, role="USER"):
        user = tables.User(email=f"{name}@example.com", hashed_password=password_hash, is_active=True, role=role)
        db.add(user)
        await db.commit()
        stores = {
            platform: tables.Integration(
                user_id=user.id,
                platform=tables.EcommercePlatform(platform),
                store_url=store_url,
                status=tables.IntegrationStatus.ACTIVE,
                access_token_encrypted=encrypt(CREDENTIALS[platform]),
                webhook_ids=[webhook_id],
            )
            for platform, store_url, webhook_id in (("shopify", SHOP, "11"), ("woocommerce", WOO, "71"))
        }
        db.add_all(stores.values())
        await db.commit()
        return SimpleNamespace(id=user.id, email=user.email, stores={name: row.id for name, row in stores.items()})

    return SimpleNamespace(
        merchant=await account("merchant"), other=await account("other"), admin=await account("admin", "ADMIN")
    )


@pytest.fixture
def state_of(session_factory, tables):
    """state_of(person): is the account active, and the status, credentials and webhooks of each store."""
    decrypt = importlib.import_module("core.encryption").decrypt_token

    async def read(person):
        async with session_factory() as session:
            active = (await session.get(tables.User, person.id)).is_active
            stores = {}
            for platform, store_id in person.stores.items():
                row = await session.get(tables.Integration, store_id)
                stored = row.access_token_encrypted
                stores[platform] = (
                    row.status.value,
                    stored.decode() if stored == b"revoked" else decrypt(stored),
                    row.webhook_ids,
                )
            return SimpleNamespace(active=active, stores=stores)

    return read


OPEN = {
    "shopify": ("active", CREDENTIALS["shopify"], ["11"]),
    "woocommerce": ("active", CREDENTIALS["woocommerce"], ["71"]),
}


@pytest.fixture
def stores_answer(network):
    """Both stores delete the webhook they are asked to."""

    def shopify(request):
        gid = json.loads(request.content)["variables"]["id"]
        answer = {"deletedWebhookSubscriptionId": gid, "userErrors": []}
        return httpx.Response(200, json={"data": {"webhookSubscriptionDelete": answer}})

    network.resolve("shop.example")
    network.answer(*GRAPHQL, shopify)
    network.answer(*WOO_DELETION, httpx.Response(200, json={"id": 71}))
    return network


async def close_own_account(browser, person, password=PASSWORD):
    return await browser(person.id).request("DELETE", f"{USERS}/me", json={"current_password": password})


async def deactivate(browser, people, person):
    return await browser(people.admin.id).patch(f"{USERS}/{person.id}/deactivate")


class TestTheOwner:
    async def test_closes_the_account_and_its_stores_and_leaves_no_credentials(
        self, browser, people, state_of, stores_answer
    ):
        response = await close_own_account(browser, people.merchant)

        assert (response.status_code, response.json()) == (200, {"message": "Account deactivated successfully"})
        after = await state_of(people.merchant)
        assert after.active is False
        assert after.stores == {
            "shopify": ("disconnected", "revoked", []),
            "woocommerce": ("disconnected", "revoked", []),
        }
        assert sorted(stores_answer.sent) == sorted([GRAPHQL, WOO_DELETION])
        for person in (people.other, people.admin):
            assert (await state_of(person)).stores == OPEN

    async def test_with_a_wrong_password_closes_nothing(self, browser, people, state_of, stores_answer):
        response = await close_own_account(browser, people.merchant, "a-guess")

        assert response.status_code == 400, response.text
        after = await state_of(people.merchant)
        assert (after.active, after.stores) == (True, OPEN)
        assert stores_answer.sent == []


class TestAnAdministrator:
    @pytest.mark.parametrize("already_closed", [False, True], ids=["open", "closed-before-the-fix"])
    async def test_disconnects_the_stores_and_keeps_their_credentials(
        self, browser, people, state_of, stores_answer, db, tables, already_closed
    ):
        """
        The deactivation can be undone. The merchant then connects the stores: they stay disconnected.
        An account that was closed before 2026-12-23 kept its stores: deactivating it once more ends that.
        """
        if already_closed:
            await db.execute(update(tables.User).where(tables.User.id == people.merchant.id).values(is_active=False))
            await db.commit()

        response = await deactivate(browser, people, people.merchant)

        assert (response.status_code, response.json()) == (200, {"message": "User merchant@example.com deactivated"})
        disconnected = {platform: ("disconnected", credentials, []) for platform, credentials in CREDENTIALS.items()}
        after = await state_of(people.merchant)
        assert (after.active, after.stores) == (False, disconnected)
        assert sorted(stores_answer.sent) == sorted([GRAPHQL, WOO_DELETION])
        for person in (people.other, people.admin):
            assert (await state_of(person)).stores == OPEN

        activated = await browser(people.admin.id).patch(f"{USERS}/{people.merchant.id}/activate")

        assert activated.status_code == 200, activated.text
        after = await state_of(people.merchant)
        assert (after.active, after.stores) == (True, disconnected)


@pytest.mark.parametrize("closed_by", ["the owner", "an administrator"])
class TestWhoeverClosesIt:
    @pytest.fixture
    def close(self, browser, people, closed_by):
        async def run():
            if closed_by == "the owner":
                return await close_own_account(browser, people.merchant)
            return await deactivate(browser, people, people.merchant)

        return run

    @pytest.mark.parametrize(
        "answer",
        [httpx.ConnectError("no route to ck_0123456789"), httpx.Response(500, text="broken")],
        ids=["none", "500"],
    )
    async def test_stores_that_do_not_answer_keep_no_account_open(
        self, close, people, state_of, network, closed_by, answer, caplog
    ):
        network.resolve("shop.example")
        network.answer(*GRAPHQL, answer)
        network.answer(*WOO_DELETION, answer)

        response = await close()

        assert response.status_code == 200, response.text
        after = await state_of(people.merchant)
        assert after.active is False
        assert {status for status, _token, _webhooks in after.stores.values()} == {"disconnected"}
        kept = {token for _status, token, _webhooks in after.stores.values()}
        assert kept == ({"revoked"} if closed_by == "the owner" else set(CREDENTIALS.values()))
        assert "no route to" not in caplog.text

    async def test_the_account_and_its_stores_are_closed_together_or_not_at_all(
        self, close, people, state_of, users_routes, network, monkeypatch, closed_by
    ):
        """A closed account whose stores went on would be the bug again, and nobody could sign in to end it."""

        async def fails(_db, _user_id):
            raise RuntimeError("the database went away")

        monkeypatch.setattr(users_routes, "disconnect_stores", fails)

        response = await close()

        assert response.status_code == 500
        after = await state_of(people.merchant)
        assert (after.active, after.stores) == (True, OPEN)
        assert network.sent == []
