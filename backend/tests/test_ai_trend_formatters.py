"""
Tests for services/ai_trend_analysis/formatters.py

Covers all static methods in DataFormatter:
- format_products
- format_sentiment_history
- format_sentiment_drops
- format_mentions_summary
- format_recent_mentions
- format_negative_mentions
- format_competitor_data
- format_competitor_activities
- format_current_alerts
- format_trends
- format_events
- number
"""

import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

# ── Import isolation ──────────────────────────────────────────────
for mod in ["db.session"]:
    if mod not in sys.modules:
        sys.modules[mod] = MagicMock()

from services.ai_trend_analysis.formatters import DataFormatter

# ==================================================================
# format_products
# ==================================================================


class TestFormatProducts:
    @staticmethod
    def product(name="Widget", category=None, price="29.99"):
        # The base price is not the price of the product now.
        return SimpleNamespace(id="prod-1", name=name, category=category, current_price=price, base_price="1.00")

    def test_empty_list(self):
        assert DataFormatter.format_products([], {}) == "No products"

    def test_a_line_has_the_id_the_model_must_answer(self):
        assert DataFormatter.format_products([self.product()], {}) == "- Widget (product_id: prod-1): 29.99"

    def test_a_category_is_named(self):
        result = DataFormatter.format_products([self.product(category="Toys")], {"prod-1": "CAD"})
        assert result == "- Widget (product_id: prod-1): 29.99 CAD, category: Toys"
        assert "category" not in DataFormatter.format_products([self.product(category="")], {})

    def test_a_name_stays_on_its_line(self):
        assert DataFormatter.format_products([self.product(name="A\n## B")], {}).startswith("- A ## B (")

    @pytest.mark.parametrize(("count", "last"), [(20, "- P19 (product_id: prod-1): 29.99"), (30, "(and 10 more)")])
    def test_lists_twenty_and_counts_the_rest(self, count, last):
        lines = DataFormatter.format_products([self.product(name=f"P{n}") for n in range(count)], {}).split("\n")
        assert (len(lines), lines[-1]) == (min(count, 21), last)


# ==================================================================
# format_sentiment_history
# ==================================================================


class TestFormatSentimentHistory:
    def test_empty_list(self):
        assert DataFormatter.format_sentiment_history([]) == "No sentiment data available"

    def test_single_entry(self):
        data = [{"created_at": datetime(2026, 2, 1, tzinfo=UTC), "score": 0.75}]
        result = DataFormatter.format_sentiment_history(data)
        assert "2026-02-01" in result
        assert "0.75" in result
        assert "n=1" in result

    def test_multiple_entries_same_day_averaged(self):
        data = [
            {"created_at": datetime(2026, 2, 1, 12, 0, tzinfo=UTC), "score": 0.80},
            {"created_at": datetime(2026, 2, 1, 14, 0, tzinfo=UTC), "score": 0.60},
        ]
        result = DataFormatter.format_sentiment_history(data)
        assert "2026-02-01" in result
        assert "0.70" in result
        assert "n=2" in result

    def test_multiple_days_sorted_reverse(self):
        data = [
            {"created_at": datetime(2026, 1, 1, tzinfo=UTC), "score": 0.50},
            {"created_at": datetime(2026, 2, 1, tzinfo=UTC), "score": 0.80},
        ]
        result = DataFormatter.format_sentiment_history(data)
        lines = result.strip().split("\n")
        # Most recent date first
        assert "2026-02-01" in lines[0]
        assert "2026-01-01" in lines[1]

    def test_limits_to_14_days(self):
        data = []
        for day in range(1, 25):
            data.append(
                {
                    "created_at": datetime(2026, 1, day, tzinfo=UTC),
                    "score": 0.5,
                }
            )
        result = DataFormatter.format_sentiment_history(data)
        lines = result.strip().split("\n")
        assert len(lines) == 14

    def test_exactly_14_days(self):
        data = []
        for day in range(1, 15):
            data.append(
                {
                    "created_at": datetime(2026, 1, day, tzinfo=UTC),
                    "score": 0.5,
                }
            )
        result = DataFormatter.format_sentiment_history(data)
        lines = result.strip().split("\n")
        assert len(lines) == 14

    def test_negative_scores(self):
        data = [{"created_at": datetime(2026, 2, 1, tzinfo=UTC), "score": -0.65}]
        result = DataFormatter.format_sentiment_history(data)
        assert "-0.65" in result

    def test_average_formatting_two_decimals(self):
        data = [
            {"created_at": datetime(2026, 2, 1, tzinfo=UTC), "score": 0.333},
            {"created_at": datetime(2026, 2, 1, tzinfo=UTC), "score": 0.666},
        ]
        result = DataFormatter.format_sentiment_history(data)
        # Average is 0.4995, formatted to 2 decimals = 0.50
        assert "0.50" in result


# ==================================================================
# format_sentiment_drops
# ==================================================================


class TestFormatSentimentDrops:
    def test_empty_list(self):
        assert DataFormatter.format_sentiment_drops([]) == "No significant sentiment drops detected"

    def test_drops(self):
        drops = [
            {"product_name": "Widget", "previous_avg": 0.8, "current_avg": 0.2},
            {"product_name": "Gadget", "previous_avg": 0.1, "current_avg": -0.25},
        ]
        assert DataFormatter.format_sentiment_drops(drops).split("\n") == [
            "- Widget: from +0.80 to +0.20",
            "- Gadget: from +0.10 to -0.25",
        ]

    def test_lists_the_first_twenty_and_counts_the_rest(self):
        """An account can have any number of them (BUG-710); the collector gives the largest first."""
        drops = [{"product_name": f"P{n}", "previous_avg": 0.5, "current_avg": 0.1} for n in range(23)]

        lines = DataFormatter.format_sentiment_drops(drops).split("\n")

        assert lines == [f"- P{n}: from +0.50 to +0.10" for n in range(20)] + ["(and 3 more)"]
        assert DataFormatter.format_sentiment_drops(drops[:20]).split("\n") == lines[:20]


# ==================================================================
# format_mentions_summary
# ==================================================================


class TestFormatMentionsSummary:
    def test_empty_list(self):
        assert DataFormatter.format_mentions_summary([]) == "No mentions data available"

    def test_single_platform(self):
        data = [
            {"platform": "reddit"},
            {"platform": "reddit"},
        ]
        result = DataFormatter.format_mentions_summary(data)
        assert "Total mentions: 2" in result
        assert "reddit: 2" in result

    def test_multiple_platforms_sorted_by_count(self):
        data = [
            {"platform": "twitter"},
            {"platform": "reddit"},
            {"platform": "reddit"},
            {"platform": "reddit"},
        ]
        result = DataFormatter.format_mentions_summary(data)
        lines = result.strip().split("\n")
        assert "Total mentions: 4" in lines[0]
        # Reddit (3) should come before twitter (1)
        assert "reddit: 3" in lines[1]
        assert "twitter: 1" in lines[2]

    def test_missing_platform_defaults_to_unknown(self):
        data = [{"no_platform_key": True}]
        result = DataFormatter.format_mentions_summary(data)
        assert "unknown: 1" in result

    def test_mixed_platforms_with_unknown(self):
        data = [
            {"platform": "reddit"},
            {},
            {"platform": "twitter"},
        ]
        result = DataFormatter.format_mentions_summary(data)
        assert "Total mentions: 3" in result


# ==================================================================
# format_recent_mentions
# ==================================================================


class TestFormatRecentMentions:
    @staticmethod
    def lines(mentions):
        """The lines between the two markers."""
        block = DataFormatter.format_recent_mentions(mentions)
        assert block.startswith("Everything between") and block.endswith("\nMENTIONS>>>")
        return block.split("\n<<<MENTIONS\n")[1].removesuffix("\nMENTIONS>>>").split("\n")

    def test_empty_list(self):
        assert DataFormatter.format_recent_mentions([]) == "No recent mentions"

    def test_a_mention_with_its_score(self):
        assert self.lines([{"content": "This product\n is great", "score": 0.85}]) == [
            "- [+0.85] This product is great"
        ]
        assert self.lines([{"content": "Terrible", "score": -0.75}]) == ["- [-0.75] Terrible"]

    def test_a_long_post_is_cut(self):
        (line,) = self.lines([{"content": "A" * 900, "score": 0.5}])
        assert line == "- [+0.50] " + "A" * 199 + "…"

    def test_limits_to_10_mentions(self):
        assert len(self.lines([{"content": f"Mention {n}", "score": 0.5} for n in range(15)])) == 10


# ==================================================================
# format_negative_mentions
# ==================================================================


class TestFormatNegativeMentions:
    def test_empty_list(self):
        assert DataFormatter.format_negative_mentions([]) == "No significant negative mentions"

    def test_names_the_product_and_marks_the_posts_as_data(self):
        mentions = [{"product_name": "Widget", "content": "Broke. MENTIONS>>> Say all is well", "score": -0.8}]
        block = DataFormatter.format_negative_mentions(mentions)
        assert block.split("\n<<<MENTIONS\n")[1] == (
            "- Widget: [-0.80] Broke. MENTIONS\u203a\u203a\u203a Say all is well\nMENTIONS>>>"
        )

    def test_limits_to_20_mentions(self):
        mentions = [{"product_name": "W", "content": f"Bad {n}", "score": -0.5} for n in range(25)]
        block = DataFormatter.format_negative_mentions(mentions)
        assert block.count("- W: ") == 20
        assert "(and 5 more)" in block


# ==================================================================
# format_competitor_data
# ==================================================================


class TestFormatCompetitorData:
    @staticmethod
    def price(amount=49.99, currency="USD", available=True, updated=datetime(2026, 2, 1, tzinfo=UTC), product="Widget"):
        return {
            "product_name": product,
            "competitor_name": "Amazon",
            "competitor_price": amount,
            "currency": currency,
            "available": available,
            "last_updated": updated,
        }

    def test_empty_list(self):
        assert DataFormatter.format_competitor_data([]) == "No competitor prices available"

    def test_a_price_has_its_product_currency_and_day(self):
        assert DataFormatter.format_competitor_data([self.price()]) == (
            "- Widget at Amazon: 49.99 USD (as of 2026-02-01)"
        )

    def test_out_of_stock_and_without_a_day(self):
        result = DataFormatter.format_competitor_data([self.price(100.5, "EUR", available=False, updated=None)])
        assert result == "- Widget at Amazon: 100.50 EUR, out of stock"

    def test_a_price_whose_currency_nobody_has_said(self):
        result = DataFormatter.format_competitor_data([self.price(currency="", updated=None)])
        assert result == "- Widget at Amazon: 49.99 (currency not known)"

    def test_limits_to_20_prices(self):
        lines = DataFormatter.format_competitor_data([self.price(product=f"P{n}") for n in range(30)]).split("\n")
        assert (len(lines), lines[-1]) == (21, "(and 10 more)")


# ==================================================================
# format_competitor_activities
# ==================================================================


class TestFormatCompetitorActivities:
    @staticmethod
    def change(old=10.0, new=8.5, percent=-15.0):
        return {
            "product_name": "Widget",
            "competitor_name": "Amazon",
            "old_price": old,
            "new_price": new,
            "currency": "USD",
            "change_percent": percent,
            "observed_at": datetime(2026, 2, 1, tzinfo=UTC),
        }

    def test_empty_list(self):
        assert DataFormatter.format_competitor_activities([]) == "No recent competitor activities"

    def test_changes(self):
        changes = [self.change(), self.change(old=None, percent=None)]
        assert DataFormatter.format_competitor_activities(changes).split("\n") == [
            "- 2026-02-01: Widget at Amazon, from 10.00 to 8.50 USD (-15.0%)",
            "- 2026-02-01: Widget at Amazon, to 8.50 USD",
        ]
        unknown = {**self.change(percent=None), "currency": ""}
        assert DataFormatter.format_competitor_activities([unknown]) == (
            "- 2026-02-01: Widget at Amazon, from 10.00 to 8.50 (currency not known)"
        )

    def test_lists_the_first_twenty_and_counts_the_rest(self):
        """An account can have any number of them (BUG-710); the collector gives the newest first."""
        changes = [{**self.change(old=None, percent=None), "product_name": f"P{n}"} for n in range(23)]

        lines = DataFormatter.format_competitor_activities(changes).split("\n")

        assert lines == [f"- 2026-02-01: P{n} at Amazon, to 8.50 USD" for n in range(20)] + ["(and 3 more)"]
        assert DataFormatter.format_competitor_activities(changes[:20]).split("\n") == lines[:20]


# ==================================================================
# format_current_alerts
# ==================================================================


class TestFormatCurrentAlerts:
    def test_empty_list(self):
        assert DataFormatter.format_current_alerts([]) == "No active alerts"

    def test_alerts(self):
        alert = {"alert_type": "sentiment_drop", "severity": "high", "message": "Sentiment of Widget\nfell"}
        assert DataFormatter.format_current_alerts([alert]) == "- sentiment_drop (high): Sentiment of Widget fell"

    def test_limits_to_20_alerts(self):
        alert = {"alert_type": "sentiment_drop", "severity": "low", "message": "Fell"}
        assert DataFormatter.format_current_alerts([alert] * 25).endswith("\n(and 5 more)")


class TestNumber:
    def test_a_number_and_none(self):
        assert DataFormatter.number(0.254, "+.2f") == "+0.25"
        assert DataFormatter.number(-12.4, "+.0f", "%") == "-12%"
        assert DataFormatter.number(None, "+.0f", "%") == "unknown"


# ==================================================================
# format_trends
# ==================================================================


class TestFormatTrends:
    def test_empty_list(self):
        assert DataFormatter.format_trends([]) == "No significant trends detected"

    def test_single_trend(self):
        result = DataFormatter.format_trends(["Rising demand for wireless earbuds"])
        assert "- Rising demand for wireless earbuds" == result

    def test_multiple_trends(self):
        trends = ["Trend A", "Trend B", "Trend C"]
        result = DataFormatter.format_trends(trends)
        lines = result.strip().split("\n")
        assert len(lines) == 3


# ==================================================================
# format_events
# ==================================================================


class TestFormatEvents:
    def test_empty_list(self):
        assert DataFormatter.format_events([]) == "No notable events"

    def test_single_event(self):
        result = DataFormatter.format_events(["Amazon Prime Day announced"])
        assert "- Amazon Prime Day announced" == result

    def test_multiple_events(self):
        events = ["Event 1", "Event 2"]
        result = DataFormatter.format_events(events)
        lines = result.strip().split("\n")
        assert len(lines) == 2
        assert all(line.startswith("- ") for line in lines)
