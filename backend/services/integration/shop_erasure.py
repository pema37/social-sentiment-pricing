# backend/services/integration/shop_erasure.py
"""
Erasure of one Shopify shop's data, for the GDPR shop/redact webhook
(api/v1/routes/integrations/shopify_gdpr.py). 2026-12-16, architecture review finding C5.

Shopify sends shop/redact 48 hours after a shop uninstalls the app, and its terms require
the app to delete all data it stores for that store, "the store's business, financial, and
product data" (https://shopify.dev/docs/apps/build/compliance/privacy-law-compliance).
The webhook used to delete the sync logs, the product links and the integration only: the
products that came from the shop and everything derived from them stayed, and with the
links gone nothing recorded any more which products those were.

What this erases, in one transaction, children before parents:

  1. The shop's integrations: every Shopify integration whose store_url names the shop,
     whoever owns it (is_shop_store_url).
  2. The shop's products: a product linked to one of those integrations, to no integration
     outside them, and owned by the owner of an integration that links it. A product also
     linked to another store of its owner (a WooCommerce store, another shop), a product
     the merchant made by hand and never linked, and a product of another account are not
     the shop's: they lose their link to the shop and nothing else.
  3. Everything derived from the shop's products: recommendations (with their context
     snapshots), their outcomes, alerts, sentiment, social mentions, competitor product
     links and their price history, pricing rules that target those products alone.
  4. The links, the products, the sync logs, the integrations.

What it keeps:

  * price_history, the audit record every pricing mutation must keep (the project's audit
    rule; services/pricing/price_audit.py). Its product_id is a NOT NULL foreign key to
    products, so a shop product that has audit rows cannot be deleted: its row is kept as
    the anchor of those rows, emptied of the shop's catalogue data (name, SKU,
    description, category, image, keywords, cost and price limits) and deactivated. The
    prices in it are the ones the audit rows hold anyway.
  * The account and what belongs to the account rather than to one store: the user,
    pricing settings, subscription and payments, competitors, alert configurations,
    retrospective audits, and the account's other stores.
  * A pricing rule that also applies to something else (all products, other products,
    categories), or that a kept recommendation or outcome refers to: it only loses its
    legacy product_id (a rule with no scope left applies to nothing, see
    services/pricing/rule_evaluator.py).

Idempotent: once the integrations are gone, nothing names the shop any more, and a second
delivery finds no integration and changes nothing.

Cost, and what it is NOT bounded by. The statements are a fixed set per chunk of ID_CHUNK
products, and lists of product and rule ids go out in chunks of ID_CHUNK (well under
asyncpg's limit of 32,767 bind parameters; the shop's integration ids, one or two, go
whole). Most statements use an index (product_id, integration_id, recommendation_id,
competitor_product_id, id; alerts by alerts.user_id, which reads all of the owners'
alerts once per chunk). These do not
(the migrations create no index on alerts.product_id, alerts.recommendation_id or
price_recommendations.triggered_rule_id, ae4a25042fb1 and d99408af71fc):

  * PostgreSQL checks foreign keys row by row. Each deleted product and each deleted
    recommendation fires the alerts foreign key's ON DELETE SET NULL, a scan of the whole
    alerts table (every merchant's rows; nothing purges old alerts). Each deleted pricing
    rule fires the price_recommendations.triggered_rule_id check, a scan of the whole
    price_recommendations table.
  * The lookup of what still refers to a rule reads price_recommendations whole, once per
    chunk of rules (_erase_rules).
  * Finding the shop reads every Shopify integration (store_url is matched in Python).

So the time grows with (the shop's deleted recommendations + products) x the rows of
alerts, plus its deleted rules x the rows of price_recommendations: with the size of the
whole platform, not only with the shop. It runs inside the webhook request, which Shopify
waits for five seconds. A request that outlives it still finishes and commits (the
handler is not cancelled when Shopify disconnects); Shopify records a failed delivery and
retries, and a retry finds no integration and answers "No data found for shop" (a retry
that arrives while the erasure still runs waits for the shop's lock). The remedies are
outside this file: indexes on those three columns, or the erasure in a Celery task.

Logs carry counts and integration ids only: no shop domain, no product data.
"""

import logging
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from uuid import UUID
from zlib import crc32

from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.alert import Alert
from models.competitor_price_history import CompetitorPriceHistory
from models.competitor_product import CompetitorProduct
from models.integration import EcommercePlatform, Integration, IntegrationSyncLog, ProductIntegrationLink
from models.price_history import PriceHistory
from models.price_recommendation import PriceRecommendation
from models.pricing_rule import PricingRule
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.sentiment import Sentiment
from models.social_mention import SocialMention
from services.integration.shopify_auth import InvalidShopDomainError, normalize_shop_domain

logger = logging.getLogger(__name__)

# Ids per IN (...) list. asyncpg refuses a statement with more than 32,767 parameters.
ID_CHUNK = 500

# The name a product row kept for its audit records is left with (products.name is NOT NULL).
ERASED_PRODUCT_NAME = "Erased product"

_NO_SYNC = {"synchronize_session": False}


def is_shop_store_url(store_url: str, shop_domain: str) -> bool:
    """
    True if an integration's store_url is the shop a webhook names.

    Shopify sends the shop host (my-store.myshopify.com). store_url holds the shop the
    way it was entered when the integration was created: that host for App Store
    installs, but POST /oauth/init stores what the merchant typed, which may be
    https://my-store.myshopify.com or the bare store name. They are compared as shop
    hosts, by the rule the Shopify client itself uses to address the shop.
    """
    if store_url == shop_domain:
        return True
    try:
        return normalize_shop_domain(store_url) == normalize_shop_domain(shop_domain)
    except InvalidShopDomainError:
        return False


def _chunks(ids: Iterable[UUID]) -> Iterator[list[UUID]]:
    values = list(ids)
    for start in range(0, len(values), ID_CHUNK):
        yield values[start : start + ID_CHUNK]


@dataclass
class ShopErasureResult:
    """What one erasure did. counts: table name -> rows deleted."""

    integration_ids: list[UUID]
    counts: dict[str, int] = field(default_factory=dict)
    products_kept_for_audit: int = 0
    products_unlinked_only: int = 0
    rules_unscoped: int = 0

    def add(self, table: str, rows: int) -> None:
        self.counts[table] = self.counts.get(table, 0) + max(rows or 0, 0)


class ShopErasureService:
    """Erases the data of one Shopify shop (see the module docstring). Takes the request's session."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def erase_shop(self, shop_domain: str) -> ShopErasureResult | None:
        """
        Erase the shop's data and commit. None if no integration names the shop (nothing
        is changed then). On any error the transaction is rolled back and the error raised.
        """
        try:
            result = await self._erase(shop_domain)
            if result is None:
                await self.session.rollback()  # ends the read transaction and the lock
                return None
            await self.session.commit()
            return result
        except Exception:
            await self.session.rollback()
            raise

    # ------------------------------------------------------------------
    # The steps
    # ------------------------------------------------------------------

    async def _erase(self, shop_domain: str) -> ShopErasureResult | None:
        await self._lock_shop(shop_domain)

        integration_owner = await self._shop_integrations(shop_domain)
        if not integration_owner:
            return None
        integration_ids = list(integration_owner)
        result = ShopErasureResult(integration_ids=integration_ids)

        shop_products, unlinked_only = await self._shop_products(integration_owner)
        result.products_unlinked_only = len(unlinked_only)
        if shop_products:
            # Every shop product's owner is one of these (see _shop_products).
            owners = {owner for owner in integration_owner.values() if owner is not None}
            audited = await self._products_with_audit_rows(shop_products)
            await self._erase_product_data(shop_products, owners, result)
            result.add(ProductIntegrationLink.__tablename__, await self._delete_links(integration_ids))
            to_delete = [product_id for product_id in shop_products if product_id not in audited]
            for chunk in _chunks(to_delete):
                rows = await self._delete(Product, Product.id.in_(chunk))
                result.add(Product.__tablename__, rows)
            kept = [product_id for product_id in shop_products if product_id in audited]
            for chunk in _chunks(kept):
                await self._empty_product_rows(chunk)
            result.products_kept_for_audit = len(kept)
        else:
            result.add(ProductIntegrationLink.__tablename__, await self._delete_links(integration_ids))

        result.add(
            IntegrationSyncLog.__tablename__,
            await self._delete(IntegrationSyncLog, IntegrationSyncLog.integration_id.in_(integration_ids)),
        )
        result.add(Integration.__tablename__, await self._delete(Integration, Integration.id.in_(integration_ids)))
        return result

    async def _lock_shop(self, shop_domain: str) -> None:
        """
        The lock the OAuth callback takes for this shop (api/v1/routes/integrations/oauth.py:
        crc32("shopify:<shop host>")), held until the transaction ends: an install of the
        shop running at the same time waits for the erasure, or the erasure for it.
        """
        try:
            host = normalize_shop_domain(shop_domain)
        except InvalidShopDomainError:
            return  # not a shop host: no install can hold its lock, and only an exact store_url matches it
        key = crc32(f"shopify:{host}".encode()) & 0x7FFFFFFF
        await self.session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})

    async def _shop_integrations(self, shop_domain: str) -> dict[UUID, UUID | None]:
        """integration id -> owner (None for an install nobody has claimed) of every integration of the shop."""
        rows = (
            await self.session.execute(
                select(Integration.id, Integration.store_url, Integration.user_id).where(
                    Integration.platform == EcommercePlatform.SHOPIFY
                )
            )
        ).all()
        return {row.id: row.user_id for row in rows if is_shop_store_url(row.store_url, shop_domain)}

    async def _shop_products(self, integration_owner: dict[UUID, UUID | None]) -> tuple[list[UUID], list[UUID]]:
        """
        (the shop's products, the products linked to the shop that are not the shop's).

        A product is the shop's when every link it has is to an integration of the shop and
        its owner owns one of the integrations of the shop that link it.
        """
        integration_ids = list(integration_owner)
        owners_linking: dict[UUID, set[UUID]] = {}
        rows = await self.session.execute(
            select(ProductIntegrationLink.product_id, ProductIntegrationLink.integration_id).where(
                ProductIntegrationLink.integration_id.in_(integration_ids)
            )
        )
        for product_id, integration_id in rows.all():
            owner = integration_owner[integration_id]
            owners_linking.setdefault(product_id, set())
            if owner is not None:
                owners_linking[product_id].add(owner)
        if not owners_linking:
            return [], []

        linked_elsewhere: set[UUID] = set()
        product_owner: dict[UUID, UUID] = {}
        for chunk in _chunks(owners_linking):
            other_links = await self.session.execute(
                select(ProductIntegrationLink.product_id)
                .where(ProductIntegrationLink.product_id.in_(chunk))
                .where(ProductIntegrationLink.integration_id.notin_(integration_ids))
            )
            linked_elsewhere.update(other_links.scalars().all())
            products = await self.session.execute(select(Product.id, Product.user_id).where(Product.id.in_(chunk)))
            product_owner.update({row.id: row.user_id for row in products.all()})

        shop_products: list[UUID] = []
        unlinked_only: list[UUID] = []
        for product_id, owners in owners_linking.items():
            if product_id not in product_owner:
                continue  # a link to no product: deleted with the links
            if product_id not in linked_elsewhere and product_owner[product_id] in owners:
                shop_products.append(product_id)
            else:
                unlinked_only.append(product_id)
        return shop_products, unlinked_only

    async def _products_with_audit_rows(self, product_ids: Sequence[UUID]) -> set[UUID]:
        audited: set[UUID] = set()
        for chunk in _chunks(product_ids):
            rows = await self.session.execute(
                select(PriceHistory.product_id).where(PriceHistory.product_id.in_(chunk)).distinct()
            )
            audited.update(rows.scalars().all())
        return audited

    async def _erase_product_data(
        self, product_ids: Sequence[UUID], owners: set[UUID], result: ShopErasureResult
    ) -> None:
        """
        Everything that refers to the shop's products, except their audit rows (price_history).
        owners: the owners of the shop's integrations, who own every one of these products.
        """
        erased = set(product_ids)
        rule_ids: set[UUID] = set()
        for chunk in _chunks(product_ids):
            # A subquery, not a list of ids: a product gathers a recommendation per run, and
            # a list of those for ID_CHUNK products could pass the bind-parameter limit.
            recommendations = select(PriceRecommendation.id).where(PriceRecommendation.product_id.in_(chunk))
            # alerts.product_id and alerts.recommendation_id have no index and the table holds
            # every merchant's alerts: the owners' alerts are found by alerts.user_id, which
            # has one. An alert of another account that points here is not deleted; the
            # foreign keys' ON DELETE SET NULL clears its references when the rows go.
            alert_match = Alert.user_id.in_(owners) & (
                Alert.product_id.in_(chunk) | Alert.recommendation_id.in_(recommendations)
            )
            outcome_match = RecommendationOutcome.product_id.in_(chunk) | RecommendationOutcome.recommendation_id.in_(
                recommendations
            )
            result.add(Alert.__tablename__, await self._delete(Alert, alert_match))
            result.add(RecommendationOutcome.__tablename__, await self._delete(RecommendationOutcome, outcome_match))
            result.add(
                PriceRecommendation.__tablename__,
                await self._delete(PriceRecommendation, PriceRecommendation.product_id.in_(chunk)),
            )
            result.add(Sentiment.__tablename__, await self._delete(Sentiment, Sentiment.product_id.in_(chunk)))
            result.add(
                SocialMention.__tablename__, await self._delete(SocialMention, SocialMention.product_id.in_(chunk))
            )
            competitor_product_ids = select(CompetitorProduct.id).where(CompetitorProduct.product_id.in_(chunk))
            result.add(
                CompetitorPriceHistory.__tablename__,
                await self._delete(
                    CompetitorPriceHistory,
                    CompetitorPriceHistory.competitor_product_id.in_(competitor_product_ids),
                ),
            )
            result.add(
                CompetitorProduct.__tablename__,
                await self._delete(CompetitorProduct, CompetitorProduct.product_id.in_(chunk)),
            )
            rules = await self.session.execute(select(PricingRule.id).where(PricingRule.product_id.in_(chunk)))
            rule_ids.update(rules.scalars().all())

        if rule_ids:
            await self._erase_rules(rule_ids, erased, result)

    async def _erase_rules(self, rule_ids: set[UUID], erased: set[UUID], result: ShopErasureResult) -> None:
        """
        Pricing rules whose legacy product_id is one of the shop's products. Deleted when
        that is all they apply to and nothing kept refers to them; otherwise they keep their
        other scope and lose the product_id (the foreign key would stop the product's delete).
        Runs after the shop's recommendations and outcomes are deleted: what still refers to
        a rule then is kept data.
        """
        erased_text = {str(product_id) for product_id in erased}
        ids = list(rule_ids)
        referenced: set[UUID] = set()
        for chunk in _chunks(ids):
            # price_recommendations.triggered_rule_id has no index: this reads the whole table
            # once per chunk of rules. It is not narrowed to the owners on purpose: a
            # recommendation of any account that refers to a rule would make the rule's DELETE
            # fail, and the whole erasure with it.
            by_recommendation = await self.session.execute(
                select(PriceRecommendation.triggered_rule_id).where(PriceRecommendation.triggered_rule_id.in_(chunk))
            )
            referenced.update(by_recommendation.scalars().all())
            by_outcome = await self.session.execute(
                select(RecommendationOutcome.rule_id).where(RecommendationOutcome.rule_id.in_(chunk))
            )
            referenced.update(by_outcome.scalars().all())

        rows = []
        for chunk in _chunks(ids):
            found = await self.session.execute(
                select(
                    PricingRule.id,
                    PricingRule.applies_to_all_products,
                    PricingRule.applies_to_products,
                    PricingRule.applies_to_categories,
                ).where(PricingRule.id.in_(chunk))
            )
            rows.extend(found.all())
        to_delete: list[UUID] = []
        to_unscope: list[UUID] = []
        for row in rows:
            only_shop_products = (
                not row.applies_to_all_products
                and not row.applies_to_categories
                and all(str(item) in erased_text for item in (row.applies_to_products or []))
            )
            if only_shop_products and row.id not in referenced:
                to_delete.append(row.id)
            else:
                to_unscope.append(row.id)
        for chunk in _chunks(to_delete):
            result.add(PricingRule.__tablename__, await self._delete(PricingRule, PricingRule.id.in_(chunk)))
        for chunk in _chunks(to_unscope):
            await self.session.execute(
                update(PricingRule)
                .where(PricingRule.id.in_(chunk))
                .values(product_id=None)
                .execution_options(**_NO_SYNC)
            )
        result.rules_unscoped += len(to_unscope)

    async def _delete_links(self, integration_ids: Sequence[UUID]) -> int:
        return await self._delete(ProductIntegrationLink, ProductIntegrationLink.integration_id.in_(integration_ids))

    async def _empty_product_rows(self, product_ids: Sequence[UUID]) -> None:
        """Keep a product row its audit rows refer to, without the shop's catalogue data."""
        await self.session.execute(
            update(Product)
            .where(Product.id.in_(product_ids))
            .values(
                name=ERASED_PRODUCT_NAME,
                sku=None,
                description=None,
                category=None,
                image_url=None,
                keywords=[],
                cost=None,
                min_price=None,
                max_price=None,
                is_active=False,
                auto_pricing_enabled=False,
            )
            .execution_options(**_NO_SYNC)
        )

    async def _delete(self, model: type, condition) -> int:
        outcome = await self.session.execute(delete(model).where(condition).execution_options(**_NO_SYNC))
        return outcome.rowcount or 0
