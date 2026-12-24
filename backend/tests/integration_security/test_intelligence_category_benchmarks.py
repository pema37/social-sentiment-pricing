"""
The Intelligence category routes on mv_category_benchmarks as migration ie002 creates it, and the
merchant minimum (k-anonymity) on the category figures and on the experiments (fixed 2026-12-16).

1. _get_top_categories (the dashboard's top_categories, GET /intelligence/categories) and
   get_category_detail (GET /intelligence/categories/{id}) selected category_id,
   total_recommendations, accepted, avg_revenue_lift_7d/14d/30d and confidence_accuracy_corr from
   mv_category_benchmarks. Migration ie002 creates the view with product_category, merchant_count,
   total_outcomes, positive_count, negative_count, success_rate, avg_confidence, avg_lift_7d/14d/30d,
   change_p25/median/p75, positive_sample_size and refreshed_at. On a migrated database the read
   failed (PostgreSQL: UndefinedColumn "column cb.category_id does not exist"; SQLite here: "no such
   column"): the categories were always [] and the detail always 500. They now read the real
   columns. The view pools every merchant's outcomes in a category, so a category is shown only when
   merchant_count >= MIN_MERCHANTS, the minimum services/pricing/outcome_benchmarks.py applies to the
   same view (DEFAULT_K_ANONYMITY); merchant_count is the view's. The view has no acceptance figure
   and no confidence/accuracy correlation: both are null (positive_count counts positive outcomes,
   not accepted recommendations). The lifts are percentages (10.0 = +10%), as the view stores them.

2. bandit_state has one row per category, rebuilt from every merchant's outcomes credited to an
   arm. The experiment routes showed a category's arms (alpha, beta, pulls, wins) and its winner to
   any merchant with a product in it, whatever the number of merchants behind them. Now an
   experiment is shown (in /experiments, /experiments/{id}, the category detail and the health
   counts) only when the credited outcomes decided by the row's last update come from at least
   MIN_MERCHANTS merchants. Each arm's figures come from the outcomes credited to that arm alone, so
   this holds per arm (review of 2026-12-16): every stored arm that holds outcomes needs
   MIN_MERCHANTS merchants of its own, or the whole experiment is hidden.

The database is SQLite in memory (aiosqlite): recommendation_outcomes and price_recommendations from
the model metadata, bandit_state from bandit_state_store's table (the migration's columns),
products as a stand-in (the route reads it with raw SQL) and mv_category_benchmarks as a table with
exactly the columns ie002 creates (test_the_view_stand_in_has_the_columns_of_migration_ie002 reads
them from the migration's SQL).
"""

import importlib
import importlib.util
import logging
import re
import sys
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlalchemy import DateTime, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel

from .conftest import BACKEND_DIR, BACKEND_URL, _TimestampTZ

ROUTE_FILE = BACKEND_DIR / "api" / "v1" / "routes" / "intelligence.py"
ROUTE_MODULE = "intelligence_category_benchmarks_tests_intelligence"
IE002 = BACKEND_DIR / "alembic" / "versions" / "ie002_materialized_benchmark_views.py"

USER = uuid.UUID("0b7d6e2a-41c3-4f8e-9a15-6d2c8e4f7a90")
OTHERS = [uuid.UUID(int=0x5EED0000 + n) for n in range(1, 12)]

# The columns of mv_category_benchmarks, in the order migration ie002's SELECT gives them.
IE002_COLUMNS = (
    "product_category",
    "merchant_count",
    "total_outcomes",
    "positive_count",
    "negative_count",
    "success_rate",
    "avg_confidence",
    "avg_lift_7d",
    "avg_lift_14d",
    "avg_lift_30d",
    "change_p25",
    "change_median",
    "change_p75",
    "positive_sample_size",
    "refreshed_at",
)
VIEW_DDL = (
    "CREATE TABLE mv_category_benchmarks (product_category TEXT PRIMARY KEY, merchant_count INTEGER,"
    " total_outcomes INTEGER, positive_count INTEGER, negative_count INTEGER, success_rate NUMERIC,"
    " avg_confidence NUMERIC, avg_lift_7d NUMERIC, avg_lift_14d NUMERIC, avg_lift_30d NUMERIC,"
    " change_p25 NUMERIC, change_median NUMERIC, change_p75 NUMERIC, positive_sample_size INTEGER,"
    " refreshed_at TEXT)"
)
PRODUCTS_DDL = "CREATE TABLE products (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, category TEXT)"

# The rebuild of bandit_state that every row below comes from.
REBUILT_AT = datetime(2026, 12, 1, 7, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def intelligence(real_application_modules):
    """api/v1/routes/intelligence.py, loaded from its file on the real application modules."""
    spec = importlib.util.spec_from_file_location(ROUTE_MODULE, ROUTE_FILE)
    module = importlib.util.module_from_spec(spec)
    sys.modules[ROUTE_MODULE] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(ROUTE_MODULE, None)


@pytest.fixture(scope="module")
def k(intelligence):
    """The merchant minimum: outcome_benchmarks' (test_the_minimum_is_outcome_benchmarks_k_anonymity)."""
    return importlib.import_module("services.pricing.outcome_benchmarks").DEFAULT_K_ANONYMITY


def view_row(category: str, merchants: int, outcomes: int, **figures) -> dict:
    """One mv_category_benchmarks row; figures not given are NULL (or 0 for the counts)."""
    row = dict.fromkeys(IE002_COLUMNS)
    row.update(product_category=category, merchant_count=merchants, total_outcomes=outcomes)
    row.update(positive_count=0, negative_count=0, refreshed_at="2026-12-15 04:30:00")
    row.update(figures)
    return row


class Database:
    """The test database: tables, and helpers to fill them."""

    def __init__(self, engine, sessions, tables):
        self.engine = engine
        self.sessions = sessions
        self.tables = tables

    async def products(self, merchant: uuid.UUID, *categories: str) -> None:
        async with self.engine.begin() as connection:
            for category in categories:
                await connection.execute(
                    text("INSERT INTO products (id, user_id, category) VALUES (:id, :user_id, :category)"),
                    {"id": uuid.uuid4().hex, "user_id": str(merchant), "category": category},
                )

    async def view(self, *rows: dict) -> None:
        """Rows of the view. Its numeric columns are PostgreSQL numerics (Decimal); SQLite stores their text."""
        rows = tuple({name: str(v) if isinstance(v, Decimal) else v for name, v in row.items()} for row in rows)
        columns = ", ".join(IE002_COLUMNS)
        values = ", ".join(f":{name}" for name in IE002_COLUMNS)
        async with self.engine.begin() as connection:
            await connection.execute(text(f"INSERT INTO mv_category_benchmarks ({columns}) VALUES ({values})"), rows)

    async def experiment(
        self, category: str, *, converged_arm: str | None = None, arm_states: dict | None = None
    ) -> None:
        """bandit_state's row for `category`, as the rebuild at REBUILT_AT wrote it (by default one
        arm, the registry's first, with 12 pulls)."""
        if arm_states is None:
            arm_states = {self.tables.arms[0]: {"alpha": 3.0, "beta": 19.0, "pulls": 12, "wins": 2}}
        async with self.engine.begin() as connection:
            await connection.execute(
                self.tables.BANDIT_STATE.insert().values(
                    id=str(uuid.uuid4()),
                    category_id=category,
                    arm_states=arm_states,
                    total_pulls=sum(
                        arm["pulls"]
                        for arm in arm_states.values()
                        if isinstance(arm, dict) and isinstance(arm.get("pulls"), int)
                    ),
                    converged_arm=converged_arm,
                    convergence_confidence=0.97 if converged_arm else None,
                    last_updated=REBUILT_AT,
                    created_at=REBUILT_AT,
                    metadata={"exploration_rate": 0.05},
                )
            )

    async def credited(
        self,
        category: str,
        merchants: list[uuid.UUID],
        *,
        decided_at: datetime = REBUILT_AT - timedelta(days=2),
        arm: str | None = None,
        decision: str = "accepted",
    ) -> None:
        """One outcome per merchant in `category`, credited to an arm (as attributed_outcomes_query reads them)."""
        arm = arm or self.tables.arms[0]
        async with self.sessions() as db:
            for merchant in merchants:
                recommendation_id, product_id = uuid.uuid4(), uuid.uuid4()
                db.add(
                    self.tables.PriceRecommendation(
                        id=recommendation_id,
                        user_id=merchant,
                        product_id=product_id,
                        current_price=Decimal("50.00"),
                        recommended_price=Decimal("55.00"),
                        change_percent=Decimal("10.00"),
                        confidence_score=Decimal("0.70"),
                        reasoning="test",
                        factors={"ie_experiment": {"strategy_name": arm, "is_exploration": False}},
                        valid_until=decided_at + timedelta(days=1),
                        created_at=decided_at,
                    )
                )
                db.add(
                    self.tables.RecommendationOutcome(
                        user_id=merchant,
                        recommendation_id=recommendation_id,
                        product_id=product_id,
                        price_before=Decimal("50.00"),
                        price_after=Decimal("55.00"),
                        price_change_percent=Decimal("10.00"),
                        original_confidence=Decimal("0.70"),
                        merchant_decision=decision,
                        revenue_lift_7d=4.0,
                        product_category=category,
                        measurement_status="measured_7d",
                        measurement_window_hours=0,
                        price_applied_at=decided_at,
                        decided_at=decided_at,
                        measured_at=decided_at,
                        created_at=decided_at,
                    )
                )
            await db.commit()


@pytest_asyncio.fixture
async def database(intelligence):
    pytest.importorskip("aiosqlite", reason="needs the async SQLite driver aiosqlite (requirements-dev.txt)")
    importlib.import_module("models")  # every table, so the foreign keys resolve
    tables = SimpleNamespace(
        RecommendationOutcome=importlib.import_module("models.recommendation_outcome").RecommendationOutcome,
        PriceRecommendation=importlib.import_module("models.price_recommendation").PriceRecommendation,
        BANDIT_STATE=importlib.import_module("services.scoring.experimentation.bandit_state_store").BANDIT_STATE,
        arms=importlib.import_module("services.scoring.experimentation.strategies").StrategyRegistry().list_names(),
    )
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _TimestampTZ}
    async with engine.begin() as connection:
        await connection.run_sync(
            SQLModel.metadata.create_all,
            tables=[tables.RecommendationOutcome.__table__, tables.PriceRecommendation.__table__],
        )
        await connection.run_sync(tables.BANDIT_STATE.metadata.create_all)
        await connection.exec_driver_sql(PRODUCTS_DDL)
        await connection.exec_driver_sql(VIEW_DDL)
    yield Database(engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False), tables)
    await engine.dispose()


@pytest_asyncio.fixture
async def get(intelligence, database):
    """get(path) -> the response of the intelligence routes, signed in as USER, on the test database."""
    app = FastAPI()
    app.include_router(intelligence.router, prefix="/api/v1")

    async def request_session():
        async with database.sessions() as db:
            yield db

    app.dependency_overrides[intelligence.get_session] = request_session
    app.dependency_overrides[intelligence.get_current_user] = lambda: SimpleNamespace(id=USER)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url=BACKEND_URL)

    async def call(path: str) -> httpx.Response:
        return await client.get(path)

    yield call
    await client.aclose()


def ok(response: httpx.Response):
    assert response.status_code == 200, response.text
    return response.json()


def ie002_benchmark_columns() -> list[str]:
    """The output columns of mv_category_benchmarks, read from the SQL migration ie002 sends."""
    spec = importlib.util.spec_from_file_location("ie002_recorded", IE002)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sent: list[str] = []
    module.op = SimpleNamespace(execute=sent.append)
    module.upgrade()
    [view] = [sql for sql in sent if "MATERIALIZED VIEW IF NOT EXISTS mv_category_benchmarks" in sql]
    # The final SELECT: from its last "SELECT" to "FROM category_stats".
    select_list = view[view.rindex("SELECT") + len("SELECT") : view.index("FROM category_stats")]
    items, depth, current = [], 0, ""
    for char in select_list:
        depth += {"(": 1, ")": -1}.get(char, 0)
        if char == "," and depth == 0:
            items.append(current)
            current = ""
        else:
            current += char
    items.append(current)
    names = []
    for item in (" ".join(part.split()) for part in items):
        alias = re.search(r"\bAS\s+(\w+)$", item)
        names.append(alias.group(1) if alias else item.rsplit(".", 1)[-1])
    return names


# ---------------------------------------------------------------------------
# The test database
# ---------------------------------------------------------------------------


def test_the_view_stand_in_has_the_columns_of_migration_ie002():
    assert ie002_benchmark_columns() == list(IE002_COLUMNS)
    names = re.findall(r"[(,]\s*(\w+) [A-Z]+", VIEW_DDL)
    assert names == list(IE002_COLUMNS)


def test_the_minimum_is_outcome_benchmarks_k_anonymity(intelligence):
    outcome_benchmarks = importlib.import_module("services.pricing.outcome_benchmarks")

    assert intelligence.MIN_MERCHANTS == outcome_benchmarks.DEFAULT_K_ANONYMITY
    assert intelligence.MIN_MERCHANTS >= 2


# ---------------------------------------------------------------------------
# 1. The category figures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def categories(database, k):
    """
    USER sells in four categories of the view, plus one with no row; another merchant's category is
    in the view too:
      at-minimum    k merchants (USER among them), 40 outcomes: shown
      below         k - 1 merchants, USER one of them, 60 outcomes: not shown
      few-outcomes  k + 3 merchants, 3 outcomes (under the 5 the routes ask for): not in the list
      zero-lift     k + 2 merchants, a measured lift of exactly 0
      not-mine      k + 5 merchants, USER sells nothing there: not shown
    """
    await database.products(USER, "at-minimum", "at-minimum", "below", "few-outcomes", "zero-lift", "no-row", None)
    await database.products(OTHERS[0], "not-mine")
    await database.view(
        view_row(
            "at-minimum",
            k,
            40,
            positive_count=30,
            negative_count=6,
            success_rate=Decimal("75.00"),
            avg_confidence=Decimal("0.7250"),
            avg_lift_7d=Decimal("10.00"),
            avg_lift_14d=Decimal("-2.50"),
            avg_lift_30d=None,
            change_p25=Decimal("2.00"),
            change_median=Decimal("4.00"),
            change_p75=Decimal("6.00"),
            positive_sample_size=30,
        ),
        view_row("below", k - 1, 60, positive_count=50, avg_confidence=Decimal("0.9"), avg_lift_7d=Decimal("25.00")),
        view_row("few-outcomes", k + 3, 3, avg_confidence=Decimal("0.5")),
        view_row(
            "zero-lift",
            k + 2,
            12,
            avg_confidence=Decimal("0.5500"),
            avg_lift_7d=Decimal("0.00"),
            avg_lift_14d=Decimal("0.00"),
            avg_lift_30d=Decimal("0.00"),
        ),
        view_row("not-mine", k + 5, 99, avg_confidence=Decimal("0.9"), avg_lift_7d=Decimal("9.00")),
    )


def at_minimum(k: int, **changed) -> dict:
    return {
        "category_id": "at-minimum",
        "category_name": None,
        "total_recommendations": 40,
        "acceptance_rate": None,  # the view holds no decisions; positive_count (30) is not an acceptance
        "avg_confidence": 0.725,
        "avg_revenue_lift_7d": 10.0,  # a percentage, as the view stores it: +10%
        "avg_revenue_lift_14d": -2.5,
        "avg_revenue_lift_30d": None,
        "confidence_accuracy_corr": None,
        "active_experiment": False,
        "converged_strategy": None,
        "data_quality_score": 0.8,
        "merchant_count": k,
        **changed,
    }


def zero_lift(k: int) -> dict:
    return {
        "category_id": "zero-lift",
        "category_name": None,
        "total_recommendations": 12,
        "acceptance_rate": None,
        "avg_confidence": 0.55,
        "avg_revenue_lift_7d": 0.0,  # a lift of 0 is a figure, not "no data"
        "avg_revenue_lift_14d": 0.0,
        "avg_revenue_lift_30d": 0.0,
        "confidence_accuracy_corr": None,
        "active_experiment": False,
        "converged_strategy": None,
        "data_quality_score": 0.24,
        "merchant_count": k + 2,
    }


@pytest.mark.asyncio
async def test_the_category_list_reads_the_view_and_keeps_to_the_minimum(categories, get, k):
    """Before the fix: [] whatever the view held (the read failed: no column cb.category_id)."""
    listed = ok(await get("/api/v1/intelligence/categories"))

    assert listed == [at_minimum(k), zero_lift(k)]


@pytest.mark.asyncio
async def test_the_dashboard_top_categories_read_the_view_and_keep_to_the_minimum(categories, get, k):
    dashboard = ok(await get("/api/v1/intelligence/dashboard"))

    assert dashboard["top_categories"] == [at_minimum(k), zero_lift(k)]


@pytest.mark.asyncio
async def test_the_list_honours_top_n_and_min_recommendations(categories, get, k):
    assert ok(await get("/api/v1/intelligence/dashboard?top_n=1"))["top_categories"] == [at_minimum(k)]
    assert ok(await get("/api/v1/intelligence/categories?min_recommendations=41")) == []
    listed = ok(await get("/api/v1/intelligence/categories?min_recommendations=1"))
    assert [row["category_id"] for row in listed] == ["at-minimum", "zero-lift", "few-outcomes"]
    assert listed[2]["merchant_count"] == k + 3


@pytest.mark.asyncio
async def test_the_detail_reads_the_view(categories, get, k):
    """Before the fix: 500 for every category (the read failed: no column cb.category_id)."""
    assert ok(await get("/api/v1/intelligence/categories/at-minimum")) == at_minimum(k)
    assert ok(await get("/api/v1/intelligence/categories/zero-lift")) == zero_lift(k)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "category",
    [
        "below",  # k - 1 merchants, USER one of them
        "not-mine",  # k + 5 merchants, none of them USER
        "no-row",  # USER sells there, the view has no row
        "unknown",
    ],
)
async def test_the_detail_of_a_category_not_shown_is_404(categories, get, category):
    response = await get(f"/api/v1/intelligence/categories/{category}")

    assert response.status_code == 404
    assert "25" not in response.text and "0.9" not in response.text


@pytest.mark.asyncio
async def test_a_merchant_who_is_one_of_too_few_sees_nothing_of_the_category(categories, database, get, k):
    """USER is one of the k - 1 merchants of "below": its pooled figures appear nowhere."""
    listed = ok(await get("/api/v1/intelligence/categories?min_recommendations=1"))
    dashboard = ok(await get("/api/v1/intelligence/dashboard?top_n=50"))

    assert "below" not in {row["category_id"] for row in listed}
    assert "below" not in {row["category_id"] for row in dashboard["top_categories"]}
    assert (await get("/api/v1/intelligence/categories/below")).status_code == 404

    # One more merchant: "below" reaches the minimum and is shown, with the view's merchant count.
    async with database.engine.begin() as connection:
        await connection.execute(text("UPDATE mv_category_benchmarks SET merchant_count = :k"), {"k": k})
    detail = ok(await get("/api/v1/intelligence/categories/below"))
    assert detail["merchant_count"] == k
    assert detail["total_recommendations"] == 60
    assert detail["avg_revenue_lift_7d"] == 25.0
    assert detail["acceptance_rate"] is None


@pytest.mark.asyncio
async def test_an_unreadable_view_still_falls_back(intelligence, database, get, caplog):
    """The view missing altogether: the list is [] (logged by error type only), the detail 500."""
    await database.products(USER, "at-minimum")
    async with database.engine.begin() as connection:
        await connection.exec_driver_sql("DROP TABLE mv_category_benchmarks")
    caplog.set_level(logging.WARNING)

    assert ok(await get("/api/v1/intelligence/categories")) == []
    assert ok(await get("/api/v1/intelligence/dashboard"))["top_categories"] == []
    assert (await get("/api/v1/intelligence/categories/at-minimum")).status_code == 500
    messages = [record.getMessage() for record in caplog.records if record.name == intelligence.logger.name]
    assert "Failed to read mv_category_benchmarks: OperationalError" in messages
    assert "no such table" not in caplog.text and str(USER) not in caplog.text


# ---------------------------------------------------------------------------
# 2. The experiments (bandit_state)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def experiments(database, k):
    """
    bandit_state rows, rebuilt at REBUILT_AT, in categories USER sells in:
      exp-at-minimum  credited outcomes of k merchants (USER among them), converged: shown
      exp-below       credited outcomes of k - 1 merchants, USER one of them, converged: hidden
      exp-late        k merchants, but one decided after the rebuild (not in the state): hidden
      exp-undecided   k merchants, but one only "pending" (not credited): hidden
      exp-open        k + 1 merchants, not converged: shown, active
    and exp-elsewhere (k merchants), where USER sells nothing: hidden.
    """
    await database.products(
        USER, "exp-at-minimum", "exp-below", "exp-late", "exp-undecided", "exp-open", "exp-at-minimum"
    )
    await database.products(OTHERS[0], "exp-elsewhere")
    arm = database.tables.arms[0]
    for category, converged in (
        ("exp-at-minimum", arm),
        ("exp-below", arm),
        ("exp-late", arm),
        ("exp-undecided", None),
        ("exp-open", None),
        ("exp-elsewhere", arm),
    ):
        await database.experiment(category, converged_arm=converged)
    await database.credited("exp-at-minimum", [USER, *OTHERS[: k - 1]])
    await database.credited("exp-at-minimum", [USER, OTHERS[0]])  # more outcomes of the same merchants
    await database.credited("exp-below", [USER, *OTHERS[: k - 2]])
    await database.credited("exp-below", [USER, USER])  # k + 1 outcomes, still k - 1 merchants
    await database.credited("exp-late", [USER, *OTHERS[: k - 2]])
    await database.credited("exp-late", [OTHERS[k]], decided_at=REBUILT_AT + timedelta(hours=1))
    await database.credited("exp-undecided", [USER, *OTHERS[: k - 2]])
    await database.credited("exp-undecided", [OTHERS[k]], decision="pending")
    await database.credited("exp-open", [USER, *OTHERS[:k]])
    await database.credited("exp-elsewhere", OTHERS[:k])
    await database.view(*(view_row(category, k, 20) for category in ("exp-at-minimum", "exp-below", "exp-open")))


@pytest.mark.asyncio
async def test_only_experiments_pooled_from_enough_merchants_are_listed(experiments, database, get):
    """Before the fix every one of USER's categories with a bandit_state row was listed."""
    listed = ok(await get("/api/v1/intelligence/experiments"))

    assert sorted(row["category_id"] for row in listed) == ["exp-at-minimum", "exp-open"]
    [shown] = [row for row in listed if row["category_id"] == "exp-at-minimum"]
    arm = database.tables.arms[0]
    assert shown["converged"] is True and shown["converged_arm"] == arm
    assert shown["arms"] == [
        {
            "arm_name": arm,
            "alpha": 3.0,
            "beta": 19.0,
            "pulls": 12,
            "wins": 2,
            "expected_reward": round(3 / 22, 4),
            "is_leader": True,
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("category", ["exp-below", "exp-late", "exp-undecided", "exp-elsewhere"])
async def test_an_experiment_pooled_from_too_few_merchants_is_not_shown(experiments, get, category):
    """Too few merchants behind the state (exp-elsewhere: enough, but USER sells nothing there)."""
    assert ok(await get(f"/api/v1/intelligence/experiments?category_id={category}")) == []
    assert (await get(f"/api/v1/intelligence/experiments/{category}")).status_code == 404


@pytest.mark.asyncio
async def test_an_experiment_at_the_minimum_is_shown(experiments, get):
    assert ok(await get("/api/v1/intelligence/experiments/exp-at-minimum"))["total_pulls"] == 12
    assert [row["category_id"] for row in ok(await get("/api/v1/intelligence/experiments?category_id=exp-open"))] == [
        "exp-open"
    ]


@pytest.mark.asyncio
async def test_the_category_detail_reports_only_an_experiment_shown(experiments, database, get, k):
    """exp-below's figures are shown (the view counts k merchants for it), its experiment is not:
    the bandit was built from k - 1 merchants, USER one of them."""
    arm = database.tables.arms[0]

    at_minimum_detail = ok(await get("/api/v1/intelligence/categories/exp-at-minimum"))
    below = ok(await get("/api/v1/intelligence/categories/exp-below"))
    open_detail = ok(await get("/api/v1/intelligence/categories/exp-open"))

    assert (at_minimum_detail["active_experiment"], at_minimum_detail["converged_strategy"]) == (False, arm)
    assert (below["active_experiment"], below["converged_strategy"]) == (False, None)
    assert (open_detail["active_experiment"], open_detail["converged_strategy"]) == (True, None)
    assert below["merchant_count"] == k


@pytest.mark.asyncio
async def test_the_category_list_and_the_dashboard_report_the_experiments_shown(experiments, database, get):
    """BUG-622: the list and the dashboard's top categories built every row without bandit_state, so
    each reported no experiment (active_experiment false, converged_strategy null). They report what
    the detail reports now."""
    arm = database.tables.arms[0]
    shown = {"exp-at-minimum": (False, arm), "exp-below": (False, None), "exp-open": (True, None)}

    listed = ok(await get("/api/v1/intelligence/categories"))
    top = ok(await get("/api/v1/intelligence/dashboard"))["top_categories"]

    for rows in (listed, top):
        assert {row["category_id"]: (row["active_experiment"], row["converged_strategy"]) for row in rows} == shown


@pytest.mark.asyncio
async def test_the_health_counts_only_the_experiments_shown(experiments, get):
    """Before the fix: 5 experiments (every row in USER's categories), 3 of them converged."""
    health = ok(await get("/api/v1/intelligence/health"))

    assert (health["total_categories"], health["converged_categories"], health["active_experiments"]) == (2, 1, 1)
    assert ok(await get("/api/v1/intelligence/dashboard"))["health"] == health


@pytest.mark.asyncio
async def test_no_experiment_is_shown_when_its_merchants_cannot_be_counted(intelligence, experiments, database, get):
    """price_recommendations unreadable: the merchants behind bandit_state cannot be counted, so no
    experiment is shown, and the pages still answer."""
    async with database.engine.begin() as connection:
        await connection.exec_driver_sql("DROP TABLE price_recommendations")

    assert ok(await get("/api/v1/intelligence/experiments")) == []
    assert (await get("/api/v1/intelligence/experiments/exp-at-minimum")).status_code == 404
    health = ok(await get("/api/v1/intelligence/health"))
    assert (health["total_categories"], health["converged_categories"], health["active_experiments"]) == (0, 0, 0)
    detail = ok(await get("/api/v1/intelligence/categories/exp-at-minimum"))
    assert (detail["active_experiment"], detail["converged_strategy"]) == (False, None)
    listed = ok(await get("/api/v1/intelligence/categories"))
    assert sorted(row["category_id"] for row in listed) == ["exp-at-minimum", "exp-below", "exp-open"]
    assert {(row["active_experiment"], row["converged_strategy"]) for row in listed} == {(False, None)}


# Each arm of bandit_state is rebuilt from the outcomes credited to that arm only (stored_arm keeps its
# own alpha, beta, pulls and wins), so the minimum holds for every arm that holds outcomes, not only
# for the category (review of 2026-12-16). Below: one category, "exp-arms", whose first arm is
# credited by k merchants (USER among them), so the category as a whole has enough merchants.


def arm_state(pulls: int, wins: int, alpha: float, beta: float) -> dict:
    return {"alpha": alpha, "beta": beta, "pulls": pulls, "wins": wins}


async def arms_experiment(database, k: int, second_arm: dict, **second_arm_state) -> None:
    """exp-arms: arm 0 credited by USER and k - 1 others (pulls k); arm 1 stored with second_arm_state
    (default: 3 pulls, 1 win); arm 2 at the prior, never credited. second_arm: credited() arguments
    for arm 1, or {} for none."""
    first, second, prior = database.tables.arms[:3]
    await database.products(USER, "exp-arms")
    await database.experiment(
        "exp-arms",
        arm_states={
            first: arm_state(k, 2, 3.0, 19.0),
            second: second_arm_state or arm_state(3, 1, 2.0, 18.0),
            prior: arm_state(0, 0, 1.0, 19.0),
        },
    )
    await database.credited("exp-arms", [USER, *OTHERS[: k - 1]], arm=first)
    for merchants, decided_at in second_arm.get("credited", []):
        await database.credited("exp-arms", merchants, arm=second, decided_at=decided_at)
    await database.view(view_row("exp-arms", k + 1, 20))


async def assert_no_experiment_shown(get) -> None:
    assert ok(await get("/api/v1/intelligence/experiments")) == []
    assert ok(await get("/api/v1/intelligence/experiments?category_id=exp-arms")) == []
    assert (await get("/api/v1/intelligence/experiments/exp-arms")).status_code == 404
    detail = ok(await get("/api/v1/intelligence/categories/exp-arms"))
    assert (detail["active_experiment"], detail["converged_strategy"]) == (False, None)
    health = ok(await get("/api/v1/intelligence/health"))
    assert (health["total_categories"], health["converged_categories"], health["active_experiments"]) == (0, 0, 0)


BEFORE = REBUILT_AT - timedelta(days=2)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "credited",
    [
        pytest.param(lambda k: [([OTHERS[k]], BEFORE)], id="one other merchant"),
        pytest.param(lambda k: [([USER, *OTHERS[k : 2 * k - 2]], BEFORE)], id="k-1 merchants, USER among them"),
        pytest.param(
            lambda k: [
                ([USER, USER, *OTHERS[k : 2 * k - 2]], BEFORE),
                ([OTHERS[2 * k - 2]], BEFORE + timedelta(days=4)),
            ],
            id="the k-th decided after the rebuild",
        ),
        pytest.param(lambda k: [], id="pulls, but no credited outcome left"),
    ],
)
async def test_an_arm_credited_by_too_few_merchants_hides_the_experiment(database, get, k, credited):
    """Before the review fix /experiments showed arm 1's own pulls and wins (here 3 and 1): with one
    other merchant behind them, that merchant's outcomes under that strategy."""
    await arms_experiment(database, k, {"credited": credited(k)})

    await assert_no_experiment_shown(get)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored",
    [
        pytest.param({"alpha": 1.0, "beta": 19.0, "pulls": 0, "wins": 0, "n_updates": 2}, id="updated, no pulls"),
        pytest.param({"alpha": 1.0, "beta": 19.0, "n_selections": 3, "n_rewards": 1}, id="the rebuild's names"),
        pytest.param({"alpha": 1.0, "beta": 19.0, "pulls": "three"}, id="unreadable pulls"),
    ],
)
async def test_an_arm_holding_outcomes_by_any_name_needs_the_minimum(database, get, k, stored):
    """Arm 1 holds outcomes (or cannot be read) and no merchant is credited on it: hidden."""
    await arms_experiment(database, k, {}, **stored)

    await assert_no_experiment_shown(get)


@pytest.mark.asyncio
async def test_an_experiment_whose_every_arm_meets_the_minimum_is_shown(database, get, k):
    """Arm 1 credited by k merchants (none of them USER); arm 2 at the prior, credited by nobody."""
    first, second, prior = database.tables.arms[:3]
    await arms_experiment(database, k, {"credited": [(OTHERS[k : 2 * k], BEFORE)]})

    [shown] = ok(await get("/api/v1/intelligence/experiments"))
    assert shown["category_id"] == "exp-arms" and shown["total_pulls"] == k + 3
    assert {arm["arm_name"]: (arm["pulls"], arm["wins"]) for arm in shown["arms"]} == {
        first: (k, 2),
        second: (3, 1),
        prior: (0, 0),
    }
    assert ok(await get("/api/v1/intelligence/experiments/exp-arms"))["category_id"] == "exp-arms"
    health = ok(await get("/api/v1/intelligence/health"))
    assert (health["total_categories"], health["converged_categories"], health["active_experiments"]) == (1, 0, 1)
    assert ok(await get("/api/v1/intelligence/categories/exp-arms"))["active_experiment"] is True


@pytest.mark.asyncio
async def test_an_unreadable_arm_states_hides_the_experiment(database, get, k):
    """arm_states not an object of arms: nothing can be checked, so nothing is shown (and no 500)."""
    await arms_experiment(database, k, {"credited": [(OTHERS[k : 2 * k], BEFORE)]})
    async with database.engine.begin() as connection:
        await connection.exec_driver_sql("UPDATE bandit_state SET arm_states = '[1, 2]'")

    assert ok(await get("/api/v1/intelligence/experiments?category_id=exp-arms")) == []
    health = ok(await get("/api/v1/intelligence/health"))
    assert (health["total_categories"], health["converged_categories"], health["active_experiments"]) == (0, 0, 0)


def test_the_merchant_count_query_names_only_columns_that_exist(intelligence):
    """Compiled for PostgreSQL: the tables and columns it names are the models' and bandit_state's."""
    from sqlalchemy.dialects import postgresql

    sql = str(intelligence._experiment_arms_query().compile(dialect=postgresql.dialect()))
    tables = SimpleNamespace(
        RecommendationOutcome=importlib.import_module("models.recommendation_outcome").RecommendationOutcome,
        PriceRecommendation=importlib.import_module("models.price_recommendation").PriceRecommendation,
        BANDIT_STATE=importlib.import_module("services.scoring.experimentation.bandit_state_store").BANDIT_STATE,
    )

    named = set(re.findall(r"\b(recommendation_outcomes|price_recommendations|bandit_state)\.(\w+)\b", sql))
    existing = {
        (table.name, column.name)
        for table in (
            tables.RecommendationOutcome.__table__,
            tables.PriceRecommendation.__table__,
            tables.BANDIT_STATE,
        )
        for column in table.columns
    }
    assert named <= existing
    assert ("recommendation_outcomes", "user_id") in named
    assert ("recommendation_outcomes", "decided_at") in named
    assert ("bandit_state", "last_updated") in named
    assert "count(DISTINCT credited.merchant_id) >=" in sql
