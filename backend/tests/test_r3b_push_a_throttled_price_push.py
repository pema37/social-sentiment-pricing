"""
push-a (round 3b, 2026-12-16): a price update Shopify throttles, and the texts of a failed one.

  a  ShopifyPricingMixin.update_price reported a THROTTLED mutation (Shopify's rate limit, a
     GraphQL error with HTTP 200: ShopifyThrottledError since BUG-472) as a FAILED push whose
     text was "GraphQL error: Throttled": the error is a ValueError and fell into that branch.
     Shopify checks the cost bucket before it runs a request, so the mutation changed nothing
     and may be sent again: RATE_LIMITED now, with a fixed text. The callers carry it through:
     EcommercePushService gives the link RATE_LIMITED (it was API_ERROR) and the push
     STORE_RATE_LIMITED when every link was rate limited, so no store took the price (it was
     ALL_PLATFORMS_FAILED; a push that another link took stays ALL_PLATFORMS_FAILED); an apply
     gives its claim back and records nothing, and its error (429 from the pricing routes) asks
     the merchant to try again later, in a fixed text.
     PricePushService already answered RATE_LIMITED with a fixed text; it now gets it.
  b  _verify_price_update logged a failed check with logger.exception, in a frame whose
     arguments hold the decrypted access token: an error tracker that sends the frames'
     variables (Sentry's default) could carry the token off (BUG-497, second layer). It logs a
     warning with the exception's type only now: no exc_info, no exception text.
  c  PriceUpdateResponse.error carried an exception's text for a store that could not be
     reached (str(e)) and for a check that failed ("Verification error: <text>"): fixed texts
     now. Shopify's own userErrors messages are still passed on.
  Also: a userError whose code is null (Shopify's code field is nullable) raised
     AttributeError out of update_price; it is a FAILED push with Shopify's message now.
     2026-12-24 (BUG-711): Shopify's messages are in no log line any more, only its codes.

The real ShopifyService, whose _graphql reads the answers. The store client (RetryableClient)
is a stand-in that answers each request from a list and records it; the product reads
(fetch_single_product) are stand-ins. The pushes and the apply run on a real AsyncSession
(in-memory SQLite through aiosqlite, configured like the app's), with the real ApprovalService,
EcommercePushService and PricePushService. Nothing leaves the process.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import DateTime
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select

from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_history import PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule
from models.pricing_settings import PricingSettings
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.user import User

pytest.importorskip(
    "aiosqlite",
    reason="needs the async SQLite driver aiosqlite (pip install -r requirements-dev.txt)",
)

SHOP = "push-a-store.myshopify.com"
TOKEN = "shpat_push_a_decrypted_access_token_0123456789"
# Text only the remote side or an exception could have produced: it must not come back.
REMOTE_TEXT = "REMOTE-pa7q-<b>quoted</b>"
PRICING_LOGGER = "services.integration.shopify_pricing"

# The texts these tests pin, written out: the tests must fail, not error, on the code before.
THROTTLED_TEXT = "Shopify refused the update for its rate limit; nothing was changed. Try again later."
UNREACHABLE_TEXT = "Could not reach the store"
CHECK_FAILED_TEXT = "Could not read the store's price after the update"
LINK_RATE_LIMITED_TEXT = "The store refused the update: too many requests"
STORE_RATE_LIMITED_TEXT = (
    "Your store is limiting how fast ActualPrice can send it changes, so the new price could not be applied. "
    "Wait a few minutes, then try again."
)

PENDING = RecommendationStatus.PENDING
APPROVED = RecommendationStatus.APPROVED
AUTO_APPROVED = RecommendationStatus.AUTO_APPROVED

TABLES = [
    model.__table__
    for model in (
        User,
        Product,
        PricingRule,
        PricingSettings,
        PriceRecommendation,
        PriceHistory,
        Integration,
        ProductIntegrationLink,
        RecommendationOutcome,
    )
]


# ---------------------------------------------------------------------------
# SQLite stand-ins for what the models get from Postgres
# (as in tests/test_r2b_apply_claims.py)
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    # A column declared UUID has NUMERIC affinity in SQLite: text keeps the 32 hex characters.
    return "CHAR(32)"


class _TimestampTZ(SQLITE_DATETIME):
    """DateTime(timezone=True) as Postgres timestamptz behaves: stored in UTC, read back aware."""

    def bind_processor(self, dialect):
        process = super().bind_processor(dialect)

        def to_utc(value):
            if isinstance(value, datetime) and value.tzinfo is not None:
                value = value.astimezone(UTC)
            return process(value)

        return to_utc if self.timezone else process

    def result_processor(self, dialect, coltype):
        process = super().result_processor(dialect, coltype)

        def as_utc(value):
            value = process(value)
            return value if value is None else value.replace(tzinfo=UTC)

        return as_utc if self.timezone else process


# ---------------------------------------------------------------------------
# The store
# ---------------------------------------------------------------------------


def throttled_answer() -> dict:
    """Shopify's THROTTLED answer (HTTP 200): the bucket could not pay, nothing ran."""
    return {
        "errors": [
            {
                "message": "Throttled",
                "extensions": {"code": "THROTTLED", "documentation": "https://shopify.dev/api/usage/rate-limits"},
            }
        ],
        "extensions": {
            "cost": {
                "requestedQueryCost": 10,
                "actualQueryCost": None,
                "throttleStatus": {"maximumAvailable": 2000.0, "currentlyAvailable": 3, "restoreRate": 100.0},
            }
        },
    }


def updated_answer(price: str = "39.20") -> dict:
    """productVariantsBulkUpdate took the price."""
    return {
        "data": {
            "productVariantsBulkUpdate": {
                "productVariants": [{"id": "gid://shopify/ProductVariant/2", "price": price}],
                "userErrors": [],
            }
        }
    }


def refused_answer(*user_errors: dict) -> dict:
    """productVariantsBulkUpdate refused the update with these userErrors."""
    return {"data": {"productVariantsBulkUpdate": {"productVariants": None, "userErrors": list(user_errors)}}}


class _Store:
    """
    The store client (RetryableClient) as a stand-in: each POST is answered by the next of
    .answers (a JSON body, or an exception to raise) and its JSON payload recorded in .sent.
    It has no store_url, so _graphql updates no rate-limit state. Nothing is sent anywhere.
    """

    def __init__(self):
        self.answers: list = []
        self.sent: list[dict] = []

    def client(self, *args, **kwargs):
        """What RetryableClient(store_url, platform, retry_config, timeout) gives: this store."""
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def post(self, url, headers=None, json=None, **kwargs):
        self.sent.append(json)
        if not self.answers:
            raise AssertionError(f"a request nothing was prepared for: {json!r}")
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return httpx.Response(200, json=answer, request=httpx.Request("POST", url))


def a_product(price: float = 30.0, variant_price: float = 39.2):
    """What fetch_single_product gives: the store's product with its one variant ("2")."""
    return SimpleNamespace(price=price, variants=[SimpleNamespace(id="2", price=variant_price)])


@pytest.fixture(scope="module", autouse=True)
def unload_modules_imported_by_tests():
    """Once this file has run, unload the core/services/api modules its tests imported (under
    conftest's mocked core.config). models.* stay: a table module imported twice redefines its table."""
    loaded_before = set(sys.modules)
    yield
    for name in set(sys.modules) - loaded_before:
        if name.partition(".")[0] not in ("core", "services", "api"):
            continue
        module = sys.modules.pop(name)
        parent_name, _, attribute = name.rpartition(".")
        if getattr(sys.modules.get(parent_name), attribute, None) is module:
            delattr(sys.modules[parent_name], attribute)


# The modules each test imports anew (see `fresh`). Shopify's service and the modules it is
# made of come first: the push services import it.
FRESH_MODULES = (
    "services.integration.shopify_auth",
    "services.integration.shopify_orders",
    "services.integration.shopify_pricing",
    "services.integration.shopify_products",
    "services.integration.shopify_webhooks",
    "services.integration.shopify_service",
    "services.pricing.ecommerce_push_service",
    "services.integration.price_push_service",
    "services.pricing.approval_service",
)


@pytest.fixture
def fresh(monkeypatch):
    """
    The modules of FRESH_MODULES imported anew, the cached copies put back afterwards: other test
    files import them under stand-ins (test_shopify_service.py, test_ecommerce_push_service.py,
    test_price_push_service.py) and leave those copies in sys.modules. Each by its last name part.
    """
    for name in FRESH_MODULES:
        parent_name, _, attribute = name.rpartition(".")
        parent = importlib.import_module(parent_name)
        monkeypatch.delitem(sys.modules, name, raising=False)
        monkeypatch.setattr(parent, attribute, parent.__dict__.get(attribute), raising=False)
    return SimpleNamespace(**{name.rpartition(".")[2]: importlib.import_module(name) for name in FRESH_MODULES})


@pytest.fixture
def shopify(fresh, monkeypatch):
    """
    The real ShopifyService on the stand-in store (.store), its product reads a stand-in
    (.reads: the store's product, a_product()), no pause before the check.
    """
    service_module = fresh.shopify_service
    pricing_globals = service_module.ShopifyPricingMixin.update_price.__globals__
    assert pricing_globals is vars(fresh.shopify_pricing)
    store = _Store()
    monkeypatch.setitem(pricing_globals, "RetryableClient", store.client)
    monkeypatch.setitem(pricing_globals, "_VERIFICATION_DELAY_SECONDS", 0)
    reads = AsyncMock(return_value=a_product())
    monkeypatch.setattr(service_module.ShopifyService, "fetch_single_product", reads)
    # A logging setup elsewhere in the run (dictConfig) may have disabled the logger.
    pricing_logger = logging.getLogger(PRICING_LOGGER)
    monkeypatch.setattr(pricing_logger, "disabled", False)
    monkeypatch.setattr(pricing_logger, "propagate", True)
    return SimpleNamespace(
        module=service_module,
        ShopifyService=service_module.ShopifyService,
        service=service_module.ShopifyService(),
        schemas=sys.modules[service_module.PriceUpdateResponse.__module__],
        store=store,
        reads=reads,
    )


def price_request(shopify, new_price: float = 39.2):
    return shopify.schemas.PriceUpdateRequest(external_product_id="1", external_variant_id="2", new_price=new_price)


def pricing_records(caplog) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name == PRICING_LOGGER]


def assert_nothing_secret_logged(caplog) -> None:
    """No record carries an exception (exc_info: its frames' variables) or text that is not ours."""
    for record in caplog.records:
        text = record.getMessage()
        assert TOKEN not in text, text
        assert REMOTE_TEXT not in text, text
        assert record.exc_info is None, (record.name, text)


# ---------------------------------------------------------------------------
# a. update_price: a THROTTLED mutation is RATE_LIMITED
# ---------------------------------------------------------------------------


async def test_a_throttled_price_update_is_rate_limited_not_failed(shopify, caplog):
    shopify.store.answers = [throttled_answer()]

    with caplog.at_level(logging.DEBUG):
        response = await shopify.service.update_price(SHOP, TOKEN, price_request(shopify))

    assert response.result.value == "rate_limited"
    assert response.error == THROTTLED_TEXT
    assert response.external_product_id == "1"
    # The mutation was sent once and not again; no check reads a price nothing changed.
    assert len(shopify.store.sent) == 1
    assert "productVariantsBulkUpdate" in shopify.store.sent[0]["query"]
    assert shopify.reads.await_count == 1  # the old price, before the mutation
    assert_nothing_secret_logged(caplog)
    warnings = [record.getMessage() for record in pricing_records(caplog) if record.levelno == logging.WARNING]
    assert len(warnings) == 1 and "rate limit" in warnings[0], warnings


async def test_an_update_shopify_takes_is_still_a_success(shopify):
    shopify.store.answers = [updated_answer("39.20")]
    shopify.reads.side_effect = [a_product(variant_price=30.0), a_product(price=39.2, variant_price=39.2)]

    response = await shopify.service.update_price(SHOP, TOKEN, price_request(shopify))

    assert response.result.value == "success"
    assert (response.old_price, response.new_price, response.error) == (30.0, 39.2, None)
    assert shopify.reads.await_count == 2  # the old price, and the check


async def test_another_graphql_error_is_still_a_failed_push(shopify):
    shopify.store.answers = [
        {"errors": [{"message": "Internal error", "extensions": {"code": "INTERNAL_SERVER_ERROR"}}]}
    ]

    response = await shopify.service.update_price(SHOP, TOKEN, price_request(shopify))

    assert response.result.value == "failed"
    assert response.error == "GraphQL error: Internal error"


# ---------------------------------------------------------------------------
# c. Fixed texts for a store that cannot be reached and for a failed check
# ---------------------------------------------------------------------------


async def test_a_store_that_cannot_be_reached_is_answered_with_a_fixed_text(shopify, caplog):
    shopify.store.answers = [httpx.ConnectError(f"connection refused: {REMOTE_TEXT}")]

    with caplog.at_level(logging.DEBUG):
        response = await shopify.service.update_price(SHOP, TOKEN, price_request(shopify))

    assert response.result.value == "failed"
    assert response.error == UNREACHABLE_TEXT
    assert_nothing_secret_logged(caplog)
    assert any("ConnectError" in record.getMessage() for record in pricing_records(caplog))


async def test_a_check_that_fails_is_answered_with_a_fixed_text(shopify, caplog):
    # The update's own answer shows another price: one that shows the new price decides (BUG-911).
    shopify.store.answers = [updated_answer("40.00")]
    shopify.reads.side_effect = [a_product(), RuntimeError(f"{REMOTE_TEXT} {TOKEN}")]

    with caplog.at_level(logging.DEBUG):
        response = await shopify.service.update_price(SHOP, TOKEN, price_request(shopify))

    assert response.result.value == "failed"
    assert response.error == f"Price verification failed: {CHECK_FAILED_TEXT}"
    assert_nothing_secret_logged(caplog)


async def test_a_user_error_without_a_code_is_a_failed_push_with_shopifys_message(shopify):
    """Shopify's userError code is nullable: `None.upper()` raised AttributeError out of update_price."""
    shopify.store.answers = [refused_answer({"field": ["variants", "0", "price"], "message": "Bad", "code": None})]

    response = await shopify.service.update_price(SHOP, TOKEN, price_request(shopify))

    assert response.result.value == "failed"
    assert response.error == "Shopify rejected update: Bad"


# ---------------------------------------------------------------------------
# b. _verify_price_update logs a failed check without the exception
# ---------------------------------------------------------------------------


async def test_a_failed_check_logs_a_warning_with_the_exception_type_only(shopify, caplog):
    """
    The frame of _verify_price_update holds the decrypted access token (its argument): a
    record with exc_info lets an error tracker send it with the frames' variables (BUG-497).
    """
    shopify.reads.side_effect = RuntimeError(f"{REMOTE_TEXT} {TOKEN}")

    with caplog.at_level(logging.DEBUG):
        result = await shopify.service._verify_price_update(
            store_url=SHOP,
            access_token=TOKEN,
            external_product_id="1",
            variant_id="2",
            expected_price=Decimal("39.20"),
        )

    assert result == {"success": False, "actual_price": None, "error": CHECK_FAILED_TEXT}
    records = pricing_records(caplog)
    assert [record.levelno for record in records] == [logging.WARNING]
    assert "RuntimeError" in records[0].getMessage()
    assert_nothing_secret_logged(caplog)


# ---------------------------------------------------------------------------
# a. end to end: the push services and the apply
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def sessions():
    """Sessions on a fresh in-memory database, configured like the app's (expire_on_commit=False)."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def pushes(fresh, shopify, monkeypatch):
    """
    The push modules, on the real ShopifyService of `shopify` (their token read is a stand-in
    that gives TOKEN). .events is the price_update event an apply or a push would send (a stand-in).
    """
    ecommerce, price_push, approval = fresh.ecommerce_push_service, fresh.price_push_service, fresh.approval_service
    price_events_module = importlib.import_module("services.pricing.price_events")
    assert ecommerce.ShopifyService is shopify.ShopifyService
    monkeypatch.setattr(ecommerce, "get_access_token", AsyncMock(return_value=TOKEN))
    monkeypatch.setattr(price_push, "get_access_token", AsyncMock(return_value=TOKEN))
    monkeypatch.setattr(price_push, "SyncService", SimpleNamespace(get_service=MagicMock(return_value=shopify.service)))
    events = AsyncMock()
    monkeypatch.setattr(approval, "emit_price_changed", events)
    monkeypatch.setattr(price_events_module, "emit_price_changed", events)
    return SimpleNamespace(ecommerce=ecommerce, price_push=price_push, approval=approval, events=events)


@dataclass(frozen=True)
class Shop:
    user_id: UUID
    product_id: UUID
    integration_id: UUID
    link_ids: tuple[UUID, ...]


async def a_shop(sessions, *, variants: int = 1) -> Shop:
    """
    A merchant with auto-approval on (confidence 0.70, increases up to 25 %, no daily limit, no
    blackout hours) and one product at 49.99, opted in to Auto-Pricing, linked to an active
    Shopify store by `variants` variant links at the store price 49.99.
    """
    now = datetime.now(UTC)
    user = User(
        id=uuid4(),
        email=f"owner-{uuid4().hex[:8]}@example.com",
        username=f"owner-{uuid4().hex[:8]}",
        hashed_password="x",
        is_active=True,
    )
    product = Product(
        id=uuid4(),
        user_id=user.id,
        name="Serum",
        sku=f"SKU-{uuid4().hex[:8]}",
        current_price=Decimal("49.99"),
        auto_pricing_enabled=True,
        created_at=now,
        updated_at=now,
    )
    integration = Integration(
        id=uuid4(),
        user_id=user.id,
        platform=EcommercePlatform.SHOPIFY,
        store_url=SHOP,
        status=IntegrationStatus.ACTIVE,
        access_token_encrypted=b"fake-encrypted-token",
        created_at=now,
        updated_at=now,
    )
    links = [
        ProductIntegrationLink(
            id=uuid4(),
            product_id=product.id,
            integration_id=integration.id,
            external_product_id="1",
            external_variant_id=str(1 + number),
            external_price=49.99,
            sync_enabled=True,
            created_at=now + timedelta(seconds=number),
            updated_at=now,
        )
        for number in range(1, variants + 1)
    ]
    settings = PricingSettings(
        user_id=user.id,
        auto_approve_enabled=True,
        auto_approve_min_confidence=Decimal("0.70"),
        auto_approve_max_increase=Decimal("25.00"),
        auto_approve_max_decrease=Decimal("10.00"),
        max_auto_changes_per_day=0,
        # No blackout hours: 0-0 is an empty window (None is stored as the default 0-6 UTC).
        blackout_hours_start=0,
        blackout_hours_end=0,
        require_approval_above_price=None,
    )
    async with sessions() as db:
        for row in (user, product, integration, *links, settings):
            db.add(row)
            await db.flush()
        await db.commit()
    return Shop(
        user_id=user.id,
        product_id=product.id,
        integration_id=integration.id,
        link_ids=tuple(link.id for link in links),
    )


async def a_recommendation(sessions, shop: Shop, status) -> UUID:
    """49.99 -> 59.99 (+20 %) at 0.95 confidence, made at the product's price, valid for a day."""
    now = datetime.now(UTC)
    async with sessions() as db:
        recommendation = PriceRecommendation(
            id=uuid4(),
            user_id=shop.user_id,
            product_id=shop.product_id,
            current_price=Decimal("49.99"),
            recommended_price=Decimal("59.99"),
            change_percent=Decimal("20.00"),
            confidence_score=Decimal("0.95"),
            reasoning="Competitors raised their prices.",
            status=status,
            requires_approval=False,
            valid_until=now + timedelta(days=1),
            created_at=now,
        )
        db.add(recommendation)
        await db.commit()
        return recommendation.id


async def stored(sessions, shop: Shop, recommendation_id: UUID | None = None) -> SimpleNamespace:
    """What the database holds (read in a new session: committed)."""
    async with sessions() as db:
        recommendation = None if recommendation_id is None else await db.get(PriceRecommendation, recommendation_id)
        product = await db.get(Product, shop.product_id)
        history = (await db.execute(select(PriceHistory))).scalars().all()
        outcomes = (await db.execute(select(RecommendationOutcome))).scalars().all()
        links = [await db.get(ProductIntegrationLink, link_id) for link_id in shop.link_ids]
        return SimpleNamespace(
            status=None if recommendation is None else recommendation.status,
            applied_at=None if recommendation is None else recommendation.applied_at,
            price=product.current_price,
            history=list(history),
            outcomes=list(outcomes),
            store_prices=[link.external_price for link in links],
            pushed_at=[link.last_price_push_at for link in links],
        )


# How each apply path applies a recommendation: (method, keyword arguments, status it is
# applied from, status once its claim is given back), as in tests/test_r2b_apply_claims.py.
APPLY_PATHS = {
    # POST /recommendations/{id}/approve
    "merchant approve": ("auto_approve_and_apply", {"automatic": False}, PENDING, PENDING),
    # process_auto_approvals and the auto-apply after generation
    "automatic approve": ("auto_approve_and_apply", {}, PENDING, PENDING),
    # POST /recommendations/{id}/apply
    "merchant apply": ("apply_price", {}, APPROVED, APPROVED),
    # the stuck-recommendation task
    "automatic apply": ("apply_price", {"automatic": True}, AUTO_APPROVED, PENDING),
}


@pytest.mark.parametrize("path", list(APPLY_PATHS))
async def test_an_apply_shopify_throttles_gives_its_claim_back_and_says_try_again_later(
    sessions, shopify, pushes, path, monkeypatch
):
    # The automatic checks' volatility measure (ConfidenceCalculator, the intel chain's code) is
    # not what this test is about: the product has no price history, which it reads as stable.
    monkeypatch.setattr(pushes.approval.ApprovalService, "_price_is_volatile", AsyncMock(return_value=False))
    shop = await a_shop(sessions)
    method, kwargs, status, given_back_as = APPLY_PATHS[path]
    recommendation_id = await a_recommendation(sessions, shop, status)
    shopify.store.answers = [throttled_answer()]

    async with sessions() as db:
        with pytest.raises(pushes.approval.ApprovalError) as raised:
            await getattr(pushes.approval.ApprovalService(db), method)(recommendation_id, shop.user_id, **kwargs)

    assert (raised.value.error_code, raised.value.message) == ("STORE_RATE_LIMITED", STORE_RATE_LIMITED_TEXT)
    assert len(shopify.store.sent) == 1  # the mutation Shopify refused, once
    after = await stored(sessions, shop, recommendation_id)
    # The claim is given back: the recommendation can be applied again.
    assert (after.status, after.applied_at) == (given_back_as, None)
    # Nothing is recorded as applied: no new price, no history row, no event, no decision.
    assert after.price == Decimal("49.99")
    assert after.history == []
    assert after.outcomes == []
    assert after.store_prices == [49.99]
    assert after.pushed_at == [None]
    pushes.events.assert_not_awaited()


def test_the_pricing_routes_answer_a_store_rate_limit_with_429_and_a_fixed_text(fresh):
    """The approval routes' answer for the code (api/v1/routes/pricing/_helpers.py, loaded without
    its package, whose routers need the app's database and Redis)."""
    path = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "pricing" / "_helpers.py"
    spec = importlib.util.spec_from_file_location("push_a_pricing_helpers", path)
    helpers = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helpers)
    error = fresh.approval_service.ApprovalError(STORE_RATE_LIMITED_TEXT, "STORE_RATE_LIMITED")

    answer = helpers.approval_error_to_http(error)

    assert answer.status_code == 429
    assert answer.detail == {"message": STORE_RATE_LIMITED_TEXT, "error_code": "STORE_RATE_LIMITED"}


async def test_a_push_shopify_throttles_is_store_rate_limited(sessions, shopify, pushes):
    shop = await a_shop(sessions)
    shopify.store.answers = [throttled_answer()]

    async with sessions() as db:
        product = await db.get(Product, shop.product_id)
        product.current_price = Decimal("59.99")
        result = await pushes.ecommerce.EcommercePushService(db).push_price(product)
        await db.rollback()

    assert result["success"] is False
    assert (result["error_code"], result["error"]) == ("STORE_RATE_LIMITED", STORE_RATE_LIMITED_TEXT)
    [link] = result["details"]
    assert (link["error_code"], link["error"]) == ("RATE_LIMITED", LINK_RATE_LIMITED_TEXT)
    after = await stored(sessions, shop)
    assert (after.price, after.store_prices, after.pushed_at) == (Decimal("49.99"), [49.99], [None])


@pytest.mark.parametrize(
    ("second_answer", "error_code"),
    [
        # Both links rate limited: try again later.
        (throttled_answer(), "STORE_RATE_LIMITED"),
        # A store that refused the credentials: reconnecting comes first.
        (
            refused_answer({"field": None, "message": "Access denied", "code": "ACCESS_DENIED"}),
            "CREDENTIALS_INVALID_RECONNECT_REQUIRED",
        ),
        # Another failure: trying again later is not known to help.
        (
            refused_answer({"field": ["variants"], "message": "Price is invalid", "code": "INVALID"}),
            "ALL_PLATFORMS_FAILED",
        ),
    ],
    ids=["both rate limited", "and unauthorized", "and refused"],
)
async def test_a_push_is_store_rate_limited_only_when_every_link_was(
    sessions, shopify, pushes, second_answer, error_code
):
    shop = await a_shop(sessions, variants=2)
    shopify.store.answers = [throttled_answer(), second_answer]

    async with sessions() as db:
        product = await db.get(Product, shop.product_id)
        product.current_price = Decimal("59.99")
        result = await pushes.ecommerce.EcommercePushService(db).push_price(product)
        await db.rollback()

    assert (result["success"], result["error_code"]) == (False, error_code)
    assert result["details"][0]["error_code"] == "RATE_LIMITED"
    assert len(shopify.store.sent) == 2


async def test_a_push_whose_other_link_took_the_price_is_not_store_rate_limited(sessions, shopify, pushes):
    """
    A link took the new price before the next one was rate limited: the store changed, so the push
    is not STORE_RATE_LIMITED, whose texts say that nothing was changed and that the same push can
    simply be sent again later (once a product sync records the new store price of the link that
    took it, a retry is refused as VARIANT_PRICES_DIFFER). It is ALL_PLATFORMS_FAILED, as before
    push-a, and its details name the link that took the price.
    """
    shop = await a_shop(sessions, variants=2)
    shopify.store.answers = [updated_answer("59.99"), throttled_answer()]
    shopify.reads.return_value = SimpleNamespace(
        price=49.99, variants=[SimpleNamespace(id="2", price=59.99), SimpleNamespace(id="3", price=49.99)]
    )

    async with sessions() as db:
        product = await db.get(Product, shop.product_id)
        product.current_price = Decimal("59.99")
        result = await pushes.ecommerce.EcommercePushService(db).push_price(product)
        await db.rollback()

    assert (result["success"], result["error_code"], result["error"]) == (
        False,
        "ALL_PLATFORMS_FAILED",
        f"Platform push failed: shopify: {LINK_RATE_LIMITED_TEXT}",
    )
    assert (result["platforms_pushed"], result["platforms_failed"]) == (1, 1)
    assert [(link["success"], link.get("error_code")) for link in result["details"]] == [
        (True, None),
        (False, "RATE_LIMITED"),
    ]


async def test_a_manual_push_shopify_throttles_records_nothing_and_says_wait(sessions, shopify, pushes):
    """PricePushService.push_price_to_platform (POST /integrations/{id}/push-prices)."""
    shop = await a_shop(sessions)
    shopify.store.answers = [throttled_answer()]

    async with sessions() as db:
        result = await pushes.price_push.PricePushService(db).push_price_to_platform(
            shop.integration_id, shop.product_id, 59.99, user_id=shop.user_id
        )

    assert result["success"] is False
    assert (result["error_code"], result["error"]) == ("RATE_LIMITED", LINK_RATE_LIMITED_TEXT)
    assert "wait" in result["suggestion"].lower()
    after = await stored(sessions, shop)
    assert (after.price, after.history, after.store_prices, after.pushed_at) == (Decimal("49.99"), [], [49.99], [None])
    pushes.events.assert_not_awaited()


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (
            refused_answer({"field": ["variants"], "message": REMOTE_TEXT, "code": "INVALID"}),
            "Shopify rejected update (INVALID)",
        ),
        (
            refused_answer({"field": None, "message": f"Access denied: {REMOTE_TEXT}", "code": "ACCESS_DENIED"}),
            "Shopify rejected update (ACCESS_DENIED)",
        ),
        (
            {"errors": [{"message": REMOTE_TEXT, "extensions": {"code": "INTERNAL_SERVER_ERROR"}}]},
            "ShopifyGraphQLError (INTERNAL_SERVER_ERROR)",
        ),
    ],
    ids=["refused", "unauthorized", "a GraphQL error"],
)
async def test_what_shopify_says_of_a_price_it_does_not_take_is_in_no_log_line(
    sessions, shopify, pushes, caplog, monkeypatch, answer, reason
):
    """The merchant's Approve and a push by hand: both logged Shopify's message until 2026-12-24 (BUG-711)."""
    for module in (pushes.ecommerce, pushes.price_push, pushes.approval):
        module_logger = logging.getLogger(module.__name__)
        monkeypatch.setattr(module_logger, "disabled", False)
        monkeypatch.setattr(module_logger, "propagate", True)
    shop = await a_shop(sessions)
    recommendation_id = await a_recommendation(sessions, shop, PENDING)
    shopify.store.answers = [answer, answer]

    with caplog.at_level(logging.DEBUG):
        async with sessions() as db:
            with pytest.raises(pushes.approval.ApprovalError) as raised:
                await pushes.approval.ApprovalService(db).auto_approve_and_apply(
                    recommendation_id, shop.user_id, automatic=False
                )
        async with sessions() as db:
            await pushes.price_push.PricePushService(db).push_price_to_platform(
                shop.integration_id, shop.product_id, 59.99, user_id=shop.user_id
            )

    assert_nothing_secret_logged(caplog)
    pushed, applied, by_hand = [m for m in caplog.messages if m.startswith("Price push")]
    assert str(shop.integration_id) in pushed and reason in pushed
    at_the_store = "INVALID_CREDENTIALS" if "RECONNECT" in raised.value.error_code else "API_ERROR"
    assert applied == (
        f"Price push failed for recommendation {recommendation_id}: [{raised.value.error_code}] shopify: {at_the_store}"
    )
    assert str(shop.product_id) in by_hand and reason in by_hand


# ---------------------------------------------------------------------------
# b. EcommercePushService logs an unexpected error without the exception
# ---------------------------------------------------------------------------


async def test_an_unexpected_error_in_a_push_is_logged_with_its_type_only(
    sessions, shopify, pushes, caplog, monkeypatch
):
    """
    _push_to_platform logged an exception the store client let through with logger.exception:
    its frame and update_price's hold the decrypted access token (BUG-497). The type only now.
    """
    shop = await a_shop(sessions)
    shopify.store.answers = [RuntimeError(f"{REMOTE_TEXT} {TOKEN}")]
    push_logger = logging.getLogger(pushes.ecommerce.__name__)
    monkeypatch.setattr(push_logger, "disabled", False)
    monkeypatch.setattr(push_logger, "propagate", True)

    with caplog.at_level(logging.DEBUG):
        async with sessions() as db:
            product = await db.get(Product, shop.product_id)
            product.current_price = Decimal("59.99")
            result = await pushes.ecommerce.EcommercePushService(db).push_price(product)
            await db.rollback()

    assert (result["success"], result["error_code"]) == (False, "ALL_PLATFORMS_FAILED")
    [link] = result["details"]
    assert (link["error_code"], link["error"]) == ("EXCEPTION", "Unexpected error while pushing the price to the store")
    assert_nothing_secret_logged(caplog)
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == pushes.ecommerce.__name__ and record.levelno == logging.ERROR
    ] == [f"Error pushing to platform for link {shop.link_ids[0]}: RuntimeError"]
