"""
The scheduled jobs do nothing for a closed account (2026-12-24).

They choose rules, products, mentions and stores, not accounts, and went on for one that was closed
or deactivated: a recommendation every hour, its price put into the store, Reddit searches, paid AI
answers, alerts. The other half of BUG-812, which disconnects the stores of such an account.

Two merchants with the same rows, the first one's account closed. The jobs, the services and the
database (SQLite) are real; the stores, Reddit and the sentiment analyzer are stand-ins that note
what they are asked.
"""

import importlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from sqlmodel import SQLModel, select

from tests.hourly_run import run_hourly

from .conftest import SQLITE_TYPES

pytestmark = pytest.mark.timeout(300)

ALERTS_URL = "https://alerts.example/new"


def table(path):
    module, name = path.split(".")
    return getattr(importlib.import_module(f"models.{module}"), name)


@pytest_asyncio.fixture
async def everything(sqlite):
    """Every table of the application."""
    importlib.import_module("models")
    sqlite.engine.dialect.colspecs = {**sqlite.engine.dialect.colspecs, **SQLITE_TYPES}
    async with sqlite.engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)


@pytest_asyncio.fixture
async def merchants(everything, db, tables):
    """The two merchants, the closed one's rows older: the ids of each one's account, product and store."""

    async def add(name, *, is_active, hours_ago):
        then = datetime.now(UTC) - timedelta(hours=hours_ago)
        user = tables.User(email=f"{name}@example.com", hashed_password="x", is_active=is_active)
        product = tables.Product(
            user_id=user.id, name=name, keywords=[name], current_price=Decimal("40.00"), auto_pricing_enabled=True
        )
        store = tables.Integration(  # connected: the account was closed before BUG-812 was fixed
            user_id=user.id,
            platform=tables.EcommercePlatform.SHOPIFY,
            store_url=f"{name}.myshopify.com",
            status=tables.IntegrationStatus.ACTIVE,
            access_token_encrypted=b"token",
        )
        competitor = table("competitor.Competitor")(user_id=user.id, name="Rival")
        for rows in (
            [user],
            [product, store, competitor],
            [
                tables.ProductIntegrationLink(product_id=product.id, integration_id=store.id, external_product_id="1"),
                table("pricing_settings.PricingSettings")(
                    user_id=user.id, blackout_hours_start=0, blackout_hours_end=0
                ),
                table("pricing_rule.PricingRule")(  # always matches
                    user_id=user.id,
                    name="Every hour",
                    rule_type="time_based",
                    applies_to_all_products=True,
                    action="decrease_percent",
                    action_value=Decimal("2.00"),
                    created_at=then,
                ),
                table("competitor_product.CompetitorProduct")(
                    product_id=product.id,
                    competitor_id=competitor.id,
                    competitor_product_name="Theirs",
                    competitor_product_url="https://rival.example/theirs",
                    current_price=Decimal("30.00"),
                ),
                tables.SocialMention(
                    user_id=user.id,
                    product_id=product.id,
                    source="reddit",
                    source_id=name,
                    content=name,
                    author="someone",
                    collected_at=then,
                ),
            ],
        ):
            db.add_all(rows)
            await db.flush()
        await db.commit()
        return SimpleNamespace(id=user.id, product=product.id, store=store.id, created_at=then)

    return SimpleNamespace(
        closed=await add("closed", is_active=False, hours_ago=2), open=await add("open", is_active=True, hours_ago=1)
    )


@pytest_asyncio.fixture
async def inactive_product(merchants, db, tables):
    """A product the open account does not sell any more, with keywords and a competitor's price below its own."""
    product = tables.Product(
        user_id=merchants.open.id, name="Old", keywords=["old"], current_price=Decimal("40.00"), is_active=False
    )
    competitor = table("competitor.Competitor")(user_id=merchants.open.id, name="Another")
    db.add_all([product, competitor])
    await db.flush()
    db.add(
        table("competitor_product.CompetitorProduct")(
            product_id=product.id,
            competitor_id=competitor.id,
            competitor_product_name="Theirs",
            competitor_product_url="https://another.example/theirs",
            current_price=Decimal("30.00"),
        )
    )
    await db.commit()


@pytest.fixture
def rows(session_factory):
    """rows(table) -> its rows, as the database has them now."""

    async def read(model):
        async with session_factory() as session:
            return list((await session.execute(select(model))).scalars().all())

    return read


@pytest.fixture
def stores(real_application_modules, monkeypatch):
    """The merchants' stores: `asked` for the price of which product, and `pushed` to which."""
    seen = SimpleNamespace(asked=[], pushed=[])

    async def get_live_price(self, product, user_id):
        seen.asked.append(product.id)

    async def push(self, product, link, **_):
        seen.pushed.append(product.id)
        return {"platform": "shopify", "success": True, "new_price": float(product.current_price)}

    price_sync = importlib.import_module("services.pricing.price_sync_service")
    monkeypatch.setattr(price_sync.PriceSyncService, "get_live_price", get_live_price)
    ecommerce_push = importlib.import_module("services.pricing.ecommerce_push_service")
    monkeypatch.setattr(ecommerce_push.EcommercePushService, "_push_to_platform", push)
    monkeypatch.setattr(ecommerce_push, "decrypt_token", lambda _encrypted: "token")
    return seen


@pytest.fixture
def pricing(stores, session_factory, monkeypatch):
    module = importlib.import_module("workers.tasks.pricing_tasks")
    monkeypatch.setattr(module, "get_task_session_maker", lambda: session_factory)
    return module


@pytest.fixture
def recommend(db, merchants):
    """recommend(status) -> a recommendation for each merchant's product, one an automatic apply takes."""
    model = table("price_recommendation.PriceRecommendation")

    async def add(status):
        for merchant in (merchants.closed, merchants.open):
            db.add(
                model(
                    user_id=merchant.id,
                    product_id=merchant.product,
                    current_price=Decimal("40.00"),
                    recommended_price=Decimal("39.20"),
                    change_percent=Decimal("-2.00"),
                    confidence_score=Decimal("0.90"),
                    reasoning="Competitors lowered their prices.",
                    factors={"data_source": "rule"},
                    status=status,
                    requires_approval=False,
                    valid_until=datetime.now(UTC) + timedelta(days=1),
                    created_at=merchant.created_at,
                )
            )
        await db.commit()

    return add


class TestThePricingJobs:
    async def test_the_hourly_run_makes_no_recommendation(self, pricing, merchants, stores, rows):
        result = await run_hourly(pricing)

        assert (result["products_checked"], result["recommendations_created"], result["errors"]) == (1, 1, 0)
        assert {row.user_id for row in await rows(table("price_recommendation.PriceRecommendation"))} == {
            merchants.open.id
        }
        assert set(stores.asked) == {merchants.open.product}

    @pytest.mark.parametrize("job", ["the hourly run", "_apply_stuck_recommendations"])
    async def test_no_price_is_changed_automatically(
        self, pricing, merchants, stores, recommend, rows, tables, monkeypatch, job
    ):
        """Nor do a closed account's recommendations, the oldest here, take the place of the others in a run."""
        monkeypatch.setattr(pricing, "_STUCK_BATCH_LIMIT", 1)
        hourly = job == "the hourly run"
        await recommend("pending" if hourly else "auto_approved")

        await (run_hourly(pricing) if hourly else getattr(pricing, job)())

        assert stores.pushed == [merchants.open.product]
        prices = {row.id: row.current_price for row in await rows(tables.Product)}
        assert prices == {merchants.closed.product: Decimal("40.00"), merchants.open.product: Decimal("39.20")}

    @pytest.mark.usefixtures("inactive_product")
    async def test_the_competitor_check_queues_nothing(self, pricing, merchants, monkeypatch):
        """Nor for a product that is not active."""
        queued = MagicMock()
        monkeypatch.setattr(pricing.generate_recommendation_for_product, "delay", queued)

        result = await pricing._check_competitor_prices()

        assert result["significant_changes"] == 1
        assert [call.args for call in queued.call_args_list] == [(str(merchants.open.product), str(merchants.open.id))]

    @pytest.mark.parametrize("account", ["open", "closed"])
    async def test_an_account_closed_after_its_product_was_queued(
        self, pricing, merchants, stores, rows, monkeypatch, account
    ):
        merchant, logger = getattr(merchants, account), MagicMock()
        monkeypatch.setattr(pricing, "logger", logger)

        await pricing._generate_recommendation_for_product(str(merchant.product), str(merchant.id))

        made = [row.product_id for row in await rows(table("price_recommendation.PriceRecommendation"))]
        assert (made, stores.asked) == (([merchant.product],) * 2 if account == "open" else ([], []))
        logger.error.assert_not_called()  # an error line is an issue in Sentry; this is none


class TestTheMentions:
    @pytest.fixture
    def ingestion(self, session_factory, settings, monkeypatch):
        """The ingestion's jobs; `searches`: the keywords Reddit was asked for, `scored`: the posts scored."""
        module = importlib.import_module("workers.tasks.ingestion_tasks")
        monkeypatch.setattr(module, "get_task_session_maker", lambda: session_factory)
        monkeypatch.setattr(settings, "REDDIT_CLIENT_ID", "an-id")
        monkeypatch.setattr(settings, "REDDIT_CLIENT_SECRET", "a-password")
        searches, scored = [], []

        async def search(_factory, keywords, limit):
            searches.append(keywords)
            return []

        async def analyze(self, text, use_ai=True):
            scored.append(text)
            return SimpleNamespace(
                **{"compound": 0.2, "positive": 0.5, "negative": 0.1, "neutral": 0.4, "confidence": 0.8},
                **{"label": "positive", "sources_used": ["vader"], "individual_scores": {"vader": 0.2}},
                **{"emotions": {}, "topics": [], "is_sarcastic": False},
            )

        monkeypatch.setattr(module, "_search_reddit", search)
        monkeypatch.setattr(module, "_broadcast_sentiment_updates", AsyncMock())
        analyzer = importlib.import_module("services.hybrid_sentiment_analyzer").HybridSentimentAnalyzer
        monkeypatch.setattr(analyzer, "analyze", analyze)
        return SimpleNamespace(jobs=module, searches=searches, scored=scored)

    @pytest.mark.usefixtures("inactive_product")
    async def test_no_search_is_queued(self, ingestion, merchants, monkeypatch):
        """Nor for a product that is not active."""
        queued = MagicMock()
        monkeypatch.setattr(ingestion.jobs.fetch_for_product, "apply_async", queued)

        result = await ingestion.jobs._fetch_all_mentions(MagicMock())

        assert result["products_queued"] == 1
        assert [call.kwargs["args"] for call in queued.call_args_list] == [[str(merchants.open.product)]]

    @pytest.mark.parametrize("account", ["open", "closed"])
    async def test_an_account_closed_after_its_search_was_queued(self, ingestion, merchants, monkeypatch, account):
        logger = MagicMock()
        monkeypatch.setattr(ingestion.jobs, "logger", logger)

        await ingestion.jobs._fetch_for_product(MagicMock(), str(getattr(merchants, account).product))

        assert ingestion.searches == ([["open"]] if account == "open" else [])
        logger.error.assert_not_called()

    async def test_no_mention_is_scored(self, ingestion, merchants, rows, tables):
        """Nor do a closed account's mentions, the oldest here, take the place of the others in a batch."""
        await ingestion.jobs._process_pending_mentions(MagicMock(), batch_size=1)

        assert ingestion.scored == ["open"]
        assert {row.content: row.processed for row in await rows(tables.SocialMention)} == {
            "closed": False,
            "open": True,
        }


@pytest.mark.parametrize("account", ["open", "closed"])
async def test_an_alert_is_sent_to_an_open_account_only(merchants, db, session_factory, network, monkeypatch, account):
    alerts = importlib.import_module("models.alert")
    tasks = importlib.import_module("workers.tasks.notification_tasks")
    monkeypatch.setattr(tasks, "_get_task_session_maker", lambda: session_factory)
    network.resolve("alerts.example")
    network.answer("POST", ALERTS_URL, httpx.Response(200))
    kind = alerts.AlertType.COMPETITOR_PRICE_CHANGE
    configuration = alerts.AlertConfiguration(
        user_id=getattr(merchants, account).id,
        name="Prices",
        alert_type=kind,
        channels=[alerts.AlertChannel.WEBHOOK],
        channel_settings={"webhook_url": ALERTS_URL},
    )
    db.add(configuration)
    await db.flush()
    alert = alerts.Alert(
        user_id=configuration.user_id,
        configuration_id=configuration.id,
        alert_type=kind,
        title="t",
        message="m",
        created_at=datetime.now(UTC),
    )
    db.add(alert)
    await db.commit()

    await tasks._dispatch_alert_async(alert.id)

    assert network.sent == ([("POST", ALERTS_URL)] if account == "open" else [])


async def test_the_webhooks_of_its_stores_are_not_renewed(merchants, session_factory, monkeypatch):
    tasks = importlib.import_module("workers.tasks.webhook_tasks")
    queued = MagicMock()
    monkeypatch.setattr(tasks, "get_task_session_maker", lambda: session_factory)
    monkeypatch.setattr(tasks.renew_webhooks_of_integration, "apply_async", queued)

    await tasks._renew_all()

    assert [call.kwargs["args"] for call in queued.call_args_list] == [[str(merchants.open.store)]]
