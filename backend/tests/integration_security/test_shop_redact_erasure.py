"""
shop/redact erases the shop's data, and nothing else (architecture review C5, 2026-12-16).

Shopify sends shop/redact 48 hours after a shop uninstalls the app; its terms require the
app to delete all data it stores for that store, "the store's business, financial, and
product data". The webhook deleted the sync logs, the product links and the integration
only: the products that came from the shop and everything derived from them stayed, and
deleting the links first lost the record of which products those were.

These tests post signed webhooks to the real route, which runs the real
ShopErasureService on a real AsyncSession (in-memory SQLite, see conftest.py) holding
every table that refers to a product, with foreign keys enforced (PRAGMA foreign_keys),
as PostgreSQL enforces them. Each test compares every row of every table before and
after the webhook.
"""

import base64
import hashlib
import hmac
import importlib
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import JSON, event, select, text, update
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.compiler import compiles
from sqlmodel import SQLModel

SHOP = "my-store.myshopify.com"
OTHER_SHOP = "other-store.myshopify.com"
THIRD_SHOP = "third-store.myshopify.com"
WOO_STORE = "https://woo.example.com"
REDACT = "/api/v1/integrations/shopify/gdpr/shop/redact"

REDACTED = {"status": "acknowledged", "message": "Shop data redacted"}
NOTHING_FOUND = {"status": "acknowledged", "message": "No data found for shop"}

TABLES = (
    "users",
    "subscriptions",
    "payments",
    "pricing_settings",
    "integrations",
    "integration_sync_logs",
    "products",
    "product_integration_links",
    "sentiments",
    "social_mentions",
    "competitors",
    "competitor_products",
    "competitor_price_history",
    "pricing_rules",
    "price_recommendations",
    "recommendation_outcomes",
    "price_history",
    "alert_configurations",
    "alerts",
    "retrospective_audits",
)


@compiles(ARRAY, "sqlite")
def _array_on_sqlite(type_, compiler, **kw):
    """alerts and alert_configurations have Postgres ARRAY columns; SQLite stores the same lists as JSON."""
    return "JSON"


def signed_webhook(payload, secret: str) -> tuple[bytes, dict[str, str]]:
    """Body and headers the way Shopify sends a webhook: base64 HMAC-SHA256 of the raw body."""
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    digest = base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()
    return body, {"X-Shopify-Hmac-Sha256": digest, "Content-Type": "application/json"}


def key(value) -> str:
    """A row id the way the test database returns it (UUID columns are 32 hex characters)."""
    return value.hex if isinstance(value, UUID) else str(value).replace("-", "")


# ---------------------------------------------------------------------------
# The database
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def models(tables):
    def load(name):
        return importlib.import_module(f"models.{name}")

    alert = load("alert")
    pricing_rule = load("pricing_rule")
    return SimpleNamespace(
        **vars(tables),
        PricingSettings=load("pricing_settings").PricingSettings,
        Payment=load("payment").Payment,
        Competitor=load("competitor").Competitor,
        CompetitorProduct=load("competitor_product").CompetitorProduct,
        CompetitorPriceHistory=load("competitor_price_history").CompetitorPriceHistory,
        PricingRule=pricing_rule.PricingRule,
        RuleType=pricing_rule.RuleType,
        RuleAction=pricing_rule.RuleAction,
        PriceRecommendation=load("price_recommendation").PriceRecommendation,
        RecommendationOutcome=load("recommendation_outcome").RecommendationOutcome,
        PriceHistory=load("price_history").PriceHistory,
        AlertConfiguration=alert.AlertConfiguration,
        Alert=alert.Alert,
        AlertType=alert.AlertType,
        RetrospectiveAudit=load("retrospective_audit").RetrospectiveAudit,
    )


@pytest_asyncio.fixture
async def full_db(sqlite, models):
    """conftest's database plus every other table that refers to a product, foreign keys enforced."""
    extra = [
        models.PricingSettings,
        models.Payment,
        models.Competitor,
        models.CompetitorProduct,
        models.CompetitorPriceHistory,
        models.PricingRule,
        models.PriceRecommendation,
        models.RecommendationOutcome,
        models.PriceHistory,
        models.AlertConfiguration,
        models.Alert,
        models.RetrospectiveAudit,
    ]
    sqlite.engine.dialect.colspecs = {**sqlite.engine.dialect.colspecs, ARRAY: JSON}
    async with sqlite.engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all, tables=[model.__table__ for model in extra])
    async with sqlite.engine.connect() as conn:  # the one connection every session uses (StaticPool)
        await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        assert (await conn.exec_driver_sql("PRAGMA foreign_keys")).scalar_one() == 1
    sqlite.statements.clear()
    return sqlite


async def snapshot(db) -> dict[str, dict[str, tuple]]:
    """Every row of every table: table -> {id: the row's (column, value) pairs}."""
    rows = {}
    for table in TABLES:
        result = await db.execute(text(f"SELECT * FROM {table}"))
        rows[table] = {key(row["id"]): tuple(sorted(row.items())) for row in result.mappings().all()}
    await db.rollback()
    return rows


def deleted(before, after) -> dict[str, set[str]]:
    assert all(set(after[table]) <= set(before[table]) for table in TABLES), "rows were added"
    return {table: set(before[table]) - set(after[table]) for table in TABLES if set(before[table]) - set(after[table])}


def changed(before, after) -> dict[str, set[str]]:
    found = {}
    for table in TABLES:
        ids = {row_id for row_id in after[table] if after[table][row_id] != before[table][row_id]}
        if ids:
            found[table] = ids
    return found


# ---------------------------------------------------------------------------
# Building stores
# ---------------------------------------------------------------------------


class World:
    """Users, their stores, their products and everything that refers to a product."""

    def __init__(self, db, models):
        self.db = db
        self.m = models
        self.n = 0
        self.competitor_of: dict[UUID, UUID] = {}

    async def add(self, *rows):
        self.db.add_all(rows)
        await self.db.flush()
        return rows[0] if len(rows) == 1 else rows

    async def user(self, settings=True) -> UUID:
        self.n += 1
        user = await self.add(self.m.User(email=f"merchant{self.n}@example.com", hashed_password="x"))
        if settings:
            subscription = await self.add(self.m.Subscription(user_id=user.id, tier="pro", monthly_price="29.00"))
            await self.add(
                self.m.PricingSettings(user_id=user.id),
                self.m.Payment(user_id=user.id, subscription_id=subscription.id, amount="29.00"),
                self.m.AlertConfiguration(
                    user_id=user.id,
                    name="Price alerts",
                    alert_type=self.m.AlertType.PRICE_RECOMMENDATION,
                    channels=None,
                    product_ids=None,
                ),
                self.m.RetrospectiveAudit(
                    user_id=user.id,
                    analysis_period_start=datetime.now(UTC) - timedelta(days=90),
                    analysis_period_end=datetime.now(UTC),
                    sku_results_json=[{"sku": "SKU-1"}],
                ),
            )
        return user.id

    async def store(self, owner: UUID | None, store_url: str, platform=None, logs: int = 1) -> UUID:
        integration = await self.add(
            self.m.Integration(
                user_id=owner,
                platform=platform or self.m.EcommercePlatform.SHOPIFY,
                store_url=store_url,
                status=self.m.IntegrationStatus.DISCONNECTED,
                access_token_encrypted=b"an-encrypted-access-token",
            )
        )
        for _ in range(logs):
            await self.add(self.m.IntegrationSyncLog(integration_id=integration.id, sync_type="full"))
        return integration.id

    async def product(self, owner: UUID, links=(), audited: bool = False, category: str = "Shoes"):
        """
        A product with one row in every table that refers to a product, linked to each
        integration in `links` (an integration may be named twice: two variants).
        Returns {table: {row keys}} of what was made for it, and .id.
        """
        m = self.m
        self.n += 1
        n = self.n
        product = await self.add(
            m.Product(
                user_id=owner,
                name=f"Shop item {n}",
                sku=f"SKU-{n}",
                description="described by the shop",
                category=category,
                image_url=f"https://cdn.example.com/{n}.png",
                base_price=Decimal("10.00"),
                current_price=Decimal("12.00"),
                cost=Decimal("4.00"),
                min_price=Decimal("8.00"),
                max_price=Decimal("20.00"),
                keywords=["red", "shoe"],
                auto_pricing_enabled=True,
            )
        )
        rows: dict[str, set[str]] = {"products": {key(product.id)}}

        def note(table, row):
            rows.setdefault(table, set()).add(key(row.id))
            return row

        for variant, integration_id in enumerate(links):
            note(
                "product_integration_links",
                await self.add(
                    m.ProductIntegrationLink(
                        product_id=product.id,
                        integration_id=integration_id,
                        external_product_id=f"gid://shopify/Product/{n}",
                        external_variant_id=f"{variant}",
                    )
                ),
            )
        note(
            "sentiments",
            await self.add(
                m.Sentiment(
                    product_id=product.id,
                    source="reddit",
                    raw_text=f"a post about Shop item {n}",
                    compound_score=Decimal("0.500"),
                    positive_score=Decimal("0.600"),
                    negative_score=Decimal("0.100"),
                    neutral_score=Decimal("0.300"),
                )
            ),
        )
        note(
            "social_mentions",
            await self.add(
                m.SocialMention(
                    user_id=owner,
                    product_id=product.id,
                    source="reddit",
                    source_id=f"t3_{n}",
                    content=f"a post about Shop item {n}",
                    author="someone",
                )
            ),
        )
        if owner not in self.competitor_of:
            competitor = await self.add(m.Competitor(user_id=owner, name="Rival", website="https://rival.example"))
            self.competitor_of[owner] = competitor.id
        competitor_product = note(
            "competitor_products",
            await self.add(
                m.CompetitorProduct(
                    product_id=product.id,
                    competitor_id=self.competitor_of[owner],
                    competitor_product_name="Rival item",
                    competitor_product_url=f"https://rival.example/{n}",
                    current_price=Decimal("11.00"),
                )
            ),
        )
        note(
            "competitor_price_history",
            await self.add(
                m.CompetitorPriceHistory(competitor_product_id=competitor_product.id, new_price=Decimal("11.00"))
            ),
        )
        rule = note("pricing_rules", await self.rule(owner, product.id))
        recommendation = note(
            "price_recommendations",
            await self.add(
                m.PriceRecommendation(
                    user_id=owner,
                    product_id=product.id,
                    triggered_rule_id=rule.id,
                    current_price=Decimal("12.00"),
                    recommended_price=Decimal("11.50"),
                    change_percent=Decimal("-4.17"),
                    confidence_score=Decimal("0.80"),
                    reasoning="context snapshot",
                    factors={"scout": {"competitor_prices": ["11.00"]}},
                    valid_until=datetime.now(UTC) + timedelta(hours=48),
                )
            ),
        )
        note(
            "recommendation_outcomes",
            await self.add(
                m.RecommendationOutcome(
                    user_id=owner,
                    recommendation_id=recommendation.id,
                    product_id=product.id,
                    rule_id=rule.id,
                    price_before=Decimal("12.00"),
                    price_after=Decimal("11.50"),
                    price_change_percent=Decimal("-4.17"),
                    revenue_before=Decimal("1200.00"),
                    original_confidence=Decimal("0.80"),
                    price_applied_at=datetime.now(UTC),
                )
            ),
        )
        note(
            "alerts",
            await self.add(
                m.Alert(
                    user_id=owner,
                    alert_type=m.AlertType.PRICE_RECOMMENDATION,
                    title="New recommendation",
                    message=f"Shop item {n}",
                    product_id=product.id,
                    recommendation_id=recommendation.id,
                    channels_sent=None,
                    channels_failed=None,
                )
            ),
        )
        if audited:
            note(
                "price_history",
                await self.add(
                    m.PriceHistory(
                        user_id=owner,
                        product_id=product.id,
                        old_price=Decimal("12.50"),
                        new_price=Decimal("12.00"),
                        change_percent=Decimal("-4.00"),
                        change_reason="sync",
                        recommendation_id=recommendation.id,
                    )
                ),
            )
        return SimpleNamespace(id=product.id, rows=rows)

    async def rule(self, owner: UUID, product_id: UUID | None, **scope):
        return await self.add(
            self.m.PricingRule(
                user_id=owner,
                product_id=product_id,
                name="Match the rival",
                rule_type=self.m.RuleType.COMPETITOR_RELATIVE,
                action=self.m.RuleAction.MATCH_COMPETITOR,
                action_value=Decimal("0"),
                created_at=datetime.now(UTC),
                **scope,
            )
        )


def union(*groups: dict[str, set[str]], skip=()) -> dict[str, set[str]]:
    total: dict[str, set[str]] = {}
    for group in groups:
        for table, ids in group.items():
            if table not in skip and ids:
                total.setdefault(table, set()).update(ids)
    return total


@pytest_asyncio.fixture
async def world(full_db, db, models):
    """
    Two users with two stores each.

    User A: the shop (SHOP, two sync logs) and a WooCommerce store.
      shop_only   linked to the shop only (two variants)            -> erased
      audited     linked to the shop only, has audit rows           -> row kept for the audit rows, emptied
      both        linked to the shop and to the WooCommerce store   -> kept, loses its shop link
      by_hand     made by hand, never linked                        -> kept
      woo         linked to the WooCommerce store only              -> kept
      wider_rule  targets shop_only and the "Shoes" category        -> kept, loses its product_id
      used_rule   targets shop_only, triggered a kept recommendation -> kept, loses its product_id
    User B: two other Shopify shops, products linked to one or both: nothing of B changes.
    """
    w = World(db, models)
    a = await w.user()
    shop = await w.store(a, SHOP, logs=2)
    woo = await w.store(a, WOO_STORE, platform=models.EcommercePlatform.WOOCOMMERCE)
    shop_only = await w.product(a, links=[shop, shop])
    audited = await w.product(a, links=[shop], audited=True)
    both = await w.product(a, links=[shop, woo], audited=True)
    by_hand = await w.product(a, audited=True)
    woo_product = await w.product(a, links=[woo])
    wider_rule = (await w.rule(a, shop_only.id, applies_to_categories=["Shoes"])).id
    used_rule = (await w.rule(a, shop_only.id)).id
    by_hand_recommendation = (
        await w.add(
            models.PriceRecommendation(
                user_id=a,
                product_id=by_hand.id,
                triggered_rule_id=used_rule,
                current_price=Decimal("12.00"),
                recommended_price=Decimal("12.50"),
                change_percent=Decimal("4.17"),
                confidence_score=Decimal("0.70"),
                reasoning="kept",
                valid_until=datetime.now(UTC) + timedelta(hours=48),
            )
        )
    ).id

    b = await w.user()
    other = await w.store(b, OTHER_SHOP)
    third = await w.store(b, THIRD_SHOP)
    b_products = [
        await w.product(b, links=[other], audited=True),
        await w.product(b, links=[third]),
        await w.product(b, links=[other, third]),
    ]
    await db.commit()

    shop_logs = {
        key(row_id)
        for row_id in (
            await db.execute(text("SELECT id FROM integration_sync_logs WHERE integration_id = :i"), {"i": shop.hex})
        ).scalars()
    }
    shop_link_of_both = {
        key(row_id)
        for row_id in (
            await db.execute(
                text("SELECT id FROM product_integration_links WHERE product_id = :p AND integration_id = :i"),
                {"p": both.id.hex, "i": shop.hex},
            )
        ).scalars()
    }
    await db.rollback()
    return SimpleNamespace(
        a=a,
        b=b,
        shop=shop,
        woo=woo,
        other=other,
        third=third,
        shop_only=shop_only,
        audited=audited,
        both=both,
        by_hand=by_hand,
        woo_product=woo_product,
        wider_rule=wider_rule,
        used_rule=used_rule,
        by_hand_recommendation=by_hand_recommendation,
        b_products=b_products,
        shop_logs=shop_logs,
        shop_link_of_both=shop_link_of_both,
    )


def expected_erasure(w) -> dict[str, set[str]]:
    """What erasing SHOP must delete, table by table: nothing more, nothing less."""
    expected = union(
        w.shop_only.rows,
        w.audited.rows,
        {
            "integrations": {key(w.shop)},
            "integration_sync_logs": w.shop_logs,
            "product_integration_links": w.shop_link_of_both,
        },
        skip=("price_history",),  # the audit rows stay
    )
    expected["products"] = {key(w.shop_only.id)}  # the audited product's row stays for its audit rows
    return expected


@pytest.fixture
def client(make_app, routes, network, session_factory):
    return make_app(routes.shopify_gdpr, session=session_factory)


@pytest.fixture
def post(client, settings):
    async def send(payload=None, secret=None, headers=None):
        body, signed_headers = signed_webhook(
            payload if payload is not None else {"shop_id": 954889, "shop_domain": SHOP},
            secret or settings.SHOPIFY_CLIENT_SECRET,
        )
        return await client.post(REDACT, content=body, headers=headers if headers is not None else signed_headers)

    return send


# ---------------------------------------------------------------------------
# The test database enforces what PostgreSQL enforces
# ---------------------------------------------------------------------------


async def test_the_database_refuses_to_delete_a_product_its_audit_rows_refer_to(world, db):
    """
    price_history.product_id is a foreign key without ON DELETE (alembic batch24_001): with
    everything else that refers to it gone, an audited product still cannot be deleted
    while its audit rows exist, and can once they are gone.
    """
    product = {"p": world.audited.id.hex}
    for statement in (
        "DELETE FROM alerts WHERE product_id = :p",
        "DELETE FROM recommendation_outcomes WHERE product_id = :p",
        "DELETE FROM price_recommendations WHERE product_id = :p",
        "DELETE FROM sentiments WHERE product_id = :p",
        "DELETE FROM social_mentions WHERE product_id = :p",
        "DELETE FROM competitor_price_history WHERE competitor_product_id IN "
        "(SELECT id FROM competitor_products WHERE product_id = :p)",
        "DELETE FROM competitor_products WHERE product_id = :p",
        "DELETE FROM pricing_rules WHERE product_id = :p",
        "DELETE FROM product_integration_links WHERE product_id = :p",
    ):
        await db.execute(text(statement), product)

    with pytest.raises(IntegrityError):
        await db.execute(text("DELETE FROM products WHERE id = :p"), product)
    await db.execute(text("DELETE FROM price_history WHERE product_id = :p"), product)
    assert (await db.execute(text("DELETE FROM products WHERE id = :p"), product)).rowcount == 1
    await db.rollback()


# ---------------------------------------------------------------------------
# The erasure
# ---------------------------------------------------------------------------


async def test_shop_redact_erases_the_shops_products_and_everything_derived_from_them(world, db, post, models):
    before = await snapshot(db)

    response = await post()

    after = await snapshot(db)
    assert (response.status_code, response.json()) == (200, REDACTED)
    assert deleted(before, after) == expected_erasure(world)
    # Rows changed in place: the audited product's row, and the two rules that also apply elsewhere.
    assert changed(before, after) == {
        "products": {key(world.audited.id)},
        "pricing_rules": {key(world.wider_rule), key(world.used_rule)},
    }


async def test_a_product_kept_for_its_audit_rows_keeps_them_and_loses_the_shops_data(world, db, post, models):
    response = await post()

    assert response.status_code == 200
    product = await db.get(models.Product, world.audited.id)
    assert (
        product.name,
        product.sku,
        product.description,
        product.category,
        product.image_url,
        product.keywords,
        product.cost,
        product.min_price,
        product.max_price,
        product.is_active,
        product.auto_pricing_enabled,
    ) == ("Erased product", None, None, None, None, [], None, None, None, False, False)
    # The audit row: user, product, old and new price, reason, time.
    [audit] = (
        (await db.execute(text("SELECT * FROM price_history WHERE product_id = :p"), {"p": world.audited.id.hex}))
        .mappings()
        .all()
    )
    assert (Decimal(str(audit["old_price"])), Decimal(str(audit["new_price"])), audit["change_reason"]) == (
        Decimal("12.50"),
        Decimal("12.00"),
        "sync",
    )
    links = await db.execute(
        text("SELECT count(*) FROM product_integration_links WHERE product_id = :p"), {"p": world.audited.id.hex}
    )
    assert links.scalar_one() == 0


async def test_rules_that_apply_elsewhere_are_kept_without_the_erased_product(world, db, post, models):
    await post()

    rules = {rule_id: await db.get(models.PricingRule, rule_id) for rule_id in (world.wider_rule, world.used_rule)}
    assert rules[world.wider_rule].product_id is None
    assert rules[world.wider_rule].applies_to_categories == ["Shoes"]
    assert rules[world.used_rule].product_id is None
    recommendation = await db.get(models.PriceRecommendation, world.by_hand_recommendation)
    assert recommendation.triggered_rule_id == world.used_rule


async def test_a_rule_whose_list_names_only_the_shops_products_goes_with_them(full_db, db, models, post):
    """
    With a product_id or without. A product that stays keeps the rule, but the shop's leave its list,
    the one too whose row is kept for its audit rows.
    """
    w = World(db, models)
    owner = await w.user(settings=False)
    shop = await w.store(owner, SHOP)
    first, second = [await w.product(owner, links=[shop], audited=audited) for audited in (False, True)]
    by_hand = await w.product(owner)
    lists = {"shop": [str(first.id), str(second.id)], "mixed": [str(second.id), str(by_hand.id)]}
    rules = {
        (name, own): (await w.rule(owner, own, applies_to_products=ids)).id
        for name, ids in lists.items()
        for own in (first.id, None)
    }
    await db.commit()
    before = await snapshot(db)

    await post()

    after = await snapshot(db)
    own_rules = union(first.rows, second.rows)["pricing_rules"]
    of_the_shop, mixed = [{key(rule) for (name, _), rule in rules.items() if name == kind} for kind in lists]
    assert deleted(before, after)["pricing_rules"] == own_rules | of_the_shop
    assert changed(before, after) == {"products": {key(second.id)}, "pricing_rules": mixed}
    for own in (first.id, None):
        kept = await db.get(models.PricingRule, rules["mixed", own])
        assert (kept.product_id, kept.applies_to_products) == (None, [str(by_hand.id)])


async def test_the_shops_products_leave_the_alerts_of_the_account(world, db, post, models):
    """The one too whose row is kept for its audit rows. An alert for them alone is switched off."""
    of_the_shop = [str(world.shop_only.id), str(world.audited.id)]
    lists = {"theirs": of_the_shop, "mixed": [*of_the_shop, str(world.both.id)], "every product": None}
    alerts = {
        name: models.AlertConfiguration(
            user_id=world.a, name=name, alert_type=models.AlertType.PRICE_APPLIED, product_ids=listed
        )
        for name, listed in lists.items()
    }
    db.add_all(alerts.values())
    await db.commit()
    ids = {name: alert.id for name, alert in alerts.items()}
    before = await snapshot(db)

    await post()

    after = await snapshot(db)
    assert changed(before, after)["alert_configurations"] == {key(ids["theirs"]), key(ids["mixed"])}
    kept = {name: await db.get(models.AlertConfiguration, alert_id) for name, alert_id in ids.items()}
    assert {name: (alert.product_ids, alert.is_active) for name, alert in kept.items()} == {
        "theirs": ([], False),
        "mixed": ([str(world.both.id)], True),
        "every product": (None, True),
    }


async def test_products_of_the_account_that_are_not_only_the_shops_keep_their_data(world, db, post):
    """Linked to another store too, made by hand, or of another store: only the shop link goes."""
    before = await snapshot(db)

    await post()

    after = await snapshot(db)
    for product in (world.both, world.by_hand, world.woo_product):
        own_rows = union(product.rows, skip=("product_integration_links",))
        for table, ids in own_rows.items():
            assert ids <= set(after[table]), (table, product)
    gone = deleted(before, after)
    assert world.shop_link_of_both <= gone["product_integration_links"]
    assert union(world.both.rows)["product_integration_links"] - world.shop_link_of_both <= set(
        after["product_integration_links"]
    )


async def test_a_kept_outcome_loses_the_ids_its_product_had_in_the_shop(world, db, post, models):
    """
    The stores that took its price are stored with an outcome, with the product's ids there (price_applied_in).
    The product is in the other store too, or its link was deleted: the outcome stays, and of the shop our own id.
    Its ids go too where an earlier connection of the shop holds them, which the merchant has deleted.
    """
    outcomes, link = models.RecommendationOutcome, models.ProductIntegrationLink
    shop, woo, other, before_it = str(world.shop), str(world.woo), str(world.other), str(uuid4())
    of_both = link.product_id == world.both.id
    in_the_shop = (
        await db.execute(select(link.external_product_id).where(of_both, link.integration_id == world.shop))
    ).scalar_one()
    stores_of = {
        world.both.id: {before_it: [in_the_shop], shop: ["gid://shopify/Product/3"], woo: ["17"]},
        world.by_hand.id: {shop: ["gid://shopify/Product/4", "gid://shopify/Product/5"]},
        world.woo_product.id: {woo: ["18"]},
        world.b_products[0].id: {other: ["gid://shopify/Product/6"]},
    }
    for product_id, stores in stores_of.items():
        await db.execute(update(outcomes).where(outcomes.product_id == product_id).values(price_applied_in=stores))
    await db.commit()

    await post()

    kept = (await db.execute(select(outcomes.product_id, outcomes.price_applied_in))).all()
    assert {product_id: stores for product_id, stores in kept if product_id in stores_of} == {
        **stores_of,
        world.both.id: {before_it: [], shop: [], woo: ["17"]},
        world.by_hand.id: {shop: []},
    }


async def test_another_users_stores_and_the_accounts_own_rows_are_untouched(world, db, post):
    before = await snapshot(db)

    await post()

    after = await snapshot(db)
    gone = deleted(before, after)
    b_rows = union(*(product.rows for product in world.b_products))
    for table, ids in b_rows.items():
        assert not ids & gone.get(table, set()), table
    for table in ("users", "subscriptions", "payments", "pricing_settings", "competitors"):
        assert table not in gone and table not in changed(before, after), table
    for table in ("alert_configurations", "retrospective_audits", "price_history"):
        assert table not in gone, table
    remaining = {key(row_id) for row_id in after["integrations"]}
    assert remaining == {key(world.woo), key(world.other), key(world.third)}


async def add_alert(db, models, user_id, product_id, recommendation_id) -> UUID:
    alert = await World(db, models).add(
        models.Alert(
            user_id=user_id,
            alert_type=models.AlertType.PRICE_RECOMMENDATION,
            title="An alert",
            message="about a recommendation",
            product_id=product_id,
            recommendation_id=recommendation_id,
            channels_sent=None,
            channels_failed=None,
        )
    )
    alert_id = alert.id
    await db.commit()
    return alert_id


async def test_an_alert_of_another_account_that_points_at_the_shop_is_not_deleted(world, db, post, models, full_db):
    """
    The erasure deletes alerts of the owners of the shop's integrations only (alerts.user_id
    has an index; alerts.product_id and alerts.recommendation_id have none, and the alerts
    table holds every merchant's rows). An alert of another account that points at a shop
    product and recommendation, which should not exist, is not deleted: the database's
    ON DELETE SET NULL clears its two references, as PostgreSQL does.
    """
    recommendation = UUID(next(iter(world.shop_only.rows["price_recommendations"])))
    alert_id = await add_alert(db, models, world.b, world.shop_only.id, recommendation)
    before = await snapshot(db)
    full_db.statements.clear()

    response = await post()

    after = await snapshot(db)
    assert (response.status_code, response.json()) == (200, REDACTED)
    assert deleted(before, after) == expected_erasure(world)
    assert changed(before, after) == {
        "products": {key(world.audited.id)},
        "pricing_rules": {key(world.wider_rule), key(world.used_rule)},
        "alerts": {key(alert_id)},
    }
    kept = (
        await db.execute(
            text("SELECT user_id, product_id, recommendation_id FROM alerts WHERE id = :i"), {"i": alert_id.hex}
        )
    ).one()
    await db.rollback()
    assert (key(kept.user_id), kept.product_id, kept.recommendation_id) == (key(world.b), None, None)
    alert_deletes = [s for s in full_db.statements if s.startswith("DELETE FROM alerts")]
    assert alert_deletes and all("alerts.user_id IN (" in s for s in alert_deletes)


async def test_an_alert_about_a_shop_recommendation_but_no_product_is_erased(world, db, post, models):
    """An alert that names a recommendation of a shop product, and no product, is the shop's data too."""
    recommendation = UUID(next(iter(world.shop_only.rows["price_recommendations"])))
    alert_id = await add_alert(db, models, world.a, None, recommendation)
    before = await snapshot(db)

    response = await post()

    after = await snapshot(db)
    assert response.status_code == 200
    expected = expected_erasure(world)
    expected["alerts"] = expected["alerts"] | {key(alert_id)}
    assert deleted(before, after) == expected


async def test_a_product_of_another_account_linked_to_the_shop_only_loses_that_link(full_db, db, models, post):
    """An install nobody claimed, linked to some account's product: the product is not the shop's to erase."""
    w = World(db, models)
    owner = await w.user(settings=False)
    stub = await w.store(None, SHOP)
    product = await w.product(owner, links=[stub])
    link, outcome = models.ProductIntegrationLink, models.RecommendationOutcome
    of_the_product = select(link.external_product_id).where(link.product_id == product.id)
    in_the_shop = (await db.execute(of_the_product)).scalar_one()
    await db.execute(
        update(outcome).where(outcome.product_id == product.id).values(price_applied_in={str(stub): [in_the_shop]})
    )
    await db.commit()
    before = await snapshot(db)

    response = await post()

    after = await snapshot(db)
    assert (response.status_code, response.json()) == (200, REDACTED)
    assert deleted(before, after) == {
        "integrations": {key(stub)},
        "integration_sync_logs": set(before["integration_sync_logs"]),
        "product_integration_links": product.rows["product_integration_links"],
    }
    assert changed(before, after) == {"recommendation_outcomes": product.rows["recommendation_outcomes"]}
    applied_in = await db.execute(select(outcome.price_applied_in).where(outcome.product_id == product.id))
    assert applied_in.scalar_one() == {str(stub): []}


async def test_many_products_are_erased_in_chunks(full_db, db, models, post, monkeypatch, routes):
    erasure = importlib.import_module("services.integration.shop_erasure")
    monkeypatch.setattr(erasure, "ID_CHUNK", 2)
    w = World(db, models)
    owner = await w.user(settings=False)
    shop = await w.store(owner, SHOP)
    products = [await w.product(owner, links=[shop], audited=n % 2 == 0) for n in range(5)]
    listed = [str(product.id) for product in [*products, *[await w.product(owner) for _ in range(3)]]]
    wider_rules = [await w.rule(owner, product.id, applies_to_categories=["Shoes"]) for product in products]
    wider_rules.append(await w.rule(owner, None, applies_to_products=listed))
    wider = {key(rule.id) for rule in wider_rules}
    alert = await w.add(
        models.AlertConfiguration(
            user_id=owner, name="Moves", alert_type=models.AlertType.PRICE_APPLIED, product_ids=listed
        )
    )
    alerts = {key(alert.id)}
    await db.commit()
    before = await snapshot(db)
    full_db.statements.clear()

    response = await post()

    # No list of ids is longer than ID_CHUNK, those of the pricing rules and of their products included,
    # and of the products of the alerts.
    in_lists = [found.count("?") for s in full_db.statements for found in re.findall(r"IN \(([?, ]+)\)", s)]
    assert in_lists and max(in_lists) <= 2, in_lists
    after = await snapshot(db)
    assert response.status_code == 200
    audited = [product for n, product in enumerate(products) if n % 2 == 0]
    gone = deleted(before, after)
    assert gone["products"] == {key(product.id) for product in products if product not in audited}
    assert gone["sentiments"] == union(*(product.rows for product in products))["sentiments"]
    assert gone["pricing_rules"] == union(*(product.rows for product in products))["pricing_rules"]
    assert changed(before, after) == {
        "products": {key(product.id) for product in audited},
        "pricing_rules": wider,
        "alert_configurations": alerts,
    }


# ---------------------------------------------------------------------------
# Idempotent, signed, all or nothing
# ---------------------------------------------------------------------------


async def test_a_second_delivery_and_a_shop_never_installed_change_nothing(world, db, post):
    first = await post()
    after_first = await snapshot(db)

    second = await post()
    never_installed = await post({"shop_id": 1, "shop_domain": "never-installed.myshopify.com"})

    assert (first.status_code, first.json()) == (200, REDACTED)
    assert (second.status_code, second.json()) == (200, NOTHING_FOUND)
    assert (never_installed.status_code, never_installed.json()) == (200, NOTHING_FOUND)
    assert await snapshot(db) == after_first


@pytest.mark.parametrize("signature", ["missing", "wrong digest", "another secret"])
async def test_an_unsigned_or_wrongly_signed_webhook_deletes_nothing(world, db, post, client, signature, caplog):
    before = await snapshot(db)
    body = json.dumps({"shop_domain": SHOP}).encode()

    if signature == "missing":
        response = await client.post(REDACT, content=body, headers={"Content-Type": "application/json"})
    elif signature == "wrong digest":
        headers = {"X-Shopify-Hmac-Sha256": "bm90LXRoZS1yaWdodC1kaWdlc3Q=", "Content-Type": "application/json"}
        response = await client.post(REDACT, content=body, headers=headers)
    else:
        response = await post(secret="not-the-client-secret")

    assert response.status_code == 401
    assert await snapshot(db) == before
    # No address: the connection's is that of Railway's edge, the same for every sender (BUG-729).
    assert "HMAC" in caplog.text and "127.0.0.1" not in caplog.text


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"not json", "Payload could not be read"),
        (b"\xff\xfe", "Payload could not be read"),
        (b"[1, 2]", "No shop_domain provided"),
        (b'{"shop_domain": 5}', "No shop_domain provided"),
        (b'{"shop_id": 1}', "No shop_domain provided"),
    ],
)
async def test_a_signed_payload_without_a_shop_deletes_nothing(world, db, post, body, message):
    before = await snapshot(db)

    response = await post(body)

    assert (response.status_code, response.json()) == (200, {"status": "acknowledged", "message": message})
    assert await snapshot(db) == before


async def test_a_failure_in_the_middle_rolls_everything_back(world, db, post, full_db):
    """The products' DELETE fails after their sentiment, recommendations, ... were deleted: none of it stays deleted."""
    before = await snapshot(db)

    def fail_on_products(_conn, _cursor, statement, *_args):
        if statement.startswith("DELETE FROM products"):
            raise RuntimeError("the database went away")

    event.listen(full_db.engine.sync_engine, "before_cursor_execute", fail_on_products)
    full_db.statements.clear()
    try:
        failed = await post()
    finally:
        event.remove(full_db.engine.sync_engine, "before_cursor_execute", fail_on_products)

    assert (failed.status_code, failed.json()) == (500, {"detail": "Shop data could not be redacted"})
    deletes_before_failure = [s.split()[2] for s in full_db.statements if s.startswith("DELETE FROM")]
    assert {"alerts", "sentiments", "price_recommendations"} <= set(deletes_before_failure)
    assert await snapshot(db) == before

    retried = await post()  # Shopify delivers it again

    assert (retried.status_code, retried.json()) == (200, REDACTED)
    assert deleted(before, await snapshot(db)) == expected_erasure(world)


async def test_the_log_names_integration_ids_and_counts_only(world, db, post, caplog):
    caplog.set_level(logging.INFO)

    await post()

    text_logged = "\n".join(record.getMessage() for record in caplog.records)
    assert key(world.shop) in text_logged.replace("-", "")
    assert "'products': 1" in text_logged and "products_kept_for_audit=1" in text_logged
    # One rule of each of the two products; the two that also apply elsewhere are not deleted.
    assert "'pricing_rules': 2" in text_logged and "rules_unscoped=2" in text_logged
    for secret in (SHOP, "my-store", "Shop item", "SKU-", "described by the shop", "a post about"):
        assert secret not in text_logged, secret
