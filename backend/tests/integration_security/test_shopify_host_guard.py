"""
No request that carries the Shopify client secret or a merchant's access token may be
addressed to a host that is not <name>.myshopify.com.

integrations.store_url is typed by a user (POST /oauth/init) and used for every later
call. ShopifyService._get_shop_domain() used to pass any value containing a dot through
unchanged, and product_sync_service.py had its own copy of that rule.

For each code path the tests ask two things of a store URL that is not a shop:
nothing is sent (the `network` fixture fails the test on any request), and the caller
gets the failure it already knows how to handle instead of an exception: a result
object, False, None, a 4xx. The same calls with a real shop URL are the positive
control: they do reach the shop host, and only that host.
"""

import importlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from sqlmodel import select

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
TOKEN_URL = f"https://{SHOP}/admin/oauth/access_token"
TOKEN = "shpat_the_merchants_access_token"
NOT_A_SHOP = "Store URL is not a Shopify shop domain (expected <store>.myshopify.com)"
# Text only the remote side could have produced; it must not come back to the caller.
REMOTE_TEXT = "REMOTE-qx9k-<script>-internal-10.0.0.5"

# Values that could be in integrations.store_url and are not Shopify shops.
BAD_STORE_URLS = [
    "attacker.example",
    "https://attacker.example",
    "shop.example.com",  # a custom storefront domain
    "my-store.myshopify.com.attacker.example",
    "https://my-store.myshopify.com@attacker.example",
    "attacker.example/#.myshopify.com",
    "attacker.example?x=.myshopify.com",
    "my-store.myshopify.com:8443",
    "169.254.169.254",
    "http://localhost:8000",
]
GOOD_STORE_URLS = [SHOP, f"https://{SHOP}", f"https://{SHOP}/", "my-store", "My-Store.MyShopify.com"]


def graphql(data: dict):
    return lambda _request: httpx.Response(200, json={"data": data})


@pytest.fixture
def shopify():
    """The real Shopify service module (and its neighbours), imported fresh for this file."""
    return SimpleNamespace(
        service=importlib.import_module("services.integration.shopify_service"),
        schemas=importlib.import_module("services.integration.schemas"),
        exceptions=importlib.import_module("services.integration.exceptions"),
        http_client=importlib.import_module("services.integration.http_client"),
        auth=importlib.import_module("services.integration.shopify_auth"),
    )


@pytest.fixture
def svc(shopify, network):
    return shopify.service.ShopifyService()


# ---------------------------------------------------------------------------
# ShopifyService: the helper itself
# ---------------------------------------------------------------------------


class TestShopDomainHelper:
    @pytest.mark.parametrize("store_url", GOOD_STORE_URLS)
    def test_a_shop_in_any_stored_form_gives_the_shop_host(self, svc, store_url):
        assert svc._get_shop_domain(store_url) == SHOP
        assert svc._graphql_url(store_url) == GRAPHQL_URL

    @pytest.mark.parametrize("store_url", BAD_STORE_URLS)
    def test_anything_else_raises(self, svc, shopify, store_url):
        with pytest.raises(shopify.auth.InvalidShopDomainError):
            svc._get_shop_domain(store_url)

    @pytest.mark.parametrize("store_url", BAD_STORE_URLS)
    def test_the_url_builder_checks_for_itself(self, svc, store_url):
        """_graphql() is handed a shop_domain by its caller; the URL builder does not take the caller's word."""
        with pytest.raises(ValueError, match="not a Shopify shop domain"):
            svc._graphql_url(store_url)

    @pytest.mark.parametrize("store_url", BAD_STORE_URLS)
    def test_generate_oauth_url_raises(self, svc, shopify, store_url):
        with pytest.raises(shopify.auth.InvalidShopDomainError):
            svc.generate_oauth_url(store_url, "state", "https://api.actualprice.test/callback")

    def test_generate_oauth_url_for_a_shop(self, svc):
        url = svc.generate_oauth_url(f"https://{SHOP}", "state-1", "https://api.actualprice.test/callback")

        assert url.startswith("https://admin.shopify.com/store/my-store/oauth/authorize?")


# ---------------------------------------------------------------------------
# ShopifyService: every method that talks to the store
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("store_url", BAD_STORE_URLS)
class TestNotAShopSendsNothing:
    """Each call returns its ordinary failure. The `network` fixture fails the test if a request is made."""

    @pytest.fixture(autouse=True)
    def _nothing_was_sent(self, network):
        yield
        assert network.requests == []
        assert network.lookups == []

    async def test_exchange_oauth_code(self, svc, store_url):
        result = await svc.exchange_oauth_code(store_url, "an-authorization-code", "https://api.actualprice.test/cb")

        assert (result.success, result.error, result.access_token) == (False, "invalid_shop_domain", None)

    async def test_validate_token_or_raise(self, svc, shopify, store_url):
        """The typed error its callers already turn into status=ERROR plus a reconnect prompt."""
        with pytest.raises(shopify.exceptions.CredentialsInvalidError) as refused:
            await svc.validate_token_or_raise(store_url, TOKEN, integration_id="integration-1")

        assert TOKEN not in str(refused.value)

    async def test_verify_credentials(self, svc, store_url):
        assert await svc.verify_credentials(store_url, TOKEN) is False

    async def test_health_check(self, svc, shopify, store_url):
        assert await svc.health_check(store_url, TOKEN) == shopify.schemas.ConnectionStatus.UNHEALTHY

    async def test_fetch_products(self, svc, store_url):
        result = await svc.fetch_products(store_url=store_url, access_token=TOKEN, cursor=None, limit=50)

        assert (result.success, result.error, result.products) == (False, NOT_A_SHOP, None)

    async def test_fetch_product_cursors(self, svc, store_url):
        """
        The error every other failure to list the pages raises (BUG-467 follow-up), not [None]:
        that read as one page of a store that has products, and callers then failed later in
        fetch_products (the sync orchestrator stops earlier, at validate_token_or_raise, for a
        URL that is not a shop).
        """
        error_class = importlib.import_module("services.integration.shopify_products").ProductCursorEnumerationError

        with pytest.raises(error_class) as refused:
            await svc.fetch_product_cursors(store_url=store_url, access_token=TOKEN, page_size=100)

        assert str(refused.value) == f"Shopify product pages could not be listed (page 1): {NOT_A_SHOP}"
        assert (refused.value.reason, refused.value.pages_read) == (error_class.REQUEST_FAILED, 0)
        assert TOKEN not in str(refused.value)

    async def test_fetch_single_product(self, svc, store_url):
        assert await svc.fetch_single_product(store_url, TOKEN, "123") is None

    async def test_fetch_single_product_for_a_caller_that_has_to_know(self, svc, shopify, store_url):
        """None says that the shop does not have the product: no link is made by hand then (BUG-674)."""
        with pytest.raises(shopify.exceptions.ProductFetchError):
            await svc.fetch_single_product(store_url, TOKEN, "123", raise_on_failure=True)

    async def test_update_price(self, svc, shopify, store_url):
        request = shopify.schemas.PriceUpdateRequest(external_product_id="123", new_price=19.99)

        response = await svc.update_price(store_url=store_url, access_token=TOKEN, request=request)

        assert response.result == shopify.schemas.PriceUpdateResult.FAILED
        assert (response.external_product_id, response.error) == ("123", NOT_A_SHOP)

    async def test_bulk_update_prices(self, svc, shopify, store_url, monkeypatch):
        base = importlib.import_module("services.integration.base")
        monkeypatch.setattr(base.asyncio, "sleep", AsyncMock())  # the 0.1 s pause between items
        requests = [shopify.schemas.PriceUpdateRequest(external_product_id=str(n), new_price=5.0) for n in (1, 2)]

        responses = await svc.bulk_update_prices(store_url, TOKEN, requests)

        assert [r.result for r in responses] == [shopify.schemas.PriceUpdateResult.FAILED] * 2

    async def test_fetch_product_sales_data(self, svc, store_url):
        assert await svc.fetch_product_sales_data(store_url, TOKEN, "123", "2026-01-01", "2026-01-31") is None

    async def test_register_webhooks(self, svc, store_url):
        results = await svc.register_webhooks(
            store_url, TOKEN, "https://api.actualprice.test/api/v1/webhooks/shopify/1"
        )

        assert [(r.success, r.error) for r in results] == [(False, NOT_A_SHOP)] * len(svc.WEBHOOK_TOPICS)
        assert [r.topic for r in results] == svc.WEBHOOK_TOPICS

    async def test_unregister_webhooks(self, svc, store_url):
        assert await svc.unregister_webhooks(store_url, TOKEN, ["1", "2"]) is False

    async def test_graphql_called_directly_with_the_bad_host(self, svc, shopify, store_url):
        """Even a caller that skips _get_shop_domain() and hands _graphql() a host cannot reach it."""
        async with shopify.http_client.RetryableClient(store_url, "shopify") as rc:
            with pytest.raises(ValueError, match="not a Shopify shop domain"):
                await svc._graphql(rc, store_url, TOKEN, "{ shop { id } }")


class TestAShopIsStillReached:
    """Positive control: the guard does not get in the way of a real shop, and the token goes to its host only."""

    @pytest.mark.parametrize("store_url", GOOD_STORE_URLS)
    async def test_health_check(self, svc, shopify, network, store_url):
        network.answer("POST", GRAPHQL_URL, graphql({"shop": {"name": "My Store"}}))

        assert await svc.health_check(store_url, TOKEN) == shopify.schemas.ConnectionStatus.HEALTHY
        assert network.sent == [("POST", GRAPHQL_URL)]
        assert network.requests[0].headers["X-Shopify-Access-Token"] == TOKEN

    async def test_exchange_validate_fetch_and_webhooks(self, svc, network):
        network.answer("POST", TOKEN_URL, httpx.Response(200, json={"access_token": TOKEN, "scope": "read_products"}))
        network.answer(
            "POST",
            GRAPHQL_URL,
            graphql(
                {
                    "shop": {"id": "gid://shopify/Shop/1"},
                    "products": {"edges": [], "pageInfo": {"hasNextPage": False}},
                    # Shopify answers with the subscription's GID (BUG-490: the id is checked now).
                    "webhookSubscriptionDelete": {
                        "deletedWebhookSubscriptionId": "gid://shopify/WebhookSubscription/1",
                        "userErrors": [],
                    },
                }
            ),
        )

        exchanged = await svc.exchange_oauth_code(SHOP, "code", "https://api.actualprice.test/cb")
        await svc.validate_token_or_raise(SHOP, TOKEN)
        fetched = await svc.fetch_products(SHOP, TOKEN)
        cursors = await svc.fetch_product_cursors(SHOP, TOKEN)
        unregistered = await svc.unregister_webhooks(SHOP, TOKEN, ["1"])

        assert (exchanged.success, exchanged.access_token) == (True, TOKEN)
        assert (fetched.success, fetched.products, cursors, unregistered) == (True, [], [None], True)
        assert {url for _method, url in network.sent} == {TOKEN_URL, GRAPHQL_URL}
        assert {request.url.host for request in network.requests} == {SHOP}


# ---------------------------------------------------------------------------
# RetryableClient: the last check before a Shopify request leaves
# ---------------------------------------------------------------------------


class TestRetryableClientShopifyRequests:
    @pytest.mark.parametrize(
        "url",
        [
            "https://attacker.example/admin/api/2025-10/graphql.json",
            f"http://{SHOP}/admin/api/2025-10/graphql.json",  # plain http: the token would travel in clear
            f"https://{SHOP}:8443/admin/api/2025-10/graphql.json",
            f"https://user:pw@{SHOP}/admin/api/2025-10/graphql.json",
            f"https://{SHOP}.attacker.example/admin/api/2025-10/graphql.json",
            f"https://attacker.example/{SHOP}/admin/api/2025-10/graphql.json",
            f"https://attacker.example#@{SHOP}/admin/api/2025-10/graphql.json",
            f"https://attacker.example\\@{SHOP}/admin/api/2025-10/graphql.json",
            f"https://{SHOP}",  # no path: nothing separates the host from what follows
            f"https://{SHOP}?x=/",
            f"HTTPS://{SHOP}/admin",
            f"//{SHOP}/admin",
            "/admin/api/2025-10/graphql.json",
            "",
        ],
    )
    @pytest.mark.parametrize("method", ["get", "post", "put", "delete"])
    async def test_request_to_anything_but_a_shop_host_is_not_sent(self, shopify, network, url, method):
        async with shopify.http_client.RetryableClient(SHOP, "shopify") as rc:
            with pytest.raises(shopify.http_client.StoreUrlNotAllowedError) as refused:
                await getattr(rc, method)(url, headers={"X-Shopify-Access-Token": TOKEN})

        assert isinstance(refused.value, ValueError)
        assert str(refused.value) == "Store URL is not allowed"
        assert network.requests == []

    async def test_request_to_a_shop_host_is_sent(self, shopify, network):
        network.answer("POST", GRAPHQL_URL, graphql({}))

        async with shopify.http_client.RetryableClient(SHOP, "shopify") as rc:
            response = await rc.post(GRAPHQL_URL, headers={"X-Shopify-Access-Token": TOKEN}, json={"query": "{}"})

        assert response.status_code == 200
        assert network.sent == [("POST", GRAPHQL_URL)]

    async def test_refused_requests_do_not_open_the_stores_circuit_breaker(self, shopify, network):
        """Five failures open the breaker. A refused URL says nothing about the store's health."""
        network.answer("POST", GRAPHQL_URL, graphql({}))

        async with shopify.http_client.RetryableClient(SHOP, "shopify") as rc:
            for _ in range(6):
                with pytest.raises(shopify.http_client.StoreUrlNotAllowedError):
                    await rc.post("https://attacker.example/x")
            response = await rc.post(GRAPHQL_URL, json={"query": "{}"})

        assert response.status_code == 200


# ---------------------------------------------------------------------------
# The second URL builder: ProductSyncService._push_to_shopify
# ---------------------------------------------------------------------------


class TestProductPushToShopify:
    NOTHING_FOUND = {"nodes": [], "pageInfo": {"hasNextPage": False, "endCursor": None}}  # no item with the SKU

    @pytest.fixture
    def push(self, network, monkeypatch):
        module = importlib.import_module("services.integration.product_sync_service")
        self.decrypt = MagicMock(return_value=TOKEN)
        monkeypatch.setattr(module, "decrypt_token", self.decrypt)
        product = SimpleNamespace(
            id=uuid4(),
            name="Widget",
            description="A widget",
            category="Gadgets",
            sku="W-1",
            current_price=19.99,
            is_active=True,
        )

        async def run(store_url):
            integration = SimpleNamespace(id=uuid4(), store_url=store_url, access_token_encrypted=b"ciphertext")
            return await module.ProductSyncService(db=AsyncMock())._push_to_shopify(product, integration)

        return run

    @pytest.mark.parametrize("store_url", BAD_STORE_URLS)
    async def test_not_a_shop_sends_nothing_and_does_not_even_decrypt_the_token(self, push, network, store_url):
        result = await push(store_url)

        assert result == {"success": False, "error": NOT_A_SHOP, "error_code": "INVALID_STORE_URL"}
        assert network.requests == []
        self.decrypt.assert_not_called()

    @pytest.mark.parametrize("store_url", GOOD_STORE_URLS)
    async def test_a_shop_gets_the_product_at_the_same_url_shopify_service_uses(self, push, network, store_url):
        answers = {
            "productVariants": self.NOTHING_FOUND,
            "productCreate": {
                "product": {
                    "id": "gid://shopify/Product/42",
                    "variants": {"edges": [{"node": {"id": "gid://shopify/ProductVariant/7"}}]},
                },
                "userErrors": [],
            },
            "productVariantsBulkUpdate": {
                "productVariants": [{"id": "gid://shopify/ProductVariant/7"}],
                "userErrors": [],
            },
        }

        def shop(request):
            query = json.loads(request.content)["query"]
            [operation] = [name for name in answers if f"{name}(" in query]
            return httpx.Response(200, json={"data": {operation: answers[operation]}})

        network.answer("POST", GRAPHQL_URL, shop)

        result = await push(store_url)

        assert result == {
            "success": True,
            "external_product_id": "42",
            "external_variant_id": "7",
            "platform": "shopify",
        }
        # Asked for its SKU (BUG-667), created, then its default variant priced (BUG-469): every
        # request to ShopifyService's URL.
        assert network.sent == [("POST", GRAPHQL_URL)] * 3
        assert [request.headers["X-Shopify-Access-Token"] for request in network.requests] == [TOKEN] * 3

    async def test_any_other_failure_reports_a_fixed_text(self, push, network):
        """str(exception) used to be the error, and the route returns it to the caller."""

        def shop(request):
            if "productVariants(" in json.loads(request.content)["query"]:
                return httpx.Response(200, json={"data": {"productVariants": self.NOTHING_FOUND}})
            raise RuntimeError(REMOTE_TEXT)

        network.answer("POST", GRAPHQL_URL, shop)

        result = await push(SHOP)

        assert result == {
            "success": False,
            "error": "Could not push the product to Shopify",
            "error_code": "UNKNOWN_ERROR",
        }

    async def test_a_failure_around_the_push_reports_a_fixed_text(self, monkeypatch):
        module = importlib.import_module("services.integration.product_sync_service")
        service = module.ProductSyncService(db=AsyncMock())

        async def fails(*_args, **_kwargs):
            raise RuntimeError(REMOTE_TEXT)

        monkeypatch.setattr(service, "_get_existing_link", fails)
        integration = SimpleNamespace(id=uuid4(), store_url=SHOP, platform=None)

        result = await service.push_product_to_store(SimpleNamespace(id=uuid4()), integration)

        assert result == {
            "success": False,
            "error": "Could not push the product to the store",
            "error_code": "PUSH_FAILED",
        }


# ---------------------------------------------------------------------------
# The billing service: four more callers of the helper
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("store_url", ["attacker.example", "shop.example.com"])
class TestBillingWithAStoreThatIsNotAShop:
    @pytest.fixture
    def billing(self, network, monkeypatch, store_url):
        module = importlib.import_module("services.integration.shopify_billing")
        self.decrypt = MagicMock(return_value=TOKEN)
        monkeypatch.setattr(module, "decrypt_token", self.decrypt)
        # A database without rows: the account has no other store (BUG-825).
        session = AsyncMock()
        session.execute.return_value = MagicMock(**{"scalars.return_value.all.return_value": []})
        service = module.ShopifyBillingService(session=session)
        integration = SimpleNamespace(
            id=uuid4(), user_id=uuid4(), store_url=store_url, access_token_encrypted=b"ciphertext", settings={}
        )
        monkeypatch.setattr(service, "_get_shopify_integration", AsyncMock(return_value=integration))
        self.network = network
        yield service
        assert network.requests == []
        self.decrypt.assert_not_called()

    async def test_create_subscription(self, billing):
        response = await billing.create_subscription("starter", user_id=uuid4())

        assert response.success is False
        assert response.message == "This store is not connected to a Shopify shop domain. Please reconnect your store."

    async def test_verify_subscription(self, billing):
        assert await billing.verify_subscription("123", "whatever.myshopify.com") == (False, None, None)

    async def test_get_subscription_status(self, billing):
        status = await billing.get_subscription_status(user_id=uuid4())

        assert status.has_active_subscription is False

    async def test_cancel_subscription(self, billing):
        response = await billing.cancel_subscription(user_id=uuid4())

        assert response.success is False

    async def test_cancel_subscription_when_a_subscription_is_reported_all_the_same(self, billing, monkeypatch):
        """cancel asks for the status first, which already fails for such a row. Its own check must hold alone."""
        schemas = importlib.import_module("schemas.shopify_billing")
        active = schemas.ShopifyBillingStatusResponse(
            has_active_subscription=True, shopify_subscription_id="gid://shopify/AppSubscription/1"
        )
        # cancel reads the status through _read_subscription_status since BUG-507.
        monkeypatch.setattr(billing, "_read_subscription_status", AsyncMock(return_value=(active, None)))

        response = await billing.cancel_subscription(user_id=uuid4())

        assert response.success is False
        assert response.message == "This store is not connected to a Shopify shop domain. Please reconnect your store."


# ---------------------------------------------------------------------------
# POST /oauth/init: where a store URL enters the database
# ---------------------------------------------------------------------------

INIT = "/api/v1/integrations/oauth/init"


class TestOAuthInit:
    @pytest.mark.parametrize("store_url", BAD_STORE_URLS)
    async def test_shopify_store_url_that_is_not_a_shop_is_refused_and_not_stored(
        self, make_app, routes, network, untouched_db, user_id, store_url
    ):
        client = make_app(routes.oauth, session=untouched_db, user=SimpleNamespace(id=user_id))

        response = await client.post(INIT, json={"platform": "shopify", "store_url": store_url})

        assert response.status_code == 422
        assert "my-store.myshopify.com" in response.text  # says what to enter
        assert untouched_db.used == []
        assert network.requests == []

    @pytest.mark.parametrize("store_url", GOOD_STORE_URLS)
    async def test_shopify_shop_is_accepted_and_stored_as_typed(
        self, make_app, routes, network, session_factory, db, tables, user_id, store_url
    ):
        client = make_app(routes.oauth, session=session_factory, user=SimpleNamespace(id=user_id))

        response = await client.post(INIT, json={"platform": "shopify", "store_url": store_url})

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["authorization_url"].startswith("https://admin.shopify.com/store/my-store/oauth/authorize?")
        [row] = (await db.execute(select(tables.Integration))).scalars().all()
        assert (row.store_url, row.user_id, row.oauth_state) == (store_url.lower().rstrip("/"), user_id, body["state"])
        assert network.requests == []

    async def test_route_refuses_too_if_the_schema_ever_lets_a_value_through(
        self, make_app, routes, network, session_factory, sqlite, user_id, monkeypatch
    ):
        """The service applies the same rule when it builds the authorisation URL: 400, nothing stored."""
        client = make_app(routes.oauth, session=session_factory, user=SimpleNamespace(id=user_id))
        monkeypatch.setattr(
            importlib.import_module("schemas.integration"), "normalize_shop_domain", lambda value: value
        )

        response = await client.post(INIT, json={"platform": "shopify", "store_url": "attacker.example"})

        assert response.status_code == 400
        assert not [s for s in sqlite.statements if s.lstrip().upper().startswith(("INSERT", "UPDATE"))]
        assert network.requests == []


class TestOAuthInitSchema:
    @pytest.fixture
    def schema(self):
        return importlib.import_module("schemas.integration")

    @pytest.mark.parametrize("store_url", BAD_STORE_URLS)
    def test_shopify_requires_a_shop(self, schema, store_url):
        from pydantic import ValidationError

        with pytest.raises(ValidationError, match=r"my-store\.myshopify\.com"):
            schema.OAuthInitRequest(platform="shopify", store_url=store_url)

    def test_value_is_kept_as_typed_so_that_reconnecting_finds_the_existing_row(self, schema):
        request = schema.OAuthInitRequest(platform="shopify", store_url=" HTTPS://My-Store.MyShopify.com/ ")

        assert request.store_url == "https://my-store.myshopify.com"

    def test_woocommerce_store_urls_are_not_held_to_the_shopify_rule(self, schema):
        request = schema.OAuthInitRequest(platform="woocommerce", store_url="https://shop.example.com")

        assert request.store_url == "https://shop.example.com"


# ---------------------------------------------------------------------------
# A row stored before the rule existed
# ---------------------------------------------------------------------------


class TestRowsStoredBeforeTheRule:
    async def test_callback_for_a_connection_started_with_another_host_sends_no_secret(
        self, make_app, routes, network, session_factory, db, tables, signed, settings
    ):
        """
        /oauth/init used to store any store_url with a state. A callback Shopify signed
        for that state exchanged the code with the stored host. Now nothing is sent.

        Changed on 2026-11-30 (work package B2, task B2-B): a state that belongs to
        anything but a Shopify integration of the signed shop is refused (400) before the
        exchange, so such a row is no longer reached at all and stays as it was. It used
        to be set to ERROR with the fixed invalid_shop_domain message after the exchange
        refused to send anything.
        """
        row = tables.Integration(
            user_id=uuid4(),
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url="attacker.example",
            status=tables.IntegrationStatus.DISCONNECTED,
            access_token_encrypted=b"pending",
            oauth_state="state-from-the-old-init",
        )
        db.add(row)
        await db.commit()
        client = make_app(routes.oauth, session=session_factory)
        signed_at = str(int(datetime.now(UTC).timestamp()))  # recent: the callback refuses an old one (BUG-361)
        params = signed({"code": "c0de", "shop": SHOP, "state": "state-from-the-old-init", "timestamp": signed_at})

        response = await client.get("/api/v1/integrations/oauth/callback", params=params)

        assert network.requests == []
        assert response.status_code == 400
        assert response.json() == {"detail": "Invalid OAuth state parameter"}
        await db.refresh(row)
        assert (row.status, row.access_token_encrypted, row.oauth_state) == (
            tables.IntegrationStatus.DISCONNECTED,
            b"pending",
            "state-from-the-old-init",
        )

    async def test_health_poll_marks_the_bad_row_and_carries_on_with_the_others(
        self, network, session_factory, db, tables, monkeypatch
    ):
        """
        The Celery task that checks every ACTIVE and ERROR integration, every 30 minutes,
        in one loop: a row that is not a shop must not end the loop, and must not be sent
        a token.
        """
        tasks = importlib.import_module("workers.tasks.sync_verification_tasks")
        encrypt = importlib.import_module("core.encryption").encrypt_token
        monkeypatch.setattr(tasks, "get_task_session_maker", lambda: session_factory)
        synced = datetime(2026, 1, 1, tzinfo=UTC)  # past the grace period for new connections

        def integration(store_url):
            return tables.Integration(
                user_id=uuid4(),
                platform=tables.EcommercePlatform.SHOPIFY,
                store_url=store_url,
                status=tables.IntegrationStatus.ACTIVE,
                access_token_encrypted=encrypt(TOKEN),
                last_sync_at=synced,
                settings={"store_currency": "USD"},  # else the check asks for it too
            )

        bad_first, good, bad_last = integration("attacker.example"), integration(SHOP), integration("10.0.0.5:8443")
        db.add_all([bad_first, good, bad_last])
        await db.commit()
        network.answer("POST", GRAPHQL_URL, graphql({"shop": {"name": "My Store"}}))

        results = await tasks._check_all_integration_health()

        assert (results["checked"], results["healthy"], results["unhealthy"], results["errors"]) == (3, 1, 2, 0)
        assert network.sent == [("POST", GRAPHQL_URL)]  # the token went to the one real shop only
        for row in (bad_first, good, bad_last):
            await db.refresh(row)
        assert [row.status for row in (bad_first, good, bad_last)] == [
            tables.IntegrationStatus.ERROR,
            tables.IntegrationStatus.ACTIVE,
            tables.IntegrationStatus.ERROR,
        ]
        assert bad_first.error_message == "Could not reach the store. Check the store URL."
