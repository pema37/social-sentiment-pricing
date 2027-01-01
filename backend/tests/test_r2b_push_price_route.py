"""
POST /api/v1/integrations/{integration_id}/push-price (fixed 2026-12-11, audit-r2-5, area push).

The route sent the merchant's price to one store link and recorded only that link's store
price: the product's current_price kept the old price and no PriceHistory row recorded the
change (CLAUDE.md: every pricing mutation leaves an audit record). It took any price, whatever
the product's min/max bounds, pushed to a link whose price sync is off, returned the store's
error text as it came, and logged the text of a decrypt failure.

Now:
  * a price outside the product's min/max bounds is refused (422) before any store is called;
  * a link whose price sync is off is refused (422);
  * the price goes to every active link of the product (all its variants, in every store), by
    EcommercePushService.push_price, with its rule for several links: when their store prices
    differ, or one is unknown, nothing is pushed (409, VARIANT_PRICES_DIFFER's text or
    VARIANT_PRICE_UNKNOWN's);
  * when every store took the price, current_price is the new price, committed with its MANUAL
    PriceHistory row, and the price_update event is sent;
  * a failure changes nothing in ActualPrice and is answered with a fixed text (success false);
    a store that rejects the credentials asks to reconnect; when another store took the price,
    the answer names it (store URL), since that store keeps the new price;
  * a stored token that cannot be decrypted is answered 400 as before; only the exception's
    type is logged.

On a real AsyncSession (in-memory SQLite through aiosqlite). The route module is loaded from its
file on the real settings, like tests/test_auto_approval_failed_push.py does: run with test
values in the environment and without backend/.env, as CI does. The store clients are stand-ins
that record what they are sent; nothing leaves the process.
"""

import contextlib
import importlib
import importlib.util
import logging
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, create_autospec, patch
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from slowapi.errors import RateLimitExceeded
from sqlalchemy import DateTime, event, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_history import PriceHistory
from models.product import Product
from models.user import User

pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")

# The first test pays for importing the models, the database layer and the services.
pytestmark = pytest.mark.timeout(180)

OPERATIONS_FILE = Path(__file__).resolve().parents[1] / "api" / "v1" / "routes" / "integrations" / "operations.py"
# Loaded under this name, without api/v1/routes/integrations/__init__.py (which imports every
# integration router). operations.py has absolute imports only.
OPERATIONS_MODULE = "r2b_push_price_route_operations"

TABLES = [model.__table__ for model in (User, Product, PriceHistory, Integration, ProductIntegrationLink)]

STORED_CIPHERTEXT = b"gAAAAABn-the-stored-ciphertext-of-the-merchants-token"
STORE_TOKEN = "shpua_the_merchants_access_token"

VARIANTS_DIFFER_TEXT = (
    "This product's variants have different prices in your store, so ActualPrice can't apply one price "
    "to all of them. Change these prices in your store."
)
PRICE_UNKNOWN_TEXT = (
    "ActualPrice does not know yet what this product or one of its variants costs in your store, so it can't "
    "apply the new price. Sync the store under Integrations, then try again. If it has no price in your store, "
    "set one there first."
)
SYNC_OFF_TEXT = "Price sync is turned off for this product link. Turn it on to push prices to it."
PUSH_FAILED_TEXT = "The price could not be updated in every linked store. Check your store and try again."
RECONNECT_TEXT = "ActualPrice can't use the saved credentials of your store. Reconnect your store under Integrations."
RATE_LIMITED_TEXT = (
    "Your store is limiting how fast ActualPrice can send it changes, so the new price could not be applied. "
    "Wait a few minutes, then try again."
)
DECRYPT_FAILED_TEXT = "Stored credentials are invalid. Please reconnect your integration."


# ---------------------------------------------------------------------------
# SQLite stand-ins for what the models get from Postgres
# (as in tests/test_auto_approval_failed_push.py)
# ---------------------------------------------------------------------------


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    return "JSON"


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    # A column declared UUID has NUMERIC affinity in SQLite: text keeps the hex characters.
    return "CHAR(32)"


class _TimestampTZ(SQLITE_DATETIME):
    """DateTime(timezone=True) the way Postgres timestamptz behaves: store UTC, return aware UTC."""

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
# The application, on the real settings
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override tests/conftest.py: everything is loaded on the real core.config."""


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override tests/conftest.py: everything is loaded on the real core.logging."""


# Everything first-party except models.*: a SQLModel table can be defined only once per
# process, so the table modules that are already imported are reused.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    return {name: module for name, module in sys.modules.items() if name.split(".", 1)[0] in _APPLICATION_PACKAGES}


@pytest.fixture(scope="module")
def app():
    """The route module and the services on freshly imported application modules (other test
    files' copies may hold their stand-ins); the set-aside copies are put back afterwards."""
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]
    try:
        # core.rate_limit pings Redis at import unless REDIS_URL names localhost. Not here,
        # whatever the environment says: without Redis it uses its memory store.
        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("redis") is not None:
                stack.enter_context(patch("redis.from_url", side_effect=ConnectionError("no Redis in tests")))
            rate_limit = importlib.import_module("core.rate_limit")
        spec = importlib.util.spec_from_file_location(OPERATIONS_MODULE, OPERATIONS_FILE)
        operations = importlib.util.module_from_spec(spec)
        sys.modules[OPERATIONS_MODULE] = operations
        spec.loader.exec_module(operations)
        yield SimpleNamespace(
            rate_limit=rate_limit,
            deps=importlib.import_module("core.deps"),
            session=importlib.import_module("db.session"),
            websocket=importlib.import_module("core.websocket"),
            operations=operations,
            ecommerce_push=importlib.import_module("services.pricing.ecommerce_push_service"),
            schemas=importlib.import_module("services.integration.schemas"),
        )
    finally:
        sys.modules.pop(OPERATIONS_MODULE, None)
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


@pytest_asyncio.fixture
async def session_factory():
    """A fresh in-memory database per test; sessions configured like the app's
    (db/session.py: expire_on_commit=False). What a test reads back was committed."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def stores(app):
    """
    The store clients: every price is taken unless .answer[platform] = (result name, error).
    .sent lists what they were sent: (platform, variant id, price, compare-at price); .events
    the price_update events: (product id, data). Both decrypt calls return the merchant's token.
    """
    schemas = app.schemas
    record = SimpleNamespace(sent=[], events=[], answer={})
    clients = {}
    for platform in ("shopify", "woocommerce"):
        client = create_autospec(app.ecommerce_push.EcommerceService, instance=True)

        def update_price(store_url, access_token, request, _platform=platform):
            record.sent.append((_platform, request.external_variant_id, request.new_price, request.compare_at_price))
            result, error = record.answer.get(_platform, ("SUCCESS", None))
            took = result == "SUCCESS"
            return schemas.PriceUpdateResponse(
                result=schemas.PriceUpdateResult[result],
                external_product_id=request.external_product_id,
                old_price=10.0 if took else None,
                new_price=request.new_price if took else None,
                error=error,
            )

        client.update_price.side_effect = update_price
        clients[platform] = client

    async def broadcast_price_update(product_id, data, user_id):
        record.events.append((product_id, data))

    with (
        # The clients EcommercePushService uses, and the ones the route's own factory gives
        # (the route pushed through it until 2026-12-11; the health check still does).
        patch.object(
            app.ecommerce_push.EcommercePushService, "_get_service", lambda self, platform: clients[platform.value]
        ),
        patch.object(app.operations, "get_ecommerce_service", lambda platform: clients[platform.value]),
        patch.object(app.ecommerce_push, "decrypt_token", MagicMock(return_value=STORE_TOKEN)),
        patch.object(app.operations, "decrypt_token", MagicMock(return_value=STORE_TOKEN)),
        patch.object(app.websocket, "broadcast_price_update", broadcast_price_update),
    ):
        yield record


@pytest_asyncio.fixture
async def api(app, session_factory):
    """The integration operation routes on the test database, behind the real rate limiter;
    set .user_id to sign in."""
    signed_in = SimpleNamespace(user_id=None, client=None)

    async def request_session():
        # As db/session.get_session does: one session per request, no commit of its own.
        async with session_factory() as session:
            yield session

    async def current_user(db: AsyncSession = Depends(app.session.get_session)):
        # Loaded in the request's session, as core.deps.get_current_user does: a rollback in
        # the route expires it too.
        return await db.get(User, signed_in.user_id)

    application = FastAPI()
    application.state.limiter = app.rate_limit.limiter
    application.add_exception_handler(RateLimitExceeded, app.rate_limit.rate_limit_exceeded_handler)
    application.include_router(app.operations.router, prefix="/api/v1/integrations")
    application.dependency_overrides[app.session.get_session] = request_session
    application.dependency_overrides[app.deps.get_current_user] = current_user
    app.rate_limit.limiter.reset()
    transport = httpx.ASGITransport(app=application, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="https://api.actualprice.test") as client:
        signed_in.client = client
        yield signed_in
    app.rate_limit.limiter.reset()


# ---------------------------------------------------------------------------
# The merchant's data
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Variant:
    """One store link of the product: its platform, the store's price (None: unknown), and state."""

    platform: str = "shopify"
    price: float | None = 10.0
    sync_enabled: bool = True
    store_active: bool = True


@dataclass(frozen=True)
class Seeded:
    user_id: UUID
    product_id: UUID
    link_ids: list  # in the order of the variants given
    link_integrations: list  # each link's integration id


T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


async def add_user(session_factory) -> UUID:
    user = User(id=uuid4(), email=f"{uuid4().hex[:12]}@example.com", hashed_password="x", is_active=True)
    async with session_factory() as db:
        db.add(user)
        await db.commit()
    return user.id


async def seed(session_factory, variants, *, current_price="10.00", min_price=None, max_price=None) -> Seeded:
    """A merchant's product at current_price with a store link per variant given; one
    integration per (platform, active) pair."""
    user_id = await add_user(session_factory)
    product = Product(
        id=uuid4(),
        user_id=user_id,
        name="Flour",
        sku="FLOUR",
        base_price=Decimal(current_price),
        current_price=Decimal(current_price),
        min_price=None if min_price is None else Decimal(min_price),
        max_price=None if max_price is None else Decimal(max_price),
        created_at=T0,
        updated_at=T0,
    )
    integrations: dict = {}
    for variant in variants:
        key = (variant.platform, variant.store_active)
        if key not in integrations:
            integrations[key] = Integration(
                id=uuid4(),
                user_id=user_id,
                platform=EcommercePlatform(variant.platform),
                store_url=(
                    f"flour-{len(integrations)}.myshopify.com"
                    if variant.platform == "shopify"
                    else f"https://flour-{len(integrations)}.example.com"
                ),
                status=IntegrationStatus.ACTIVE if variant.store_active else IntegrationStatus.PAUSED,
                access_token_encrypted=STORED_CIPHERTEXT,
                created_at=T0,
                updated_at=T0,
            )
    links = [
        ProductIntegrationLink(
            id=uuid4(),
            product_id=product.id,
            integration_id=integrations[(variant.platform, variant.store_active)].id,
            external_product_id="gid://shopify/Product/1" if variant.platform == "shopify" else "1",
            external_variant_id=f"variant-{number}",
            external_price=variant.price,
            sync_enabled=variant.sync_enabled,
            created_at=T0 + timedelta(seconds=number),
            updated_at=T0,
        )
        for number, variant in enumerate(variants)
    ]
    async with session_factory() as db:
        for row in (product, *integrations.values(), *links):
            db.add(row)
            await db.flush()
        await db.commit()
    return Seeded(
        user_id=user_id,
        product_id=product.id,
        link_ids=[link.id for link in links],
        link_integrations=[link.integration_id for link in links],
    )


async def push(api, seeded: Seeded, *, link=0, new_price="12.00", compare_at_price=None):
    """The merchant pushes new_price to the link given (its index in the variants seeded)."""
    body = {"product_link_id": str(seeded.link_ids[link]), "new_price": new_price}
    if compare_at_price is not None:
        body["compare_at_price"] = compare_at_price
    integration_id = seeded.link_integrations[link]
    return await api.client.post(f"/api/v1/integrations/{integration_id}/push-price", json=body)


async def state(session_factory, seeded: Seeded) -> SimpleNamespace:
    """What the database holds now: the product's price, the price history, the links' store prices."""
    async with session_factory() as db:
        product = await db.get(Product, seeded.product_id)
        rows = (await db.execute(select(PriceHistory).order_by(PriceHistory.created_at))).scalars().all()
        links = {link.id: link for link in (await db.execute(select(ProductIntegrationLink))).scalars()}
        return SimpleNamespace(
            price=product.current_price,
            history=[(row.old_price, row.new_price, row.change_reason, row.user_id) for row in rows],
            link_prices=[links[link_id].external_price for link_id in seeded.link_ids],
            compare_at_prices=[links[link_id].external_compare_at_price for link_id in seeded.link_ids],
            pushed_at=[links[link_id].last_price_push_at for link_id in seeded.link_ids],
        )


async def assert_nothing_changed(session_factory, seeded: Seeded, stores, link_prices) -> None:
    after = await state(session_factory, seeded)
    assert after.price == Decimal("10.00")
    assert after.history == []
    assert after.link_prices == link_prices
    assert stores.events == []


# ---------------------------------------------------------------------------
# A price every store took
# ---------------------------------------------------------------------------


async def test_the_pushed_price_becomes_the_products_price_with_its_manual_audit_row(api, session_factory, stores):
    seeded = await seed(session_factory, [Variant("shopify", 10.0)], min_price="5.00", max_price="20.00")
    api.user_id = seeded.user_id

    response = await push(api, seeded, new_price="12.00")

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["success"], body["error"]) == (True, None)
    assert body["product_link_id"] == str(seeded.link_ids[0])
    assert Decimal(body["new_price"]) == Decimal("12.00")
    assert Decimal(body["old_price"]) == Decimal("10.00")  # the store's price before
    assert stores.sent == [("shopify", "variant-0", 12.0, None)]
    after = await state(session_factory, seeded)
    assert after.price == Decimal("12.00")
    assert after.history == [(Decimal("10.00"), Decimal("12.00"), "manual", seeded.user_id)]
    assert after.link_prices == [12.0]
    assert after.pushed_at[0] is not None
    assert stores.events == [
        (
            str(seeded.product_id),
            {"current_price": 12.0, "previous_price": 10.0, "change_percent": 20.0, "recommendation_id": None},
        )
    ]


async def test_the_product_is_locked_before_its_price_is_read(api, session_factory, stores):
    """What Postgres is asked, since SQLite has no row locks. Another change of the price (a sync, an
    apply) waits, or is waited for, so the history row names the price that was replaced."""
    seeded = await seed(session_factory, [Variant("shopify", 10.0)])
    api.user_id = seeded.user_id
    engine, asked = session_factory.kw["bind"].sync_engine, []

    def executed(_connection, statement, *_):
        asked.append(" ".join(str(statement.compile(dialect=postgresql.dialect())).split()))

    event.listen(engine, "before_execute", executed)
    try:
        assert (await push(api, seeded, new_price="12.00")).status_code == 200
    finally:
        event.remove(engine, "before_execute", executed)

    first_read = next(sql for sql in asked if "FROM products" in sql)
    assert first_read.endswith("FOR NO KEY UPDATE")


async def test_every_variant_at_one_price_gets_the_new_price(api, session_factory, stores):
    seeded = await seed(session_factory, [Variant("shopify", 10.0), Variant("shopify", 10.0)])
    api.user_id = seeded.user_id

    response = await push(api, seeded, link=1, new_price="12.00")

    assert response.status_code == 200, response.text
    assert response.json()["success"] is True
    assert sorted(stores.sent) == [("shopify", "variant-0", 12.0, None), ("shopify", "variant-1", 12.0, None)]
    after = await state(session_factory, seeded)
    assert after.price == Decimal("12.00")
    assert after.history == [(Decimal("10.00"), Decimal("12.00"), "manual", seeded.user_id)]
    assert after.link_prices == [12.0, 12.0]


async def test_the_price_goes_to_the_products_links_in_every_store(api, session_factory, stores):
    """The product has one price: a store left at the old one would make its links differ."""
    seeded = await seed(session_factory, [Variant("shopify", 10.0), Variant("woocommerce", 10.0)])
    api.user_id = seeded.user_id

    response = await push(api, seeded, link=0, new_price="12.00")

    assert response.status_code == 200, response.text
    assert sorted(stores.sent) == [("shopify", "variant-0", 12.0, None), ("woocommerce", "variant-1", 12.0, None)]
    assert (await state(session_factory, seeded)).link_prices == [12.0, 12.0]


async def test_the_compare_at_price_is_sent_with_the_price(api, session_factory, stores):
    seeded = await seed(session_factory, [Variant("shopify", 10.0)])
    api.user_id = seeded.user_id

    response = await push(api, seeded, new_price="12.00", compare_at_price="15.00")

    assert response.status_code == 200, response.text
    assert stores.sent == [("shopify", "variant-0", 12.0, 15.0)]
    assert (await state(session_factory, seeded)).compare_at_prices == [15.0]


# ---------------------------------------------------------------------------
# Refused before any store is called
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("other_price", "text"),
    [(40.0, VARIANTS_DIFFER_TEXT), (None, PRICE_UNKNOWN_TEXT)],
    ids=["differ", "one is unknown"],
)
async def test_variants_at_different_prices_answer_409_and_nothing_changes(
    api, session_factory, stores, other_price, text
):
    seeded = await seed(session_factory, [Variant("shopify", 10.0), Variant("shopify", other_price)])
    api.user_id = seeded.user_id

    response = await push(api, seeded, link=0, new_price="12.00")

    assert response.status_code == 409, response.text
    assert response.json()["detail"] == text
    assert stores.sent == []
    await assert_nothing_changed(session_factory, seeded, stores, [10.0, other_price])


@pytest.mark.parametrize(
    ("new_price", "bounds", "detail"),
    [
        (
            "10.50",
            {"min_price": "11.00"},
            "The new price 10.50 is outside this product's price bounds (min 11.00, max none). "
            "Change the price, or the bounds.",
        ),
        (
            "25.00",
            {"min_price": "5.00", "max_price": "20.00"},
            "The new price 25.00 is outside this product's price bounds (min 5.00, max 20.00). "
            "Change the price, or the bounds.",
        ),
    ],
    ids=["below the minimum", "above the maximum"],
)
async def test_a_price_outside_the_products_bounds_answers_422_and_nothing_is_sent(
    api, session_factory, stores, new_price, bounds, detail
):
    seeded = await seed(session_factory, [Variant("shopify", 10.0)], **bounds)
    api.user_id = seeded.user_id

    response = await push(api, seeded, new_price=new_price)

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == detail
    assert stores.sent == []
    await assert_nothing_changed(session_factory, seeded, stores, [10.0])


async def test_a_link_whose_price_sync_is_off_answers_422_and_nothing_is_sent(api, session_factory, stores):
    seeded = await seed(session_factory, [Variant("shopify", 10.0, sync_enabled=False)])
    api.user_id = seeded.user_id

    response = await push(api, seeded)

    assert response.status_code == 422, response.text
    assert response.json()["detail"] == SYNC_OFF_TEXT
    assert stores.sent == []
    await assert_nothing_changed(session_factory, seeded, stores, [10.0])


async def test_another_merchants_integration_answers_404(api, session_factory, stores):
    seeded = await seed(session_factory, [Variant("shopify", 10.0)])
    api.user_id = await add_user(session_factory)

    response = await push(api, seeded)

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Integration not found"
    assert stores.sent == []
    await assert_nothing_changed(session_factory, seeded, stores, [10.0])


async def test_a_token_that_cannot_be_decrypted_answers_400_and_is_not_logged(
    app, api, session_factory, stores, caplog
):
    seeded = await seed(session_factory, [Variant("shopify", 10.0)])
    api.user_id = seeded.user_id
    caplog.set_level(logging.DEBUG)
    # A decrypt error whose text holds what it could not decrypt
    failure = ValueError(f"could not decrypt {STORED_CIPHERTEXT!r}")

    with patch.object(app.operations, "decrypt_token", MagicMock(side_effect=failure)):
        response = await push(api, seeded)

    assert response.status_code == 400, response.text
    assert response.json()["detail"] == DECRYPT_FAILED_TEXT
    assert stores.sent == []
    assert f"integration {seeded.link_integrations[0]}" in caplog.text  # the failure is logged...
    assert "gAAAAABn" not in caplog.text  # ...without the stored token
    await assert_nothing_changed(session_factory, seeded, stores, [10.0])


# ---------------------------------------------------------------------------
# A store that did not take the price
# ---------------------------------------------------------------------------


async def test_a_store_failure_changes_nothing_and_does_not_return_the_stores_text(api, session_factory, stores):
    seeded = await seed(session_factory, [Variant("shopify", 10.0)])
    api.user_id = seeded.user_id
    stores.answer["shopify"] = ("FAILED", "ConnectError: postgresql://app:secret@db/prod refused")

    response = await push(api, seeded)

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["success"], body["error"], body["old_price"]) == (False, PUSH_FAILED_TEXT, None)
    assert "secret" not in response.text
    assert stores.sent == [("shopify", "variant-0", 12.0, None)]
    await assert_nothing_changed(session_factory, seeded, stores, [10.0])


@pytest.mark.parametrize(
    ("answer", "text"),
    [(("UNAUTHORIZED", "HTTP 401"), RECONNECT_TEXT), (("RATE_LIMITED", "THROTTLED"), RATE_LIMITED_TEXT)],
    ids=["credentials refused", "rate limited"],
)
async def test_a_failure_the_merchant_can_end_says_how(api, session_factory, stores, answer, text):
    seeded = await seed(session_factory, [Variant("shopify", 10.0)])
    api.user_id = seeded.user_id
    stores.answer["shopify"] = answer

    response = await push(api, seeded)

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["success"], body["error"]) == (False, text)
    await assert_nothing_changed(session_factory, seeded, stores, [10.0])


@pytest.mark.parametrize(
    ("answer", "text"),
    [(("FAILED", "HTTP 500"), PUSH_FAILED_TEXT), (("UNAUTHORIZED", "HTTP 401"), RECONNECT_TEXT)],
    ids=["store error", "credentials refused"],
)
async def test_one_store_failing_changes_nothing_in_actualprice_and_names_the_store_that_took_it(
    api, session_factory, stores, answer, text
):
    """
    All stores must take the price (AP-003), as for an applied recommendation: ActualPrice keeps
    the old price. The store that took the new price keeps it, so the answer names it (found
    2026-12-11 by the round-2b verifier of area push: the answer did not say which store changed).
    """
    seeded = await seed(session_factory, [Variant("shopify", 10.0), Variant("woocommerce", 10.0)])
    api.user_id = seeded.user_id
    stores.answer["woocommerce"] = answer

    response = await push(api, seeded, link=0)

    assert response.status_code == 200, response.text
    assert (response.json()["success"], response.json()["error"]) == (
        False,
        f"{text} Stores that already have the new price: flour-0.myshopify.com. ActualPrice kept the old price.",
    )
    assert [platform for platform, *_ in stores.sent] == ["shopify", "woocommerce"]
    await assert_nothing_changed(session_factory, seeded, stores, [10.0, 10.0])


# ---------------------------------------------------------------------------
# A price every store took, which cannot be recorded (BUG-930, 2026-12-24)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("times", [1, 99], ids=["once", "always"])
async def test_the_price_stands_when_only_the_links_push_data_cannot_be_written(api, session_factory, stores, times):
    """It is written after the commit."""
    seeded = await seed(session_factory, [Variant("shopify", 10.0)])
    api.user_id = seeded.user_id
    engine, left = session_factory.kw["bind"].sync_engine, [times]

    def refuse(_connection, _cursor, statement, parameters, _context, _executemany):
        if left[0] and statement.startswith("UPDATE product_integration_links"):
            left[0] -= 1
            return "UPDATE no_such_table SET id = 1", ()
        return statement, parameters

    event.listen(engine, "before_cursor_execute", refuse, retval=True)
    try:
        response = await push(api, seeded, compare_at_price="15.00")
    finally:
        event.remove(engine, "before_cursor_execute", refuse)

    assert (response.status_code, response.json()["success"]) == (200, True), response.text
    after = await state(session_factory, seeded)
    assert after.price == Decimal("12.00")
    assert after.history == [(Decimal("10.00"), Decimal("12.00"), "manual", seeded.user_id)]
    recorded = times == 1
    assert (after.link_prices, after.compare_at_prices) == (([12.0], [15.0]) if recorded else ([10.0], [None]))
    assert (after.pushed_at[0] is not None) == recorded
    assert len(stores.events) == 1


async def test_a_price_that_cannot_be_committed_is_answered_with_its_own_text(
    api, session_factory, stores, monkeypatch
):
    seeded = await seed(session_factory, [Variant("shopify", 10.0)])
    api.user_id = seeded.user_id

    async def commit(self):
        raise ConnectionResetError("connection lost: secret")

    monkeypatch.setattr(AsyncSession, "commit", commit)
    response = await push(api, seeded)
    monkeypatch.undo()

    assert response.status_code == 200, response.text
    assert (response.json()["success"], response.json()["error"]) == (
        False,
        "The store took the new price, but ActualPrice could not record the push. Try again.",
    )
    assert stores.sent == [("shopify", "variant-0", 12.0, None)]
    await assert_nothing_changed(session_factory, seeded, stores, [10.0])


async def test_a_failed_push_on_a_lost_connection_still_names_the_stores(api, session_factory, stores, monkeypatch):
    """The rollback raises on a connection that was lost while the stores were called."""
    seeded = await seed(session_factory, [Variant("shopify", 10.0), Variant("woocommerce", 10.0)])
    api.user_id = seeded.user_id
    stores.answer["woocommerce"] = ("FAILED", "remote text")
    rollback = AsyncSession.rollback

    async def lost(self):
        await rollback(self)
        raise ConnectionResetError("connection lost: secret")

    monkeypatch.setattr(AsyncSession, "rollback", lost)
    response = await push(api, seeded)
    monkeypatch.undo()

    assert response.status_code == 200, response.text
    assert response.json()["error"] == (
        f"{PUSH_FAILED_TEXT} Stores that already have the new price: flour-0.myshopify.com. "
        "ActualPrice kept the old price."
    )
    await assert_nothing_changed(session_factory, seeded, stores, [10.0, 10.0])
