"""
Expiring Shopify offline access tokens (required for public apps from 2027-01-01).

  * The code exchange asks for an expiring token (expiring=1) and reads the refresh token
    and expiry Shopify answers with.
  * ShopifyService.refresh_access_token() and migrate_to_expiring_token() post the grants
    Shopify documents, form-encoded, to the shop's token endpoint; a 400/401 answer means
    the token sent is dead (OAUTH_ERROR_TOKEN_DEAD), anything else may be retried.
  * token_manager.get_access_token() refreshes a token with under 5 minutes left, under the
    shop's advisory lock, stores the new pair in one write and hands back the new token;
    a dead refresh token sets the integration to ERROR (reconnect required).
  * token_manager.migrate_integration_token() and the hourly Celery task swap stored
    non-expiring tokens for expiring pairs.

https://shopify.dev/docs/apps/build/authentication-authorization/migrate-to-expiring-offline-access-tokens
"""

import importlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qsl

import httpx
import pytest
from sqlmodel import select

from .conftest import CLIENT_SECRET

SHOP = "my-store.myshopify.com"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
OLD_ACCESS = "shpat_old_access_token"
OLD_REFRESH = "shprt_old_refresh_token"
NEW_ACCESS = "shpat_new_access_token"
NEW_REFRESH = "shprt_new_refresh_token"


def pair_answer(access=NEW_ACCESS, refresh=NEW_REFRESH) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "access_token": access,
            "scope": "read_products,write_products,read_orders",
            "expires_in": 3600,
            "refresh_token": refresh,
            "refresh_token_expires_in": 7776000,
        },
    )


def form(request: httpx.Request) -> dict[str, str]:
    assert request.headers["content-type"] == "application/x-www-form-urlencoded"
    return dict(parse_qsl(request.content.decode()))


def encryption():
    return importlib.import_module("core.encryption")


@pytest.fixture
def shopify(network):
    module = importlib.import_module("services.integration.shopify_service")
    return SimpleNamespace(module=module, service=module.ShopifyService())


@pytest.fixture
def tm():
    return importlib.import_module("services.integration.token_manager")


async def add(db, tables, **fields):
    enc = encryption().encrypt_token
    defaults = {
        "platform": tables.EcommercePlatform.SHOPIFY,
        "store_url": SHOP,
        "status": tables.IntegrationStatus.ACTIVE,
        "access_token_encrypted": enc(OLD_ACCESS),
        "refresh_token_encrypted": enc(OLD_REFRESH),
        "token_expires_at": datetime.now(UTC) + timedelta(minutes=2),
    }
    row = tables.Integration(**{**defaults, **fields})
    db.add(row)
    await db.commit()
    return row


async def reload(session_factory, tables, integration_id):
    async with session_factory() as session:
        return (
            await session.execute(select(tables.Integration).where(tables.Integration.id == integration_id))
        ).scalar_one()


def aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


# ---------------------------------------------------------------------------
# ShopifyService: the three token requests
# ---------------------------------------------------------------------------


class TestCodeExchange:
    async def test_asks_for_an_expiring_token_and_reads_the_pair(self, shopify, network):
        network.answer("POST", TOKEN_URL, pair_answer())

        result = await shopify.service.exchange_oauth_code(SHOP, "the-code", "https://cb.test/callback")

        assert form(network.requests[0])["expiring"] == "1"
        assert (result.success, result.access_token, result.refresh_token) == (True, NEW_ACCESS, NEW_REFRESH)
        assert timedelta(minutes=59) < result.expires_at - datetime.now(UTC) <= timedelta(hours=1)

    async def test_a_non_expiring_answer_has_no_refresh_token_or_expiry(self, shopify, network):
        network.answer("POST", TOKEN_URL, httpx.Response(200, json={"access_token": NEW_ACCESS, "scope": "x"}))

        result = await shopify.service.exchange_oauth_code(SHOP, "the-code", "https://cb.test/callback")

        assert (result.success, result.refresh_token, result.expires_at) == (True, None, None)


class TestRefreshRequest:
    async def test_posts_the_refresh_grant_and_returns_the_new_pair(self, shopify, network):
        network.answer("POST", TOKEN_URL, pair_answer())

        result = await shopify.service.refresh_access_token(SHOP, OLD_REFRESH)

        assert network.sent == [("POST", TOKEN_URL)]
        body = form(network.requests[0])
        assert body["grant_type"] == "refresh_token"
        assert body["refresh_token"] == OLD_REFRESH
        assert body["client_secret"] == CLIENT_SECRET
        assert (result.success, result.access_token, result.refresh_token) == (True, NEW_ACCESS, NEW_REFRESH)

    @pytest.mark.parametrize("status", [400, 401])
    async def test_a_refused_refresh_token_is_dead_and_not_retried(self, shopify, network, status):
        network.answer("POST", TOKEN_URL, httpx.Response(status, json={"error": "invalid_request"}))

        result = await shopify.service.refresh_access_token(SHOP, OLD_REFRESH)

        assert (result.success, result.error) == (False, shopify.module.OAUTH_ERROR_TOKEN_DEAD)
        assert len(network.requests) == 1

    async def test_a_server_error_is_not_dead(self, shopify, network):
        network.answer("POST", TOKEN_URL, httpx.Response(503, text="busy"))

        result = await shopify.service.refresh_access_token(SHOP, OLD_REFRESH)

        assert result.success is False
        assert result.error != shopify.module.OAUTH_ERROR_TOKEN_DEAD

    async def test_an_answer_without_a_refresh_token_is_refused(self, shopify, network):
        network.answer("POST", TOKEN_URL, httpx.Response(200, json={"access_token": NEW_ACCESS}))

        result = await shopify.service.refresh_access_token(SHOP, OLD_REFRESH)

        assert (result.success, result.error) == (False, shopify.module.OAUTH_ERROR_BAD_RESPONSE)

    async def test_nothing_is_sent_to_a_host_that_is_not_a_shop(self, shopify, network):
        result = await shopify.service.refresh_access_token("attacker.example", OLD_REFRESH)

        assert (result.success, result.error) == (False, shopify.module.OAUTH_ERROR_INVALID_SHOP)
        assert network.requests == []


class TestMigrationRequest:
    async def test_posts_the_documented_token_exchange(self, shopify, network):
        network.answer("POST", TOKEN_URL, pair_answer())

        result = await shopify.service.migrate_to_expiring_token(SHOP, OLD_ACCESS)

        body = form(network.requests[0])
        assert body["grant_type"] == "urn:ietf:params:oauth:grant-type:token-exchange"
        assert body["subject_token"] == OLD_ACCESS
        assert body["subject_token_type"] == "urn:shopify:params:oauth:token-type:offline-access-token"
        assert body["requested_token_type"] == "urn:shopify:params:oauth:token-type:offline-access-token"
        assert body["expiring"] == "1"
        assert (result.success, result.access_token, result.refresh_token) == (True, NEW_ACCESS, NEW_REFRESH)

    async def test_an_invalid_old_token_is_dead(self, shopify, network):
        network.answer("POST", TOKEN_URL, httpx.Response(400, json={"error": "invalid_subject_token"}))

        result = await shopify.service.migrate_to_expiring_token(SHOP, OLD_ACCESS)

        assert (result.success, result.error) == (False, shopify.module.OAUTH_ERROR_TOKEN_DEAD)


# ---------------------------------------------------------------------------
# token_manager.get_access_token
# ---------------------------------------------------------------------------


class TestGetAccessToken:
    async def test_a_token_with_time_left_is_used_without_a_request(self, tm, db, tables, network):
        row = await add(db, tables, token_expires_at=datetime.now(UTC) + timedelta(minutes=30))

        assert await tm.get_access_token(db, row) == OLD_ACCESS
        assert network.requests == []

    async def test_a_non_expiring_token_is_used_as_before(self, tm, db, tables, network):
        row = await add(db, tables, refresh_token_encrypted=None, token_expires_at=None)

        assert await tm.get_access_token(db, row) == OLD_ACCESS
        assert network.requests == []

    async def test_a_woocommerce_integration_is_only_decrypted(self, tm, db, tables, network):
        row = await add(db, tables, platform=tables.EcommercePlatform.WOOCOMMERCE, store_url="https://shop.example")

        assert await tm.get_access_token(db, row) == OLD_ACCESS
        assert network.requests == []

    async def test_a_token_about_to_expire_is_refreshed_and_the_pair_stored(
        self, tm, db, tables, network, session_factory
    ):
        network.answer("POST", TOKEN_URL, pair_answer())
        row = await add(db, tables)  # 2 minutes left: inside the 5-minute margin

        assert await tm.get_access_token(db, row) == NEW_ACCESS

        stored = await reload(session_factory, tables, row.id)
        dec = encryption().decrypt_token
        assert dec(stored.access_token_encrypted) == NEW_ACCESS
        assert dec(stored.refresh_token_encrypted) == NEW_REFRESH
        assert aware(stored.token_expires_at) > datetime.now(UTC) + timedelta(minutes=55)
        # The caller's object holds the new token, so the next call sends nothing.
        assert await tm.get_access_token(db, row) == NEW_ACCESS
        assert len(network.requests) == 1

    async def test_a_shop_another_worker_refreshed_is_not_refreshed_again(
        self, tm, db, tables, network, session_factory
    ):
        row = await add(db, tables)
        async with session_factory() as other:  # another worker refreshed meanwhile
            fresh = await other.get(tables.Integration, row.id)
            fresh.access_token_encrypted = encryption().encrypt_token(NEW_ACCESS)
            fresh.token_expires_at = datetime.now(UTC) + timedelta(hours=1)
            await other.commit()
        stale = tables.Integration(
            id=row.id,
            platform=row.platform,
            store_url=SHOP,
            access_token_encrypted=encryption().encrypt_token(OLD_ACCESS),
            refresh_token_encrypted=row.refresh_token_encrypted,
            token_expires_at=datetime.now(UTC) + timedelta(minutes=1),
        )

        assert await tm.get_access_token(db, stale) == NEW_ACCESS
        assert network.requests == []

    async def test_a_dead_refresh_token_requires_a_reconnect(self, tm, db, tables, network, session_factory):
        network.answer("POST", TOKEN_URL, httpx.Response(401, json={"error": "invalid_request"}))
        row = await add(db, tables)
        exceptions = importlib.import_module("services.integration.exceptions")

        with pytest.raises(exceptions.CredentialsInvalidError):
            await tm.get_access_token(db, row)

        stored = await reload(session_factory, tables, row.id)
        assert stored.status == tables.IntegrationStatus.ERROR
        assert stored.error_message == "CREDENTIALS_INVALID_RECONNECT_REQUIRED"

    async def test_a_paused_integration_keeps_its_status_when_the_token_is_dead(
        self, tm, db, tables, network, session_factory
    ):
        network.answer("POST", TOKEN_URL, httpx.Response(401, json={"error": "invalid_request"}))
        row = await add(db, tables, status=tables.IntegrationStatus.PAUSED)
        exceptions = importlib.import_module("services.integration.exceptions")

        with pytest.raises(exceptions.CredentialsInvalidError):
            await tm.get_access_token(db, row)

        assert (await reload(session_factory, tables, row.id)).status == tables.IntegrationStatus.PAUSED

    async def test_a_failed_refresh_uses_the_token_while_it_lasts(self, tm, db, tables, network, session_factory):
        network.answer("POST", TOKEN_URL, httpx.Response(503, text="busy"))
        row = await add(db, tables)  # 2 minutes left

        assert await tm.get_access_token(db, row) == OLD_ACCESS
        stored = await reload(session_factory, tables, row.id)
        assert encryption().decrypt_token(stored.refresh_token_encrypted) == OLD_REFRESH
        assert stored.status == tables.IntegrationStatus.ACTIVE

    async def test_a_failed_refresh_of_an_expired_token_is_transient(self, tm, db, tables, network, session_factory):
        network.answer("POST", TOKEN_URL, httpx.Response(503, text="busy"))
        row = await add(db, tables, token_expires_at=datetime.now(UTC) - timedelta(minutes=1))

        with pytest.raises(tm.TokenRefreshUnavailableError):
            await tm.get_access_token(db, row)
        assert (await reload(session_factory, tables, row.id)).status == tables.IntegrationStatus.ACTIVE

    async def test_a_lock_that_cannot_be_had_is_transient(self, tm, db, tables, network, monkeypatch):
        from sqlalchemy.exc import OperationalError

        async def lock_timeout(*_args):
            raise OperationalError("SET LOCAL lock_timeout", {}, Exception("canceling statement due to lock timeout"))

        monkeypatch.setattr(tm, "_refresh_under_lock", lock_timeout)
        row = await add(db, tables)  # 2 minutes left
        assert await tm.get_access_token(db, row) == OLD_ACCESS

        expired = await add(db, tables, store_url="other.myshopify.com", token_expires_at=datetime.now(UTC))
        with pytest.raises(tm.TokenRefreshUnavailableError):
            await tm.get_access_token(db, expired)
        assert network.requests == []

    def test_a_stand_in_integration_is_never_refreshed(self, tm):
        assert tm.needs_refresh(MagicMock(platform="shopify")) is False


# ---------------------------------------------------------------------------
# Migration of stored non-expiring tokens
# ---------------------------------------------------------------------------


class TestMigration:
    async def test_a_non_expiring_token_is_swapped_for_a_pair(self, tm, db, tables, network, session_factory):
        network.answer("POST", TOKEN_URL, pair_answer())
        row = await add(db, tables, refresh_token_encrypted=None, token_expires_at=None)

        async with session_factory() as session:
            outcome = await tm.migrate_integration_token(session, row.id)

        assert outcome.outcome == "migrated"
        assert form(network.requests[0])["subject_token"] == OLD_ACCESS
        stored = await reload(session_factory, tables, row.id)
        assert encryption().decrypt_token(stored.access_token_encrypted) == NEW_ACCESS
        assert encryption().decrypt_token(stored.refresh_token_encrypted) == NEW_REFRESH
        assert stored.token_expires_at is not None

    @pytest.mark.parametrize(
        "fields",
        [
            pytest.param({"access_token_encrypted": b"pending", "refresh_token_encrypted": None}, id="placeholder"),
            pytest.param({}, id="already-expiring"),
        ],
    )
    async def test_nothing_to_migrate_sends_nothing(self, tm, db, tables, network, session_factory, fields):
        row = await add(db, tables, **fields)

        async with session_factory() as session:
            outcome = await tm.migrate_integration_token(session, row.id)

        assert outcome.outcome == "skipped"
        assert network.requests == []

    async def test_a_dead_token_requires_a_reconnect(self, tm, db, tables, network, session_factory):
        network.answer("POST", TOKEN_URL, httpx.Response(400, json={"error": "invalid_subject_token"}))
        row = await add(db, tables, refresh_token_encrypted=None, token_expires_at=None)

        async with session_factory() as session:
            outcome = await tm.migrate_integration_token(session, row.id)

        assert outcome.outcome == "dead"
        stored = await reload(session_factory, tables, row.id)
        assert stored.status == tables.IntegrationStatus.ERROR
        assert encryption().decrypt_token(stored.access_token_encrypted) == OLD_ACCESS

    async def test_a_failed_exchange_keeps_the_old_token_for_the_next_run(
        self, tm, db, tables, network, session_factory
    ):
        network.answer("POST", TOKEN_URL, httpx.Response(503, text="busy"))
        row = await add(db, tables, refresh_token_encrypted=None, token_expires_at=None)

        async with session_factory() as session:
            outcome = await tm.migrate_integration_token(session, row.id)

        assert outcome.outcome == "failed"
        stored = await reload(session_factory, tables, row.id)
        assert (stored.status, stored.refresh_token_encrypted) == (tables.IntegrationStatus.ACTIVE, None)

    async def test_the_celery_task_migrates_every_candidate(self, db, tables, network, session_factory, monkeypatch):
        network.answer("POST", TOKEN_URL, pair_answer())
        await add(db, tables, refresh_token_encrypted=None, token_expires_at=None)
        await add(
            db, tables, store_url="other.myshopify.com", access_token_encrypted=b"revoked", refresh_token_encrypted=None
        )
        tasks = importlib.import_module("workers.tasks.sync_verification_tasks")
        monkeypatch.setattr(tasks, "get_task_session_maker", lambda: session_factory)

        report = await tasks._migrate_shopify_tokens_to_expiring()

        assert report == {"candidates": 2, "migrated": 1, "skipped": 1}
