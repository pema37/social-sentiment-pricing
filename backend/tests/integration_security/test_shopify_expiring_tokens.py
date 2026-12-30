"""
Expiring Shopify offline access tokens (required for public apps from 2027-01-01).

  * The code exchange asks for an expiring token (expiring=1) and reads the refresh token
    and expiry Shopify answers with.
  * ShopifyService.refresh_access_token() and migrate_to_expiring_token() post the grants
    Shopify documents, form-encoded, to the shop's token endpoint. Only the answers Shopify
    documents for a dead token (401 invalid_grant for a refresh token, where its pages said
    401 invalid_request before; 400 invalid_subject_token for a migration), and invalid_grant
    for either, are OAUTH_ERROR_TOKEN_DEAD; any other 400/401 (a wrong client secret: 400
    invalid_request) is OAUTH_ERROR_REFUSED, and
    nothing is sent without the app's client id and secret (2026-12-15). Any other 4xx but
    408 and 429 (a frozen, closed or locked shop) is OAUTH_ERROR_DECLINED (2026-12-16). A
    grant is sent twice at most; the code exchange once, or twice when no connection was
    made.
  * Every token request asks for a JSON answer (BUG-823, 2026-12-23). Without that, Shopify
    refuses these form-encoded requests with an HTML page, in which no error code is found,
    so a dead token counted as OAUTH_ERROR_REFUSED. The fake Shopify does the same
    (conftest.py, Network).
  * token_manager.get_access_token() refreshes a token with under 5 minutes left, under the
    shop's advisory lock, stores the new pair and hands back the new token; a dead refresh
    token sets the integration to ERROR (reconnect required), any other failure changes
    nothing. One pair per account and shop: the newest pair among the account's
    integrations of the shop is used, refreshed and written to all of them, never to
    another account's (2026-12-15).
  * token_manager.migrate_integration_token() and the hourly Celery task swap stored
    non-expiring tokens for expiring pairs, changing no status (but see BUG-811's
    "superseded" below); the task picks
    ACTIVE, PAUSED or ERROR integrations holding a token, in id order, and stops early when
    the app's credentials are refused or Shopify cannot be reached (2026-12-15). ERROR
    since 2026-12-16: an exchange whose answer was lost is recovered only by sending it
    again, after the health poll has set ERROR.
  * A refresh that failed for now is not a reconnect in the health poll, and the price
    verification asks once per integration and run (2026-12-15). While the token lasts, a
    failed refresh is not asked again for a minute (2026-12-16).
  * The migration reads every integration of the shop (BUG-811, 2026-12-21). An install
    nobody has claimed is never exchanged, nor a candidate. Nothing is sent while another
    account's integration links the shop: "superseded" when that account holds the newer
    pair (this integration's token is taken out of use), "contested" otherwise. The
    account's pair is adopted only when no integration of the shop holds a newer one, and
    an exchange deletes the shop's unclaimed installs that held a token.
  * Celery's soft time limit is raised again by the token requests, the migration and the
    tasks of sync_verification_tasks, never read as a failed answer or an unusable token
    (BUG-819, 2026-12-21).

https://shopify.dev/docs/apps/build/authentication-authorization/migrate-to-expiring-offline-access-tokens
"""

import asyncio
import importlib
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import parse_qsl
from uuid import uuid4

import httpx
import pytest
import redis
from celery.exceptions import SoftTimeLimitExceeded
from sqlmodel import select

from .conftest import CLIENT_SECRET

SHOP = "my-store.myshopify.com"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
OLD_ACCESS = "shpat_old_access_token"
OLD_REFRESH = "shprt_old_refresh_token"
NEW_ACCESS = "shpat_new_access_token"
NEW_REFRESH = "shprt_new_refresh_token"
OWNER = uuid4()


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


def token_url(shop: str) -> str:
    return f"https://{shop}/admin/oauth/access_token"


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


@pytest.fixture(autouse=True)
def no_failed_refreshes_remembered():
    """token_manager remembers failed refreshes per process for a minute (2026-12-16)."""
    remembered = importlib.import_module("services.integration.token_manager")._failed_refreshes
    remembered.clear()
    yield
    remembered.clear()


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


def holds(row, access: str, refresh: str | None) -> bool:
    dec = encryption().decrypt_token
    stored_refresh = dec(row.refresh_token_encrypted) if row.refresh_token_encrypted else None
    return (dec(row.access_token_encrypted), stored_refresh) == (access, refresh)


def non_expiring(**fields) -> dict:
    """A non-expiring token of OWNER's: an install nobody has claimed is not migrated (BUG-811)."""
    return {"user_id": OWNER, "refresh_token_encrypted": None, "token_expires_at": None, **fields}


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

    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param(httpx.ReadTimeout("no answer"), id="read-timeout"),
            pytest.param(httpx.Response(503, text="busy"), id="server-error"),
            pytest.param(httpx.Response(429, text="slow down"), id="rate-limited"),
        ],
    )
    async def test_a_code_that_may_have_reached_shopify_is_sent_once(self, shopify, network, answer):
        # A code is good for one exchange, and an exchange Shopify processed retires the
        # shop's other refresh tokens: sent again it could only be refused (2026-12-15).
        network.answer("POST", TOKEN_URL, answer)

        result = await shopify.service.exchange_oauth_code(SHOP, "the-code", "https://cb.test/callback")

        assert result.success is False
        assert len(network.requests) == 1

    async def test_a_code_whose_connection_was_never_made_is_sent_once_more(self, shopify, network):
        network.answer("POST", TOKEN_URL, httpx.ConnectError("connection refused"))

        result = await shopify.service.exchange_oauth_code(SHOP, "the-code", "https://cb.test/callback")

        assert (result.success, result.error) == (False, shopify.module.OAUTH_ERROR_UNREACHABLE)
        assert len(network.requests) == 2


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

    @pytest.mark.parametrize(
        ("status", "code"), [(401, "invalid_request"), (400, "invalid_grant"), (401, "invalid_grant")]
    )
    async def test_a_dead_refresh_token_is_dead_and_not_retried(self, shopify, network, status, code):
        network.answer("POST", TOKEN_URL, httpx.Response(status, json={"error": code}))

        result = await shopify.service.refresh_access_token(SHOP, OLD_REFRESH)

        assert (result.success, result.error) == (False, shopify.module.OAUTH_ERROR_TOKEN_DEAD)
        assert len(network.requests) == 1

    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param(httpx.Response(401, json={"error": "invalid_client"}), id="401-invalid_client"),
            pytest.param(httpx.Response(400, json={"error": "invalid_client"}), id="400-invalid_client"),
            pytest.param(httpx.Response(400, json={"error": "invalid_request"}), id="400-invalid_request"),
            pytest.param(httpx.Response(400, json={"error": "unsupported_grant_type"}), id="400-unsupported"),
            pytest.param(httpx.Response(400, json={"error": "application_cannot_be_found"}), id="400-unknown-client"),
            pytest.param(httpx.Response(400, html="<title>Oauth error</title>"), id="400-page"),
            pytest.param(httpx.Response(401, text="Unauthorized"), id="401-not-json"),
            pytest.param(httpx.Response(401, json={"errors": "[API] Invalid API key"}), id="401-no-code"),
        ],
    )
    async def test_a_refusal_that_is_not_about_the_token_is_not_dead(self, shopify, network, caplog, answer):
        # 2026-12-15: until then every 400/401 was a dead token, so a wrong client secret
        # would have set every Shopify integration to "reconnect required".
        network.answer("POST", TOKEN_URL, answer)

        with caplog.at_level(logging.ERROR):
            result = await shopify.service.refresh_access_token(SHOP, OLD_REFRESH)

        assert (result.success, result.error) == (False, shopify.module.OAUTH_ERROR_REFUSED)
        assert len(network.requests) == 1
        assert "check SHOPIFY_CLIENT_ID" in caplog.text
        for secret in (CLIENT_SECRET, OLD_REFRESH):
            assert secret not in caplog.text

    async def test_only_an_error_code_shaped_value_of_the_answer_is_logged(self, shopify, network, caplog):
        network.answer("POST", TOKEN_URL, httpx.Response(401, json={"error": "shprt_echoed_back_123"}))

        with caplog.at_level(logging.INFO):
            result = await shopify.service.refresh_access_token(SHOP, OLD_REFRESH)

        assert result.error == shopify.module.OAUTH_ERROR_REFUSED
        assert "shprt_echoed" not in caplog.text
        assert "no OAuth error code" in caplog.text

    @pytest.mark.parametrize("missing", ["SHOPIFY_CLIENT_ID", "SHOPIFY_CLIENT_SECRET"])
    async def test_nothing_is_sent_without_the_apps_credentials(self, shopify, network, monkeypatch, missing):
        monkeypatch.setattr(shopify.module.settings, missing, None)

        refreshed = await shopify.service.refresh_access_token(SHOP, OLD_REFRESH)
        migrated = await shopify.service.migrate_to_expiring_token(SHOP, OLD_ACCESS)
        exchanged = await shopify.service.exchange_oauth_code(SHOP, "the-code", "https://cb.test/callback")

        for result in (refreshed, migrated, exchanged):
            assert (result.success, result.error) == (False, shopify.module.OAUTH_ERROR_NOT_CONFIGURED)
        assert network.requests == []

    async def test_a_server_error_is_not_dead_and_is_sent_twice_at_most(self, shopify, network):
        network.answer("POST", TOKEN_URL, httpx.Response(503, text="busy"))

        result = await shopify.service.refresh_access_token(SHOP, OLD_REFRESH)

        assert result.success is False
        assert result.error != shopify.module.OAUTH_ERROR_TOKEN_DEAD
        assert len(network.requests) == 2  # 2026-12-15: was 4, with pauses of up to 30 s

    async def test_an_answer_without_a_refresh_token_is_refused(self, shopify, network):
        network.answer("POST", TOKEN_URL, httpx.Response(200, json={"access_token": NEW_ACCESS}))

        result = await shopify.service.refresh_access_token(SHOP, OLD_REFRESH)

        assert (result.success, result.error) == (False, shopify.module.OAUTH_ERROR_BAD_RESPONSE)

    @pytest.mark.parametrize("expires_in", [0, -1, "3600", 3600.0, True, 366 * 24 * 60 * 60 + 1, 10**12, 10**30])
    async def test_an_answer_whose_expiry_cannot_be_used_is_refused(self, shopify, network, expires_in):
        # 2026-12-16: past about 2.5e11 seconds, now + expires_in raised OverflowError.
        network.answer(
            "POST",
            TOKEN_URL,
            httpx.Response(
                200, json={"access_token": NEW_ACCESS, "refresh_token": NEW_REFRESH, "expires_in": expires_in}
            ),
        )

        result = await shopify.service.refresh_access_token(SHOP, OLD_REFRESH)

        assert (result.success, result.error) == (False, shopify.module.OAUTH_ERROR_BAD_RESPONSE)

    async def test_the_longest_expiry_read_is_a_year(self, shopify, network):
        longest = shopify.module.MAX_EXPIRES_IN_SECONDS
        network.answer(
            "POST",
            TOKEN_URL,
            httpx.Response(200, json={"access_token": NEW_ACCESS, "refresh_token": NEW_REFRESH, "expires_in": longest}),
        )

        result = await shopify.service.refresh_access_token(SHOP, OLD_REFRESH)

        assert (result.success, result.refresh_token) == (True, NEW_REFRESH)
        assert result.expires_at - datetime.now(UTC) > timedelta(days=365)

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

    @pytest.mark.parametrize(
        "answer",
        [
            pytest.param(httpx.Response(400, json={"error": "invalid_requested_token_type"}), id="400-token-type"),
            pytest.param(httpx.Response(401, json={"error": "invalid_client"}), id="401-invalid_client"),
            pytest.param(httpx.Response(400, json={"error": "invalid_request"}), id="400-invalid_request"),
            pytest.param(httpx.Response(400, json={"error": "application_cannot_be_found"}), id="400-unknown-client"),
            pytest.param(httpx.Response(400, html="<title>Oauth error</title>"), id="400-page"),
            pytest.param(httpx.Response(401, html="<title>Oauth error</title>"), id="401-page"),
        ],
    )
    async def test_a_refusal_that_is_not_about_the_token_is_not_dead(self, shopify, network, answer):
        network.answer("POST", TOKEN_URL, answer)

        result = await shopify.service.migrate_to_expiring_token(SHOP, OLD_ACCESS)

        assert (result.success, result.error) == (False, shopify.module.OAUTH_ERROR_REFUSED)

    @pytest.mark.parametrize("grant", ["refresh", "migration"])
    @pytest.mark.parametrize(
        ("status", "declined", "sent"),
        [(402, True, 1), (404, True, 1), (423, True, 1), (429, False, 2), (503, False, 2)],
    )
    async def test_another_4xx_is_declined_and_a_429_or_5xx_is_not(
        self, shopify, network, grant, status, declined, sent
    ):
        # 2026-12-16: a shop's own answer (frozen, gone, locked) is told apart from Shopify
        # being down, which the token migration stops for.
        network.answer("POST", TOKEN_URL, httpx.Response(status, text="no"))

        if grant == "refresh":
            result = await shopify.service.refresh_access_token(SHOP, OLD_REFRESH)
        else:
            result = await shopify.service.migrate_to_expiring_token(SHOP, OLD_ACCESS)

        assert result.success is False
        assert (result.error == shopify.module.OAUTH_ERROR_DECLINED) is declined
        assert result.error != shopify.module.OAUTH_ERROR_TOKEN_DEAD
        assert len(network.requests) == sent


class TestJsonAnswers:
    """BUG-823 (2026-12-23). The tests of a dead token in this file need the header as well."""

    @pytest.mark.parametrize(
        ("method", "arguments"),
        [
            pytest.param("exchange_oauth_code", ("the-code", "https://cb.test/callback"), id="exchange"),
            pytest.param("refresh_access_token", (OLD_REFRESH,), id="refresh"),
            pytest.param("migrate_to_expiring_token", (OLD_ACCESS,), id="migration"),
        ],
    )
    async def test_every_token_request_asks_for_json(self, shopify, network, method, arguments):
        network.answer("POST", TOKEN_URL, pair_answer())

        result = await getattr(shopify.service, method)(SHOP, *arguments)

        assert result.success is True
        assert [request.headers["accept"] for request in network.requests] == ["application/json"]

    @pytest.mark.parametrize(
        ("method", "token", "status", "code"),
        [
            pytest.param("refresh_access_token", OLD_REFRESH, 401, "invalid_grant", id="refresh"),
            pytest.param("migrate_to_expiring_token", OLD_ACCESS, 400, "invalid_subject_token", id="migration"),
        ],
    )
    async def test_the_second_attempt_asks_for_json_too(self, shopify, network, method, token, status, code):
        answers = iter([httpx.Response(429), httpx.Response(status, json={"error": code})])
        network.answer("POST", TOKEN_URL, lambda _request: next(answers))

        result = await getattr(shopify.service, method)(SHOP, token)

        assert result.error == shopify.module.OAUTH_ERROR_TOKEN_DEAD
        assert [request.headers["accept"] for request in network.requests] == ["application/json"] * 2

    async def test_a_refused_code_exchange_logs_shopifys_error_code(self, shopify, network, caplog):
        refusal = {"error": "invalid_request", "error_description": "Missing or invalid client secret"}
        network.answer("POST", TOKEN_URL, httpx.Response(400, json=refusal))

        with caplog.at_level(logging.ERROR):
            result = await shopify.service.exchange_oauth_code(SHOP, "the-code", "https://cb.test/callback")

        assert (result.success, result.error) == (False, shopify.module.OAUTH_ERROR_REJECTED)
        assert f"OAuth exchange failed for shop={SHOP}: HTTP 400 (invalid_request)" in caplog.text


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

    async def test_a_failed_refresh_is_not_asked_again_for_a_minute_while_the_token_lasts(
        self, tm, db, tables, network, monkeypatch
    ):
        # 2026-12-16 (review of 2026-12-15): nothing was remembered, so a loop over a
        # store's products sent the refresh again, under the shop's lock, for each product.
        network.answer("POST", TOKEN_URL, httpx.Response(503, text="busy"))
        row = await add(db, tables)  # 2 minutes left

        for _ in range(3):
            assert await tm.get_access_token(db, row) == OLD_ACCESS
        assert len(network.requests) == 2  # one refresh, sent twice at most

        monkeypatch.setattr(tm, "REFRESH_RETRY_AFTER", timedelta(0))  # the minute has passed
        assert await tm.get_access_token(db, row) == OLD_ACCESS
        assert len(network.requests) == 4

    async def test_only_the_pair_whose_refresh_failed_is_held_back_and_never_an_expired_one(
        self, tm, db, tables, network, session_factory
    ):
        network.answer("POST", TOKEN_URL, httpx.Response(503, text="busy"))
        row = await add(db, tables)  # 2 minutes left
        assert await tm.get_access_token(db, row) == OLD_ACCESS

        # Another worker stored a newer pair, itself due for a refresh: it is refreshed at once.
        enc = encryption().encrypt_token
        async with session_factory() as other:
            stored = await other.get(tables.Integration, row.id)
            stored.access_token_encrypted = enc("shpat_middle")
            stored.refresh_token_encrypted = enc("shprt_middle")
            stored.token_expires_at = datetime.now(UTC) + timedelta(minutes=3)
            await other.commit()
        await db.refresh(row)
        network.answer("POST", TOKEN_URL, pair_answer())
        assert await tm.get_access_token(db, row) == NEW_ACCESS
        assert form(network.requests[-1])["refresh_token"] == "shprt_middle"

        # An expired token is never held back: there is nothing else to use.
        shop = "other.myshopify.com"
        network.answer("POST", token_url(shop), httpx.Response(503, text="busy"))
        expired = await add(db, tables, store_url=shop, token_expires_at=datetime.now(UTC))
        for _ in range(2):
            with pytest.raises(tm.TokenRefreshUnavailableError):
                await tm.get_access_token(db, expired)
        assert network.sent.count(("POST", token_url(shop))) == 4

    @pytest.mark.parametrize("minutes_left", [2, -1])
    async def test_a_refusal_that_is_not_about_the_token_is_not_a_reconnect(
        self, tm, db, tables, network, session_factory, minutes_left
    ):
        network.answer("POST", TOKEN_URL, httpx.Response(401, json={"error": "invalid_client"}))
        row = await add(db, tables, token_expires_at=datetime.now(UTC) + timedelta(minutes=minutes_left))

        if minutes_left > 0:
            assert await tm.get_access_token(db, row) == OLD_ACCESS
        else:
            with pytest.raises(tm.TokenRefreshUnavailableError):
                await tm.get_access_token(db, row)

        stored = await reload(session_factory, tables, row.id)
        assert (stored.status, stored.error_message) == (tables.IntegrationStatus.ACTIVE, None)
        assert holds(stored, OLD_ACCESS, OLD_REFRESH)

    async def test_a_pause_made_while_the_caller_held_the_row_is_not_undone(
        self, tm, db, tables, network, session_factory
    ):
        # 2026-12-15: the refresh copied the status it read onto the caller's object, so a
        # caller that then set ACTIVE (the health poll) wrote over the merchant's pause.
        network.answer("POST", TOKEN_URL, pair_answer())
        row = await add(db, tables)
        async with session_factory() as merchant:
            paused = await merchant.get(tables.Integration, row.id)
            paused.status = tables.IntegrationStatus.PAUSED
            await merchant.commit()

        assert await tm.get_access_token(db, row) == NEW_ACCESS
        row.status = tables.IntegrationStatus.ACTIVE  # what the caller read, set again
        await db.commit()

        assert (await reload(session_factory, tables, row.id)).status == tables.IntegrationStatus.PAUSED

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


class TestOnePairPerAccountAndShop:
    """
    Shopify keeps one current pair per app and shop. An account's integrations of one shop
    (its store URL typed differently) share it; another account's never do (2026-12-15).
    """

    async def test_the_newer_pair_of_the_accounts_other_integration_is_taken_without_a_request(
        self, tm, db, tables, network, session_factory
    ):
        row = await add(db, tables, user_id=OWNER, store_url="my-store")  # 2 minutes left
        newer = await add(
            db,
            tables,
            user_id=OWNER,
            store_url="https://My-Store.myshopify.com/",
            access_token_encrypted=encryption().encrypt_token(NEW_ACCESS),
            refresh_token_encrypted=encryption().encrypt_token(NEW_REFRESH),
            token_expires_at=datetime.now(UTC) + timedelta(hours=1),
        )

        assert await tm.get_access_token(db, row) == NEW_ACCESS

        assert network.requests == []
        assert holds(await reload(session_factory, tables, row.id), NEW_ACCESS, NEW_REFRESH)
        assert holds(await reload(session_factory, tables, newer.id), NEW_ACCESS, NEW_REFRESH)

    async def test_a_refresh_sends_the_newest_refresh_token_and_writes_the_pair_to_the_account_only(
        self, tm, db, tables, network, session_factory
    ):
        network.answer("POST", TOKEN_URL, pair_answer())
        enc = encryption().encrypt_token
        older = await add(
            db,
            tables,
            user_id=OWNER,
            store_url="my-store",
            refresh_token_encrypted=enc("shprt_retired"),
            token_expires_at=datetime.now(UTC) - timedelta(minutes=30),
        )
        row = await add(db, tables, user_id=OWNER)  # 2 minutes left: the newest pair
        placeholder = await add(
            db,
            tables,
            user_id=OWNER,
            store_url="MY-STORE",
            access_token_encrypted=b"pending",
            refresh_token_encrypted=None,
        )
        other_account = await add(db, tables, user_id=uuid4(), access_token_encrypted=enc("shpat_theirs"))
        unowned = await add(db, tables, user_id=None, access_token_encrypted=enc("shpat_unclaimed"))
        elsewhere = await add(db, tables, user_id=OWNER, store_url="other-store.myshopify.com")

        assert await tm.get_access_token(db, older) == NEW_ACCESS

        assert len(network.requests) == 1
        assert form(network.requests[0])["refresh_token"] == OLD_REFRESH  # the newest pair's
        for shared in (older, row):
            assert holds(await reload(session_factory, tables, shared.id), NEW_ACCESS, NEW_REFRESH)
        assert (await reload(session_factory, tables, placeholder.id)).access_token_encrypted == b"pending"
        assert holds(await reload(session_factory, tables, other_account.id), "shpat_theirs", OLD_REFRESH)
        assert holds(await reload(session_factory, tables, unowned.id), "shpat_unclaimed", OLD_REFRESH)
        assert holds(await reload(session_factory, tables, elsewhere.id), OLD_ACCESS, OLD_REFRESH)

    async def test_another_accounts_newer_pair_is_never_taken(self, tm, db, tables, network, session_factory):
        network.answer("POST", TOKEN_URL, pair_answer())
        row = await add(db, tables, user_id=OWNER)  # 2 minutes left
        theirs = await add(
            db,
            tables,
            user_id=uuid4(),
            access_token_encrypted=encryption().encrypt_token("shpat_theirs"),
            refresh_token_encrypted=encryption().encrypt_token("shprt_theirs"),
            token_expires_at=datetime.now(UTC) + timedelta(hours=1),
        )

        assert await tm.get_access_token(db, row) == NEW_ACCESS

        assert form(network.requests[0])["refresh_token"] == OLD_REFRESH
        assert holds(await reload(session_factory, tables, theirs.id), "shpat_theirs", "shprt_theirs")

    async def test_an_unowned_integration_keeps_its_own_pair(self, tm, db, tables, network, session_factory):
        network.answer("POST", TOKEN_URL, pair_answer())
        unowned = await add(db, tables, user_id=None)  # 2 minutes left
        await add(
            db,
            tables,
            user_id=OWNER,
            access_token_encrypted=encryption().encrypt_token("shpat_owned"),
            token_expires_at=datetime.now(UTC) + timedelta(hours=1),
        )

        assert await tm.get_access_token(db, unowned) == NEW_ACCESS
        assert len(network.requests) == 1

    async def test_a_dead_refresh_token_requires_a_reconnect_of_each_of_the_accounts_integrations(
        self, tm, db, tables, network, session_factory
    ):
        network.answer("POST", TOKEN_URL, httpx.Response(401, json={"error": "invalid_request"}))
        row = await add(db, tables, user_id=OWNER)
        sibling = await add(
            db, tables, user_id=OWNER, store_url="my-store", token_expires_at=datetime.now(UTC) - timedelta(hours=2)
        )
        paused = await add(
            db, tables, user_id=OWNER, store_url="My-Store.myshopify.com", status=tables.IntegrationStatus.PAUSED
        )
        theirs = await add(db, tables, user_id=uuid4())
        exceptions = importlib.import_module("services.integration.exceptions")

        with pytest.raises(exceptions.CredentialsInvalidError):
            await tm.get_access_token(db, row)

        for marked in (row, sibling):
            stored = await reload(session_factory, tables, marked.id)
            assert (stored.status, stored.error_message) == (
                tables.IntegrationStatus.ERROR,
                "CREDENTIALS_INVALID_RECONNECT_REQUIRED",
            )
        assert (await reload(session_factory, tables, paused.id)).status == tables.IntegrationStatus.PAUSED
        assert (await reload(session_factory, tables, theirs.id)).status == tables.IntegrationStatus.ACTIVE


# ---------------------------------------------------------------------------
# Migration of stored non-expiring tokens
# ---------------------------------------------------------------------------


class TestMigration:
    async def test_a_non_expiring_token_is_swapped_for_a_pair(self, tm, db, tables, network, session_factory):
        network.answer("POST", TOKEN_URL, pair_answer())
        row = await add(db, tables, **non_expiring())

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
        # Owned (BUG-811): an integration nobody owns is skipped before this is looked at.
        row = await add(db, tables, user_id=OWNER, **fields)

        async with session_factory() as session:
            outcome = await tm.migrate_integration_token(session, row.id)

        assert (outcome.outcome, outcome.error) == ("skipped", None)
        assert network.requests == []

    @pytest.mark.parametrize(
        ("answer", "outcome"),
        [
            pytest.param(httpx.Response(400, json={"error": "invalid_subject_token"}), "dead", id="dead"),
            pytest.param(httpx.Response(401, json={"error": "invalid_client"}), "refused", id="refused"),
        ],
    )
    async def test_a_migration_shopify_did_not_take_leaves_the_status_to_the_health_check(
        self, tm, db, tables, network, session_factory, answer, outcome
    ):
        # 2026-12-15: a dead token set ERROR at minute 20 of every hour, and the health poll,
        # whose Admin API call the old token passed, set ACTIVE again at minute 30.
        network.answer("POST", TOKEN_URL, answer)
        row = await add(db, tables, **non_expiring())

        async with session_factory() as session:
            result = await tm.migrate_integration_token(session, row.id)

        assert result.outcome == outcome
        stored = await reload(session_factory, tables, row.id)
        assert (stored.status, stored.error_message) == (tables.IntegrationStatus.ACTIVE, None)
        assert holds(stored, OLD_ACCESS, None)

    async def test_the_live_pair_of_the_accounts_other_integration_is_adopted_without_a_request(
        self, tm, db, tables, network, session_factory
    ):
        # An exchange would retire that pair: the other integration would need a reconnect.
        row = await add(db, tables, **non_expiring(user_id=OWNER))
        await add(
            db,
            tables,
            user_id=OWNER,
            store_url="my-store",
            access_token_encrypted=encryption().encrypt_token(NEW_ACCESS),
            refresh_token_encrypted=encryption().encrypt_token(NEW_REFRESH),
            token_expires_at=datetime.now(UTC) + timedelta(minutes=40),
        )

        async with session_factory() as session:
            result = await tm.migrate_integration_token(session, row.id)

        assert result.outcome == "adopted"
        assert network.requests == []
        assert holds(await reload(session_factory, tables, row.id), NEW_ACCESS, NEW_REFRESH)

    async def test_a_migrated_pair_is_written_to_each_of_the_accounts_integrations_of_the_shop(
        self, tm, db, tables, network, session_factory
    ):
        network.answer("POST", TOKEN_URL, pair_answer())
        row = await add(db, tables, **non_expiring(user_id=OWNER))
        typed = await add(db, tables, **non_expiring(user_id=OWNER, store_url="my-store"))
        expired = await add(
            db, tables, user_id=OWNER, store_url="https://my-store.myshopify.com", token_expires_at=datetime(2026, 1, 1)
        )
        # Another account's, disconnected: a connected one stops the exchange (BUG-811).
        theirs = await add(db, tables, **non_expiring(user_id=uuid4(), status=tables.IntegrationStatus.DISCONNECTED))

        async with session_factory() as session:
            assert (await tm.migrate_integration_token(session, row.id)).outcome == "migrated"
        async with session_factory() as session:
            assert (await tm.migrate_integration_token(session, typed.id)).outcome == "skipped"

        assert len(network.requests) == 1
        for shared in (row, typed, expired):
            assert holds(await reload(session_factory, tables, shared.id), NEW_ACCESS, NEW_REFRESH)
        assert holds(await reload(session_factory, tables, theirs.id), OLD_ACCESS, None)

    async def test_another_accounts_pair_is_never_adopted(self, tm, db, tables, network, session_factory):
        # Nor is an exchange sent, which would retire it (BUG-811): that account connected
        # the shop last, and this integration's token is taken out of use.
        network.answer("POST", TOKEN_URL, pair_answer())
        enc = encryption().encrypt_token
        row = await add(db, tables, **non_expiring(user_id=OWNER))
        theirs = await add(
            db,
            tables,
            user_id=uuid4(),
            access_token_encrypted=enc("shpat_theirs"),
            refresh_token_encrypted=enc("shprt_theirs"),
            token_expires_at=datetime.now(UTC) + timedelta(minutes=40),
        )

        async with session_factory() as session:
            assert (await tm.migrate_integration_token(session, row.id)).outcome == "superseded"
        assert network.requests == []
        assert (await reload(session_factory, tables, row.id)).access_token_encrypted == b"revoked"
        assert holds(await reload(session_factory, tables, theirs.id), "shpat_theirs", "shprt_theirs")

    async def test_a_failed_exchange_keeps_the_old_token_for_the_next_run(
        self, tm, db, tables, network, session_factory
    ):
        network.answer("POST", TOKEN_URL, httpx.Response(503, text="busy"))
        row = await add(db, tables, **non_expiring())

        async with session_factory() as session:
            outcome = await tm.migrate_integration_token(session, row.id)

        assert outcome.outcome == "failed"
        stored = await reload(session_factory, tables, row.id)
        assert (stored.status, stored.refresh_token_encrypted) == (tables.IntegrationStatus.ACTIVE, None)


class TestMigrationOfAShopOfSeveralAccounts:
    """
    BUG-811 (2026-12-21). An exchange retires the shop's current pair, whichever
    integration holds it, and a code grant leaves a non-expiring token valid: an old token
    of another account, or of an unclaimed install, outlived the merchant's newer pair, and
    exchanging it made the merchant reconnect. The migration now reads every integration
    of the shop under its lock.
    """

    @staticmethod
    async def migrate(tm, session_factory, integration_id):
        async with session_factory() as session:
            return await tm.migrate_integration_token(session, integration_id)

    async def test_an_unclaimed_install_is_never_exchanged(self, tm, db, tables, network, session_factory):
        network.answer("POST", TOKEN_URL, pair_answer())
        row = await add(db, tables, **non_expiring(user_id=None))

        result = await self.migrate(tm, session_factory, row.id)

        assert (result.outcome, result.error) == ("skipped", "unowned")
        assert network.requests == []
        assert holds(await reload(session_factory, tables, row.id), OLD_ACCESS, None)

    @pytest.mark.parametrize("status", ["active", "paused", "error"])
    async def test_another_accounts_connection_with_an_old_token_stops_the_exchange(
        self, tm, db, tables, network, session_factory, caplog, status
    ):
        network.answer("POST", TOKEN_URL, pair_answer())
        row = await add(db, tables, **non_expiring())
        theirs = await add(
            db,
            tables,
            **non_expiring(
                user_id=uuid4(),
                store_url="https://My-Store.myshopify.com/",
                status=tables.IntegrationStatus(status),
                access_token_encrypted=encryption().encrypt_token("shpat_theirs"),
            ),
        )

        with caplog.at_level(logging.WARNING):
            result = await self.migrate(tm, session_factory, row.id)

        assert result.outcome == "contested"
        assert network.requests == []
        stored = await reload(session_factory, tables, row.id)
        assert holds(stored, OLD_ACCESS, None)
        assert (stored.status, stored.error_message) == (tables.IntegrationStatus.ACTIVE, None)
        stored = await reload(session_factory, tables, theirs.id)
        assert holds(stored, "shpat_theirs", None)
        assert stored.status == tables.IntegrationStatus(status)
        assert str(row.id) in caplog.text
        assert str(theirs.id) in caplog.text

    @pytest.mark.parametrize(
        ("status", "after"),
        [
            pytest.param("active", ("error", "CREDENTIALS_INVALID_RECONNECT_REQUIRED"), id="active"),
            pytest.param("error", ("error", "CREDENTIALS_INVALID_RECONNECT_REQUIRED"), id="error"),
            pytest.param("paused", ("paused", None), id="paused"),
        ],
    )
    async def test_an_old_token_is_taken_out_of_use_when_another_account_holds_a_newer_pair(
        self, tm, db, tables, network, session_factory, caplog, status, after
    ):
        # The other account connected the shop last. Its access token has expired, but its
        # pair is the shop's newest, issued after the account's own, which it retired.
        enc = encryption().encrypt_token
        row = await add(
            db,
            tables,
            **non_expiring(
                status=tables.IntegrationStatus(status), error_message="earlier" if status == "error" else None
            ),
        )
        retired = await add(
            db, tables, user_id=OWNER, store_url="my-store", token_expires_at=datetime.now(UTC) - timedelta(hours=2)
        )
        theirs = await add(
            db,
            tables,
            user_id=uuid4(),
            access_token_encrypted=enc("shpat_theirs"),
            refresh_token_encrypted=enc("shprt_theirs"),
            token_expires_at=datetime.now(UTC) - timedelta(minutes=10),
        )

        with caplog.at_level(logging.WARNING):
            result = await self.migrate(tm, session_factory, row.id)

        assert result.outcome == "superseded"
        assert network.requests == []
        stored = await reload(session_factory, tables, row.id)
        assert (stored.access_token_encrypted, stored.refresh_token_encrypted, stored.token_expires_at) == (
            b"revoked",
            None,
            None,
        )
        assert (stored.status, stored.error_message) == (tables.IntegrationStatus(after[0]), after[1])
        assert holds(await reload(session_factory, tables, retired.id), OLD_ACCESS, OLD_REFRESH)
        assert holds(await reload(session_factory, tables, theirs.id), "shpat_theirs", "shprt_theirs")
        assert str(row.id) in caplog.text
        assert str(theirs.id) in caplog.text

    async def test_the_accounts_live_pair_is_not_adopted_when_another_account_holds_a_newer_one(
        self, tm, db, tables, network, session_factory
    ):
        # The other account connected the shop after the account's pair was issued: that pair
        # is retired although it has not expired yet, so it is not copied to this integration.
        enc = encryption().encrypt_token
        row = await add(db, tables, **non_expiring())
        await add(
            db, tables, user_id=OWNER, store_url="my-store", token_expires_at=datetime.now(UTC) + timedelta(minutes=30)
        )
        theirs = await add(
            db,
            tables,
            user_id=uuid4(),
            access_token_encrypted=enc("shpat_theirs"),
            refresh_token_encrypted=enc("shprt_theirs"),
            token_expires_at=datetime.now(UTC) + timedelta(minutes=50),
        )

        result = await self.migrate(tm, session_factory, row.id)

        assert result.outcome == "superseded"
        assert network.requests == []
        assert (await reload(session_factory, tables, row.id)).access_token_encrypted == b"revoked"
        assert holds(await reload(session_factory, tables, theirs.id), "shpat_theirs", "shprt_theirs")

    async def test_an_older_pair_of_another_account_does_not_supersede_the_accounts_newer_one(
        self, tm, db, tables, network, session_factory
    ):
        network.answer("POST", TOKEN_URL, pair_answer())
        enc = encryption().encrypt_token
        row = await add(db, tables, **non_expiring())
        await add(
            db, tables, user_id=OWNER, store_url="my-store", token_expires_at=datetime.now(UTC) - timedelta(minutes=10)
        )
        await add(
            db,
            tables,
            user_id=uuid4(),
            access_token_encrypted=enc("shpat_theirs"),
            refresh_token_encrypted=enc("shprt_theirs"),
            token_expires_at=datetime.now(UTC) - timedelta(hours=2),
        )

        result = await self.migrate(tm, session_factory, row.id)

        assert result.outcome == "contested"
        assert network.requests == []
        assert holds(await reload(session_factory, tables, row.id), OLD_ACCESS, None)

    @pytest.mark.parametrize(
        ("status", "message", "expired_ago"),
        [
            pytest.param(
                "error", "CREDENTIALS_INVALID_RECONNECT_REQUIRED", timedelta(minutes=10), id="refused-by-a-refresh"
            ),
            pytest.param("paused", None, timedelta(days=91), id="paused-past-the-refresh-tokens-life"),
        ],
    )
    async def test_a_newer_pair_supersedes_even_after_shopify_refused_it(
        self, tm, db, tables, network, session_factory, status, message, expired_ago
    ):
        # Decided 2026-12-21 (BUG-811 review): the later connection owns the shop, even when
        # its pair has since died; keeping the older account's token in use would let it act
        # on a shop another account connected after it. One reconnect settles it. In the
        # usual order this does not happen: the run after the other account connects takes
        # the old token out of use while the newer pair lives.
        enc = encryption().encrypt_token
        row = await add(db, tables, **non_expiring())
        theirs = await add(
            db,
            tables,
            user_id=uuid4(),
            access_token_encrypted=enc("shpat_theirs"),
            refresh_token_encrypted=enc("shprt_theirs"),
            token_expires_at=datetime.now(UTC) - expired_ago,
            status=tables.IntegrationStatus(status),
            error_message=message,
        )

        result = await self.migrate(tm, session_factory, row.id)

        assert result.outcome == "superseded"
        assert network.requests == []
        assert (await reload(session_factory, tables, row.id)).access_token_encrypted == b"revoked"
        assert holds(await reload(session_factory, tables, theirs.id), "shpat_theirs", "shprt_theirs")

    async def test_a_disconnected_connection_of_another_account_does_not_stop_the_exchange(
        self, tm, db, tables, network, session_factory
    ):
        network.answer("POST", TOKEN_URL, pair_answer())
        enc = encryption().encrypt_token
        row = await add(db, tables, **non_expiring())
        theirs = await add(
            db,
            tables,
            user_id=uuid4(),
            status=tables.IntegrationStatus.DISCONNECTED,
            access_token_encrypted=enc("shpat_theirs"),
            refresh_token_encrypted=enc("shprt_theirs"),
            token_expires_at=datetime.now(UTC) + timedelta(minutes=40),
        )

        result = await self.migrate(tm, session_factory, row.id)

        assert result.outcome == "migrated"
        assert form(network.requests[0])["subject_token"] == OLD_ACCESS
        assert holds(await reload(session_factory, tables, row.id), NEW_ACCESS, NEW_REFRESH)
        assert holds(await reload(session_factory, tables, theirs.id), "shpat_theirs", "shprt_theirs")

    async def test_the_accounts_live_pair_is_adopted_while_another_account_holds_an_old_token(
        self, tm, db, tables, network, session_factory
    ):
        enc = encryption().encrypt_token
        row = await add(db, tables, **non_expiring())
        await add(
            db,
            tables,
            user_id=OWNER,
            store_url="my-store",
            access_token_encrypted=enc(NEW_ACCESS),
            refresh_token_encrypted=enc(NEW_REFRESH),
            token_expires_at=datetime.now(UTC) + timedelta(minutes=40),
        )
        theirs = await add(db, tables, **non_expiring(user_id=uuid4(), access_token_encrypted=enc("shpat_theirs")))

        result = await self.migrate(tm, session_factory, row.id)

        assert result.outcome == "adopted"
        assert network.requests == []
        assert holds(await reload(session_factory, tables, row.id), NEW_ACCESS, NEW_REFRESH)
        assert holds(await reload(session_factory, tables, theirs.id), "shpat_theirs", None)

    @pytest.mark.parametrize("holder", ["unowned", "disconnected"])
    async def test_a_pair_that_a_newer_one_retired_is_not_adopted(
        self, tm, db, tables, network, session_factory, holder
    ):
        # The account's pair has 30 minutes left, but the shop's newest pair was issued
        # after it and retired it: the exchange gets the account a current one.
        network.answer("POST", TOKEN_URL, pair_answer())
        enc = encryption().encrypt_token
        row = await add(db, tables, **non_expiring())
        own = await add(
            db, tables, user_id=OWNER, store_url="my-store", token_expires_at=datetime.now(UTC) + timedelta(minutes=30)
        )
        statuses = tables.IntegrationStatus
        newer = await add(
            db,
            tables,
            user_id=None if holder == "unowned" else uuid4(),
            status=statuses.ACTIVE if holder == "unowned" else statuses.DISCONNECTED,
            access_token_encrypted=enc("shpat_newer"),
            refresh_token_encrypted=enc("shprt_newer"),
            token_expires_at=datetime.now(UTC) + timedelta(minutes=50),
        )

        result = await self.migrate(tm, session_factory, row.id)

        assert result.outcome == "migrated"
        assert form(network.requests[0])["subject_token"] == OLD_ACCESS
        for shared in (row, own):
            assert holds(await reload(session_factory, tables, shared.id), NEW_ACCESS, NEW_REFRESH)
        async with session_factory() as session:
            stored = await session.get(tables.Integration, newer.id)
            if holder == "unowned":
                assert stored is None  # the exchange retired its pair
            else:
                assert holds(stored, "shpat_newer", "shprt_newer")  # never another account's

    async def test_an_exchange_deletes_the_shops_unclaimed_installs_that_hold_a_token(
        self, tm, db, tables, network, session_factory
    ):
        # As the OAuth callback does after a code exchange (BUG-807): the exchange retired the
        # pairs they held, their non-expiring tokens are older than the new pair, and a claim
        # compares a claimed token only with the claimer's own.
        network.answer("POST", TOKEN_URL, pair_answer())
        enc = encryption().encrypt_token
        row = await add(db, tables, **non_expiring())
        old_install = await add(
            db,
            tables,
            **non_expiring(user_id=None, store_url="MY-STORE", access_token_encrypted=enc("shpat_unclaimed")),
        )
        pair_install = await add(db, tables, user_id=None, store_url="https://my-store.myshopify.com")
        unfinished = await add(db, tables, **non_expiring(user_id=None, access_token_encrypted=b"pending"))
        elsewhere = await add(db, tables, **non_expiring(user_id=None, store_url="other-store.myshopify.com"))
        product = tables.Product(user_id=OWNER, name="Product", current_price=Decimal("10.00"))
        db.add(product)
        await db.commit()
        db.add(
            tables.ProductIntegrationLink(product_id=product.id, integration_id=old_install.id, external_product_id="1")
        )
        db.add(tables.IntegrationSyncLog(integration_id=old_install.id, sync_type="full"))
        await db.commit()

        result = await self.migrate(tm, session_factory, row.id)

        assert result.outcome == "migrated"
        async with session_factory() as session:
            for deleted in (old_install, pair_install):
                assert await session.get(tables.Integration, deleted.id) is None
            for model in (tables.ProductIntegrationLink, tables.IntegrationSyncLog):
                children = await session.execute(select(model).where(model.integration_id == old_install.id))
                assert children.first() is None
            for kept in (unfinished, elsewhere):
                assert await session.get(tables.Integration, kept.id) is not None
            assert await session.get(tables.Product, product.id) is not None


class FakeRedis:
    """What the token migration keeps in Redis. With `error` no command gets an answer, and each takes `seconds`."""

    def __init__(self):
        self.values, self.lifetimes, self.commands = {}, {}, 0
        self.error, self.seconds, self.now, self.closed = None, 0, 0.0, False

    def _answer(self):
        self.commands += 1
        self.now += self.seconds
        if self.error:
            raise self.error

    def mget(self, keys):
        self._answer()
        return [self.values.get(key) for key in keys]

    def set(self, key, value, ex):
        self._answer()
        self.values[key], self.lifetimes[key] = value, ex

    def delete(self, key):
        self._answer()
        self.values.pop(key, None)

    def close(self):
        self.closed = True


@pytest.fixture
def marks(monkeypatch):
    fake = FakeRedis()

    def from_url(_url, *, socket_connect_timeout, socket_timeout, **_):
        assert (socket_connect_timeout, socket_timeout) == (2, 2)
        fake.closed = False
        return fake

    monkeypatch.setattr(redis.Redis, "from_url", from_url)
    return fake


REDIS_FROM_URL = redis.Redis.from_url


class TestMigrationTask:
    @pytest.fixture
    def tasks(self, session_factory, monkeypatch, marks):
        module = importlib.import_module("workers.tasks.sync_verification_tasks")
        monkeypatch.setattr(module, "get_task_session_maker", lambda: session_factory)
        monkeypatch.setattr(module, "logger", logging.getLogger(module.__name__))  # so that caplog has its lines
        return module

    async def test_the_active_paused_and_error_integrations_holding_a_token_are_the_candidates(
        self, tasks, db, tables, network, session_factory
    ):
        statuses = tables.IntegrationStatus
        shops = [SHOP, "paused-store.myshopify.com", "error-store.myshopify.com"]
        for shop in shops:
            network.answer("POST", token_url(shop), pair_answer())
        await add(db, tables, **non_expiring())
        await add(db, tables, **non_expiring(store_url=shops[1], status=statuses.PAUSED))
        # ERROR too (2026-12-16): a lost exchange is recovered only by sending it again.
        await add(db, tables, **non_expiring(store_url=shops[2], status=statuses.ERROR))
        # Not candidates (2026-12-15): placeholders, a disconnected integration, and one
        # already migrated.
        await add(db, tables, **non_expiring(store_url="revoked.myshopify.com", access_token_encrypted=b"revoked"))
        await add(db, tables, **non_expiring(store_url="pending.myshopify.com", access_token_encrypted=b"pending"))
        await add(db, tables, **non_expiring(store_url="gone.myshopify.com", status=statuses.DISCONNECTED))
        await add(db, tables, user_id=OWNER, store_url="done.myshopify.com")

        report = await tasks._migrate_shopify_tokens_to_expiring()

        assert report == {"candidates": 3, "migrated": 3}
        assert sorted(network.sent) == sorted(("POST", token_url(shop)) for shop in shops)

    async def test_a_lost_exchange_is_sent_again_after_the_health_poll_set_error(
        self, tasks, db, tables, network, session_factory
    ):
        # 2026-12-16 (review of 2026-12-15): Shopify processed the exchange, which
        # invalidated the old token, but its answer did not arrive. The health poll then
        # finds the old token refused and sets ERROR; the next run must send the same
        # exchange again, which Shopify answers with the same pair for seven days. With
        # ERROR left out of the candidates the merchant had to reconnect.
        row = await add(db, tables, **non_expiring())
        network.answer("POST", TOKEN_URL, httpx.ReadTimeout("no answer"))
        assert await tasks._migrate_shopify_tokens_to_expiring() == {"candidates": 1, "failed": 1}

        async with session_factory() as poll:
            stored = await poll.get(tables.Integration, row.id)
            stored.status = tables.IntegrationStatus.ERROR
            stored.error_message = "Shopify access token was revoked. Reconnect your store."
            await poll.commit()

        network.answer("POST", TOKEN_URL, pair_answer())
        assert await tasks._migrate_shopify_tokens_to_expiring() == {"candidates": 1, "migrated": 1}

        assert [form(request)["subject_token"] for request in network.requests] == [OLD_ACCESS] * 3
        stored = await reload(session_factory, tables, row.id)
        assert holds(stored, NEW_ACCESS, NEW_REFRESH)
        # The status is the health poll's to set back: a failed migration does not change it.
        assert stored.status == tables.IntegrationStatus.ERROR

    async def test_when_every_exchange_fails_each_run_stops_on_the_same_integrations(
        self, tasks, marks, db, tables, network, session_factory, monkeypatch
    ):
        # 2026-12-16: an answer that cannot be read means Shopify processed the exchange and
        # invalidated the old token. Each run must stop on the integrations that failed
        # before, now in ERROR, and not move on to the next merchants.
        monkeypatch.setattr(tasks, "MAX_FAILED_TOKEN_MIGRATIONS_IN_A_ROW", 2)
        rows = []
        for index in range(4):
            shop = f"shop-{index}.myshopify.com"
            network.answer("POST", token_url(shop), httpx.Response(200, json={"unexpected": True}))
            rows.append(await add(db, tables, **non_expiring(store_url=shop)))
        first_two = sorted(rows, key=lambda row: row.id)[:2]

        assert await tasks._migrate_shopify_tokens_to_expiring() == {"candidates": 4, "failed": 2, "stopped": "failed"}
        async with session_factory() as poll:
            for row in first_two:
                (await poll.get(tables.Integration, row.id)).status = tables.IntegrationStatus.ERROR
            await poll.commit()
        assert await tasks._migrate_shopify_tokens_to_expiring() == {"candidates": 4, "failed": 2, "stopped": "failed"}

        assert sorted(set(network.sent)) == sorted(("POST", token_url(row.store_url)) for row in first_two)
        assert not marks.values

    async def test_candidates_are_taken_in_id_order_up_to_the_limit(
        self, tasks, db, tables, network, session_factory, monkeypatch
    ):
        monkeypatch.setattr(tasks, "MAX_TOKEN_MIGRATIONS_PER_RUN", 2)
        rows = []
        for name in ("shop-a", "shop-b", "shop-c"):
            network.answer("POST", token_url(f"{name}.myshopify.com"), pair_answer())
            rows.append(await add(db, tables, **non_expiring(store_url=f"{name}.myshopify.com")))

        report = await tasks._migrate_shopify_tokens_to_expiring()

        assert report == {"candidates": 2, "migrated": 2}
        first_two = sorted(rows, key=lambda row: row.id)[:2]
        assert sorted(network.sent) == sorted(("POST", token_url(row.store_url)) for row in first_two)

    @pytest.mark.parametrize(
        ("answer", "outcome"),
        [
            ((400, {"error": "invalid_subject_token"}), "dead"),
            ((402, None), "declined"),
            ((400, {"error": "a_reason_of_this_shop_alone"}), "refused"),
        ],
    )
    async def test_stores_that_cannot_be_migrated_do_not_keep_the_others_waiting(
        self, tasks, marks, db, tables, network, session_factory, monkeypatch, answer, outcome
    ):
        """BUG-808: they filled every run, because each kept its place in the id order."""
        monkeypatch.setattr(tasks, "MAX_TOKEN_MIGRATIONS_PER_RUN", 3)
        monkeypatch.setattr(tasks, "MAX_REFUSED_TOKEN_MIGRATIONS", 3)
        rows = [await add(db, tables, **non_expiring(store_url=f"shop-{index}.myshopify.com")) for index in range(5)]
        *stuck, last, newest = sorted(rows, key=lambda row: row.id)
        for row in stuck:
            network.answer("POST", token_url(row.store_url), httpx.Response(answer[0], json=answer[1]))
        for row in (last, newest):
            network.answer("POST", token_url(row.store_url), pair_answer())
        stopped = {"stopped": "refused"} if outcome == "refused" else {}

        assert await tasks._migrate_shopify_tokens_to_expiring() == {"candidates": 3, outcome: 3, **stopped}
        assert await tasks._migrate_shopify_tokens_to_expiring() == {"candidates": 3, "migrated": 2, outcome: 1}

        for row in (last, newest):
            assert (await reload(session_factory, tables, row.id)).refresh_token_encrypted
        # The places that are left go to them, in id order; after a day each has its old place again.
        assert [url for _, url in network.sent][-1] == token_url(stuck[0].store_url)
        assert set(marks.lifetimes.values()) == {24 * 3600}

    @pytest.fixture
    async def three_dead(self, db, tables, network):
        """Three integrations whose token Shopify takes no more, and the requests a run sends for them in id order."""
        rows = [await add(db, tables, **non_expiring(store_url=f"shop-{index}.myshopify.com")) for index in range(3)]
        for row in rows:
            answer = httpx.Response(400, json={"error": "invalid_subject_token"})
            network.answer("POST", token_url(row.store_url), answer)
        return [("POST", token_url(row.store_url)) for row in sorted(rows, key=lambda row: row.id)]

    @pytest.mark.parametrize(
        "error",
        [
            redis.ConnectionError("Error 61 connecting to redis.internal:6379."),
            redis.TimeoutError("Timeout reading from redis.internal:6379"),
            redis.ResponseError("OOM command not allowed: redis.internal"),
            ConnectionResetError("redis.internal"),
        ],
        ids=lambda error: type(error).__name__,
    )
    async def test_without_redis_the_run_takes_the_id_order(self, tasks, marks, three_dead, network, caplog, error):
        marks.error = error

        assert await tasks._migrate_shopify_tokens_to_expiring() == {"candidates": 3, "dead": 3}

        assert network.sent == three_dead
        assert marks.commands == 1  # a run does not wait for it again
        assert f"Redis did not answer ({type(error).__name__})" in caplog.text and "redis.internal" not in caplog.text

    async def test_nor_does_an_address_of_redis_nobody_can_read_end_the_run(
        self, tasks, three_dead, network, monkeypatch, caplog
    ):
        monkeypatch.setattr(redis.Redis, "from_url", REDIS_FROM_URL)
        monkeypatch.setattr(tasks, "settings", SimpleNamespace(REDIS_URL="redis.internal:6379"))

        assert await tasks._migrate_shopify_tokens_to_expiring() == {"candidates": 3, "dead": 3}
        assert network.sent == three_dead
        assert "Redis did not answer (ValueError)" in caplog.text and "redis.internal" not in caplog.text

    async def test_a_run_waits_five_seconds_for_a_slow_redis_and_no_longer(self, tasks, marks, three_dead, monkeypatch):
        monkeypatch.setattr(tasks, "monotonic", lambda: marks.now)
        marks.seconds = 1.9
        await tasks._migrate_shopify_tokens_to_expiring()
        assert marks.commands == 3  # the question and two marks: 5.7 s

        marks.seconds = 0.1  # the next run asks again
        await tasks._migrate_shopify_tokens_to_expiring()
        assert marks.commands == 3 + 1 + 2 + 3  # the question, two old marks taken away, three set
        assert marks.closed

    async def test_an_exchange_that_is_lost_has_its_place_in_front_again(
        self, tasks, marks, db, tables, network, monkeypatch
    ):
        """BUG-808: it kept the mark of a day before. Shopify may have ended the old token, and only the same
        exchange sent again gets the new pair."""
        rows = [await add(db, tables, **non_expiring(store_url=f"shop-{index}.myshopify.com")) for index in range(3)]
        first, *others = [token_url(row.store_url) for row in sorted(rows, key=lambda row: row.id)]
        network.answer("POST", first, httpx.Response(402))
        for url in others:
            network.answer("POST", url, httpx.Response(503))

        async def order():
            network.requests.clear()
            await tasks._migrate_shopify_tokens_to_expiring()
            return list(dict.fromkeys(url for _, url in network.sent))

        assert await order() == [first, *others]  # frozen: set aside
        network.answer("POST", first, httpx.Response(503))
        assert await order() == [*others, first]  # its turn comes last, and its answer is lost
        assert await order() == [first, *others]

    async def test_which_outcomes_are_set_aside(self, tasks, marks, db, tables, monkeypatch):
        outcomes = ["dead", "refused", "declined", "undecryptable", "contested", "superseded", "skipped"]
        others = ["migrated", "failed"]
        token_manager = importlib.import_module("services.integration.token_manager")
        rows = [
            await add(db, tables, **non_expiring(store_url=f"shop-{index}.myshopify.com"))
            for index in range(len(outcomes + others))
        ]
        by_id = dict(zip([row.id for row in rows], outcomes + others, strict=True))

        async def migrate(_session, integration_id):
            return SimpleNamespace(outcome=by_id[integration_id])

        monkeypatch.setattr(token_manager, "migrate_integration_token", migrate)
        await tasks._migrate_shopify_tokens_to_expiring()

        assert sorted(marks.values.values()) == sorted(outcomes)
        for integration_id, outcome in by_id.items():
            assert (f"shopify:token_migration:set_aside:{integration_id}" in marks.values) == (outcome in outcomes)

    @pytest.mark.parametrize("cause", ["invalid_client", "no_secret"])
    async def test_a_run_stops_when_the_apps_credentials_are_refused(
        self, tasks, shopify, db, tables, network, monkeypatch, cause
    ):
        if cause == "no_secret":
            monkeypatch.setattr(shopify.module.settings, "SHOPIFY_CLIENT_SECRET", None)
        for index in range(5):
            shop = f"shop-{index}.myshopify.com"
            network.answer("POST", token_url(shop), httpx.Response(401, json={"error": "invalid_client"}))
            await add(db, tables, **non_expiring(store_url=shop))

        report = await tasks._migrate_shopify_tokens_to_expiring()

        assert report == {"candidates": 5, "refused": 3, "stopped": "refused"}
        assert len(network.requests) == (3 if cause == "invalid_client" else 0)

    async def test_dead_tokens_do_not_stop_the_run(self, tasks, db, tables, network, monkeypatch, caplog):
        # BUG-823 (2026-12-23): Shopify's answers were HTML pages, so each dead token counted as
        # the app's credentials being refused. Three stopped every run before the stores after
        # them, and a dead token stays a candidate. Nor is a row of them Shopify being down.
        monkeypatch.setattr(tasks, "MAX_FAILED_TOKEN_MIGRATIONS_IN_A_ROW", 2)
        rows = [await add(db, tables, **non_expiring(store_url=f"shop-{index}.myshopify.com")) for index in range(5)]
        *dead, last = sorted(rows, key=lambda row: row.id)
        assert len(dead) > tasks.MAX_REFUSED_TOKEN_MIGRATIONS
        for row in dead:
            answer = httpx.Response(400, json={"error": "invalid_subject_token"})
            network.answer("POST", token_url(row.store_url), answer)
        network.answer("POST", token_url(last.store_url), pair_answer())

        report = await tasks._migrate_shopify_tokens_to_expiring()

        assert report == {"candidates": 5, "dead": 4, "migrated": 1}
        # Another app's id and secret would be refused in the same words, for every store.
        assert caplog.text.count("SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET may be another app's") == 4

    async def test_shops_that_decline_do_not_stop_the_run(self, tasks, db, tables, network, monkeypatch):
        # 2026-12-16 (review of 2026-12-15): frozen, closed or locked shops at the head of
        # the id order counted as Shopify being down and stopped every run before the rest.
        monkeypatch.setattr(tasks, "MAX_FAILED_TOKEN_MIGRATIONS_IN_A_ROW", 2)
        rows = [await add(db, tables, **non_expiring(store_url=f"shop-{index}.myshopify.com")) for index in range(4)]
        answers = [
            httpx.Response(402, text="frozen"),
            httpx.Response(404, text="gone"),
            httpx.Response(423, text="locked"),
        ]
        for row, answer in zip(sorted(rows, key=lambda row: row.id), [*answers, pair_answer()], strict=True):
            network.answer("POST", token_url(row.store_url), answer)

        report = await tasks._migrate_shopify_tokens_to_expiring()

        assert report == {"candidates": 4, "declined": 3, "migrated": 1}
        assert len(network.requests) == 4  # a declined exchange is not sent again

    async def test_a_run_stops_when_shopify_cannot_be_reached(self, tasks, db, tables, network, monkeypatch):
        monkeypatch.setattr(tasks, "MAX_FAILED_TOKEN_MIGRATIONS_IN_A_ROW", 2)
        for index in range(4):
            shop = f"shop-{index}.myshopify.com"
            network.answer("POST", token_url(shop), httpx.Response(503, text="busy"))
            await add(db, tables, **non_expiring(store_url=shop))

        report = await tasks._migrate_shopify_tokens_to_expiring()

        assert report == {"candidates": 4, "failed": 2, "stopped": "failed"}
        assert len(network.requests) == 4  # two migrations, each sent twice

    async def test_an_unclaimed_install_is_not_a_candidate(self, tasks, db, tables, network, session_factory):
        # BUG-811 (2026-12-21): its exchange retired the pair of the merchant's integration.
        # The integration that claims it is migrated instead.
        unclaimed_shop = "unclaimed.myshopify.com"
        network.answer("POST", TOKEN_URL, pair_answer())
        network.answer("POST", token_url(unclaimed_shop), pair_answer())
        await add(db, tables, **non_expiring())
        unclaimed = await add(db, tables, **non_expiring(user_id=None, store_url=unclaimed_shop))

        report = await tasks._migrate_shopify_tokens_to_expiring()

        assert report == {"candidates": 1, "migrated": 1}
        assert network.sent == [("POST", TOKEN_URL)]
        assert holds(await reload(session_factory, tables, unclaimed.id), OLD_ACCESS, None)

    async def test_the_health_poll_leaves_an_integration_whose_token_was_taken_out_of_use(
        self, tasks, db, tables, network, session_factory
    ):
        # Its placeholder was taken for an unreadable token every 30 minutes, which replaced
        # the reconnect message and logged a decryption failure each time.
        row = await add(
            db,
            tables,
            **non_expiring(
                access_token_encrypted=b"revoked",
                status=tables.IntegrationStatus.ERROR,
                error_message="CREDENTIALS_INVALID_RECONNECT_REQUIRED",
                last_sync_at=datetime.now(UTC) - timedelta(days=1),  # past the poll's grace period
            ),
        )
        before = await reload(session_factory, tables, row.id)

        await tasks._check_all_integration_health()

        stored = await reload(session_factory, tables, row.id)
        assert (stored.status, stored.error_message, stored.updated_at) == (
            before.status,
            before.error_message,
            before.updated_at,
        )
        assert network.requests == []

    async def test_shops_another_account_holds_are_counted_and_the_run_goes_on(
        self, tasks, db, tables, network, session_factory
    ):
        network.answer("POST", TOKEN_URL, pair_answer())
        contested, superseded = "contested.myshopify.com", "superseded.myshopify.com"
        await add(db, tables, **non_expiring())
        await add(db, tables, **non_expiring(store_url=contested))
        await add(db, tables, **non_expiring(user_id=uuid4(), store_url=contested))
        await add(db, tables, **non_expiring(store_url=superseded))
        await add(
            db,
            tables,
            user_id=uuid4(),
            store_url=superseded,
            token_expires_at=datetime.now(UTC) + timedelta(minutes=40),
        )

        report = await tasks._migrate_shopify_tokens_to_expiring()

        assert report == {"candidates": 4, "migrated": 1, "contested": 2, "superseded": 1}
        assert network.sent == [("POST", TOKEN_URL)]


# ---------------------------------------------------------------------------
# Callers: a refresh that failed for now is not a reconnect
# ---------------------------------------------------------------------------


class TestCallers:
    @pytest.fixture
    def tasks(self, session_factory, monkeypatch):
        module = importlib.import_module("workers.tasks.sync_verification_tasks")
        monkeypatch.setattr(module, "get_task_session_maker", lambda: session_factory)
        return module

    @pytest.mark.parametrize("status", ["active", "error"])
    async def test_the_health_poll_keeps_the_status_when_a_refresh_fails_for_now(
        self, tasks, db, tables, network, session_factory, status
    ):
        network.answer("POST", TOKEN_URL, httpx.Response(503, text="busy"))
        row = await add(
            db,
            tables,
            status=tables.IntegrationStatus(status),
            error_message="earlier" if status == "error" else None,
            last_sync_at=datetime.now(UTC) - timedelta(days=1),
            token_expires_at=datetime.now(UTC) - timedelta(minutes=1),
        )

        report = await tasks._check_all_integration_health()

        assert [detail["result"] for detail in report["details"]] == ["refresh_unavailable"]
        stored = await reload(session_factory, tables, row.id)
        assert stored.status == tables.IntegrationStatus(status)
        assert stored.error_message == ("earlier" if status == "error" else None)

    async def test_the_health_poll_asks_for_a_reconnect_when_the_refresh_token_is_dead(
        self, tasks, db, tables, network, session_factory, caplog
    ):
        # BUG-823 (2026-12-23): read from an HTML page, the refusal counted as one for now, and
        # the integration stayed ACTIVE without a word to its merchant.
        refusal = {"error": "invalid_grant", "error_description": "This request requires an active refresh_token"}
        network.answer("POST", TOKEN_URL, httpx.Response(401, json=refusal))
        row = await add(
            db,
            tables,
            last_sync_at=datetime.now(UTC) - timedelta(days=1),
            token_expires_at=datetime.now(UTC) - timedelta(minutes=1),
        )

        await tasks._check_all_integration_health()

        stored = await reload(session_factory, tables, row.id)
        assert stored.status == tables.IntegrationStatus.ERROR
        assert "reconnect" in stored.error_message.lower()
        assert "SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET may be another app's" in caplog.text

    async def test_the_health_poll_takes_the_reconnect_request_back_when_the_refresh_works_again(
        self, tasks, db, tables, network, session_factory
    ):
        # BUG-823 (2026-12-23): with another app's id and secret every refresh token reads as dead.
        # Once they are put right the next poll repairs the stores, without their merchants.
        network.answer("POST", TOKEN_URL, httpx.Response(401, json={"error": "invalid_grant"}))
        row = await add(
            db,
            tables,
            last_sync_at=datetime.now(UTC) - timedelta(days=1),
            token_expires_at=datetime.now(UTC) - timedelta(minutes=1),
        )
        await tasks._check_all_integration_health()
        assert (await reload(session_factory, tables, row.id)).status == tables.IntegrationStatus.ERROR
        network.answer("POST", TOKEN_URL, pair_answer())
        shop_answer = httpx.Response(200, json={"data": {"shop": {"name": "My Store"}}})
        network.answer("POST", f"https://{SHOP}/admin/api/2025-10/graphql.json", shop_answer)

        report = await tasks._check_all_integration_health()

        assert report["recovered"] == 1
        stored = await reload(session_factory, tables, row.id)
        assert (stored.status, stored.error_message) == (tables.IntegrationStatus.ACTIVE, None)
        assert holds(stored, NEW_ACCESS, NEW_REFRESH)

    async def test_the_manual_health_check_keeps_the_status_when_a_refresh_fails_for_now(
        self, make_app, routes, db, tables, network, session_factory
    ):
        network.answer("POST", TOKEN_URL, httpx.Response(503, text="busy"))
        row = await add(db, tables, user_id=OWNER, token_expires_at=datetime.now(UTC) - timedelta(minutes=1))
        client = make_app(routes.operations, session=session_factory, user=SimpleNamespace(id=OWNER))

        response = await client.get(f"/api/v1/integrations/{row.id}/health")

        assert response.status_code == 200, response.text
        assert response.json()["status"] == "unhealthy"
        stored = await reload(session_factory, tables, row.id)
        assert (stored.status, stored.error_message) == (tables.IntegrationStatus.ACTIVE, None)
        assert network.sent == [("POST", TOKEN_URL)] * 2

    @staticmethod
    async def link_three_products(db, tables, integration):
        products = [
            tables.Product(user_id=OWNER, name=f"Product {index}", current_price=Decimal("10.00")) for index in range(3)
        ]
        db.add_all(products)
        await db.commit()
        db.add_all(
            tables.ProductIntegrationLink(
                product_id=product.id, integration_id=integration.id, external_product_id=str(index)
            )
            for index, product in enumerate(products)
        )
        await db.commit()

    async def test_the_price_verification_asks_for_a_token_once_per_integration(
        self, tasks, db, tables, network, session_factory
    ):
        # 2026-12-15: one refresh per product link, each under the shop's lock.
        network.answer("POST", TOKEN_URL, httpx.Response(503, text="busy"))
        row = await add(db, tables, user_id=OWNER, token_expires_at=datetime.now(UTC) - timedelta(minutes=1))
        await self.link_three_products(db, tables, row)

        report = await tasks._verify_all_price_syncs()

        assert (report["checked"], report["errors"]) == (3, 3)
        assert len(network.requests) == 2  # one refresh, sent twice at most
        assert {detail["error"].split(":")[0] for detail in report["error_details"]} == {
            "Store token could not be refreshed yet"
        }

    async def test_the_price_verification_does_not_resend_a_failed_refresh_while_the_token_lasts(
        self, tasks, db, tables, network, session_factory
    ):
        # 2026-12-16 (review of 2026-12-15): with minutes left, the failed refresh handed
        # back the token it had and nothing was remembered, so each link sent it again.
        graphql_url = f"https://{SHOP}/admin/api/2025-10/graphql.json"
        network.answer("POST", TOKEN_URL, httpx.Response(503, text="busy"))
        network.answer("POST", graphql_url, httpx.Response(200, json={"data": {"product": None}}))
        row = await add(db, tables, user_id=OWNER)  # 2 minutes left
        await self.link_three_products(db, tables, row)

        report = await tasks._verify_all_price_syncs()

        assert report["checked"] == 3
        assert network.sent.count(("POST", graphql_url)) == 3  # each link read with the token it had
        assert network.sent.count(("POST", TOKEN_URL)) == 2  # one refresh, sent twice at most
        assert (await reload(session_factory, tables, row.id)).status == tables.IntegrationStatus.ACTIVE


# ---------------------------------------------------------------------------
# Celery's soft time limit (BUG-819)
# ---------------------------------------------------------------------------


class TestSoftTimeLimit:
    """
    BUG-819 (2026-12-21). Celery's soft time limit is an Exception (billiard). When it
    landed while the token code ran, a broad except took it for an unreadable answer or an
    unusable token, and the task went on until the hard limit killed it, without its
    failure handlers. (Since 2026-12-23 run_async makes a cancellation of it wherever it
    lands: workers/event_loop.py. Raised here by a stand-in, it is still let through.)
    """

    @pytest.fixture
    def tasks(self, session_factory, monkeypatch, marks):
        module = importlib.import_module("workers.tasks.sync_verification_tasks")
        monkeypatch.setattr(module, "get_task_session_maker", lambda: session_factory)
        return module

    @pytest.mark.parametrize("grant", ["code", "refresh", "migration"])
    async def test_a_token_request_raises_it(self, shopify, network, grant):
        network.answer("POST", TOKEN_URL, SoftTimeLimitExceeded())
        requests = {
            "code": lambda: shopify.service.exchange_oauth_code(SHOP, "the-code", "https://cb.test/callback"),
            "refresh": lambda: shopify.service.refresh_access_token(SHOP, OLD_REFRESH),
            "migration": lambda: shopify.service.migrate_to_expiring_token(SHOP, OLD_ACCESS),
        }

        with pytest.raises(SoftTimeLimitExceeded):
            await requests[grant]()
        assert len(network.requests) == 1

    async def test_reading_an_error_answer_raises_it(self, shopify):
        def json():
            raise SoftTimeLimitExceeded()

        with pytest.raises(SoftTimeLimitExceeded):
            shopify.module._oauth_error_code(SimpleNamespace(json=json))

    @pytest.mark.parametrize("raised", [SoftTimeLimitExceeded, ValueError])
    async def test_the_migration_raises_it_from_the_decryption(
        self, tm, db, tables, network, session_factory, monkeypatch, raised
    ):
        network.answer("POST", TOKEN_URL, pair_answer())
        row = await add(db, tables, **non_expiring())

        def decrypt(_ciphertext):
            raise raised()

        monkeypatch.setattr(tm, "_decrypt", decrypt)
        async with session_factory() as session:
            if raised is SoftTimeLimitExceeded:
                with pytest.raises(SoftTimeLimitExceeded):
                    await tm.migrate_integration_token(session, row.id)
            else:
                assert (await tm.migrate_integration_token(session, row.id)).outcome == "undecryptable"

        assert network.requests == []
        assert holds(await reload(session_factory, tables, row.id), OLD_ACCESS, None)

    async def test_the_migration_raises_it_from_the_exchange(self, tm, db, tables, network, session_factory):
        network.answer("POST", TOKEN_URL, SoftTimeLimitExceeded())
        row = await add(db, tables, **non_expiring())

        with pytest.raises(SoftTimeLimitExceeded):
            async with session_factory() as session:
                await tm.migrate_integration_token(session, row.id)

        assert holds(await reload(session_factory, tables, row.id), OLD_ACCESS, None)

    # What the coroutine gets is a cancellation (workers/event_loop.py, 2026-12-23).
    @pytest.mark.parametrize("raised", [SoftTimeLimitExceeded, asyncio.CancelledError])
    async def test_the_migration_task_stops_at_it(
        self, tasks, db, tables, network, session_factory, monkeypatch, raised
    ):
        rows = [await add(db, tables, **non_expiring(store_url=f"shop-{index}.myshopify.com")) for index in range(3)]
        first, second, third = sorted(rows, key=lambda row: row.id)
        network.answer("POST", token_url(first.store_url), pair_answer())
        network.answer("POST", token_url(second.store_url), raised())
        network.answer("POST", token_url(third.store_url), pair_answer())
        logger = MagicMock()
        monkeypatch.setattr(tasks, "logger", logger)  # structlog's: caplog does not see it

        with pytest.raises(raised):
            await tasks._migrate_shopify_tokens_to_expiring()

        assert network.sent == [("POST", token_url(first.store_url)), ("POST", token_url(second.store_url))]
        assert holds(await reload(session_factory, tables, first.id), NEW_ACCESS, NEW_REFRESH)
        for untouched in (second, third):
            assert holds(await reload(session_factory, tables, untouched.id), OLD_ACCESS, None)
        message, counts, left = logger.warning.call_args.args
        assert "time limit" in message
        assert (counts, left) == ({"migrated": 1}, 2)

    @pytest.mark.parametrize("where", ["token", "health_check"])
    async def test_the_health_poll_stops_at_it_without_setting_error(
        self, tasks, db, tables, network, session_factory, where
    ):
        # Taken for an unusable token, it set ERROR: "Stored credentials are invalid".
        if where == "token":
            network.answer("POST", TOKEN_URL, SoftTimeLimitExceeded())
            left = timedelta(minutes=-1)
        else:
            network.answer("POST", f"https://{SHOP}/admin/api/2025-10/graphql.json", SoftTimeLimitExceeded())
            left = timedelta(hours=1)
        row = await add(
            db,
            tables,
            user_id=OWNER,
            last_sync_at=datetime.now(UTC) - timedelta(days=1),
            token_expires_at=datetime.now(UTC) + left,
        )

        with pytest.raises(SoftTimeLimitExceeded):
            await tasks._check_all_integration_health()

        stored = await reload(session_factory, tables, row.id)
        assert (stored.status, stored.error_message) == (tables.IntegrationStatus.ACTIVE, None)
        assert len(network.requests) == 1

    async def test_the_price_verification_stops_at_it(self, tasks, db, tables, network, session_factory):
        network.answer("POST", TOKEN_URL, SoftTimeLimitExceeded())
        row = await add(db, tables, user_id=OWNER, token_expires_at=datetime.now(UTC) - timedelta(minutes=1))
        await TestCallers.link_three_products(db, tables, row)

        with pytest.raises(SoftTimeLimitExceeded):
            await tasks._verify_all_price_syncs()

        assert network.sent == [("POST", TOKEN_URL)]

    async def test_the_price_auto_fix_stops_at_it(self, tasks, db, tables, network, session_factory, monkeypatch):
        network.answer("POST", TOKEN_URL, SoftTimeLimitExceeded())
        row = await add(db, tables, user_id=OWNER, token_expires_at=datetime.now(UTC) - timedelta(minutes=1))
        await TestCallers.link_three_products(db, tables, row)
        async with session_factory() as session:
            links = (await session.execute(select(tables.ProductIntegrationLink))).scalars().all()
            mismatches = [{"product_id": str(link.product_id), "link_id": str(link.id)} for link in links]

        async def verification():
            return {"mismatches": mismatches}

        monkeypatch.setattr(tasks, "_verify_all_price_syncs", verification)

        with pytest.raises(SoftTimeLimitExceeded):
            await tasks._auto_fix_price_mismatches(dry_run=False)

        assert network.sent == [("POST", TOKEN_URL)]
