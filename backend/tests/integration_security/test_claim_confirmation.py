"""
The claim page asks before it claims, and names the shop the backend has, not the link.

POST /api/v1/integrations/{id}/claim attaches an integration nobody owns (a Shopify
connection completed while signed out, or kept for a claim) to the signed-in account. The
frontend's claim page sent it as soon as it loaded, so a link to that page with the id of an
integration of the attacker's own shop attached the attacker's shop to whoever opened it,
ACTIVE and with webhooks (the security verifier's r3_attacks.py S3). The Origin rule cannot
stop that: the request comes from the frontend itself.

Now the page first reads GET /api/v1/integrations/{id}/claim, shows the shop and the account
that answer names, and posts the claim only when the merchant confirms. The preview applies
claim_integration's conditions (nobody owns the integration and it holds a token), writes
nothing, and answers the same 404 to everything else.

Real oauth.py routes, real get_current_user (the session cookie), real AsyncSession on SQLite.
"""

import importlib
import re
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlmodel import select

SHOP = "attacker-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
SHOPS_TOKEN = "shpat_the_shops_offline_token"
NOT_FOUND = {"detail": "Integration not found or already claimed"}
WRITES = re.compile(r"\s*(INSERT|UPDATE|DELETE)\b", re.IGNORECASE)


def encrypt(plaintext: str) -> bytes:
    return importlib.import_module("core.encryption").encrypt_token(plaintext)


def signed_in(user_id) -> dict[str, str]:
    token = importlib.import_module("core.security").create_access_token({"sub": str(user_id)})
    return {"Cookie": f"ssp_access_token={token}"}


def webhook_created(_request) -> httpx.Response:
    body = {
        "data": {"webhookSubscriptionCreate": {"webhookSubscription": {"id": "gid://shopify/W/1"}, "userErrors": []}}
    }
    return httpx.Response(200, json=body)


@pytest_asyncio.fixture
async def world(make_app, routes, network, session_factory, db, tables, sqlite):
    network.answer("POST", GRAPHQL_URL, webhook_created)

    async def account(name):
        user = tables.User(email=f"{name}@example.test", hashed_password="not-used-here", is_active=True)
        db.add(user)
        await db.commit()
        return user.id

    async def integration(**fields):
        defaults = {
            "platform": tables.EcommercePlatform.SHOPIFY,
            "store_url": SHOP,
            "status": tables.IntegrationStatus.DISCONNECTED,
            "access_token_encrypted": encrypt(SHOPS_TOKEN),
        }
        row = tables.Integration(**{**defaults, **fields})
        db.add(row)
        await db.commit()
        return row.id

    async def rows():
        db.expire_all()
        return {
            row.id: (row.user_id, row.status, row.store_url, row.access_token_encrypted, row.updated_at)
            for row in (await db.execute(select(tables.Integration))).scalars().all()
        }

    client = make_app(routes.oauth, session=session_factory)  # no user override: the real sign-in
    merchant = await account("merchant")
    return SimpleNamespace(
        client=client,
        merchant=merchant,
        other=await account("other"),
        integration=integration,
        rows=rows,
        statements=sqlite.statements,
        network=network,
    )


async def preview(world, integration_id, user_id=None):
    headers = signed_in(user_id or world.merchant)
    return await world.client.get(f"/api/v1/integrations/{integration_id}/claim", headers=headers)


async def test_the_preview_names_the_shop_and_the_account_and_writes_nothing(world, tables):
    unowned = await world.integration()
    before = await world.rows()
    world.statements.clear()

    response = await preview(world, unowned)

    assert (response.status_code, response.json()) == (
        200,
        {
            "integration_id": str(unowned),
            "platform": "shopify",
            "shop_domain": SHOP,
            "account_email": "merchant@example.test",
        },
    )
    assert [statement for statement in world.statements if WRITES.match(statement)] == []
    assert await world.rows() == before
    assert world.network.sent == []


@pytest.mark.parametrize("stored", [f"https://{SHOP}/", "Attacker-Store.MyShopify.com", "  attacker-store  "])
async def test_the_shop_is_named_as_its_shop_host(world, stored):
    unowned = await world.integration(store_url=stored)

    response = await preview(world, unowned)

    assert response.json()["shop_domain"] == SHOP


@pytest.mark.parametrize(
    ("platform", "stored", "named"),
    [
        ("WOOCOMMERCE", "  https://shop.example.com/  ", "https://shop.example.com/"),
        ("SHOPIFY", " https://attacker-store.example/admin ", "https://attacker-store.example/admin"),
    ],
    ids=["woocommerce", "shopify-address-that-is-not-a-shop-host"],
)
async def test_another_address_is_named_as_it_is_stored(world, tables, platform, stored, named):
    """
    No flow leaves such a row unowned today (those come from the Shopify callback, which
    stores the shop host), but the confirmation still names what the row holds.
    """
    unowned = await world.integration(platform=getattr(tables.EcommercePlatform, platform), store_url=stored)

    response = await preview(world, unowned)

    assert (response.status_code, response.json()["shop_domain"]) == (200, named)


@pytest.mark.parametrize("stored", ["", "   "], ids=["empty", "spaces"])
async def test_a_connection_whose_shop_cannot_be_named_is_not_offered(world, stored):
    """A confirmation that names no shop would ask the merchant to attach they do not know what."""
    unowned = await world.integration(store_url=stored)
    before = await world.rows()

    response = await preview(world, unowned)

    assert (response.status_code, response.json()) == (404, NOT_FOUND)
    assert await world.rows() == before


@pytest.mark.parametrize(
    "kind",
    [
        "owned-by-another-account",
        "owned-by-the-caller",
        "waiting-for-a-token",
        "revoked-by-an-uninstall",
        "empty",
        "unknown",
    ],
)
async def test_anything_a_claim_would_not_take_is_the_same_404(world, tables, kind):
    fields = {
        "owned-by-another-account": {"user_id": world.other, "status": tables.IntegrationStatus.ACTIVE},
        "owned-by-the-caller": {"user_id": world.merchant, "status": tables.IntegrationStatus.ACTIVE},
        "waiting-for-a-token": {"access_token_encrypted": b"pending"},
        "revoked-by-an-uninstall": {"access_token_encrypted": b"revoked"},
        "empty": {"access_token_encrypted": b""},
    }
    integration_id = uuid4() if kind == "unknown" else await world.integration(**fields[kind])
    before = await world.rows()
    world.statements.clear()

    response = await preview(world, integration_id)

    assert (response.status_code, response.json()) == (404, NOT_FOUND)
    assert [statement for statement in world.statements if WRITES.match(statement)] == []
    assert await world.rows() == before


@pytest.mark.parametrize(
    "kind", ["claimable", "owned-by-another-account", "waiting-for-a-token", "revoked-by-an-uninstall", "unknown"]
)
async def test_the_preview_and_the_claim_agree(world, tables, kind):
    """The preview answers 200 exactly for what the claim then accepts."""
    fields = {
        "claimable": {},
        "owned-by-another-account": {"user_id": world.other, "status": tables.IntegrationStatus.ACTIVE},
        "waiting-for-a-token": {"access_token_encrypted": b"pending"},
        "revoked-by-an-uninstall": {"access_token_encrypted": b"revoked"},
    }
    integration_id = uuid4() if kind == "unknown" else await world.integration(**fields[kind])

    previewed = await preview(world, integration_id)
    claimed = await world.client.post(f"/api/v1/integrations/{integration_id}/claim", headers=signed_in(world.merchant))

    assert (previewed.status_code == 200) == (claimed.status_code == 200) == (kind == "claimable")
    if kind == "claimable":
        assert claimed.json()["integration_id"] == str(integration_id)
        assert (await world.rows())[integration_id][:2] == (world.merchant, tables.IntegrationStatus.ACTIVE)


async def test_after_a_preview_the_integration_is_still_nobodys(world, tables):
    unowned = await world.integration()

    await preview(world, unowned)
    await preview(world, unowned, world.other)

    assert (await world.rows())[unowned][:2] == (None, tables.IntegrationStatus.DISCONNECTED)


async def test_the_preview_needs_a_signed_in_user(world):
    unowned = await world.integration()

    response = await world.client.get(f"/api/v1/integrations/{unowned}/claim")

    assert response.status_code == 401
