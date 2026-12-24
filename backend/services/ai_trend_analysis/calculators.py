"""
Calculation utilities for trend analysis.
Handles sentiment calculations, trend detection, and metrics.
"""

from datetime import UTC, datetime, timedelta


class TrendCalculators:
    """Calculation methods for trend analysis metrics."""

    # ==========================================
    # Sentiment Calculations
    # ==========================================

    @staticmethod
    def calculate_avg_sentiment(sentiment_data: list[dict]) -> float:
        """Calculate average sentiment score."""
        if not sentiment_data:
            return 0.0
        scores = [s["score"] for s in sentiment_data]
        return sum(scores) / len(scores)

    @staticmethod
    def calculate_sentiment_trend(sentiment_data: list[dict]) -> str:
        """Determine overall sentiment trend."""
        if len(sentiment_data) < 7:
            return "stable"

        # Compare first half vs second half
        mid = len(sentiment_data) // 2
        recent = [s["score"] for s in sentiment_data[:mid]]
        older = [s["score"] for s in sentiment_data[mid:]]

        recent_avg = sum(recent) / len(recent) if recent else 0
        older_avg = sum(older) / len(older) if older else 0

        diff = recent_avg - older_avg
        if diff > 0.1:
            return "rising"
        elif diff < -0.1:
            return "falling"
        return "stable"

    @staticmethod
    def calculate_sentiment_volatility(sentiment_data: list[dict]) -> float:
        """Calculate sentiment score volatility (standard deviation)."""
        if len(sentiment_data) < 2:
            return 0.0

        scores = [s["score"] for s in sentiment_data]
        mean = sum(scores) / len(scores)
        variance = sum((s - mean) ** 2 for s in scores) / len(scores)
        return variance**0.5

    @staticmethod
    def product_signals(mentions: list[tuple[datetime, float]], days: int, now: datetime | None = None) -> dict:
        """
        What the opportunity prompt says about one product's mentions: (when, score) pairs of the
        last `days` days. None stands for what the mentions cannot tell.

        BUG-659 (2026-12-23): the "7-day average" was the mean of the newest seven mentions, a
        week's mentions were stated as "current daily mentions" beside a daily average, and the
        change of the volume was always 0.
        """

        def mean(scores: list[float]) -> float | None:
            return sum(scores) / len(scores) if scores else None

        now = now or datetime.now(UTC)
        week_ago = now - timedelta(days=7)
        week = [score for when, score in mentions if when >= week_ago]
        before = [score for when, score in mentions if when < week_ago]
        newest = max((when for when, _score in mentions), default=None)
        current = [score for when, score in mentions if newest and when > newest - timedelta(days=1)]

        trend = "unknown"
        if len(week) >= 3 and len(before) >= 3:
            change = mean(week) - mean(before)
            trend = "rising" if change > 0.1 else "falling" if change < -0.1 else "stable"

        daily_volume = len(week) / 7
        avg_volume = volume_change = None
        if before:
            # From the first mention on: a product collected for ten days has no thirty days' average.
            oldest = min(when for when, _score in mentions)
            avg_volume = len(before) / min(max((week_ago - oldest).total_seconds() / 86400, 1), max(days - 7, 1))
            volume_change = (daily_volume - avg_volume) / avg_volume * 100

        return {
            "current": mean(current),
            "avg_7d": mean(week),
            "avg_30d": mean(week + before),
            "trend": trend,
            "daily_volume": daily_volume,
            "avg_volume": avg_volume,
            "volume_change": volume_change,
        }

    # ==========================================
    # Volume Calculations
    # ==========================================

    @staticmethod
    def calculate_volume_change(mentions_data: list[dict], days: int) -> float | None:
        """
        The change of the mention volume in percent, the newer half of the days against the older
        one. None when there is nothing to compare with; it was 0, "no change", to the model.
        """
        if not mentions_data or days < 14:
            return None

        mid_date = datetime.now(UTC) - timedelta(days=days // 2)
        recent = [m for m in mentions_data if m["created_at"] >= mid_date]
        older = [m for m in mentions_data if m["created_at"] < mid_date]

        if not older:
            return None

        recent_daily = len(recent) / (days // 2)
        older_daily = len(older) / (days // 2)

        if older_daily == 0:
            return 100.0 if recent_daily > 0 else 0.0

        return ((recent_daily - older_daily) / older_daily) * 100

    # ==========================================
    # Competitor Calculations
    # ==========================================

    @staticmethod
    def summarize_competitor_changes(activities: list[dict]) -> str:
        """The price changes of DataCollector.get_recent_competitor_activities in one line."""
        changes = [a["change_percent"] for a in activities if a.get("change_percent")]
        if not changes:
            return "none observed"
        parts = []
        for word, some in (("down", [c for c in changes if c < 0]), ("up", [c for c in changes if c > 0])):
            if some:
                parts.append(f"{len(some)} {word} ({sum(some) / len(some):+.1f}% on average)")
        return ", ".join(parts)

    # ==========================================
    # Product Performance
    # ==========================================

    @staticmethod
    def get_top_performing_product(products: list, sentiment_data: list[dict]) -> str:
        """Get the product with highest sentiment."""
        if not products:
            return "N/A"

        if not sentiment_data:
            return products[0].name if products else "N/A"

        # Calculate average sentiment per product
        product_scores = {}
        for s in sentiment_data:
            pid = str(s.get("product_id", ""))
            if pid not in product_scores:
                product_scores[pid] = []
            product_scores[pid].append(s["score"])

        if not product_scores:
            return products[0].name if products else "N/A"

        # Find product with highest average
        best_pid = max(product_scores.keys(), key=lambda p: sum(product_scores[p]) / len(product_scores[p]))

        # Find product name
        for p in products:
            if str(p.id) == best_pid:
                return p.name

        return products[0].name if products else "N/A"

    @staticmethod
    def get_worst_performing_product(products: list, sentiment_data: list[dict]) -> str:
        """Get the product with lowest sentiment."""
        if not products:
            return "N/A"

        if not sentiment_data:
            return products[-1].name if products else "N/A"

        # Calculate average sentiment per product
        product_scores = {}
        for s in sentiment_data:
            pid = str(s.get("product_id", ""))
            if pid not in product_scores:
                product_scores[pid] = []
            product_scores[pid].append(s["score"])

        if not product_scores:
            return products[-1].name if products else "N/A"

        # Find product with lowest average
        worst_pid = min(product_scores.keys(), key=lambda p: sum(product_scores[p]) / len(product_scores[p]))

        # Find product name
        for p in products:
            if str(p.id) == worst_pid:
                return p.name

        return products[-1].name if products else "N/A"

    # ==========================================
    # Trend Detection
    # ==========================================

    @staticmethod
    def detect_basic_trends(sentiment_data: list[dict]) -> list[dict]:
        """Detect basic trends in the data."""
        trends = []

        if not sentiment_data:
            return trends

        # Check for overall trend
        if len(sentiment_data) >= 7:
            recent_scores = [s["score"] for s in sentiment_data[:7]]
            older_scores = [s["score"] for s in sentiment_data[7:14]] if len(sentiment_data) > 7 else recent_scores

            recent_avg = sum(recent_scores) / len(recent_scores)
            older_avg = sum(older_scores) / len(older_scores)

            diff = recent_avg - older_avg
            if diff > 0.2:
                trends.append({"type": "sentiment_rise", "description": f"Sentiment increased by {diff:.2f} points"})
            elif diff < -0.2:
                trends.append(
                    {"type": "sentiment_drop", "description": f"Sentiment decreased by {abs(diff):.2f} points"}
                )

        # Check for volume spike
        if len(sentiment_data) >= 14:
            recent_count = len([s for s in sentiment_data[:7]])
            older_count = len([s for s in sentiment_data[7:14]])

            if older_count > 0 and recent_count > older_count * 1.5:
                trends.append(
                    {
                        "type": "volume_spike",
                        "description": f"Mention volume increased {(recent_count / older_count - 1) * 100:.0f}%",
                    }
                )

        return trends

    @staticmethod
    def detect_notable_events(sentiment_data: list[dict], mentions_data: list[dict]) -> list[dict]:
        """Detect notable events (volume spikes, sentiment shifts)."""
        events = []

        # Detect sudden sentiment changes
        if len(sentiment_data) >= 3:
            for i in range(len(sentiment_data) - 2):
                current = sentiment_data[i]["score"]
                previous = sentiment_data[i + 1]["score"]

                if abs(current - previous) > 0.5:
                    events.append(
                        {
                            "type": "sentiment_shift",
                            "date": sentiment_data[i]["created_at"].strftime("%Y-%m-%d"),
                            "description": f"Sudden sentiment change: {previous:.2f} → {current:.2f}",
                        }
                    )
                    break  # Only report the most recent

        return events
