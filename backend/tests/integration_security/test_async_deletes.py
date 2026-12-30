"""
db.delete(...) on an AsyncSession has to be awaited.

AsyncSession.delete() is a coroutine function (SQLAlchemy 1.4 and 2.0). Called without
`await` it only creates a coroutine object, nothing is marked for deletion, and the
commit that follows deletes nothing. BUGS.md BUG-038 took the awaits out of the
integration hard delete on the opposite assumption ("Session.delete() is synchronous"),
and the GDPR shop/redact webhook was written the same way. Both then answered success
and removed no row:

  * DELETE /api/v1/integrations/{id} on a disconnected integration: 204, record kept;
  * POST /api/v1/integrations/shopify/gdpr/shop/redact, the erasure Shopify requires
    48 hours after an uninstall: 200 "Shop data redacted", every row kept, the
    encrypted access token included.

These tests use a real AsyncSession (in-memory SQLite through aiosqlite): a mocked
session cannot show the difference, because a MagicMock accepts both spellings.
"""

import base64
import hashlib
import hmac
import importlib
import inspect
import json
import warnings
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

SHOP = "my-store.myshopify.com"
REDACT = "/api/v1/integrations/shopify/gdpr/shop/redact"


async def count(db, table) -> int:
    return (await db.execute(select(func.count()).select_from(table))).scalar_one()


@pytest.fixture
def seed(db, tables):
    """seed(store_url, ...) stores an integration with two sync logs and two product links; returns the integration."""

    async def add(store_url=SHOP, **fields):
        defaults = {
            "user_id": uuid4(),
            "platform": tables.EcommercePlatform.SHOPIFY,
            "status": tables.IntegrationStatus.DISCONNECTED,
            "access_token_encrypted": b"an-encrypted-access-token",
        }
        integration = tables.Integration(store_url=store_url, **{**defaults, **fields})
        db.add(integration)
        await db.flush()
        for n in (1, 2):
            db.add(tables.IntegrationSyncLog(integration_id=integration.id, sync_type="full"))
            db.add(
                tables.ProductIntegrationLink(
                    integration_id=integration.id, product_id=uuid4(), external_product_id=f"{integration.id}-{n}"
                )
            )
        await db.commit()
        return integration

    return add


def deleted_tables(statements: list[str]) -> list[str]:
    """The tables rows were deleted from, in the order the DELETE statements were sent."""
    return [statement.split()[2] for statement in statements if statement.upper().startswith("DELETE FROM")]


def assert_children_were_deleted_before_their_integration(statements: list[str]) -> None:
    """
    Both child tables have a foreign key to integrations. On PostgreSQL, which enforces
    it (SQLite here does not), deleting an integration before its children would fail or
    leave the work to ON DELETE CASCADE; the routes delete the children themselves, first.

    With several integrations the session flushes once per integration (the next SELECT
    autoflushes), so the order is children, integration, children, integration, ...
    """
    order = deleted_tables(statements)
    children = {"integration_sync_logs", "product_integration_links"}
    assert set(order) == children | {"integrations"}
    assert set(order[: order.index("integrations")]) == children
    assert order[-1] == "integrations"


async def remaining(db, tables) -> tuple[int, int, int]:
    """(integrations, sync logs, product links) left in the database."""
    db.expire_all()
    return (
        await count(db, tables.Integration),
        await count(db, tables.IntegrationSyncLog),
        await count(db, tables.ProductIntegrationLink),
    )


# ---------------------------------------------------------------------------
# What the library does
# ---------------------------------------------------------------------------


class TestAsyncSessionDelete:
    def test_delete_is_a_coroutine_function(self):
        assert inspect.iscoroutinefunction(AsyncSession.delete)

    async def test_without_await_nothing_is_deleted(self, db, tables, seed):
        integration = await seed()

        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)  # "coroutine ... was never awaited"
            pending = db.delete(integration)
            assert inspect.iscoroutine(pending)
            await db.commit()
            pending.close()

        assert (await remaining(db, tables))[0] == 1

    async def test_with_await_the_row_is_deleted(self, db, tables, seed):
        integration = await seed()
        for table in (tables.IntegrationSyncLog, tables.ProductIntegrationLink):
            for row in (await db.execute(select(table))).scalars().all():
                await db.delete(row)

        await db.delete(integration)
        await db.commit()

        assert await remaining(db, tables) == (0, 0, 0)


# ---------------------------------------------------------------------------
# DELETE /api/v1/integrations/{id}
# ---------------------------------------------------------------------------


class TestIntegrationHardDelete:
    @pytest.fixture
    def client_for(self, make_app, routes, network, session_factory):
        return lambda user_id: make_app(routes.crud, session=session_factory, user=SimpleNamespace(id=user_id))

    async def test_deleting_a_disconnected_integration_removes_it_with_its_logs_and_links(
        self, client_for, db, tables, seed, sqlite
    ):
        integration = await seed()
        other = await seed("other-store.myshopify.com")
        sqlite.statements.clear()

        response = await client_for(integration.user_id).delete(f"/api/v1/integrations/{integration.id}")

        assert response.status_code == 204, response.text
        assert_children_were_deleted_before_their_integration(sqlite.statements)
        assert await remaining(db, tables) == (1, 2, 2)  # only the other integration's rows are left
        assert [row.id for row in (await db.execute(select(tables.Integration))).scalars().all()] == [other.id]

    async def test_first_delete_disconnects_and_the_second_removes(self, client_for, db, tables, seed):
        """The documented behaviour: an active integration is kept, DISCONNECTED; deleting it again removes it."""
        integration = await seed(status=tables.IntegrationStatus.PAUSED)
        client = client_for(integration.user_id)

        first = await client.delete(f"/api/v1/integrations/{integration.id}")
        after_first = await remaining(db, tables)
        await db.refresh(integration)
        status_after_first = integration.status
        second = await client.delete(f"/api/v1/integrations/{integration.id}")

        assert (first.status_code, after_first, status_after_first) == (
            204,
            (1, 2, 2),
            tables.IntegrationStatus.DISCONNECTED,
        )
        assert (second.status_code, await remaining(db, tables)) == (204, (0, 0, 0))

    async def test_another_users_integration_is_not_found_and_not_deleted(self, client_for, db, tables, seed):
        integration = await seed()

        response = await client_for(uuid4()).delete(f"/api/v1/integrations/{integration.id}")

        assert response.status_code == 404
        assert await remaining(db, tables) == (1, 2, 2)


# ---------------------------------------------------------------------------
# POST /api/v1/integrations/shopify/gdpr/shop/redact
# ---------------------------------------------------------------------------


def signed_webhook(payload: dict, secret: str) -> tuple[bytes, dict[str, str]]:
    """Body and headers the way Shopify sends a webhook: base64 HMAC-SHA256 of the raw body."""
    body = json.dumps(payload).encode()
    digest = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()
    return body, {"X-Shopify-Hmac-Sha256": digest, "Content-Type": "application/json"}


class TestShopRedactWebhook:
    @pytest_asyncio.fixture(autouse=True)
    async def outcomes(self, sqlite):
        """The erasure looks through the outcomes that the shop's owners keep, too (BUG-1003)."""
        outcome = importlib.import_module("models.recommendation_outcome").RecommendationOutcome
        importlib.import_module("models.price_recommendation")  # it has a foreign key to these
        async with sqlite.engine.begin() as connection:
            await connection.run_sync(outcome.__table__.create)

    @pytest.fixture
    def client(self, make_app, routes, network, session_factory):
        return make_app(routes.shopify_gdpr, session=session_factory)

    async def test_shop_redact_erases_every_row_of_that_shop_and_only_that_shop(
        self, client, db, tables, seed, settings, sqlite
    ):
        await seed(SHOP, status=tables.IntegrationStatus.ACTIVE)
        await seed(SHOP, user_id=None)  # an unclaimed App Store install of the same shop
        kept = await seed("other-store.myshopify.com", status=tables.IntegrationStatus.ACTIVE)
        body, headers = signed_webhook({"shop_id": 1, "shop_domain": SHOP}, settings.SHOPIFY_CLIENT_SECRET)
        sqlite.statements.clear()

        response = await client.post(REDACT, content=body, headers=headers)

        assert_children_were_deleted_before_their_integration(sqlite.statements)
        assert (response.status_code, response.json()) == (
            200,
            {"status": "acknowledged", "message": "Shop data redacted"},
        )
        assert await remaining(db, tables) == (1, 2, 2)
        [row] = (await db.execute(select(tables.Integration))).scalars().all()
        assert (row.id, row.store_url) == (kept.id, "other-store.myshopify.com")

    async def test_shop_redact_finds_the_shop_however_its_integration_was_stored(
        self, client, db, tables, seed, settings
    ):
        """
        Shopify names the shop by its host. /oauth/init stores what the merchant typed,
        and an exact comparison with the host left those integrations in place.
        """
        for stored in (f"https://{SHOP}", f"http://{SHOP}/", "my-store", "My-Store.MyShopify.com"):
            await seed(stored)
        kept = [
            await seed("my-store-2.myshopify.com"),
            await seed("my-store.myshopify.com.example.com"),
            await seed(SHOP, platform=tables.EcommercePlatform.WOOCOMMERCE),
        ]
        body, headers = signed_webhook({"shop_domain": SHOP}, settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(REDACT, content=body, headers=headers)

        assert response.status_code == 200
        assert await remaining(db, tables) == (3, 6, 6)
        left = {row.id for row in (await db.execute(select(tables.Integration))).scalars().all()}
        assert left == {row.id for row in kept}

    async def test_shop_without_data_is_acknowledged(self, client, db, tables, seed, settings):
        await seed("other-store.myshopify.com")
        body, headers = signed_webhook({"shop_domain": SHOP}, settings.SHOPIFY_CLIENT_SECRET)

        response = await client.post(REDACT, content=body, headers=headers)

        assert response.status_code == 200
        assert await remaining(db, tables) == (1, 2, 2)

    @pytest.mark.parametrize("digest", [None, "", "bm90LXRoZS1yaWdodC1kaWdlc3Q=", "\u00e9"])
    async def test_unsigned_or_wrongly_signed_webhook_deletes_nothing(self, client, db, tables, seed, digest):
        """Unchanged: the HMAC is verified before the payload is looked at."""
        await seed(SHOP)
        body = json.dumps({"shop_domain": SHOP}).encode()
        headers = {"Content-Type": "application/json"}
        if digest is not None:
            headers["X-Shopify-Hmac-Sha256"] = digest.encode("latin-1")

        response = await client.post(REDACT, content=body, headers=headers)

        assert response.status_code == 401
        assert await remaining(db, tables) == (1, 2, 2)

    async def test_webhook_signed_with_another_secret_deletes_nothing(self, client, db, tables, seed):
        await seed(SHOP)
        body, headers = signed_webhook({"shop_domain": SHOP}, "not-the-client-secret")

        response = await client.post(REDACT, content=body, headers=headers)

        assert response.status_code == 401
        assert await remaining(db, tables) == (1, 2, 2)
