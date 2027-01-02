"""
services/notification/alert_rules.py: the pure rules of the scheduled alert evaluator (BUG-390).

Thresholds parsed from a configuration's conditions (numbers only; anything else falls back
to the type's default), what qualifies as an event, its key, severity, the texts of a digest
(a title fits alerts.title, VARCHAR(255)), the window an evaluation looks at, and the data
each channel receives. No database, no I/O.
"""

import math
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import pytest

from services.notification import alert_rules
from services.notification.alert_rules import AlertEvent, Thresholds

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
AT_NOW = "On 2026-12-16 12:00 UTC."  # the last line of a message about events of that time


def competitor_event(old=10.0, new=11.0, **overrides):
    fields = {
        "key": alert_rules.competitor_change_key(uuid4()),
        "alert_type": alert_rules.COMPETITOR_PRICE_CHANGE,
        "occurred_at": NOW,
        "product_id": uuid4(),
        "product_name": "Widget",
        "competitor_id": uuid4(),
        "competitor_name": "Acme",
        "old_value": old,
        "new_value": new,
        "change_percent": alert_rules.change_percent(old, new),
        "currency": "USD",
    }
    fields.update(overrides)
    return AlertEvent(**fields)


class TestParseThresholds:
    def test_missing_conditions_give_the_types_default(self):
        assert alert_rules.parse_thresholds(alert_rules.COMPETITOR_PRICE_CHANGE, {}) == Thresholds(percent=5.0)
        assert alert_rules.parse_thresholds(alert_rules.PRICE_RECOMMENDATION, None) == Thresholds(percent=0.0)
        assert alert_rules.parse_thresholds(alert_rules.PRICE_APPLIED, "x") == Thresholds(percent=0.0)
        assert alert_rules.parse_thresholds(alert_rules.SENTIMENT_DROP, {}) == Thresholds(percent=20.0)
        assert alert_rules.parse_thresholds(alert_rules.VOLUME_SURGE, {}) == Thresholds(percent=100.0)

    def test_numbers_are_taken(self):
        thresholds = alert_rules.parse_thresholds(
            alert_rules.COMPETITOR_PRICE_CHANGE, {"threshold_percent": 12, "threshold_value": 2.5}
        )

        assert thresholds == Thresholds(percent=12.0, value=2.5)

    @pytest.mark.parametrize(
        "bad", ["8", "", None, True, False, math.nan, math.inf, -math.inf, -3, [5], {"a": 1}, 10**400, -(10**400)]
    )
    def test_a_percent_that_is_not_a_positive_number_falls_back_to_the_default(self, bad):
        thresholds = alert_rules.parse_thresholds(alert_rules.COMPETITOR_PRICE_CHANGE, {"threshold_percent": bad})

        assert thresholds.percent == 5.0

    @pytest.mark.parametrize("bad", ["0.3", None, True, math.nan, math.inf, [1], 10**400, -(10**400)])
    def test_a_value_that_is_not_a_number_is_ignored(self, bad):
        thresholds = alert_rules.parse_thresholds(alert_rules.SENTIMENT_DROP, {"threshold_value": bad})

        assert thresholds.value is None

    def test_a_negative_value_is_kept_for_a_sentiment_level(self):
        thresholds = alert_rules.parse_thresholds(alert_rules.SENTIMENT_DROP, {"threshold_value": -0.4})

        assert thresholds.value == -0.4

    def test_a_negative_value_is_ignored_for_a_price_amount(self):
        thresholds = alert_rules.parse_thresholds(alert_rules.COMPETITOR_PRICE_CHANGE, {"threshold_value": -2})

        assert thresholds.value is None


class TestPriceChangeQualifies:
    def test_a_change_under_the_threshold_does_not_qualify(self):
        assert not alert_rules.price_change_qualifies(100.0, 103.0, Thresholds(percent=5.0))

    def test_a_change_at_or_over_the_threshold_qualifies_either_way(self):
        assert alert_rules.price_change_qualifies(100.0, 105.0, Thresholds(percent=5.0))
        assert alert_rules.price_change_qualifies(100.0, 92.0, Thresholds(percent=5.0))

    def test_no_change_never_qualifies(self):
        assert not alert_rules.price_change_qualifies(100.0, 100.0, Thresholds(percent=0.0))

    @pytest.mark.parametrize(("old", "new"), [(None, 10.0), (0.0, 10.0), (-5.0, 10.0), (10.0, None), (math.nan, 1.0)])
    def test_without_a_price_to_compare_with_nothing_qualifies(self, old, new):
        assert not alert_rules.price_change_qualifies(old, new, Thresholds(percent=0.0))

    def test_the_amount_must_reach_the_value_when_one_is_set(self):
        thresholds = Thresholds(percent=5.0, value=3.0)

        assert not alert_rules.price_change_qualifies(20.0, 22.0, thresholds)  # +10 %, 2.00
        assert alert_rules.price_change_qualifies(20.0, 23.0, thresholds)  # +15 %, 3.00

    def test_a_number_too_large_for_a_float_is_no_price(self):
        assert alert_rules.to_float(10**400) is None
        assert alert_rules.to_float(-(10**400)) is None
        assert not alert_rules.price_change_qualifies(10**400, 1.0, Thresholds(percent=0.0))


class TestSentimentRules:
    def test_a_drop_of_the_default_size_with_enough_samples_qualifies(self):
        thresholds = alert_rules.parse_thresholds(alert_rules.SENTIMENT_DROP, {})

        assert alert_rules.sentiment_shift_qualifies(alert_rules.SENTIMENT_DROP, 0.4, 0.15, 10, 10, thresholds)
        assert not alert_rules.sentiment_shift_qualifies(alert_rules.SENTIMENT_DROP, 0.4, 0.25, 10, 10, thresholds)
        assert not alert_rules.sentiment_shift_qualifies(alert_rules.SENTIMENT_DROP, 0.4, 0.15, 9, 10, thresholds)
        assert not alert_rules.sentiment_shift_qualifies(alert_rules.SENTIMENT_DROP, 0.4, 0.15, 10, 9, thresholds)

    def test_a_rise_is_not_a_drop_and_a_drop_is_not_a_spike(self):
        thresholds = Thresholds(percent=20.0)

        assert not alert_rules.sentiment_shift_qualifies(alert_rules.SENTIMENT_DROP, 0.1, 0.5, 20, 20, thresholds)
        assert alert_rules.sentiment_shift_qualifies(alert_rules.SENTIMENT_SPIKE, 0.1, 0.5, 20, 20, thresholds)
        assert not alert_rules.sentiment_shift_qualifies(alert_rules.SENTIMENT_SPIKE, 0.5, 0.1, 20, 20, thresholds)

    def test_a_level_set_as_the_value_must_be_crossed(self):
        thresholds = Thresholds(percent=20.0, value=-0.2)

        assert not alert_rules.sentiment_shift_qualifies(alert_rules.SENTIMENT_DROP, 0.3, 0.0, 20, 20, thresholds)
        assert alert_rules.sentiment_shift_qualifies(alert_rules.SENTIMENT_DROP, 0.1, -0.3, 20, 20, thresholds)

    def test_volume_surge_needs_the_percent_and_a_base_volume(self):
        thresholds = alert_rules.parse_thresholds(alert_rules.VOLUME_SURGE, {})

        assert alert_rules.volume_surge_qualifies(10, 20, thresholds)
        assert not alert_rules.volume_surge_qualifies(10, 19, thresholds)
        assert not alert_rules.volume_surge_qualifies(5, 50, thresholds)


class TestKeysAndSeverity:
    def test_event_keys(self):
        history_id, recommendation_id, product_id = uuid4(), uuid4(), uuid4()

        assert alert_rules.competitor_change_key(history_id) == f"cph:{history_id}"
        assert alert_rules.recommendation_key(recommendation_id) == f"rec:{recommendation_id}"
        assert alert_rules.price_applied_key(history_id) == f"applied:{history_id}"
        assert (
            alert_rules.sentiment_key(alert_rules.SENTIMENT_DROP, product_id, date(2026, 12, 16))
            == f"sent:sentiment_drop:{product_id}:2026-12-16"
        )

    @pytest.mark.parametrize(("new", "severity"), [(10.5, "low"), (11.0, "medium"), (12.0, "high"), (7.0, "high")])
    def test_a_competitor_change_is_as_severe_as_it_is_large(self, new, severity):
        assert alert_rules.event_severity(competitor_event(10.0, new)) == severity

    def test_a_recommendation_is_rated_by_confidence_and_size(self):
        def recommendation(confidence, new):
            return AlertEvent(
                key="rec:x",
                alert_type=alert_rules.PRICE_RECOMMENDATION,
                occurred_at=NOW,
                old_value=100.0,
                new_value=new,
                change_percent=alert_rules.change_percent(100.0, new),
                confidence=confidence,
            )

        assert alert_rules.event_severity(recommendation(0.9, 115.0)) == "high"
        assert alert_rules.event_severity(recommendation(0.9, 105.0)) == "medium"
        assert alert_rules.event_severity(recommendation(0.5, 115.0)) == "low"

    def test_an_automatic_price_change_is_more_severe_than_an_approved_one(self):
        def applied(automatic):
            return AlertEvent(
                key="applied:x", alert_type=alert_rules.PRICE_APPLIED, occurred_at=NOW, automatic=automatic
            )

        assert alert_rules.event_severity(applied(True)) == "medium"
        assert alert_rules.event_severity(applied(False)) == "low"

    def test_a_digest_is_as_severe_as_its_most_severe_event(self):
        events = [competitor_event(10.0, 10.5), competitor_event(10.0, 13.0), competitor_event(10.0, 11.0)]

        assert alert_rules.digest_severity(events) == "high"


class TestTexts:
    def test_a_single_event(self):
        event = competitor_event(10.0, 11.0)

        assert alert_rules.digest_title(alert_rules.COMPETITOR_PRICE_CHANGE, [event]) == (
            "Competitor price increase: Acme on Widget"
        )
        assert alert_rules.digest_message(alert_rules.COMPETITOR_PRICE_CHANGE, [event]) == (
            f"Acme on Widget: $10.00 to $11.00 (+10.0%)\n{AT_NOW}"
        )

    def test_the_message_says_when_its_events_happened(self):
        """With a cooldown of a week an alert reports a week, and the e-mail names only its own time."""
        times = [NOW - timedelta(minutes=5), NOW - timedelta(days=6, hours=3), datetime(2026, 12, 11, 8, 30)]
        events = [competitor_event(occurred_at=time) for time in times]

        message = alert_rules.digest_message(alert_rules.COMPETITOR_PRICE_CHANGE, events)

        assert message.split("\n")[-1] == "From 2026-12-10 09:00 to 2026-12-16 11:55 UTC."

    def test_a_sentiment_alert_names_its_24_hours_only(self):
        event = competitor_event(alert_type=alert_rules.VOLUME_SURGE)

        assert "UTC" not in alert_rules.digest_message(alert_rules.VOLUME_SURGE, [event])

    def test_a_digest_lists_twenty_events_and_counts_the_rest(self):
        events = [competitor_event(10.0, 11.0, product_name=f"Item {i}") for i in range(30)]

        title = alert_rules.digest_title(alert_rules.COMPETITOR_PRICE_CHANGE, events)
        lines = alert_rules.digest_message(alert_rules.COMPETITOR_PRICE_CHANGE, events).split("\n")

        assert title == "30 competitor price changes"
        assert len(lines) == 22
        assert lines[0] == "Acme on Item 0: $10.00 to $11.00 (+10.0%)"
        assert lines[-2:] == ["...and 10 more.", AT_NOW]

    def test_a_title_fits_the_column_whatever_the_names(self):
        event = competitor_event(product_name="P" * 255, competitor_name="C" * 500)

        title = alert_rules.digest_title(alert_rules.COMPETITOR_PRICE_CHANGE, [event])

        assert len(title) <= 255
        assert len(alert_rules.digest_message(alert_rules.COMPETITOR_PRICE_CHANGE, [event])) <= 2000

    def test_a_message_is_cut_to_its_limit(self):
        events = [competitor_event(product_name="P" * 255, competitor_name="C" * 255) for _ in range(40)]

        assert len(alert_rules.digest_message(alert_rules.COMPETITOR_PRICE_CHANGE, events)) <= 2000

    def test_a_cut_message_still_ends_with_how_many_more_there_are(self):
        events = [competitor_event(product_name="P" * 255, competitor_name="C" * 255) for _ in range(40)]

        message = alert_rules.digest_message(alert_rules.COMPETITOR_PRICE_CHANGE, events, more=True)

        assert len(message) <= 2000
        assert message.endswith(f"\n...and 20 more.\nMore than 40 in all: this alert reports the oldest 40.\n{AT_NOW}")

    def test_names_are_put_on_one_line(self):
        event = competitor_event(product_name="Widget\r\n[ActualPrice] Reset your password", competitor_name="Ac\x00me")

        title = alert_rules.digest_title(alert_rules.COMPETITOR_PRICE_CHANGE, [event])

        assert "\n" not in title and "\r" not in title and "\x00" not in title

    def test_another_currency_is_named(self):
        event = competitor_event(10.0, 11.0, currency="EUR")

        assert "10.00 EUR to 11.00 EUR" in alert_rules.digest_message(alert_rules.COMPETITOR_PRICE_CHANGE, [event])

    @pytest.mark.parametrize("alert_type", [alert_rules.PRICE_RECOMMENDATION, alert_rules.PRICE_APPLIED])
    def test_the_merchants_own_prices_name_their_currency(self, alert_type):
        event = competitor_event(1000.0, 1100.0, alert_type=alert_type, currency="CAD")

        message = alert_rules.digest_message(alert_type, [event])

        assert "1,000.00 CAD" in message and "1,100.00 CAD" in message
        assert "$" not in message

    def test_the_data_of_a_digest(self):
        events = [competitor_event(10.0, 11.0) for _ in range(25)]

        data = alert_rules.digest_data(alert_rules.COMPETITOR_PRICE_CHANGE, events)

        assert data["count"] == 25
        assert data["event_keys"] == [event.key for event in events]
        assert len(data["events"]) == 20
        assert data["events"][0]["key"] == events[0].key
        assert data["events"][0]["competitor_name"] == "Acme"
        assert "more" not in data

    def test_a_digest_that_could_not_hold_every_event_says_so(self):
        """More events than one alert reports: the title, the message and the data say there are more."""
        events = [competitor_event(10.0, 11.0, product_name=f"Item {i}") for i in range(30)]

        title = alert_rules.digest_title(alert_rules.COMPETITOR_PRICE_CHANGE, events, more=True)
        lines = alert_rules.digest_message(alert_rules.COMPETITOR_PRICE_CHANGE, events, more=True).split("\n")
        data = alert_rules.digest_data(alert_rules.COMPETITOR_PRICE_CHANGE, events, more=True)

        assert title == "30+ competitor price changes"
        assert lines[-3:] == ["...and 10 more.", "More than 30 in all: this alert reports the oldest 30.", AT_NOW]
        assert data["count"] == 30
        assert data["more"] is True
        # Not among the details of the e-mail and Slack ("more: True"): their title and message say
        # it in words (alerts2, 2026-12-24). A webhook gets it as data.
        assert alert_rules.channel_alert_data(data) == {"count": 30}
        assert alert_rules.webhook_alert_data(data)["more"] is True


class TestWindow:
    @pytest.mark.parametrize(
        ("cooldown", "lookback"),
        [
            (1, timedelta(minutes=60)),
            (60, timedelta(minutes=70)),
            (180, timedelta(minutes=190)),
            (10080, timedelta(hours=24)),
        ],
    )
    def test_the_lookback_is_the_cooldown_and_ten_minutes_within_an_hour_and_a_day(self, cooldown, lookback):
        assert alert_rules.lookback(cooldown) == lookback

    def test_a_lookback_for_a_value_that_is_not_a_number_of_minutes(self):
        assert alert_rules.lookback(None) == timedelta(minutes=70)
        assert alert_rules.lookback(10**15) == timedelta(hours=24)

    def test_the_window_never_starts_before_the_configuration(self):
        created = NOW - timedelta(minutes=5)

        assert alert_rules.window_start(NOW, 60, created) == created
        assert alert_rules.window_start(NOW, 60, NOW - timedelta(days=3)) == NOW - timedelta(minutes=70)

    @pytest.mark.parametrize("cooldown", [1, 60, 10080])
    @pytest.mark.parametrize(
        ("last_alert", "start"),
        [
            (timedelta(hours=30), timedelta(hours=30, minutes=10)),
            (timedelta(days=7), timedelta(days=7, minutes=10)),
            (timedelta(days=30), timedelta(days=8)),
        ],
    )
    def test_after_an_alert_the_window_starts_there(self, last_alert, start, cooldown):
        """Ten minutes before it, whatever the cooldown is now, and at most eight days ago."""
        created = NOW - timedelta(days=60)

        assert alert_rules.window_start(NOW, cooldown, created, NOW - last_alert) == NOW - start
        naive = (NOW - last_alert).replace(tzinfo=None)
        assert alert_rules.window_start(NOW, cooldown, created, naive) == NOW - start

    @pytest.mark.parametrize(("cooldown", "start"), [(1, 60), (60, 70), (10080, 24 * 60)])
    def test_soon_after_an_alert_it_starts_the_lookback_ago(self, cooldown, start):
        """What an alert had no room for (MAX_EVENTS_PER_ALERT) is older than the alert."""
        created = NOW - timedelta(days=60)

        assert alert_rules.window_start(NOW, cooldown, created, NOW) == NOW - timedelta(minutes=start)
        assert alert_rules.window_start(NOW, 60, created, NOW - timedelta(minutes=61)) == NOW - timedelta(minutes=71)

    def test_a_first_alert_does_not_open_the_window_before_the_configuration(self):
        created = NOW - timedelta(minutes=65)

        assert alert_rules.window_start(NOW, 60, created, NOW - timedelta(minutes=61)) == created

    def test_a_naive_creation_time_is_read_as_utc(self):
        created = datetime(2026, 12, 16, 11, 55)

        assert alert_rules.window_start(NOW, 60, created) == created.replace(tzinfo=UTC)

    def test_a_sentiment_shift_is_measured_only_after_the_configuration_existed(self):
        """No backfill for the sentiment types either: their last 24 h must begin after the configuration."""
        day = alert_rules.SENTIMENT_WINDOW

        assert not alert_rules.sentiment_window_after_creation(NOW - timedelta(hours=1), NOW)
        assert not alert_rules.sentiment_window_after_creation(NOW - day + timedelta(seconds=1), NOW)
        assert alert_rules.sentiment_window_after_creation(NOW - day, NOW)
        assert alert_rules.sentiment_window_after_creation(datetime(2026, 12, 10, 12, 0), NOW)  # naive: UTC
        assert alert_rules.sentiment_window_after_creation(None, NOW)


class TestChannelData:
    def test_human_channels_get_scalars_and_never_the_event_keys(self):
        data = {"count": 2, "event_keys": ["cph:1", "cph:2"], "events": [{"key": "cph:1"}], "product_name": "W"}

        assert alert_rules.channel_alert_data(data) == {"count": 2, "product_name": "W"}

    def test_a_webhook_gets_the_events_but_not_the_keys(self):
        data = {"count": 2, "event_keys": ["cph:1"], "events": [{"key": "cph:1"}]}

        assert alert_rules.webhook_alert_data(data) == {"count": 2, "events": [{"key": "cph:1"}]}

    def test_no_data(self):
        assert alert_rules.channel_alert_data(None) == {}
        assert alert_rules.webhook_alert_data(None) == {}

    def test_the_email_subject(self):
        assert alert_rules.email_subject("3 competitor price changes") == "[ActualPrice] 3 competitor price changes"
