"""
BUG-390: alerts are made from the merchants' alert configurations, and sent once.

Until 2026-12-16 nothing called AlertGenerator: no alert was ever created. Now
workers/tasks/alert_tasks.py's task "alerts.evaluate_configurations" (beat entry
"evaluate-alerts", every 5 minutes) turns each active configuration of an active user into at
most one alert per run (a digest of the events since the start of its window that it has not
reported yet), within its cooldown, its daily maximum and the hard caps; the dispatch
(notifications.dispatch_alert) sends an alert once, to the account's own e-mail address, and
never changes its status: it stays PENDING until the merchant acknowledges or resolves it.

On a real AsyncSession: SQLite in memory, through aiosqlite. The ARRAY columns of the alert
tables are JSON there (patched for each test). Nothing leaves the process: the e-mail, Slack and
webhook services are replaced by recorders, the realtime broadcast and the dispatch queue by
stand-ins.
"""

import contextlib
import importlib
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import JSON, DateTime, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.dialects.sqlite.base import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, select

import models  # noqa: F401  -- every table, so SQLAlchemy can configure the mappers
from models.alert import Alert, AlertConfiguration, AlertSeverity, AlertStatus, AlertType
from models.competitor import Competitor
from models.competitor_price_history import CompetitorPriceHistory
from models.competitor_product import CompetitorProduct
from models.price_history import ChangeReason, PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.product import Product
from models.sentiment import Sentiment
from models.social_mention import SocialMention
from models.user import User
from services.notification.email_service import EmailResult
from services.notification.slack_service import SlackResult
from services.notification.webhook_service import WebhookResult
from workers.tasks import notification_tasks

pytestmark = pytest.mark.timeout(120)

GENERATOR_MODULE = "services.notification.alert_generator"
_ABSENT = object()


# =====================================================================
# SQLite in memory
# =====================================================================


@compiles(PG_UUID, "sqlite")
def _uuid_on_sqlite(type_, compiler, **kw):
    """Text column: a column declared UUID has NUMERIC affinity in SQLite and mangles all-digit ids."""
    return "CHAR(32)"


@compiles(JSONB, "sqlite")
def _jsonb_on_sqlite(type_, compiler, **kw):
    """SQLite has no JSONB; its JSON type stores the same documents."""
    return "JSON"


class _TimestampTZ(SQLITE_DATETIME):
    """DateTime(timezone=True) the way Postgres returns it: aware, in UTC (SQLite returns naive values)."""

    def bind_processor(self, dialect):
        process = super().bind_processor(dialect)

        def to_utc(value):
            if isinstance(value, datetime) and value.tzinfo is not None:
                value = value.astimezone(UTC)
            return process(value)

        return to_utc if self.timezone else process

    def result_processor(self, dialect, coltype):
        process = super().result_processor(dialect, coltype)

        def as_utc(value):
            value = process(value)
            return value if value is None else value.replace(tzinfo=UTC)

        return as_utc if self.timezone else process


ARRAY_COLUMNS = (
    AlertConfiguration.__table__.c.product_ids,
    AlertConfiguration.__table__.c.channels,
    Alert.__table__.c.channels_sent,
    Alert.__table__.c.channels_failed,
)
TABLES = [
    model.__table__
    for model in (
        User,
        Product,
        Competitor,
        CompetitorProduct,
        CompetitorPriceHistory,
        PriceRecommendation,
        PriceHistory,
        AlertConfiguration,
        Alert,
        Sentiment,
        SocialMention,
    )
]


@pytest_asyncio.fixture
async def db(monkeypatch):
    pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
    for column in ARRAY_COLUMNS:  # Postgres ARRAY(String): SQLite has none
        monkeypatch.setattr(column, "type", JSON())
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all, tables=TABLES)
    yield SimpleNamespace(
        engine=engine, sessions=async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    )
    await engine.dispose()


async def add(db, *rows):
    async with db.sessions() as session:
        session.add_all(rows)
        await session.commit()


async def alerts_of(db, owner):
    async with db.sessions() as session:
        result = await session.execute(select(Alert).where(Alert.user_id == owner.id).order_by(Alert.created_at))
        return list(result.scalars().all())


async def stored(db, model, row_id):
    async with db.sessions() as session:
        return await session.get(model, row_id)


# =====================================================================
# The real alert_generator, recorders and stand-ins
# =====================================================================


# Imported afresh for each test, in this order (each binds to the ones before it).
NOTIFICATION_MODULES = (
    "services.notification.email_service",
    "services.notification.slack_service",
    "services.notification.webhook_service",
    "services.notification.notification_dispatcher",
    GENERATOR_MODULE,
)


@pytest.fixture
def notification(monkeypatch):
    """
    Copies of the e-mail, Slack and webhook services, the dispatcher and alert_generator,
    bound to the real models, SQLAlchemy and each other.

    tests/test_alert_generator.py imports alert_generator with sqlmodel, models.alert and the
    dispatcher replaced, tests/test_notification_dispatcher.py the dispatcher with the three
    services replaced, and the copies they leave in sys.modules keep those stand-ins. These
    are installed in sys.modules (and as the package's attributes) for the test only. The
    realtime broadcast of alert_generator is a recorder, and its clock stands at NOW.
    """
    package = importlib.import_module("services.notification")
    saved = {}
    for name in NOTIFICATION_MODULES:
        attribute = name.rpartition(".")[2]
        saved[name] = (sys.modules.pop(name, _ABSENT), package.__dict__.get(attribute, _ABSENT))
    modules = {name.rpartition(".")[2]: importlib.import_module(name) for name in NOTIFICATION_MODULES}
    monkeypatch.setattr(modules["alert_generator"], "_broadcast_new_alert", AsyncMock())
    monkeypatch.setattr(modules["alert_generator"], "datetime", StoppedClock)
    # The copies set aside, and the package (it re-exports the classes it imported first): `outbox`
    # replaces the send methods of these too.
    set_aside = [module for module, _attribute in saved.values() if module is not _ABSENT]
    yield SimpleNamespace(**modules, package=package, set_aside=set_aside)
    for name, (saved_module, saved_attribute) in saved.items():
        attribute = name.rpartition(".")[2]
        if saved_module is _ABSENT:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = saved_module
        if saved_attribute is _ABSENT:
            package.__dict__.pop(attribute, None)
        else:
            setattr(package, attribute, saved_attribute)


@pytest.fixture
def generator(notification):
    """services.notification.alert_generator, as `notification` installed it."""
    return notification.alert_generator


@pytest.fixture
def outbox(notification, monkeypatch):
    """
    Every e-mail, Slack message and webhook call, recorded instead of sent.

    The recorders replace the send methods of every copy of the three services a dispatch can
    reach: the fresh ones, the ones `notification` set aside and the package's re-exports. Below
    them, SendGrid and the guarded fetch refuse (and the test fails at its teardown), so that a
    dispatch that gets past the recorders never tries the network.
    """
    from core import safe_fetch
    from services.notification import sendgrid_client

    sent = SimpleNamespace(emails=[], slack=[], webhooks=[], refused=[])

    async def send_email(self, **kwargs):
        sent.emails.append(kwargs)
        return EmailResult(success=True, message_id="test-message")

    async def send_slack(self, **kwargs):
        sent.slack.append(kwargs)
        return SlackResult(success=True)

    async def send_webhook(self, **kwargs):
        sent.webhooks.append(kwargs)
        return WebhookResult(success=True, status_code=200)

    recorders = {
        "EmailService": ("send_alert_email", send_email),
        "SlackService": ("send_alert", send_slack),
        "WebhookService": ("send_alert", send_webhook),
    }
    holders = [
        notification.email_service,
        notification.slack_service,
        notification.webhook_service,
        notification.notification_dispatcher,
        notification.package,
        *notification.set_aside,
    ]
    for holder in holders:
        for class_name, (method, recorder) in recorders.items():
            service = getattr(holder, class_name, None)
            if isinstance(service, type) and hasattr(service, method):
                monkeypatch.setattr(service, method, recorder)

    def refuse(what):
        def refused(*args, **kwargs):
            sent.refused.append(what)
            raise AssertionError(f"{what} went past the recorders")

        return refused

    async def refuse_mail(*args, **kwargs):
        refuse("an e-mail")()

    async def refuse_fetch(*args, **kwargs):
        refuse("a webhook call")()

    monkeypatch.setattr(sendgrid_client, "send_mail", refuse_mail)
    monkeypatch.setattr(safe_fetch, "fetch", refuse_fetch)
    monkeypatch.setattr(safe_fetch, "PinnedTransport", refuse("a Slack message"))
    yield sent
    assert sent.refused == [], f"sent past the recorders: {sent.refused}"


@pytest.fixture
def queue(monkeypatch):
    """notifications.dispatch_alert as AlertGenerator queues it: the ids it was sent."""
    queued = []
    tasks = importlib.import_module("workers.tasks.notification_tasks")
    monkeypatch.setattr(tasks, "dispatch_alert_task", SimpleNamespace(delay=queued.append))
    return queued


@pytest.fixture
def evaluator(db, generator, queue, outbox, monkeypatch):
    tasks = importlib.import_module("workers.tasks.alert_tasks")
    monkeypatch.setattr(tasks, "_session_maker", lambda: db.sessions)
    monkeypatch.setattr(tasks, "AlertGenerator", generator.AlertGenerator)
    return SimpleNamespace(tasks=tasks, queued=queue, run=lambda now: tasks._evaluate(now=now))


@pytest.fixture
def task_session(db, monkeypatch):
    """notifications.dispatch_alert's session, on the SQLite database."""

    @contextlib.asynccontextmanager
    async def session():
        async with db.sessions() as task_session:
            yield task_session

    monkeypatch.setattr(notification_tasks, "_get_task_session", session)


# =====================================================================
# Merchants and their data
# =====================================================================

# Noon UTC of a fixed day: the runs of a test (up to an hour later) stay within one UTC day, which
# the daily caps count by. The evaluator is given the time; the dispatch reads the clock itself,
# and `notification` stops it here. (NOW was the import day's noon and the dispatch's clock the
# real one: in a run that passed midnight UTC in between, the earlier e-mails of
# test_twenty_alert_e_mails_a_day_per_merchant belonged to the day before.)
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


class StoppedClock(datetime):
    """alert_generator's datetime: its now() is NOW."""

    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)


async def merchant(db, *, active=True, name="Widget", email=None, confirmed=True):
    owner = User(
        email=email or f"merchant-{uuid4().hex[:12]}@example.com",
        hashed_password="x",
        is_active=active,
        email_verified_at=NOW - timedelta(days=30) if confirmed else None,
    )
    product = Product(user_id=owner.id, name=name, current_price=Decimal("20.00"), base_price=Decimal("20.00"))
    competitor = Competitor(user_id=owner.id, name="Acme")
    listing = CompetitorProduct(
        product_id=product.id,
        competitor_id=competitor.id,
        competitor_product_name="Acme widget",
        competitor_product_url="https://acme.example/widget",
    )
    await add(db, owner, product, competitor, listing)
    return SimpleNamespace(user=owner, product=product, competitor=competitor, listing=listing)


async def another_product(db, shop, name):
    product = Product(user_id=shop.user.id, name=name, current_price=Decimal("20.00"), base_price=Decimal("20.00"))
    listing = CompetitorProduct(
        product_id=product.id,
        competitor_id=shop.competitor.id,
        competitor_product_name=f"Acme {name}",
        competitor_product_url="https://acme.example/other",
    )
    await add(db, product, listing)
    return SimpleNamespace(product=product, listing=listing)


def competitor_change(listing, old, new, at):
    old, new = Decimal(str(old)), Decimal(str(new))
    return CompetitorPriceHistory(
        competitor_product_id=listing.id,
        old_price=old,
        new_price=new,
        change_amount=new - old,
        change_percent=((new - old) / old * 100).quantize(Decimal("0.01")),
        change_type="increase" if new > old else "decrease",
        observed_at=at,
    )


def configuration(owner, alert_type=AlertType.COMPETITOR_PRICE_CHANGE, *, created_at=None, **fields):
    fields.setdefault("channels", ["in_app"])
    created_at = created_at or NOW - timedelta(days=2)
    return AlertConfiguration(
        user_id=owner.id, name="My alert", alert_type=alert_type, created_at=created_at, updated_at=created_at, **fields
    )


def pending_recommendation(shop, at, **fields):
    fields.setdefault("current_price", Decimal("20.00"))
    fields.setdefault("recommended_price", Decimal("22.00"))
    fields.setdefault("change_percent", Decimal("10.00"))
    fields.setdefault("confidence_score", Decimal("0.7"))
    fields.setdefault("status", RecommendationStatus.PENDING)
    return PriceRecommendation(
        user_id=shop.user.id,
        product_id=shop.product.id,
        reasoning="Competitors raised their prices.",
        valid_until=NOW + timedelta(days=1),
        created_at=at,
        **fields,
    )


def existing_alert(owner, config, *, at=NOW, **fields):
    fields.setdefault("data", {"event_keys": []})
    fields.setdefault("title", "An earlier alert")
    fields.setdefault("message", "An earlier alert")
    return Alert(
        user_id=owner.id,
        configuration_id=config.id if config else None,
        alert_type=AlertType.COMPETITOR_PRICE_CHANGE,
        severity=AlertSeverity.LOW,
        status=AlertStatus.PENDING,
        created_at=at,
        **fields,
    )


# =====================================================================
# The evaluator
# =====================================================================


class TestOptIn:
    async def test_without_a_configuration_no_alert_is_made(self, db, evaluator):
        shop = await merchant(db)
        await add(db, competitor_change(shop.listing, 20, 25, NOW - timedelta(minutes=10)))

        summary = await evaluator.run(NOW)

        assert await alerts_of(db, shop.user) == []
        assert summary["alerts"] == 0
        assert evaluator.queued == []

    async def test_an_inactive_configuration_or_user_gets_nothing(self, db, evaluator):
        paused, gone = await merchant(db), await merchant(db, active=False)
        await add(
            db,
            configuration(paused.user, is_active=False),
            configuration(gone.user),
            competitor_change(paused.listing, 20, 25, NOW - timedelta(minutes=10)),
            competitor_change(gone.listing, 20, 25, NOW - timedelta(minutes=10)),
        )

        await evaluator.run(NOW)

        assert await alerts_of(db, paused.user) == []
        assert await alerts_of(db, gone.user) == []

    async def test_another_merchants_changes_are_not_seen(self, db, evaluator):
        watching, other = await merchant(db), await merchant(db)
        await add(
            db,
            configuration(watching.user),
            competitor_change(other.listing, 20, 30, NOW - timedelta(minutes=10)),
        )

        await evaluator.run(NOW)

        assert await alerts_of(db, watching.user) == []
        assert await alerts_of(db, other.user) == []

    async def test_a_configuration_with_no_channel_makes_no_alert(self, db, evaluator):
        """The notification settings save no channel when both switches of a type are off: nothing is made."""
        shop = await merchant(db)
        await add(
            db,
            configuration(shop.user, channels=[]),
            competitor_change(shop.listing, 20, 25, NOW - timedelta(minutes=10)),
        )

        summary = await evaluator.run(NOW)

        assert summary["alerts"] == 0
        assert await alerts_of(db, shop.user) == []
        assert evaluator.queued == []


class TestCompetitorPriceChanges:
    async def test_a_change_at_or_over_the_threshold_makes_one_pending_alert(self, db, evaluator):
        shop = await merchant(db)
        config = configuration(shop.user)
        small = competitor_change(shop.listing, 20, 20.6, NOW - timedelta(minutes=20))  # +3 %
        large = competitor_change(shop.listing, 20.6, 22.25, NOW - timedelta(minutes=10))  # +8 %
        await add(db, config, small, large)

        summary = await evaluator.run(NOW)

        [alert] = await alerts_of(db, shop.user)
        assert summary["alerts"] == 1
        assert alert.status == AlertStatus.PENDING
        assert alert.configuration_id == config.id
        assert alert.alert_type == AlertType.COMPETITOR_PRICE_CHANGE
        assert alert.data["event_keys"] == [f"cph:{large.id}"]
        assert alert.title == "Competitor price increase: Acme on Widget"
        assert alert.message == "Acme on Widget: $20.60 to $22.25 (+8.0%)\nOn 2026-12-16 11:50 UTC."
        assert alert.product_id == shop.product.id
        assert alert.competitor_id == shop.competitor.id
        assert evaluator.queued == [str(alert.id)]
        assert (await stored(db, AlertConfiguration, config.id)).last_triggered_at == NOW

    async def test_the_configurations_own_threshold_is_used(self, db, evaluator):
        shop = await merchant(db)
        await add(
            db,
            configuration(shop.user, conditions={"threshold_percent": 10}),
            competitor_change(shop.listing, 20, 21.6, NOW - timedelta(minutes=10)),  # +8 %
        )

        await evaluator.run(NOW)

        assert await alerts_of(db, shop.user) == []

    async def test_the_product_filter_is_honoured(self, db, evaluator):
        shop = await merchant(db)
        other = await another_product(db, shop, "Gadget")
        watched = competitor_change(shop.listing, 20, 24, NOW - timedelta(minutes=10))
        await add(
            db,
            configuration(shop.user, product_ids=[str(shop.product.id)]),
            watched,
            competitor_change(other.listing, 20, 24, NOW - timedelta(minutes=10)),
        )

        await evaluator.run(NOW)

        [alert] = await alerts_of(db, shop.user)
        assert alert.data["event_keys"] == [f"cph:{watched.id}"]

    async def test_an_alert_whose_products_were_deleted_is_not_for_every_product(self, db, evaluator):
        """
        Deleting its last product leaves an empty list (services/notification/alert_scope.py), which was
        read as no limit. It is switched off by that, and says nothing if it is switched on without one.
        """
        shop = await merchant(db)
        await add(
            db,
            configuration(shop.user, product_ids=[]),
            competitor_change(shop.listing, 20, 24, NOW - timedelta(minutes=5)),
        )

        await evaluator.run(NOW)

        assert await alerts_of(db, shop.user) == []

    async def test_many_changes_make_one_digest(self, db, evaluator):
        shop = await merchant(db)
        changes = [
            competitor_change(shop.listing, 20, 22 + i / 100, NOW - timedelta(minutes=40 - i)) for i in range(30)
        ]
        await add(db, configuration(shop.user), *changes)

        await evaluator.run(NOW)

        [alert] = await alerts_of(db, shop.user)
        assert sorted(alert.data["event_keys"]) == sorted(f"cph:{change.id}" for change in changes)
        assert alert.data["count"] == 30
        assert alert.title == "30 competitor price changes"
        assert alert.product_id is None and alert.competitor_id is None
        *shown, more, when = alert.message.split("\n")
        assert len(shown) == 20
        assert more == "...and 10 more."
        first, last = changes[0].observed_at, changes[-1].observed_at
        assert when == f"From {first:%Y-%m-%d %H:%M} to {last:%Y-%m-%d %H:%M} UTC."

    async def test_a_second_run_reports_nothing_twice(self, db, evaluator):
        shop = await merchant(db)
        await add(
            db,
            configuration(shop.user, cooldown_minutes=1),
            competitor_change(shop.listing, 20, 24, NOW - timedelta(minutes=10)),
        )

        await evaluator.run(NOW)
        second = await evaluator.run(NOW + timedelta(minutes=5))

        assert len(await alerts_of(db, shop.user)) == 1
        assert second["alerts"] == 0

    async def test_the_cooldown_holds_new_changes_back_and_they_come_after_it(self, db, evaluator):
        shop = await merchant(db)
        first = competitor_change(shop.listing, 20, 24, NOW - timedelta(minutes=5))
        await add(db, configuration(shop.user, cooldown_minutes=60), first)
        await evaluator.run(NOW)
        later = competitor_change(shop.listing, 24, 20, NOW + timedelta(minutes=10))
        await add(db, later)

        during = await evaluator.run(NOW + timedelta(minutes=15))
        after = await evaluator.run(NOW + timedelta(minutes=61))

        alerts = await alerts_of(db, shop.user)
        assert during["alerts"] == 0
        assert after["alerts"] == 1
        assert [alert.data["event_keys"] for alert in alerts] == [[f"cph:{first.id}"], [f"cph:{later.id}"]]

    async def test_a_change_older_than_the_configuration_is_not_reported(self, db, evaluator):
        shop = await merchant(db)
        await add(
            db,
            configuration(shop.user, created_at=NOW - timedelta(minutes=5)),
            competitor_change(shop.listing, 20, 24, NOW - timedelta(minutes=10)),
        )

        await evaluator.run(NOW)

        assert await alerts_of(db, shop.user) == []

    async def test_a_change_older_than_the_lookback_is_not_reported(self, db, evaluator):
        shop = await merchant(db)
        await add(
            db,
            configuration(shop.user, cooldown_minutes=60),
            competitor_change(shop.listing, 20, 24, NOW - timedelta(minutes=71)),
        )

        await evaluator.run(NOW)

        assert await alerts_of(db, shop.user) == []

    async def test_small_changes_do_not_hide_an_older_large_one(self, db, evaluator):
        """The threshold is applied in SQL: 500 newer +1 % changes cannot push a +50 % one out of the read."""
        shop = await merchant(db)
        large = competitor_change(shop.listing, 20, 30, NOW - timedelta(minutes=60))
        small = [
            competitor_change(shop.listing, 20, 20.2, NOW - timedelta(minutes=50) + timedelta(seconds=i))
            for i in range(500)
        ]
        await add(db, configuration(shop.user), large, *small)

        summary = await evaluator.run(NOW)

        [alert] = await alerts_of(db, shop.user)
        assert summary["alerts"] == 1
        assert alert.data["event_keys"] == [f"cph:{large.id}"]

    async def test_changes_under_the_threshold_never_use_up_the_scan(self, db, evaluator, monkeypatch):
        monkeypatch.setattr(evaluator.tasks, "PAGE_ROWS", 5, raising=False)
        monkeypatch.setattr(evaluator.tasks, "MAX_SCANNED_ROWS", 10, raising=False)
        shop = await merchant(db)
        small = [
            competitor_change(shop.listing, 20, 20.2, NOW - timedelta(minutes=50) + timedelta(seconds=i))
            for i in range(20)
        ]
        large = competitor_change(shop.listing, 20, 30, NOW - timedelta(minutes=10))
        await add(db, configuration(shop.user), *small, large)

        await evaluator.run(NOW)

        [alert] = await alerts_of(db, shop.user)
        assert alert.data["event_keys"] == [f"cph:{large.id}"]

    async def test_a_change_of_exactly_the_threshold_is_reported(self, db, evaluator):
        shop = await merchant(db)
        exact = competitor_change(shop.listing, 20, 21, NOW - timedelta(minutes=10))  # +5.00 %, the default
        under = competitor_change(shop.listing, 21, 21.9, NOW - timedelta(minutes=5))  # +4.29 %
        await add(db, configuration(shop.user), exact, under)

        await evaluator.run(NOW)

        [alert] = await alerts_of(db, shop.user)
        assert alert.data["event_keys"] == [f"cph:{exact.id}"]

    async def test_an_amount_threshold(self, db, evaluator):
        shop = await merchant(db)
        two = competitor_change(shop.listing, 20, 22, NOW - timedelta(minutes=20))  # +2.00
        three = competitor_change(shop.listing, 22, 19, NOW - timedelta(minutes=10))  # -3.00
        await add(db, configuration(shop.user, conditions={"threshold_percent": 0, "threshold_value": 3}), two, three)

        await evaluator.run(NOW)

        [alert] = await alerts_of(db, shop.user)
        assert alert.data["event_keys"] == [f"cph:{three.id}"]

    async def test_a_stored_threshold_too_large_for_a_float_falls_back_to_the_default(self, db, evaluator):
        """A row written before the schema refused such a number: the configuration runs at the type's default."""
        shop = await merchant(db)
        await add(
            db,
            configuration(shop.user, conditions={"threshold_percent": 10**400, "threshold_value": 10**400}),
            competitor_change(shop.listing, 20, 24, NOW - timedelta(minutes=10)),
        )

        summary = await evaluator.run(NOW)

        [alert] = await alerts_of(db, shop.user)
        assert summary["failed"] == 0
        assert alert.title == "Competitor price increase: Acme on Widget"


class TestWhatWasHeldBack:
    """
    The next alert reports what came since the last one (2026-12-30). The window was the cooldown and ten
    minutes, at most a day: with a cooldown of a week, the changes of six days were in no alert, and after
    the daily maximum those of the rest of the day.
    """

    @pytest.mark.parametrize(
        ("limits", "again_after"),
        [
            ({"cooldown_minutes": 10080}, timedelta(days=7)),
            ({"cooldown_minutes": 2880}, timedelta(days=2)),
            ({"cooldown_minutes": 1, "max_per_day": 1}, timedelta(hours=12)),  # the next day, UTC
        ],
        ids=["a week", "two days", "one alert a day"],
    )
    async def test_it_comes_with_the_next_alert(self, db, evaluator, limits, again_after):
        shop = await merchant(db)
        first, held_back, late = [
            competitor_change(shop.listing, 20, 24, NOW + after)
            for after in (timedelta(minutes=-5), timedelta(minutes=20), timedelta(minutes=-2))
        ]
        await add(db, configuration(shop.user, **limits), first)
        await evaluator.run(NOW)
        await add(db, held_back, late)  # one is from before the alert, and was stored after it

        between = await evaluator.run(NOW + timedelta(minutes=30))
        after = await evaluator.run(NOW + again_after)

        assert (between["alerts"], after["alerts"]) == (0, 1)
        keys = [alert.data["event_keys"] for alert in await alerts_of(db, shop.user)]
        assert keys == [[f"cph:{first.id}"], [f"cph:{late.id}", f"cph:{held_back.id}"]]

    async def test_nothing_is_reported_twice_by_alerts_days_apart(self, db, evaluator):
        shop = await merchant(db)
        await add(
            db,
            configuration(shop.user, cooldown_minutes=60),
            competitor_change(shop.listing, 20, 24, NOW - timedelta(minutes=5)),
        )
        await evaluator.run(NOW)

        later = [await evaluator.run(NOW + timedelta(days=days)) for days in (2, 5)]

        assert [run["alerts"] for run in later] == [0, 0]

    async def test_it_goes_back_eight_days_at_most(self, db, evaluator):
        shop = await merchant(db)
        long_ago = NOW - timedelta(days=30)
        config = configuration(shop.user, created_at=long_ago - timedelta(days=1), last_triggered_at=long_ago)
        changes = [competitor_change(shop.listing, 20, 24, NOW - timedelta(days=days)) for days in (9, 7)]
        await add(db, config, *changes)

        await evaluator.run(NOW)

        [alert] = await alerts_of(db, shop.user)
        assert alert.data["event_keys"] == [f"cph:{changes[1].id}"]


class TestLimits:
    async def test_the_daily_maximum_of_the_configuration(self, db, evaluator):
        shop = await merchant(db)
        await add(
            db,
            configuration(shop.user, cooldown_minutes=1, max_per_day=1),
            competitor_change(shop.listing, 20, 24, NOW - timedelta(minutes=10)),
        )
        await evaluator.run(NOW)
        await add(db, competitor_change(shop.listing, 24, 20, NOW + timedelta(minutes=1)))

        second = await evaluator.run(NOW + timedelta(minutes=3))

        assert second["alerts"] == 0
        assert len(await alerts_of(db, shop.user)) == 1

    async def test_fifty_alerts_a_day_per_configuration_whatever_its_maximum(self, db, evaluator, generator):
        shop = await merchant(db)
        config = configuration(shop.user, max_per_day=100)
        earlier = [existing_alert(shop.user, config) for _ in range(generator.MAX_ALERTS_PER_CONFIG_PER_DAY)]
        await add(db, config, *earlier, competitor_change(shop.listing, 20, 24, NOW - timedelta(minutes=10)))

        summary = await evaluator.run(NOW)

        assert summary["alerts"] == 0
        assert generator.MAX_ALERTS_PER_CONFIG_PER_DAY == 50

    async def test_a_hundred_alerts_a_day_per_merchant(self, db, evaluator, generator):
        shop = await merchant(db)
        other_rule = configuration(shop.user, is_active=False)
        earlier = [existing_alert(shop.user, other_rule) for _ in range(generator.MAX_ALERTS_PER_USER_PER_DAY)]
        await add(
            db,
            other_rule,
            *earlier,
            configuration(shop.user),
            competitor_change(shop.listing, 20, 24, NOW - timedelta(minutes=10)),
        )

        summary = await evaluator.run(NOW)

        assert summary["alerts"] == 0
        assert generator.MAX_ALERTS_PER_USER_PER_DAY == 100

    async def test_one_failing_configuration_does_not_stop_the_others(self, db, evaluator, monkeypatch):
        broken, fine = await merchant(db), await merchant(db)
        broken_config = configuration(broken.user)
        await add(
            db,
            broken_config,
            configuration(fine.user),
            competitor_change(broken.listing, 20, 24, NOW - timedelta(minutes=10)),
            competitor_change(fine.listing, 20, 24, NOW - timedelta(minutes=10)),
        )
        producer = evaluator.tasks._PRODUCERS["competitor_price_change"]

        async def fails_for_one(session, user_id, *args):
            if user_id == broken.user.id:
                raise RuntimeError("the database went away")
            return await producer(session, user_id, *args)

        monkeypatch.setitem(evaluator.tasks._PRODUCERS, "competitor_price_change", fails_for_one)

        summary = await evaluator.run(NOW)

        assert summary["failed"] == 1
        assert summary["alerts"] == 1
        assert len(await alerts_of(db, fine.user)) == 1
        assert await alerts_of(db, broken.user) == []

    async def test_a_run_in_which_every_configuration_fails_has_failed(self, db, evaluator, monkeypatch):
        """BUG-940: it ended normally, a success for whoever watches the schedule."""
        for _ in range(2):
            await add(db, configuration((await merchant(db)).user))

        async def fails(*_):
            raise RuntimeError("the database went away")

        monkeypatch.setitem(evaluator.tasks._PRODUCERS, "competitor_price_change", fails)

        with pytest.raises(RuntimeError, match="went away"):
            await evaluator.run(NOW)


class TestRecommendationsAndAppliedPrices:
    async def test_a_new_pending_recommendation(self, db, evaluator):
        shop = await merchant(db)
        pending = PriceRecommendation(
            user_id=shop.user.id,
            product_id=shop.product.id,
            current_price=Decimal("20.00"),
            recommended_price=Decimal("22.00"),
            change_percent=Decimal("10.00"),
            confidence_score=Decimal("0.85"),
            reasoning="Competitors raised their prices.",
            factors={"currency": "CAD"},
            status=RecommendationStatus.PENDING,
            valid_until=NOW + timedelta(days=1),
            created_at=NOW - timedelta(minutes=10),
        )
        applied = PriceRecommendation(
            user_id=shop.user.id,
            product_id=shop.product.id,
            current_price=Decimal("20.00"),
            recommended_price=Decimal("21.00"),
            change_percent=Decimal("5.00"),
            confidence_score=Decimal("0.9"),
            reasoning="Auto-applied.",
            status=RecommendationStatus.APPLIED,
            valid_until=NOW + timedelta(days=1),
            created_at=NOW - timedelta(minutes=10),
        )
        await add(db, configuration(shop.user, AlertType.PRICE_RECOMMENDATION), pending, applied)

        await evaluator.run(NOW)

        [alert] = await alerts_of(db, shop.user)
        assert alert.data["event_keys"] == [f"rec:{pending.id}"]
        assert alert.recommendation_id == pending.id
        assert alert.title == "New price recommendation for Widget"
        assert "20.00 CAD" in alert.message and "22.00 CAD" in alert.message
        assert alert.severity == AlertSeverity.HIGH

    async def test_a_price_applied_by_a_recommendation(self, db, evaluator):
        shop = await merchant(db)
        recommendation = pending_recommendation(
            shop, NOW - timedelta(hours=1), status=RecommendationStatus.APPLIED, factors={"currency": "CAD"}
        )
        await add(db, recommendation)
        applied = PriceHistory(
            user_id=shop.user.id,
            product_id=shop.product.id,
            recommendation_id=recommendation.id,
            old_price=Decimal("20.00"),
            new_price=Decimal("18.00"),
            change_percent=Decimal("-10.00"),
            change_reason=ChangeReason.RECOMMENDATION_APPLIED.value,
            created_at=NOW - timedelta(minutes=10),
        )
        synced = PriceHistory(
            user_id=shop.user.id,
            product_id=shop.product.id,
            old_price=Decimal("18.00"),
            new_price=Decimal("19.00"),
            change_percent=Decimal("5.56"),
            change_reason=ChangeReason.SYNC.value,
            created_at=NOW - timedelta(minutes=5),
        )
        await add(db, configuration(shop.user, AlertType.PRICE_APPLIED), applied, synced)

        await evaluator.run(NOW)

        [alert] = await alerts_of(db, shop.user)
        assert alert.data["event_keys"] == [f"applied:{applied.id}"]
        assert alert.title == "Price decreased for Widget"
        assert "20.00 CAD" in alert.message and "18.00 CAD" in alert.message


class TestMoreEventsThanAnAlertHolds:
    async def test_the_alert_says_so_and_the_next_run_reports_the_rest(self, db, evaluator, generator):
        """600 new recommendations: the oldest 500 in one alert that says there are more, then the other 100."""
        shop = await merchant(db)
        held = generator.MAX_EVENTS_PER_ALERT
        recommendations = [
            pending_recommendation(shop, NOW - timedelta(minutes=30) + timedelta(seconds=i)) for i in range(held + 100)
        ]
        await add(db, configuration(shop.user, AlertType.PRICE_RECOMMENDATION, cooldown_minutes=1), *recommendations)

        runs = [await evaluator.run(NOW + timedelta(minutes=minutes)) for minutes in (0, 5, 10)]

        first, second = await alerts_of(db, shop.user)
        assert [run["alerts"] for run in runs] == [1, 1, 0]
        assert held == 500
        assert first.title == "500+ new price recommendations"
        assert first.data["count"] == 500
        assert first.data["more"] is True
        assert first.data["event_keys"] == [f"rec:{rec.id}" for rec in recommendations[:500]]
        assert first.message.split("\n")[-2] == "More than 500 in all: this alert reports the oldest 500."
        assert second.title == "100 new price recommendations"
        assert second.data["event_keys"] == [f"rec:{rec.id}" for rec in recommendations[500:]]
        assert "more" not in second.data

    async def test_rows_of_one_instant_are_all_read_across_pages(self, db, evaluator, monkeypatch):
        """Pages of 5 rows: 12 recommendations made at the same instant are all reported."""
        monkeypatch.setattr(evaluator.tasks, "PAGE_ROWS", 5)
        shop = await merchant(db)
        recommendations = [pending_recommendation(shop, NOW - timedelta(minutes=10)) for _ in range(12)]
        await add(db, configuration(shop.user, AlertType.PRICE_RECOMMENDATION), *recommendations)

        await evaluator.run(NOW)

        (alert,) = await alerts_of(db, shop.user)
        assert alert.data["count"] == 12
        assert sorted(alert.data["event_keys"]) == sorted(f"rec:{rec.id}" for rec in recommendations)

    async def test_a_row_that_leaves_the_window_between_pages_hides_no_other(self, db, evaluator, monkeypatch):
        """
        Pages of 5 rows: the merchant approves 3 of the first page's recommendations before the
        second page is read. The next pages start after the last row read, not 5 rows into what
        is left, so that no recommendation is skipped (2026-12-16).
        """
        monkeypatch.setattr(evaluator.tasks, "PAGE_ROWS", 5)
        shop = await merchant(db)
        recommendations = [
            pending_recommendation(shop, NOW - timedelta(minutes=30) + timedelta(seconds=i)) for i in range(12)
        ]
        await add(db, configuration(shop.user, AlertType.PRICE_RECOMMENDATION), *recommendations)

        execute = AsyncSession.execute
        pages = []

        async def approve_three_after_the_first_page(session, statement, *args, **kwargs):
            sql = str(statement)
            if "FROM price_recommendations" in sql and "LIMIT" in sql:
                pages.append(sql)
                if len(pages) == 2:  # before the second page is read
                    await execute(
                        session,
                        update(PriceRecommendation)
                        .where(PriceRecommendation.id.in_([rec.id for rec in recommendations[:3]]))
                        .values(status=RecommendationStatus.APPROVED),
                    )
            return await execute(session, statement, *args, **kwargs)

        monkeypatch.setattr(AsyncSession, "execute", approve_three_after_the_first_page)

        await evaluator.run(NOW)

        (alert,) = await alerts_of(db, shop.user)
        assert len(pages) >= 2
        # the first page was read while all 12 were pending; none after it is skipped
        assert alert.data["event_keys"] == [f"rec:{rec.id}" for rec in recommendations]


def sentiment_rows(product, scores, start, *, url=None, written=None):
    return [
        Sentiment(
            product_id=product.id,
            source="reddit",
            raw_text=f"post {i}",
            compound_score=Decimal(str(score)),
            positive_score=Decimal("0.1"),
            negative_score=Decimal("0.1"),
            neutral_score=Decimal("0.8"),
            url=url,
            analyzed_at=start + timedelta(minutes=10 * i),
            published_at=written,
        )
        for i, score in enumerate(scores)
    ]


def mentions(shop, count, start, *, mock=False):
    return [
        SocialMention(
            user_id=shop.user.id,
            product_id=shop.product.id,
            source="reddit",
            source_id=f"mock_widget_{i}" if mock else f"t3_{uuid4().hex[:8]}",
            content="a post",
            author="someone",
            raw_data={"mock": True} if mock else {},
            collected_at=start + timedelta(minutes=10 * i),
        )
        for i in range(count)
    ]


class TestSentimentAlerts:
    async def test_they_are_off_even_with_a_drop_and_mock_mentions(self, db, evaluator):
        shop = await merchant(db)
        await add(
            db,
            configuration(shop.user, AlertType.SENTIMENT_DROP),
            configuration(shop.user, AlertType.VOLUME_SURGE),
            *sentiment_rows(shop.product, [0.5] * 12, NOW - timedelta(hours=47)),
            *sentiment_rows(shop.product, [-0.4] * 12, NOW - timedelta(hours=23)),
            *mentions(shop, 12, NOW - timedelta(hours=47)),
            *mentions(shop, 40, NOW - timedelta(hours=23), mock=True),
        )

        summary = await evaluator.run(NOW)

        assert evaluator.tasks.SENTIMENT_ALERTS_ENABLED is False
        assert summary["alerts"] == 0
        assert await alerts_of(db, shop.user) == []

    async def test_once_enabled_a_drop_is_reported_without_the_mock_rows(self, db, evaluator, monkeypatch):
        monkeypatch.setattr(evaluator.tasks, "SENTIMENT_ALERTS_ENABLED", True)
        shop = await merchant(db)
        mock_url = "https://reddit.com/r/test/comments/mock_3"
        await add(
            db,
            configuration(shop.user, AlertType.SENTIMENT_DROP),
            *sentiment_rows(shop.product, [0.5] * 12, NOW - timedelta(hours=47)),
            *sentiment_rows(shop.product, [0.2] * 12, NOW - timedelta(hours=23)),
            # counted, these would turn the drop into a rise
            *sentiment_rows(shop.product, [1.0] * 30, NOW - timedelta(hours=20), url=mock_url),
            # and so would old posts that were scored today (BUG-739)
            *sentiment_rows(shop.product, [1.0] * 30, NOW - timedelta(hours=20), written=NOW - timedelta(days=60)),
        )

        await evaluator.run(NOW)

        [alert] = await alerts_of(db, shop.user)
        assert alert.data["event_keys"] == [f"sent:sentiment_drop:{shop.product.id}:{NOW.date().isoformat()}"]
        assert alert.title == "Sentiment dropped for Widget"

    async def test_once_enabled_a_volume_surge_counts_real_mentions_only(self, db, evaluator, monkeypatch):
        monkeypatch.setattr(evaluator.tasks, "SENTIMENT_ALERTS_ENABLED", True)
        shop, mocked = await merchant(db), await merchant(db)
        await add(
            db,
            configuration(shop.user, AlertType.VOLUME_SURGE),
            configuration(mocked.user, AlertType.VOLUME_SURGE),
            *mentions(shop, 10, NOW - timedelta(hours=47)),
            *mentions(shop, 25, NOW - timedelta(hours=23)),
            *mentions(mocked, 10, NOW - timedelta(hours=47)),
            *mentions(mocked, 40, NOW - timedelta(hours=23), mock=True),
        )

        await evaluator.run(NOW)

        [alert] = await alerts_of(db, shop.user)
        assert alert.title == "Mention volume surge for Widget"
        assert await alerts_of(db, mocked.user) == []

    async def test_once_enabled_a_configuration_younger_than_a_day_reports_no_shift(self, db, evaluator, monkeypatch):
        """No backfill: a shift over the last 24 h is measured only once those 24 h began after the configuration."""
        monkeypatch.setattr(evaluator.tasks, "SENTIMENT_ALERTS_ENABLED", True)
        shop = await merchant(db)
        await add(
            db,
            configuration(shop.user, AlertType.SENTIMENT_DROP, created_at=NOW - timedelta(hours=1)),
            configuration(shop.user, AlertType.VOLUME_SURGE, created_at=NOW - timedelta(hours=23)),
            *sentiment_rows(shop.product, [0.5] * 12, NOW - timedelta(hours=47)),
            *sentiment_rows(shop.product, [0.2] * 12, NOW - timedelta(hours=23)),
            *mentions(shop, 10, NOW - timedelta(hours=47)),
            *mentions(shop, 25, NOW - timedelta(hours=23)),
        )

        summary = await evaluator.run(NOW)

        assert summary["alerts"] == 0
        assert await alerts_of(db, shop.user) == []


# =====================================================================
# The dispatch
# =====================================================================


async def alert_to_send(db, shop, channels, **config_fields):
    config = configuration(shop.user, channels=channels, **config_fields)
    alert = existing_alert(
        shop.user,
        config,
        title="Competitor price increase: Acme on Widget",
        message="Acme on Widget: $20.00 to $24.00 (+20.0%)",
        data={"count": 1, "event_keys": ["cph:1"], "events": [{"key": "cph:1", "product_name": "Widget"}]},
    )
    await add(db, config, alert)
    return config, alert


@pytest.mark.usefixtures("generator", "task_session")
class TestDispatch:
    async def test_the_alert_stays_pending_with_what_was_sent_recorded(self, db, outbox):
        shop = await merchant(db)
        _config, alert = await alert_to_send(db, shop, ["in_app", "email"])

        result = await notification_tasks._dispatch_alert_async(alert.id)

        sent = await stored(db, Alert, alert.id)
        assert sent.status == AlertStatus.PENDING
        assert sent.channels_sent == ["in_app", "email"]
        assert sent.channels_failed == []
        assert sent.sent_at is not None
        assert result["channels_sent"] == ["in_app", "email"]

    async def test_an_alert_is_sent_once(self, db, outbox):
        shop = await merchant(db)
        _config, alert = await alert_to_send(db, shop, ["email"])

        await notification_tasks._dispatch_alert_async(str(alert.id))
        again = await notification_tasks._dispatch_alert_async(str(alert.id))

        assert len(outbox.emails) == 1
        assert again["skipped"] is True

    async def test_the_e_mail_goes_to_the_accounts_own_address(self, db, outbox):
        shop = await merchant(db, email="owner@shop.example")
        _config, alert = await alert_to_send(
            db, shop, ["email"], channel_settings={"email": "someone-else@elsewhere.example"}
        )

        await notification_tasks._dispatch_alert_async(alert.id)

        [email] = outbox.emails
        assert email["to_email"] == "owner@shop.example"
        assert email["subject"] == "[ActualPrice] Competitor price increase: Acme on Widget"
        assert "event_keys" not in (email["alert_data"] or {})

    @pytest.mark.parametrize("without_celery", [False, True], ids=["task", "fallback"])
    async def test_no_alert_e_mail_to_an_address_nobody_confirmed(
        self, db, outbox, generator, monkeypatch, without_celery
    ):
        """BUG-914. The confirmation itself: integration_security/test_email_confirmation.py."""
        reminded = []

        async def remind_to_confirm(account_id, address):
            reminded.append((account_id, address))

        name = "services.notification.email_confirmation"
        monkeypatch.setitem(sys.modules, name, SimpleNamespace(remind_to_confirm=remind_to_confirm))
        shop = await merchant(db, email="somebody-else@elsewhere.example", confirmed=False)
        config, alert = await alert_to_send(
            db, shop, ["email", "in_app", "webhook"], channel_settings={"webhook_url": "https://hooks.shop.example/a"}
        )

        if without_celery:
            async with db.sessions() as session:
                mine, rule = await session.get(Alert, alert.id), await session.get(AlertConfiguration, config.id)
                await generator.AlertGenerator(session, use_celery=False)._dispatch_alert(mine, rule)
        else:
            result = await notification_tasks._dispatch_alert_async(alert.id)
            assert "not confirmed" in result["errors"]["email"]

        sent = await stored(db, Alert, alert.id)
        assert outbox.emails == []
        assert (sent.channels_sent, sent.channels_failed) == (["in_app", "webhook"], ["email"])
        assert len(outbox.webhooks) == 1
        assert reminded == [(shop.user.id, "somebody-else@elsewhere.example")]

    async def test_twenty_alert_e_mails_a_day_per_merchant(self, db, outbox, generator):
        shop = await merchant(db)
        config, alert = await alert_to_send(db, shop, ["in_app", "email"])
        earlier = [
            existing_alert(shop.user, config, sent_at=NOW - timedelta(minutes=1), channels_sent=["email"])
            for _ in range(generator.MAX_ALERT_EMAILS_PER_USER_PER_DAY)
        ]
        await add(db, *earlier)

        await notification_tasks._dispatch_alert_async(alert.id)

        sent = await stored(db, Alert, alert.id)
        assert outbox.emails == []
        assert sent.channels_sent == ["in_app"]
        assert sent.channels_failed == ["email"]
        assert generator.MAX_ALERT_EMAILS_PER_USER_PER_DAY == 20

    async def test_slack_and_webhook_go_only_to_the_merchants_own_urls(self, db, outbox):
        shop = await merchant(db)
        _config, alert = await alert_to_send(
            db,
            shop,
            ["slack", "webhook"],
            channel_settings={"webhook_url": "https://hooks.shop.example/alerts", "webhook_secret": "s3cret"},
        )

        await notification_tasks._dispatch_alert_async(alert.id)

        sent = await stored(db, Alert, alert.id)
        assert outbox.slack == []  # no URL of its own: never the application's default Slack webhook
        [webhook] = outbox.webhooks
        assert webhook["webhook_url"] == "https://hooks.shop.example/alerts"
        assert webhook["alert_data"] == {"count": 1, "events": [{"key": "cph:1", "product_name": "Widget"}]}
        assert sent.channels_sent == ["webhook"]
        assert sent.channels_failed == ["slack"]
        assert sent.status == AlertStatus.PENDING

    async def test_the_fallback_without_celery_follows_the_same_rules(self, db, outbox, generator):
        shop = await merchant(db, email="owner@shop.example")
        config, alert = await alert_to_send(db, shop, ["email", "slack"], channel_settings={"email": "x@y.example"})

        async with db.sessions() as session:
            mine = await session.get(Alert, alert.id)
            rule = await session.get(AlertConfiguration, config.id)
            await generator.AlertGenerator(session, use_celery=False)._dispatch_alert(mine, rule)

        sent = await stored(db, Alert, alert.id)
        assert [email["to_email"] for email in outbox.emails] == ["owner@shop.example"]
        assert outbox.slack == []
        assert sent.status == AlertStatus.PENDING
        assert sent.sent_at is not None


# =====================================================================
# The schedule
# =====================================================================


class TestSchedule:
    def test_the_evaluator_runs_every_five_minutes(self):
        from celery.schedules import crontab

        from workers.celery_app import celery_app

        entry = celery_app.conf.beat_schedule["evaluate-alerts"]

        assert entry["task"] == "alerts.evaluate_configurations"
        assert entry["schedule"] == crontab(minute="*/5")
        assert entry["options"] == {"queue": "celery", "expires": 240}
        assert "workers.tasks.alert_tasks" in celery_app.conf.include

    def test_the_task_stops_before_the_next_run(self):
        tasks = importlib.import_module("workers.tasks.alert_tasks")

        task = tasks.evaluate_alert_configurations
        assert task.name == "alerts.evaluate_configurations"
        assert task.soft_time_limit == 240
        assert task.time_limit == 300
