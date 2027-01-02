"""
Data formatters for AI prompts.
Converts the collected data into formatted strings for AI consumption.

BUG-659 (2026-12-23): the formatters read attributes the rows do not have (a product's data was
never shown); a competitor's price stood without the product it is for and always as dollars, an
unknown one as $0.00; the products had no id, although the prompt asks the model for "product_id
from input". Public posts are given as data, never as instructions (services/prompt_data.py).
"""

from models.product import Product
from services.prompt_data import as_data

# The most lines of one kind in a prompt.
MAX_LINES = 20


def _line(text: object, length: int = 200) -> str:
    """`text` on one line, at most `length` characters of it."""
    collapsed = " ".join(str(text or "").split())
    return collapsed if len(collapsed) <= length else collapsed[: length - 1].rstrip() + "…"


def _listed(lines: list[str]) -> str:
    """The first MAX_LINES lines, and how many more there are."""
    left_out = len(lines) - MAX_LINES
    return "\n".join(lines[:MAX_LINES] + ([f"(and {left_out} more)"] if left_out > 0 else []))


class DataFormatter:
    """Formats data for AI prompts."""

    @staticmethod
    def number(value: float | None, spec: str, unit: str = "") -> str:
        """`value` in the format `spec`; "unknown" without one."""
        return "unknown" if value is None else f"{value:{spec}}{unit}"

    # ==========================================
    # Product Formatting
    # ==========================================

    @staticmethod
    def format_products(products: list[Product], currencies: dict[str, str]) -> str:
        """Format products for AI prompt; `currencies` by their ids, as far as they are known."""
        if not products:
            return "No products"

        lines = []
        for p in products:
            line = f"- {_line(p.name)} (product_id: {p.id}): {p.current_price} {currencies.get(str(p.id), '')}".rstrip()
            if p.category:
                line += f", category: {_line(p.category)}"
            lines.append(line)

        return _listed(lines)

    # ==========================================
    # Sentiment Formatting
    # ==========================================

    @staticmethod
    def format_sentiment_history(sentiment_data: list[dict]) -> str:
        """Format sentiment history for AI prompt."""
        if not sentiment_data:
            return "No sentiment data available"

        # Group by date and average
        by_date = {}
        for s in sentiment_data:
            date_key = s["created_at"].strftime("%Y-%m-%d")
            if date_key not in by_date:
                by_date[date_key] = []
            by_date[date_key].append(s["score"])

        lines = []
        for date, scores in sorted(by_date.items(), reverse=True)[:14]:  # Last 14 days
            avg = sum(scores) / len(scores)
            lines.append(f"- {date}: {avg:.2f} (n={len(scores)})")

        return "\n".join(lines)

    @staticmethod
    def format_sentiment_drops(drops: list[dict]) -> str:
        """Format sentiment drops for risk prompt."""
        if not drops:
            return "No significant sentiment drops detected"
        return _listed(
            [f"- {_line(d['product_name'])}: from {d['previous_avg']:+.2f} to {d['current_avg']:+.2f}" for d in drops]
        )

    # ==========================================
    # Mentions Formatting
    # ==========================================

    @staticmethod
    def format_mentions_summary(mentions_data: list[dict]) -> str:
        """Format mentions summary for AI prompt."""
        if not mentions_data:
            return "No mentions data available"

        # Count by platform
        platforms = {}
        for m in mentions_data:
            platform = m.get("platform", "unknown")
            platforms[platform] = platforms.get(platform, 0) + 1

        lines = [f"Total mentions: {len(mentions_data)}"]
        for platform, count in sorted(platforms.items(), key=lambda x: x[1], reverse=True):
            lines.append(f"- {platform}: {count}")

        return "\n".join(lines)

    @staticmethod
    def format_recent_mentions(mentions: list[dict]) -> str:
        """The newest mentions of a product, as data from public posts."""
        if not mentions:
            return "No recent mentions"
        return as_data("\n".join(f"- [{m['score']:+.2f}] {_line(m['content'])}" for m in mentions[:10]))

    @staticmethod
    def format_negative_mentions(mentions: list[dict]) -> str:
        """The most negative mentions, as data from public posts."""
        if not mentions:
            return "No significant negative mentions"
        return as_data(
            _listed([f"- {_line(m['product_name'])}: [{m['score']:+.2f}] {_line(m['content'])}" for m in mentions])
        )

    # ==========================================
    # Competitor Formatting
    # ==========================================

    @staticmethod
    def format_competitor_data(competitor_data: list[dict]) -> str:
        """The competitors' prices, each with the product it is for and its currency."""
        lines = []
        for c in competitor_data:
            line = f"- {_line(c['product_name'])} at {_line(c['competitor_name'])}: "
            line += f"{c['competitor_price']:.2f} {c['currency'] or '(currency not known)'}"
            if not c["available"]:
                line += ", out of stock"
            if c["last_updated"]:
                line += f" (as of {c['last_updated']:%Y-%m-%d})"
            lines.append(line)
        return _listed(lines) or "No competitor prices available"

    @staticmethod
    def format_competitor_activities(activities: list[dict]) -> str:
        """The competitors' price changes."""
        lines = []
        for a in activities:
            line = f"- {a['observed_at']:%Y-%m-%d}: {_line(a['product_name'])} at {_line(a['competitor_name'])}, "
            if a["old_price"] is not None:
                line += f"from {a['old_price']:.2f} "
            line += f"to {a['new_price']:.2f} {a['currency'] or '(currency not known)'}"
            if a["change_percent"] is not None:
                line += f" ({a['change_percent']:+.1f}%)"
            lines.append(line)
        return _listed(lines) or "No recent competitor activities"

    # ==========================================
    # Alerts Formatting
    # ==========================================

    @staticmethod
    def format_current_alerts(alerts: list[dict]) -> str:
        """Format current alerts for risk prompt."""
        return (
            _listed([f"- {a['alert_type']} ({a['severity']}): {_line(a['message'], 300)}" for a in alerts])
            or "No active alerts"
        )

    # ==========================================
    # Trends & Events Formatting
    # ==========================================

    @staticmethod
    def format_trends(trends: list[dict]) -> str:
        """Format detected trends."""
        if not trends:
            return "No significant trends detected"
        return "\n".join([f"- {t}" for t in trends])

    @staticmethod
    def format_events(events: list[dict]) -> str:
        """Format notable events."""
        if not events:
            return "No notable events"
        return "\n".join([f"- {e}" for e in events])
