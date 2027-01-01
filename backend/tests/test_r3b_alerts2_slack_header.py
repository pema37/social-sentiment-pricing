"""
Slack takes an alert with a long title (alerts2, 2026-12-24).

A header block holds plain text of at most 150 characters. SlackService put the severity's emoji
and the whole title into it, and an alert's title may have 255 characters: Slack refused an alert
about a long competitor and product name (400, invalid_blocks) and its Slack channel was recorded
as failed. The header is now cut to 150 characters, the cut marked with an ellipsis. The full title
stays in the fallback text and, when the header is cut, comes first in the message section.

Nothing is sent: SlackService._post is a stand-in that refuses what Slack refuses.
"""

from datetime import UTC, datetime

import pytest

from services.notification import alert_rules
from services.notification.slack_service import SlackService

HEADER_LIMIT = 150  # Block Kit reference, header block
LONG_NAME = "W" * 200
EMOJI = {"low": "ℹ️", "medium": "⚠️", "high": "🔴", "critical": "🚨"}


def _payload(title: str, severity: str = "high") -> dict:
    return SlackService()._build_payload(title, "Widget: $20.00 to $15.00", severity, {"count": 1})


def _header(payload: dict) -> str:
    block = payload["blocks"][0]
    assert (block["type"], block["text"]["type"]) == ("header", "plain_text")
    return block["text"]["text"]


def _message(payload: dict) -> str:
    block = payload["blocks"][1]
    assert (block["type"], block["text"]["type"]) == ("section", "mrkdwn")
    return block["text"]["text"]


@pytest.mark.parametrize("severity", EMOJI)
def test_a_long_title_is_cut_in_the_header_and_kept_everywhere_else(severity):
    title = f"New price recommendation for {LONG_NAME}"

    payload = _payload(title, severity)

    assert len(_header(payload)) == HEADER_LIMIT
    assert _header(payload).startswith(f"{EMOJI[severity]} New price recommendation for WWW")
    assert _header(payload).endswith("W…")
    assert _message(payload) == f"{title}\nWidget: $20.00 to $15.00"
    assert payload["text"] == f"{EMOJI[severity]} {title}: Widget: $20.00 to $15.00"


def test_a_title_that_just_fits_is_not_cut():
    title = "T" * (HEADER_LIMIT - len("🔴 "))

    fits, too_long = _payload(title), _payload(title + "T")

    assert _header(fits) == f"🔴 {title}"
    assert _message(fits) == "Widget: $20.00 to $15.00"
    assert _header(too_long) == f"🔴 {title[:-1]}…"
    assert _message(too_long) == f"{title}T\nWidget: $20.00 to $15.00"


async def test_slack_takes_the_alert_of_a_long_competitor_and_product_name(monkeypatch):
    """The evaluator's own texts for one competitor price change, with two names of 200 characters."""
    posted = []

    async def post(self, url, payload):
        posted.append(payload)
        return (200, None) if len(_header(payload)) <= HEADER_LIMIT else (400, "invalid_blocks")

    monkeypatch.setattr(SlackService, "_post", post)
    event = alert_rules.AlertEvent(
        key="cph:1",
        alert_type=alert_rules.COMPETITOR_PRICE_CHANGE,
        occurred_at=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
        product_name=LONG_NAME,
        competitor_name="C" * 200,
        old_value=20.0,
        new_value=15.0,
        change_percent=-25.0,
    )
    title = alert_rules.digest_title(event.alert_type, [event])

    result = await SlackService().send_alert(
        alert_title=title,
        alert_message=alert_rules.digest_message(event.alert_type, [event]),
        severity="high",
        webhook_url="https://hooks.slack.com/services/T0/B0/x",
    )

    assert (result.success, result.error) == (True, None)
    assert title in posted[0]["text"] and _message(posted[0]).startswith(f"{title}\n")


def test_a_name_that_slack_would_read_as_a_mention_or_a_link_stays_text():
    """A product or a competitor can have any name, and <!channel> calls everybody in the channel."""
    name = "<!channel> <https://example.com|Sale> A&B"
    payload = SlackService()._build_payload("Price alert", f"{name}: $20.00 to $15.00", "high", {"product": name})
    shown = "&lt;!channel&gt; &lt;https://example.com|Sale&gt; A&amp;B"

    assert _message(payload) == f"{shown}: $20.00 to $15.00"
    assert payload["blocks"][2]["fields"][0]["text"] == f"*product:*\n{shown}"
    assert payload["text"].endswith(f"Price alert: {shown}: $20.00 to $15.00")
    # A header is plain text: Slack reads no mention in it
    assert _header(SlackService()._build_payload("A&B", "m", "high", None)).endswith("A&B")


def test_a_text_that_grows_over_slacks_limit_is_cut_before_it_is_written_out():
    payload = SlackService()._build_payload("Price alert", "&" * 2000, "high", {"product": "&" * 2000})

    assert _message(payload) == "&amp;" * 599 + "…"
    assert payload["blocks"][2]["fields"][0]["text"] == "*product:*\n" + "&amp;" * 379 + "…"
    assert len(payload["text"]) <= 3000


def test_slack_makes_nothing_of_the_words_of_a_name():
    """
    Without "verbatim" Slack turns an address in a text into a link, and #sale or @here may become a
    channel or a call. A product's name comes from the store, a competitor's from its page.
    """
    payload = SlackService()._build_payload("Price alert", "sale.example #sale @here", "high", {"product": "@here"})

    texts = [payload["blocks"][1]["text"], *payload["blocks"][2]["fields"]]
    assert [(text["type"], text["verbatim"]) for text in texts] == [("mrkdwn", True)] * 2
