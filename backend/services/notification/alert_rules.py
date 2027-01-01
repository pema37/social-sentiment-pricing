# backend/services/notification/alert_rules.py
"""
The rules of the scheduled alert evaluator (BUG-390, 2026-12-16).

workers/tasks/alert_tasks.py reads the events of each active alert configuration and
AlertGenerator.create_digest() turns the new ones into one alert. This module decides, for
both of them:
  * the thresholds of a configuration (its conditions: threshold_percent and threshold_value,
    finite numbers only; anything else, an int too large for a float included, falls back to
    the type's default);
  * whether an event qualifies, and its key (what an alert's data["event_keys"] records, so
    that no event is reported twice);
  * the severity, title, message and data of a digest (a title fits alerts.title,
    VARCHAR(255); a message is at most 2000 characters). A digest that could not hold every
    new event says so (more=True): "500+ ..." in its title, how many it reports at the end of
    its message, "more": true in its data;
  * the window an evaluation looks at, and for the sentiment types whether the configuration
    is old enough that the last 24 h began after it existed (no backfill);
  * what each channel receives of an alert's data, and the subject of an alert e-mail.

Pure: no database, no I/O and no import of the models (types and severities are their string
values), so that it can be imported and tested anywhere.

Defaults per type (threshold_percent):
  * competitor_price_change: an absolute change of at least 5 %;
  * price_recommendation, price_applied: any change (0 %);
  * sentiment_drop / sentiment_spike: the mean compound score of the last 24 h falls / rises
    by at least 0.2 (20 points of the -1..1 scale) from the 24 h before, with at least 10
    scores in each window;
  * volume_surge: at least +100 % mentions in the last 24 h over the 24 h before, from at
    least 10.
threshold_value, when a configuration sets one: for the price types, the least change of the
price itself (an amount); for sentiment_drop / sentiment_spike, the level the mean score must
end below / above; for volume_surge, the least number of mentions in the last 24 h.
"""

from __future__ import annotations

import math
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from uuid import UUID

# ---------------------------------------------------------------------------
# Types and severities (the values of models.alert.AlertType and AlertSeverity)
# ---------------------------------------------------------------------------
SENTIMENT_DROP = "sentiment_drop"
SENTIMENT_SPIKE = "sentiment_spike"
VOLUME_SURGE = "volume_surge"
VIRAL_MENTION = "viral_mention"
COMPETITOR_PRICE_CHANGE = "competitor_price_change"
PRICE_RECOMMENDATION = "price_recommendation"
PRICE_APPLIED = "price_applied"
TREND_DETECTED = "trend_detected"
ANOMALY_DETECTED = "anomaly_detected"

PRICE_ALERT_TYPES = frozenset({COMPETITOR_PRICE_CHANGE, PRICE_RECOMMENDATION, PRICE_APPLIED})
# The types that need social data (mentions and their sentiment scores).
SENTIMENT_ALERT_TYPES = frozenset(
    {SENTIMENT_DROP, SENTIMENT_SPIKE, VOLUME_SURGE, VIRAL_MENTION, TREND_DETECTED, ANOMALY_DETECTED}
)

LOW, MEDIUM, HIGH, CRITICAL = "low", "medium", "high", "critical"
_SEVERITY_RANK = {LOW: 0, MEDIUM: 1, HIGH: 2, CRITICAL: 3}

# ---------------------------------------------------------------------------
# Limits of the texts and the data of an alert
# ---------------------------------------------------------------------------
TITLE_MAX_CHARS = 255  # alerts.title is VARCHAR(255)
MESSAGE_MAX_CHARS = 2000
NAME_MAX_CHARS = 80  # a product's or a competitor's name inside a title or a line
EVENTS_SHOWN = 20  # lines of a digest's message, and event summaries kept in its data
_ELLIPSIS = "…"

ALERT_EMAIL_SUBJECT_PREFIX = "[ActualPrice]"
# The keys of an alert's data that are bookkeeping, sent to no channel.
INTERNAL_DATA_KEYS = frozenset({"event_keys"})

# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------
DEFAULT_THRESHOLD_PERCENT = {
    COMPETITOR_PRICE_CHANGE: 5.0,
    PRICE_RECOMMENDATION: 0.0,
    PRICE_APPLIED: 0.0,
    SENTIMENT_DROP: 20.0,
    SENTIMENT_SPIKE: 20.0,
    VOLUME_SURGE: 100.0,
}
SENTIMENT_MIN_SAMPLES = 10  # scores (or mentions) in each 24 h window
SENTIMENT_WINDOW = timedelta(hours=24)
_EPSILON = 1e-9  # a change exactly at a threshold qualifies, whatever the float rounding

# ---------------------------------------------------------------------------
# The window of an evaluation
# ---------------------------------------------------------------------------
DEFAULT_COOLDOWN_MINUTES = 60
LOOKBACK_EXTRA = timedelta(minutes=10)
MIN_LOOKBACK = timedelta(minutes=60)
MAX_LOOKBACK = timedelta(hours=24)
# The longest window back to the last alert: the longest cooldown a configuration can have (a week,
# schemas/alert.py) and a day that a daily maximum adds to it.
MAX_WINDOW = timedelta(days=8)


@dataclass(frozen=True)
class Thresholds:
    """What an event must reach: `percent` (an absolute change, in percent) and, when set, `value`."""

    percent: float
    value: float | None = None


@dataclass(frozen=True)
class AlertEvent:
    """
    One event an alert can report. `key` identifies it across runs.

    old_value / new_value: two prices, two mean sentiment scores or two mention counts;
    change_percent: the change between them, in percent.
    """

    key: str
    alert_type: str
    occurred_at: datetime
    product_id: UUID | None = None
    product_name: str | None = None
    competitor_id: UUID | None = None
    competitor_name: str | None = None
    recommendation_id: UUID | None = None
    old_value: float | None = None
    new_value: float | None = None
    change_percent: float | None = None
    currency: str | None = None
    confidence: float | None = None  # a recommendation's
    automatic: bool | None = None  # a price applied without the merchant (None: not known)
    samples: int | None = None  # sentiment scores in the last 24 h


def alert_type_value(alert_type: object) -> str:
    """The string value of an AlertType member, or of a string."""
    return str(getattr(alert_type, "value", alert_type))


def as_utc(moment: datetime) -> datetime:
    """`moment` in UTC; a naive one is read as UTC."""
    return moment.replace(tzinfo=UTC) if moment.tzinfo is None else moment.astimezone(UTC)


def _number(value: object) -> float | None:
    """
    A finite int or float as a float; None for anything else (text, bool, NaN, infinity, None,
    an int too large for a float).
    """
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def parse_thresholds(alert_type: str, conditions: object) -> Thresholds:
    """
    The thresholds of a configuration of type `alert_type` from its `conditions`.

    threshold_percent: a number of at least 0, else the type's default. threshold_value: a
    number, else none; for the price types an amount, so a negative one counts as none.
    """
    conditions = conditions if isinstance(conditions, dict) else {}
    percent = _number(conditions.get("threshold_percent"))
    if percent is None or percent < 0:
        percent = DEFAULT_THRESHOLD_PERCENT.get(alert_type, 0.0)
    value = _number(conditions.get("threshold_value"))
    if value is not None and alert_type in PRICE_ALERT_TYPES and value < 0:
        value = None
    return Thresholds(percent=percent, value=value)


def to_float(value: object) -> float | None:
    """A Decimal, int or float from the database as a finite float; None otherwise."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def change_percent(old: object, new: object) -> float | None:
    """(new - old) / old in percent; None without a positive old price or with no new one."""
    old, new = to_float(old), to_float(new)
    if old is None or new is None or old <= 0 or new < 0:
        return None
    return (new - old) / old * 100


def price_change_qualifies(old: object, new: object, thresholds: Thresholds) -> bool:
    """A price that changed from `old` to `new` by at least the thresholds (never no change)."""
    percent = change_percent(old, new)
    if percent is None or percent == 0:
        return False
    if abs(percent) < thresholds.percent - _EPSILON:
        return False
    return thresholds.value is None or abs(float(new) - float(old)) >= thresholds.value - _EPSILON


def sentiment_shift_qualifies(
    alert_type: str,
    previous_mean: object,
    current_mean: object,
    previous_count: int,
    current_count: int,
    thresholds: Thresholds,
) -> bool:
    """
    The mean sentiment score fell (sentiment_drop) or rose (sentiment_spike) by at least
    thresholds.percent / 100 from the previous 24 h to the last 24 h, with at least
    SENTIMENT_MIN_SAMPLES scores in each, and ended below / above thresholds.value when set.
    """
    previous, current = to_float(previous_mean), to_float(current_mean)
    if previous is None or current is None:
        return False
    if previous_count < SENTIMENT_MIN_SAMPLES or current_count < SENTIMENT_MIN_SAMPLES:
        return False
    needed = thresholds.percent / 100
    if alert_type == SENTIMENT_DROP:
        shift = previous - current
        level_crossed = thresholds.value is None or current < thresholds.value
    elif alert_type == SENTIMENT_SPIKE:
        shift = current - previous
        level_crossed = thresholds.value is None or current > thresholds.value
    else:
        return False
    return shift > 0 and shift >= needed - _EPSILON and level_crossed


def volume_surge_qualifies(previous_count: int, current_count: int, thresholds: Thresholds) -> bool:
    """At least thresholds.percent more mentions in the last 24 h than in the 24 h before (from at least 10)."""
    if previous_count < SENTIMENT_MIN_SAMPLES or current_count <= previous_count:
        return False
    increase = (current_count - previous_count) / previous_count * 100
    if increase < thresholds.percent - _EPSILON:
        return False
    return thresholds.value is None or current_count >= thresholds.value - _EPSILON


# ---------------------------------------------------------------------------
# Event keys
# ---------------------------------------------------------------------------
def competitor_change_key(history_id: object) -> str:
    """A row of competitor_price_history."""
    return f"cph:{history_id}"


def recommendation_key(recommendation_id: object) -> str:
    """A row of price_recommendations."""
    return f"rec:{recommendation_id}"


def price_applied_key(price_history_id: object) -> str:
    """A row of price_history."""
    return f"applied:{price_history_id}"


def sentiment_key(alert_type: str, product_id: object, day: date) -> str:
    """A product's sentiment or volume shift, once a (UTC) day."""
    return f"sent:{alert_type}:{product_id}:{day.isoformat()}"


# ---------------------------------------------------------------------------
# Severity
# ---------------------------------------------------------------------------
def event_severity(event: AlertEvent) -> str:
    """How severe one event is, by its type and size (the scales AlertGenerator's generate_* methods use)."""
    size = abs(event.change_percent) if event.change_percent is not None else 0.0
    if event.alert_type == COMPETITOR_PRICE_CHANGE:
        return HIGH if size >= 20 else MEDIUM if size >= 10 else LOW
    if event.alert_type == PRICE_RECOMMENDATION:
        confidence = event.confidence or 0.0
        if confidence >= 0.8 and size >= 10:
            return HIGH
        return MEDIUM if confidence >= 0.6 else LOW
    if event.alert_type == PRICE_APPLIED:
        return MEDIUM if event.automatic else LOW
    if event.alert_type in (SENTIMENT_DROP, SENTIMENT_SPIKE):
        shift = abs((event.new_value or 0.0) - (event.old_value or 0.0))
        return CRITICAL if shift >= 0.5 else HIGH if shift >= 0.3 else MEDIUM if shift >= 0.15 else LOW
    if event.alert_type == VOLUME_SURGE:
        multiplier = (event.new_value or 0.0) / event.old_value if event.old_value else 0.0
        return HIGH if multiplier >= 5 else MEDIUM if multiplier >= 3 else LOW
    return LOW


def digest_severity(events: list[AlertEvent]) -> str:
    """The severity of the most severe event."""
    return max((event_severity(event) for event in events), key=_SEVERITY_RANK.__getitem__, default=LOW)


# ---------------------------------------------------------------------------
# Texts
# ---------------------------------------------------------------------------
def one_line(text: object) -> str:
    """`text` on one line: control characters and line breaks become spaces, runs of white space one space."""
    if text is None:
        return ""
    return " ".join(
        "".join(" " if unicodedata.category(char) in ("Cc", "Zl", "Zp") else char for char in str(text)).split()
    )


def clip(text: str, limit: int) -> str:
    """`text` cut to at most `limit` characters, the cut marked with an ellipsis."""
    return text if len(text) <= limit else text[: max(limit - 1, 0)].rstrip() + _ELLIPSIS


def clip_title(text: object) -> str:
    """A title on one line that fits alerts.title."""
    return clip(one_line(text), TITLE_MAX_CHARS)


def clip_message(text: object) -> str:
    """A message of at most MESSAGE_MAX_CHARS characters (its line breaks kept)."""
    return clip("" if text is None else str(text), MESSAGE_MAX_CHARS)


def _name(text: object, fallback: str) -> str:
    return clip(one_line(text), NAME_MAX_CHARS) or fallback


def _price(value: float | None, currency: str | None) -> str:
    if value is None:
        return "?"
    code = one_line(currency).upper()[:3]
    return f"${value:,.2f}" if code in ("", "USD") else f"{value:,.2f} {code}"


def _percent(value: float | None, decimals: int = 1) -> str:
    return "?" if value is None else f"{value:+.{decimals}f}%"


def event_line(event: AlertEvent) -> str:
    """One event, on one line."""
    product = _name(event.product_name, "a product")
    if event.alert_type == COMPETITOR_PRICE_CHANGE:
        competitor = _name(event.competitor_name, "A competitor")
        return (
            f"{competitor} on {product}: {_price(event.old_value, event.currency)} to "
            f"{_price(event.new_value, event.currency)} ({_percent(event.change_percent)})"
        )
    if event.alert_type == PRICE_RECOMMENDATION:
        confidence = f", {event.confidence:.0%} confidence" if event.confidence is not None else ""
        return (
            f"{product}: {_price(event.old_value, None)} to {_price(event.new_value, None)} "
            f"({_percent(event.change_percent)}){confidence}"
        )
    if event.alert_type == PRICE_APPLIED:
        how = {True: ", applied automatically", False: ", approved"}.get(event.automatic, "")
        return (
            f"{product}: {_price(event.old_value, None)} to {_price(event.new_value, None)} "
            f"({_percent(event.change_percent)}){how}"
        )
    if event.alert_type in (SENTIMENT_DROP, SENTIMENT_SPIKE):
        return (
            f"{product}: mean sentiment {event.old_value or 0.0:+.2f} to {event.new_value or 0.0:+.2f} "
            f"over the last 24 h ({event.samples or 0} scores)"
        )
    if event.alert_type == VOLUME_SURGE:
        return (
            f"{product}: {event.new_value or 0:.0f} mentions in the last 24 h, "
            f"up from {event.old_value or 0:.0f} ({_percent(event.change_percent, 0)})"
        )
    return product


def _single_title(event: AlertEvent) -> str:
    product = _name(event.product_name, "a product")
    rising = (event.change_percent or 0.0) > 0
    if event.alert_type == COMPETITOR_PRICE_CHANGE:
        competitor = _name(event.competitor_name, "a competitor")
        return f"Competitor price {'increase' if rising else 'decrease'}: {competitor} on {product}"
    if event.alert_type == PRICE_RECOMMENDATION:
        return f"New price recommendation for {product}"
    if event.alert_type == PRICE_APPLIED:
        return f"Price {'increased' if rising else 'decreased'} for {product}"
    if event.alert_type == SENTIMENT_DROP:
        return f"Sentiment dropped for {product}"
    if event.alert_type == SENTIMENT_SPIKE:
        return f"Sentiment rose for {product}"
    if event.alert_type == VOLUME_SURGE:
        return f"Mention volume surge for {product}"
    return f"Alert for {product}"


_DIGEST_TITLES = {
    COMPETITOR_PRICE_CHANGE: "{n} competitor price changes",
    PRICE_RECOMMENDATION: "{n} new price recommendations",
    PRICE_APPLIED: "{n} prices changed by recommendations",
    SENTIMENT_DROP: "Sentiment dropped for {n} products",
    SENTIMENT_SPIKE: "Sentiment rose for {n} products",
    VOLUME_SURGE: "Mention volume surge for {n} products",
}


def digest_title(alert_type: str, events: list[AlertEvent], *, more: bool = False) -> str:
    """
    The title of an alert reporting `events` (at least one). more: there were more events than
    the alert reports, so the count reads "500+".
    """
    if len(events) == 1 and not more:
        return clip_title(_single_title(events[0]))
    count = f"{len(events)}+" if more else str(len(events))
    return clip_title(_DIGEST_TITLES.get(alert_type, "{n} alerts").format(n=count))


def _when(events: list[AlertEvent]) -> str:
    """When the events happened, to the minute."""
    times = [as_utc(event.occurred_at) for event in events]
    first, last = (f"{time:%Y-%m-%d %H:%M}" for time in (min(times), max(times)))
    return f"On {first} UTC." if first == last else f"From {first} to {last} UTC."


def digest_message(alert_type: str, events: list[AlertEvent], *, more: bool = False) -> str:
    """
    One line per event, for the first EVENTS_SHOWN, then how many more, (more) that the alert
    reports only the oldest of them, and when they happened: an alert can come days later. At most
    MESSAGE_MAX_CHARS. Cut, the event lines are cut and the closing lines kept.
    """
    lines = [event_line(event) for event in events[:EVENTS_SHOWN]]
    closing = []
    if len(events) > EVENTS_SHOWN:
        closing.append(f"...and {len(events) - EVENTS_SHOWN} more.")
    if more:
        closing.append(f"More than {len(events)} in all: this alert reports the oldest {len(events)}.")
    if alert_type not in SENTIMENT_ALERT_TYPES:  # those lines name their 24 h
        closing.append(_when(events))
    if not closing:
        return clip_message("\n".join(lines))
    ending = "\n".join(closing)
    room = MESSAGE_MAX_CHARS - len(ending) - 1
    return clip("\n".join(lines), room) + "\n" + ending


def event_summary(event: AlertEvent) -> dict[str, Any]:
    """An event as JSON-safe data (no None values)."""
    summary: dict[str, Any] = {
        "key": event.key,
        "occurred_at": as_utc(event.occurred_at).isoformat(),
        "product_id": str(event.product_id) if event.product_id else None,
        "product_name": one_line(event.product_name) or None,
        "competitor_id": str(event.competitor_id) if event.competitor_id else None,
        "competitor_name": one_line(event.competitor_name) or None,
        "recommendation_id": str(event.recommendation_id) if event.recommendation_id else None,
        "old_value": event.old_value,
        "new_value": event.new_value,
        "change_percent": round(event.change_percent, 2) if event.change_percent is not None else None,
        "currency": event.currency,
        "confidence": event.confidence,
        "automatic": event.automatic,
        "samples": event.samples,
    }
    return {name: value for name, value in summary.items() if value is not None}


def digest_data(alert_type: str, events: list[AlertEvent], *, more: bool = False) -> dict[str, Any]:
    """
    The data of an alert of type `alert_type` reporting `events`: their keys (every one: what
    later runs check), how many, the summaries of the first EVENTS_SHOWN, and "more": true when
    there were more events than the alert reports.
    """
    data: dict[str, Any] = {"count": len(events)}
    if more:
        data["more"] = True
    data["event_keys"] = [event.key for event in events]
    data["events"] = [event_summary(event) for event in events[:EVENTS_SHOWN]]
    return data


# ---------------------------------------------------------------------------
# The window of an evaluation
# ---------------------------------------------------------------------------
def lookback(cooldown_minutes: object) -> timedelta:
    """The configuration's cooldown and 10 minutes, at least an hour and at most a day."""
    if isinstance(cooldown_minutes, bool) or not isinstance(cooldown_minutes, int):
        cooldown_minutes = DEFAULT_COOLDOWN_MINUTES
    minutes = min(max(cooldown_minutes, 0), int(MAX_LOOKBACK.total_seconds() // 60))
    return min(max(timedelta(minutes=minutes) + LOOKBACK_EXTRA, MIN_LOOKBACK), MAX_LOOKBACK)


def window_start(
    now: datetime, cooldown_minutes: object, created_at: datetime | None, last_alert_at: datetime | None = None
) -> datetime:
    """
    Where an evaluation at `now` starts to look: the lookback before `now`, or ten minutes before the
    configuration's last alert (what was stored late counts now) when that is earlier, so that the next
    alert reports what its cooldown or its daily maximum held back; at most MAX_WINDOW. Never before the
    configuration was created (no backfill).
    """
    start = now - lookback(cooldown_minutes)
    if last_alert_at is not None:
        start = max(min(start, as_utc(last_alert_at) - LOOKBACK_EXTRA), now - MAX_WINDOW)
    return max(start, as_utc(created_at)) if created_at is not None else start


def sentiment_window_after_creation(created_at: datetime | None, now: datetime) -> bool:
    """
    Whether the last SENTIMENT_WINDOW before `now`, which a sentiment or volume shift is
    measured over, began after the configuration was created (no backfill). A configuration
    younger than that measures no shift yet.
    """
    return created_at is None or as_utc(created_at) <= now - SENTIMENT_WINDOW


# ---------------------------------------------------------------------------
# What the channels receive
# ---------------------------------------------------------------------------
def _scalar(value: object) -> bool:
    return value is None or isinstance(value, str | int | float | bool)


def channel_alert_data(data: object) -> dict[str, Any]:
    """
    An alert's data for the e-mail and Slack: its plain values (no list, no bookkeeping, and no
    "more": the title and the message say in words that there were more events).
    """
    if not isinstance(data, dict):
        return {}
    left_out = INTERNAL_DATA_KEYS | {"more"}
    return {key: value for key, value in data.items() if key not in left_out and _scalar(value)}


def webhook_alert_data(data: object) -> dict[str, Any]:
    """An alert's data for a webhook: all of it but the bookkeeping."""
    if not isinstance(data, dict):
        return {}
    return {key: value for key, value in data.items() if key not in INTERNAL_DATA_KEYS}


def email_subject(title: object) -> str:
    """The subject of an alert e-mail."""
    return f"{ALERT_EMAIL_SUBJECT_PREFIX} {one_line(title)}"
