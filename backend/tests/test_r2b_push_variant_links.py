"""
Pushing a product's price to a product with several store links (fixed 2026-12-11, area push).

  pricing-r3-1   applied_to_platform is VARCHAR(50). EcommercePushService.push_price joined one
                 platform name per variant link ("shopify, shopify, ..."), so a product with 6
                 Shopify variants (or 5 WooCommerce variations) gave 52 (63) characters, and the
                 apply's final commit failed on PostgreSQL after every store had taken the price.
                 Each platform name now appears once, in the order of the pushes.
  pricing-r3-2   Every push sent the product's one price to all of its variant links, so a
  (audit-r2-1)   variant with another price was overwritten (1 kg at 10.00 and 5 kg at 40.00
                 both became 11.00). When a product has more than one active, sync-enabled link
                 and their store prices differ by more than 0.01, nothing is pushed:
                 VARIANT_PRICES_DIFFER. Nor when one of them is unknown: VARIANT_PRICE_UNKNOWN
                 (BUG-674; until then the same code). The same rule holds in
                 PricePushService.push_all_pending_prices, for the product's links in that store.
  pricing-r3-10  A store token that cannot be decrypted (Bug 313.01) was reported as
                 ALL_PLATFORMS_FAILED (HTTP 400). It is a credentials failure now: the per-link
                 code INVALID_CREDENTIALS (BUG-323), so CREDENTIALS_INVALID_RECONNECT_REQUIRED for
                 the push, and neither the stored ciphertext nor a token is logged.

Found by the round-2b verifier and fixed the same day: push_price pushes the links oldest first
(its query had no ORDER BY); push_all_pending_prices binds no parameter per product (asyncpg
takes at most 32767) and answers a failed link with a fixed text, not the store client's.

On a real AsyncSession (in-memory SQLite through aiosqlite) configured like the app's
(expire_on_commit=False). The store clients are stand-ins that record what they are sent and
take every price; nothing leaves the process.
"""

from __future__ import annotations

import importlib
import logging
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import DateTime, event, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.integration import EcommercePlatform, Integration, IntegrationStatus, ProductIntegrationLink
from models.price_history import PriceHistory
from models.product import Product
from models.user import User

pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")

pytestmark = pytest.mark.timeout(120)

TABLES = (User, Product, PriceHistory, Integration, ProductIntegrationLink)

VARIANTS_DIFFER_TEXT = (
    "This product's variants have different prices in your store, so ActualPrice can't apply one price "
    "to all of them. Change these prices in your store."
)
PRICE_UNKNOWN_TEXT = (
    "ActualPrice does not know yet what this product or one of its variants costs in your store, so it can't "
    "apply the new price. Sync the store under Integrations, then try again. If it has no price in your store, "
    "set one there first."
)
STORED_CIPHERTEXT = b"gAAAAABn-the-stored-ciphertext-of-the-merchants-token"
STORE_TOKEN = "shpua_the_merchants_access_token"


# ---------------------------------------------------------------------------
# SQLite stand-ins for what the models get from Postgres
# (as in tests/test_price_audit_rows.py)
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
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def unload_modules_imported_by_tests():
    """Once this file has run, unload the core/services modules its tests imported.

    They were imported under conftest's mocked core.config; left in sys.modules, those copies
    would reach the next test file. models.* stay loaded: importing a SQLModel table module
    twice redefines its table.
    """
    loaded_before = set(sys.modules)
    yield
    for name in set(sys.modules) - loaded_before:
        if name.partition(".")[0] not in ("core", "services"):
            continue
        module = sys.modules.pop(name)
        parent_name, _, attribute = name.rpartition(".")
        if getattr(sys.modules.get(parent_name), attribute, None) is module:
            delattr(sys.modules[parent_name], attribute)


@pytest.fixture
def fresh(monkeypatch):
    """
    fresh(name): the module imported anew, the cached copy put back afterwards. Other test files
    import these services under stand-ins (test_ecommerce_push_service.py, test_price_push_service.py);
    a copy bound to those must not run here.
    """

    def load(name: str):
        parent_name, _, attribute = name.rpartition(".")
        parent = importlib.import_module(parent_name)
        monkeypatch.delitem(sys.modules, name, raising=False)
        monkeypatch.setattr(parent, attribute, getattr(parent, attribute, None), raising=False)
        return importlib.import_module(name)

    return load


@pytest.fixture(autouse=True)
def no_broadcast():
    """The price_update event a committed price change sends goes nowhere (no Redis)."""
    with patch.object(importlib.import_module("core.websocket"), "broadcast_price_update", AsyncMock()) as sent:
        yield sent


@pytest_asyncio.fixture
async def sessions():
    """A fresh in-memory database; sessions configured like the app's (expire_on_commit=False)."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=[model.__table__ for model in TABLES])
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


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
    integration_ids: dict  # (platform, store_active) -> integration id
    link_ids: list  # in the order of the variants given


async def seed(sessions, variants, *, current_price="10.00") -> Seeded:
    """A merchant with one product at current_price, linked to the stores of `variants` (one link each)."""
    now = datetime.now(UTC)
    user = User(id=uuid4(), email="merchant@example.com", username="merchant", hashed_password="x", is_active=True)
    product = Product(
        id=uuid4(),
        user_id=user.id,
        name="Flour",
        sku="FLOUR",
        base_price=Decimal(current_price),
        current_price=Decimal(current_price),
        created_at=now,
        updated_at=now,
    )
    integrations: dict = {}
    for variant in variants:
        key = (variant.platform, variant.store_active)
        if key not in integrations:
            integrations[key] = Integration(
                id=uuid4(),
                user_id=user.id,
                platform=EcommercePlatform(variant.platform),
                store_url=f"{variant.platform}-{len(integrations)}.example.com",
                status=IntegrationStatus.ACTIVE if variant.store_active else IntegrationStatus.PAUSED,
                access_token_encrypted=STORED_CIPHERTEXT,
                created_at=now,
                updated_at=now,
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
            # The order the variants were given in, oldest first
            created_at=now + timedelta(microseconds=number),
            updated_at=now,
        )
        for number, variant in enumerate(variants)
    ]
    async with sessions() as db:
        for row in (user, product, *integrations.values(), *links):
            db.add(row)
            await db.flush()
        await db.commit()
    return Seeded(
        user_id=user.id,
        product_id=product.id,
        integration_ids={key: integration.id for key, integration in integrations.items()},
        link_ids=[link.id for link in links],
    )


async def link_prices(sessions, seeded: Seeded) -> list:
    """The store prices the database holds for the product's links, in the order they were seeded."""
    async with sessions() as db:
        rows = {link.id: link.external_price for link in (await db.execute(select(ProductIntegrationLink))).scalars()}
    return [rows[link_id] for link_id in seeded.link_ids]


# ---------------------------------------------------------------------------
# EcommercePushService.push_price: what an applied recommendation pushes
# ---------------------------------------------------------------------------


@pytest.fixture
def push(fresh):
    """
    push(sessions, seeded, new_price) -> push_price's result, with the product's price set to
    new_price first, as ApprovalService does before it calls push_price. .sent lists what the
    stores were sent: (platform, variant id, price).
    """
    module = fresh("services.pricing.ecommerce_push_service")
    schemas = importlib.import_module("services.integration.schemas")
    sent: list = []
    clients = {}
    for platform in ("shopify", "woocommerce"):
        client = create_autospec(module.EcommerceService, instance=True)

        def update_price(store_url, access_token, request, _platform=platform):
            sent.append((_platform, request.external_variant_id, request.new_price))
            return schemas.PriceUpdateResponse(
                result=schemas.PriceUpdateResult.SUCCESS,
                external_product_id=request.external_product_id,
                old_price=10.0,
            )

        client.update_price.side_effect = update_price
        clients[platform] = client

    async def call(sessions, seeded: Seeded, new_price: str):
        async with sessions() as db:
            product = await db.get(Product, seeded.product_id)
            product.current_price = Decimal(new_price)
            result = await module.EcommercePushService(db).push_price(product)
            if result["success"]:
                await db.commit()
            else:
                await db.rollback()
        return result

    with (
        patch.object(module.EcommercePushService, "_get_service", lambda self, platform: clients[platform.value]),
        patch.object(module, "decrypt_token", MagicMock(return_value=STORE_TOKEN)),
    ):
        yield SimpleNamespace(call=call, sent=sent, module=module)


class TestPlatformNamesFitTheColumn:
    """pricing-r3-1: price_recommendations.applied_to_platform is VARCHAR(50)."""

    async def test_six_shopify_variants_give_shopify_once(self, sessions, push):
        seeded = await seed(sessions, [Variant("shopify", 10.0)] * 6)

        result = await push.call(sessions, seeded, "11.00")

        assert result["success"] is True
        assert result["platform"] == "shopify"
        assert len(result["platform"]) <= 50
        assert result["platforms_pushed"] == 6
        assert sorted(push.sent) == sorted(("shopify", f"variant-{n}", 11.0) for n in range(6))

    async def test_five_woocommerce_variations_give_woocommerce_once(self, sessions, push):
        seeded = await seed(sessions, [Variant("woocommerce", 10.0)] * 5)

        result = await push.call(sessions, seeded, "11.00")

        assert result["success"] is True
        assert result["platform"] == "woocommerce"
        assert len(result["platform"]) <= 50
        assert len(push.sent) == 5

    async def test_two_stores_give_each_name_once(self, sessions, push):
        seeded = await seed(
            sessions, [Variant("shopify", 10.0), Variant("woocommerce", 10.0), Variant("shopify", 10.0)]
        )

        result = await push.call(sessions, seeded, "11.00")

        assert result["success"] is True
        names = result["platform"].split(", ")
        assert sorted(names) == ["shopify", "woocommerce"]  # each once, in the order of the pushes
        assert names[0] == push.sent[0][0]

    async def test_six_shopify_variants_and_five_woocommerce_variations_fit(self, sessions, push):
        """Before: 11 names, 6 x "shopify" and 5 x "woocommerce", 117 characters."""
        seeded = await seed(sessions, [Variant("shopify", 10.0)] * 6 + [Variant("woocommerce", 10.0)] * 5)

        result = await push.call(sessions, seeded, "11.00")

        assert result["success"] is True
        assert sorted(result["platform"].split(", ")) == ["shopify", "woocommerce"]
        assert len(result["platform"]) <= 50
        assert result["platforms_pushed"] == 11
        assert len(push.sent) == 11

    async def test_the_links_are_pushed_oldest_first(self, sessions, push):
        """
        The pushes, and so the names, came in the order the database happened to return the
        links in (the query had no ORDER BY), which changes as rows are updated. The oldest link
        is pushed first now (created_at, then id), the order PriceSyncService chooses a product's
        link by. Here the WooCommerce link is stored first but was made after the Shopify one.
        """
        seeded = await seed(sessions, [Variant("woocommerce", 10.0), Variant("shopify", 10.0)])
        async with sessions() as db:
            woocommerce_link = await db.get(ProductIntegrationLink, seeded.link_ids[0])
            woocommerce_link.created_at += timedelta(seconds=10)  # an UPDATE: the row stays where it is
            await db.commit()

        result = await push.call(sessions, seeded, "11.00")

        assert result["success"] is True
        assert [platform for platform, _variant, _price in push.sent] == ["shopify", "woocommerce"]
        assert result["platform"] == "shopify, woocommerce"


class TestVariantsWithDifferentPrices:
    """pricing-r3-2 / audit-r2-1: one product price is never pushed over variants that have others."""

    async def test_variants_at_10_and_40_are_refused_and_no_store_is_called(self, sessions, push):
        seeded = await seed(sessions, [Variant("shopify", 10.0), Variant("shopify", 40.0)])

        result = await push.call(sessions, seeded, "11.00")

        assert result["success"] is False
        assert result["error_code"] == "VARIANT_PRICES_DIFFER"
        assert result["error"] == VARIANTS_DIFFER_TEXT
        assert result["platform"] is None
        assert push.sent == []
        assert await link_prices(sessions, seeded) == [10.0, 40.0]

    async def test_variants_at_one_price_are_all_pushed(self, sessions, push):
        seeded = await seed(sessions, [Variant("shopify", 10.0), Variant("shopify", 10.0)])

        result = await push.call(sessions, seeded, "11.00")

        assert result["success"] is True
        assert sorted(push.sent) == [("shopify", "variant-0", 11.0), ("shopify", "variant-1", 11.0)]
        assert await link_prices(sessions, seeded) == [11.0, 11.0]

    async def test_a_single_link_is_pushed(self, sessions, push):
        seeded = await seed(sessions, [Variant("shopify", 10.0)])

        result = await push.call(sessions, seeded, "11.00")

        assert result["success"] is True
        assert push.sent == [("shopify", "variant-0", 11.0)]

    async def test_a_single_link_with_an_unknown_store_price_is_pushed(self, sessions, push):
        seeded = await seed(sessions, [Variant("shopify", None)])

        result = await push.call(sessions, seeded, "11.00")

        assert result["success"] is True
        assert push.sent == [("shopify", "variant-0", 11.0)]

    async def test_an_unknown_variant_price_is_refused(self, sessions, push):
        seeded = await seed(sessions, [Variant("shopify", 10.0), Variant("shopify", None)])

        result = await push.call(sessions, seeded, "11.00")

        assert (result["success"], result["error_code"], result["error"]) == (
            False,
            "VARIANT_PRICE_UNKNOWN",
            PRICE_UNKNOWN_TEXT,
        )
        assert push.sent == []

    async def test_prices_a_cent_apart_count_as_one_price(self, sessions, push):
        seeded = await seed(sessions, [Variant("shopify", 10.0), Variant("shopify", 10.01)])

        result = await push.call(sessions, seeded, "11.00")

        assert result["success"] is True
        assert len(push.sent) == 2

    async def test_prices_two_cents_apart_are_refused(self, sessions, push):
        seeded = await seed(sessions, [Variant("shopify", 10.0), Variant("shopify", 10.02)])

        result = await push.call(sessions, seeded, "11.00")

        assert result["error_code"] == "VARIANT_PRICES_DIFFER"
        assert push.sent == []

    async def test_the_prices_of_now_decide_and_not_those_loaded_before(self, sessions, push):
        """POST /push-price loads a link and then waits, while another push gives every link a new price."""
        seeded = await seed(sessions, [Variant("shopify", 10.0), Variant("shopify", 10.0)])
        async with sessions() as db:
            product = await db.get(Product, seeded.product_id)
            link = await db.get(ProductIntegrationLink, seeded.link_ids[0])
            behind_its_back = update(ProductIntegrationLink).execution_options(synchronize_session=False)
            await db.execute(behind_its_back.values(external_price=12.0))
            assert link.external_price == 10.0

            result = await push.module.EcommercePushService(db).push_price(product)

        assert result["success"] is True, result
        assert len(push.sent) == 2

    async def test_two_stores_with_different_prices_are_refused(self, sessions, push):
        seeded = await seed(sessions, [Variant("shopify", 10.0), Variant("woocommerce", 12.0)])

        result = await push.call(sessions, seeded, "11.00")

        assert result["error_code"] == "VARIANT_PRICES_DIFFER"
        assert push.sent == []

    async def test_links_that_are_not_pushed_do_not_count(self, sessions, push):
        """Only the links push_price would push decide: a disabled link or a paused store's link
        keeps its own price and is left alone, as before."""
        seeded = await seed(
            sessions,
            [
                Variant("shopify", 10.0),
                Variant("shopify", 40.0, sync_enabled=False),
                Variant("woocommerce", 55.0, store_active=False),
            ],
        )

        result = await push.call(sessions, seeded, "11.00")

        assert result["success"] is True
        assert push.sent == [("shopify", "variant-0", 11.0)]
        assert await link_prices(sessions, seeded) == [11.0, 40.0, 55.0]


class TestTokenThatCannotBeDecrypted:
    """pricing-r3-10 (Bug 313.01): reconnecting the store stores a token under the current key."""

    async def test_is_a_credentials_failure_and_logs_no_token(self, sessions, push, caplog):
        failure = ValueError("Token decryption failed — reconnect required.")  # decrypt_token's
        seeded = await seed(sessions, [Variant("shopify", 10.0)])
        caplog.set_level(logging.DEBUG, logger="services")  # the application's loggers

        with patch.object(push.module, "decrypt_token", MagicMock(side_effect=failure)):
            result = await push.call(sessions, seeded, "11.00")

        assert result["success"] is False
        assert result["error_code"] == "CREDENTIALS_INVALID_RECONNECT_REQUIRED"
        [detail] = result["details"]
        assert detail["error_code"] == "INVALID_CREDENTIALS"
        assert push.sent == []
        assert "Could not use the saved credentials of integration" in caplog.text  # logged...
        assert STORED_CIPHERTEXT.decode() not in caplog.text  # ...without the stored token
        assert STORE_TOKEN not in caplog.text


class TestOnePriceRefusal:
    """The rule itself (one_price_refusal), on the store prices of a product's links."""

    @pytest.mark.parametrize(
        ("store_prices", "refusal"),
        [
            ([], None),
            ([10.0], None),
            ([None], None),  # one link takes any price
            ([10.0, 10.0], None),
            ([10.0, 10.01], None),  # a cent apart: one price
            ([10.01, 10.0, 10.0], None),
            ([Decimal("10.00"), 10.0], None),
            ([10.0, 10.02], "VARIANT_PRICES_DIFFER"),
            ([10.0, 40.0], "VARIANT_PRICES_DIFFER"),
            ([10.0, None], "VARIANT_PRICE_UNKNOWN"),
            ([None, None], "VARIANT_PRICE_UNKNOWN"),
            ([10.0, float("nan")], "VARIANT_PRICE_UNKNOWN"),
            ([10.0, float("inf")], "VARIANT_PRICE_UNKNOWN"),
            ([None, 10.0, 40.0], "VARIANT_PRICES_DIFFER"),  # the known ones differ: a sync would not help
        ],
    )
    def test_store_prices(self, fresh, store_prices, refusal):
        module = fresh("services.pricing.ecommerce_push_service")

        assert module.one_price_refusal(store_prices) == refusal

    def test_takes_any_iterable(self, fresh):
        module = fresh("services.pricing.ecommerce_push_service")

        assert module.one_price_refusal(price for price in (10.0, 40.0)) == "VARIANT_PRICES_DIFFER"


# ---------------------------------------------------------------------------
# PricePushService.push_all_pending_prices: POST /integrations/{id}/push-prices
# ---------------------------------------------------------------------------


@pytest.fixture
def push_pending(fresh):
    """
    push_pending(sessions, seeded, platform="shopify") -> push_all_pending_prices' summary for
    that store. .sent lists what the store was sent: (variant id, price). The store takes every
    price unless .answer = (PriceUpdateResult name, the store client's error text); its client raises
    .raises[variant id].
    """
    module = fresh("services.integration.price_push_service")
    schemas = importlib.import_module("services.integration.schemas")
    record = SimpleNamespace(call=None, sent=[], module=module, answer=("SUCCESS", None), raises={})
    store = MagicMock()

    async def update_price(store_url, access_token, request):
        record.sent.append((request.external_variant_id, request.new_price))
        if request.external_variant_id in record.raises:
            raise record.raises[request.external_variant_id]
        result, error = record.answer
        return schemas.PriceUpdateResponse(
            result=schemas.PriceUpdateResult[result], external_product_id=request.external_product_id, error=error
        )

    store.update_price = AsyncMock(side_effect=update_price)

    async def call(sessions, seeded: Seeded, platform: str = "shopify"):
        async with sessions() as db:
            return await module.PricePushService(db).push_all_pending_prices(
                seeded.integration_ids[(platform, True)], user_id=seeded.user_id
            )

    record.call = call
    with (
        patch.object(module.SyncService, "get_service", MagicMock(return_value=store)),
        patch.object(module, "decrypt_token", MagicMock(return_value=STORE_TOKEN)),
    ):
        yield record


async def seed_catalogue(sessions, *, products: int) -> Seeded:
    """
    One merchant and one Shopify store with `products` products at 12.00, each linked to one
    variant at 12.00 (nothing to push), except the first: two variants, at 10.00 and 40.00.
    """
    now = datetime.now(UTC)
    user = User(id=uuid4(), email="merchant@example.com", username="merchant", hashed_password="x", is_active=True)
    store = Integration(
        id=uuid4(),
        user_id=user.id,
        platform=EcommercePlatform.SHOPIFY,
        store_url="shopify-0.example.com",
        status=IntegrationStatus.ACTIVE,
        access_token_encrypted=STORED_CIPHERTEXT,
        created_at=now,
        updated_at=now,
    )
    products_made, links = [], []
    for number in range(products):
        product = Product(
            id=uuid4(),
            user_id=user.id,
            name=f"Product {number}",
            sku=f"SKU-{number}",
            base_price=Decimal("12.00"),
            current_price=Decimal("12.00"),
            created_at=now,
            updated_at=now,
        )
        products_made.append(product)
        for variant, price in enumerate([10.0, 40.0] if number == 0 else [12.0]):
            links.append(
                ProductIntegrationLink(
                    id=uuid4(),
                    product_id=product.id,
                    integration_id=store.id,
                    external_product_id=f"gid://shopify/Product/{number}",
                    external_variant_id=f"variant-{number}-{variant}",
                    external_price=price,
                    sync_enabled=True,
                    created_at=now + timedelta(microseconds=len(links)),
                    updated_at=now,
                )
            )
    async with sessions() as db:
        db.add_all([user, store, *products_made, *links])
        await db.commit()
    return Seeded(
        user_id=user.id,
        product_id=products_made[0].id,
        integration_ids={("shopify", True): store.id},
        link_ids=[link.id for link in links],
    )


class TestPushAllPendingPrices:
    """The same rule per product: the product's price is pushed to all its variants, or to none."""

    async def test_variants_at_10_and_40_are_not_pushed(self, sessions, push_pending):
        seeded = await seed(sessions, [Variant("shopify", 10.0), Variant("shopify", 40.0)], current_price="12.00")

        summary = await push_pending.call(sessions, seeded)

        assert push_pending.sent == []
        assert (summary["pushed"], summary["failed"], summary["skipped"]) == (0, 2, 0)
        assert {(error["error_code"], error["error"]) for error in summary["errors"]} == {
            ("VARIANT_PRICES_DIFFER", VARIANTS_DIFFER_TEXT)
        }
        assert await link_prices(sessions, seeded) == [10.0, 40.0]

    async def test_variants_at_one_price_are_all_pushed(self, sessions, push_pending):
        seeded = await seed(sessions, [Variant("shopify", 10.0), Variant("shopify", 10.0)], current_price="12.00")

        summary = await push_pending.call(sessions, seeded)

        assert sorted(push_pending.sent) == [("variant-0", 12.0), ("variant-1", 12.0)]
        assert (summary["pushed"], summary["failed"], summary["skipped"]) == (2, 0, 0)

    async def test_a_single_link_is_pushed(self, sessions, push_pending):
        seeded = await seed(sessions, [Variant("shopify", 10.0)], current_price="12.00")

        summary = await push_pending.call(sessions, seeded)

        assert push_pending.sent == [("variant-0", 12.0)]
        assert summary["pushed"] == 1

    async def test_an_unknown_variant_price_is_refused(self, sessions, push_pending):
        seeded = await seed(sessions, [Variant("shopify", 12.0), Variant("shopify", None)], current_price="12.00")

        summary = await push_pending.call(sessions, seeded)

        assert push_pending.sent == []
        # The link already at the product's price has nothing to push; the other is refused.
        assert (summary["pushed"], summary["failed"], summary["skipped"]) == (0, 1, 1)
        [error] = summary["errors"]
        assert (error["error_code"], error["error"]) == ("VARIANT_PRICE_UNKNOWN", PRICE_UNKNOWN_TEXT)

    async def test_another_stores_price_does_not_count(self, sessions, push_pending):
        """The push goes to one store. The other keeps its price: an applied one goes to both, and is refused."""
        seeded = await seed(sessions, [Variant("shopify", 10.0), Variant("woocommerce", 14.0)], current_price="12.00")

        summary = await push_pending.call(sessions, seeded, "shopify")

        assert push_pending.sent == [("variant-0", 12.0)]
        assert (summary["pushed"], summary["failed"], summary["skipped"]) == (1, 0, 0)
        assert await link_prices(sessions, seeded) == [12.0, 14.0]

    async def test_an_unexpected_error_is_reported_without_its_text(self, sessions, push_pending):
        """And it is that variant's alone: the others are pushed and counted. The links keep the old price until
        every one of them took the new one: two prices would have every later push refused (BUG-1005)."""
        seeded = await seed(sessions, [Variant("shopify", 10.0)] * 3, current_price="12.00")
        push_pending.raises["variant-1"] = RuntimeError("postgresql://app:secret@db/prod refused")

        summary = await push_pending.call(sessions, seeded)

        [error] = summary["errors"]
        assert "secret" not in error["error"]
        assert (error["error_code"], error["external_variant_id"]) == ("UNKNOWN_ERROR", "variant-1")
        assert (summary["pushed"], summary["failed"], summary["skipped"]) == (2, 1, 0)
        assert await link_prices(sessions, seeded) == [10.0, 10.0, 10.0]

    @pytest.mark.parametrize(
        ("result", "code", "text"),
        [
            ("FAILED", "UPDATE_FAILED", "The store did not take the new price"),
            ("UNAUTHORIZED", "INVALID_CREDENTIALS", "The store refused ActualPrice's credentials"),
            ("PRODUCT_NOT_FOUND", "PRODUCT_NOT_FOUND_IN_STORE", "The product was not found in the store"),
            ("RATE_LIMITED", "RATE_LIMITED", "The store refused the update: too many requests"),
        ],
    )
    async def test_a_store_failure_is_reported_with_a_fixed_text(self, sessions, push_pending, result, code, text):
        """
        Each failed link's error was the store client's own text (an exception's, such as
        shopify_pricing's str(e) for a connection error, or the store's answer), and POST
        /integrations/{id}/push-prices returns the summary as it is. A fixed text per error_code
        is returned now (found 2026-12-11 by the round-2b verifier of area push).
        """
        seeded = await seed(sessions, [Variant("shopify", 10.0)], current_price="12.00")
        push_pending.answer = (result, "ConnectError: postgresql://app:secret@db/prod refused")

        summary = await push_pending.call(sessions, seeded)

        [error] = summary["errors"]
        assert (error["error_code"], error["error"]) == (code, text)
        assert (summary["pushed"], summary["failed"]) == (0, 1)
        assert push_pending.sent == [("variant-0", 12.0)]

    async def test_the_variant_check_binds_no_parameter_per_product(self, sessions, push_pending):
        """
        asyncpg refuses a statement with more than 32767 bind parameters. The variant check put
        every product of the store in an IN (...), one parameter each, so a store with more than
        about 32,766 linked products got a 500 from POST /integrations/{id}/push-prices (found
        2026-12-11 by the round-2b verifier of area push). No statement's parameters grow with
        the number of products now. Here 40 products: the first has variants at 10.00 and 40.00
        (refused), the others are in step with the store.
        """
        seeded = await seed_catalogue(sessions, products=40)
        engine = sessions.kw["bind"]
        parameter_counts: list[int] = []

        def count(connection, cursor, statement, parameters, context, executemany):
            parameter_counts.append(len(parameters or ()))

        event.listen(engine.sync_engine, "before_cursor_execute", count)
        try:
            summary = await push_pending.call(sessions, seeded)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", count)

        assert (summary["total"], summary["pushed"], summary["failed"], summary["skipped"]) == (41, 0, 2, 39)
        assert {error["error_code"] for error in summary["errors"]} == {"VARIANT_PRICES_DIFFER"}
        assert push_pending.sent == []
        assert parameter_counts
        assert max(parameter_counts) <= 5, parameter_counts
