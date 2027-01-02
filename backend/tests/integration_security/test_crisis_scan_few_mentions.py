"""
GET /api/v1/alerts/crisis-detection gives no verdict on a handful of mentions (2026-12-30).

One negative mention within the period was a "critical sentiment crisis", with a drop measured against
a period without any, and the model was asked to write about it. The scheduled sentiment alert judges
nothing with fewer than 10 scores in each of its two windows (services/notification/alert_rules.py):
the scan asks for as many now. Checked on main.py's application, with the merchant's rows in the database.
"""

import importlib
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.timeout(300)

SCAN = "/api/v1/alerts/crisis-detection"
CRISIS_JSON = json.dumps({"summary": "Reports of breakage.", "actions": ["Reply to reviews"]})


@pytest.fixture
def model(production, monkeypatch):
    generator = importlib.import_module("services.ai_generator").ai_generator
    monkeypatch.setattr(generator, "is_available", lambda: True)
    asked = AsyncMock(return_value=(CRISIS_JSON, "gemini"))
    monkeypatch.setattr(generator, "generate_text", asked)
    return asked


@pytest.fixture
def scan(api, account, engine, tables):
    """scan({"Serum": (recent scores, scores before)}) -> the answer to a merchant with these products."""

    async def run(products, written=None, **params):
        merchant = await account()
        now = datetime.now(UTC)
        hours = params.get("hours", 24)
        async with importlib.import_module("db.session").async_session() as db:
            for number, (name, (recent, before)) in enumerate(products.items()):
                product = tables.Product(user_id=merchant.id, name=name, sku=f"S-{number}")
                db.add(product)
                await db.flush()
                for scores, at in ((recent, now), (before, now - timedelta(hours=hours))):
                    db.add_all(_mention(tables, product, score, at - timedelta(minutes=5), written) for score in scores)
            await db.commit()
        response = await api.get(SCAN, headers=merchant.headers, params=params)
        assert response.status_code == 200, response.text
        return SimpleNamespace(**response.json())

    return run


def _mention(tables, product, score, at, written):
    return tables.Sentiment(
        product_id=product.id,
        source="reddit",
        raw_text="It broke in a day",
        compound_score=Decimal(str(score)),
        positive_score=Decimal(0),
        negative_score=Decimal(0),
        neutral_score=Decimal(1),
        analyzed_at=at,
        published_at=written,
    )


async def test_one_negative_mention_is_no_crisis(scan, model):
    answer = await scan({"Serum": ([-0.9], [])})

    (alert,) = answer.alerts
    assert (answer.crises_detected, answer.ai_powered) == (0, False)
    assert (alert["severity"], alert["too_few_mentions"], alert["negative_mentions"]) == ("watch", True, 1)
    assert alert["ai_summary"] == (
        "Too few mentions to judge Serum: 1 in the last 24 hours, 0 in the 24 hours before. "
        "At least 10 in each are needed."
    )
    assert alert["recommended_actions"][0] == "Read the mentions"
    assert alert["sample_texts"] == ["It broke in a day"]  # the merchant can read what there is
    model.assert_not_awaited()


@pytest.mark.parametrize(
    ("recent", "before", "judged"),
    [(10, 10, True), (9, 10, False), (10, 9, False), (50, 0, False)],
    ids=["ten in each", "nine now", "nine before", "none before"],
)
async def test_a_level_needs_as_many_mentions_as_the_scheduled_alert(scan, model, recent, before, judged):
    """The same rows, asked of the alert's own rule."""
    rules = importlib.import_module("services.notification.alert_rules")
    alert_fires = rules.sentiment_shift_qualifies(
        rules.SENTIMENT_DROP, 0.4, -0.8, before, recent, rules.parse_thresholds(rules.SENTIMENT_DROP, {})
    )
    assert alert_fires is judged

    answer = await scan({"Serum": ([-0.8] * recent, [0.4] * before)})

    (alert,) = answer.alerts
    assert alert["severity"] == ("critical" if judged else "watch")
    assert alert["too_few_mentions"] is not judged
    assert (answer.crises_detected, model.await_count) == ((1, 1) if judged else (0, 0))
    assert alert["ai_summary"].startswith("Reports of breakage." if judged else "Too few mentions to judge Serum")


async def test_posts_of_last_year_are_no_crisis_of_today(scan, model):
    """The first fetch of a new product scores posts of any age at once (BUG-739)."""
    answer = await scan({"Serum": ([-0.8] * 10, [0.4] * 10)}, written=datetime.now(UTC) - timedelta(days=400))

    assert (answer.alerts, answer.crises_detected) == ([], 0)
    model.assert_not_awaited()


async def test_products_with_a_verdict_come_first_and_keep_the_model(scan, model):
    """Five are summarized by the model at most: one without a verdict takes no place among them."""
    judged = {f"Judged {number}": ([-0.2] * 10, [0.02] * 10) for number in range(5)}  # a drop of 22 points: watch

    answer = await scan({"Alone": ([-0.9], [0.9]), **judged})

    assert [alert["product_name"] for alert in answer.alerts][-1] == "Alone"
    assert [alert["severity"] for alert in answer.alerts] == ["watch"] * 6
    assert [alert["ai_powered"] for alert in answer.alerts] == [True] * 5 + [False]
    assert (answer.crises_detected, model.await_count) == (5, 5)


async def test_the_periods_are_those_of_the_scan(scan, model):
    answer = await scan({"Serum": ([-0.9] * 3, [0.5] * 2)}, hours=72)

    assert answer.alerts[0]["ai_summary"].startswith(
        "Too few mentions to judge Serum: 3 in the last 72 hours, 2 in the 72 hours before."
    )
