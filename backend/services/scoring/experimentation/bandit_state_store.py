"""
bandit_state: the Thompson Sampling bandit's state, one row per product category.

The table is migration ie003's, dropped by eb1b1cb111ad and created again by
restore_tables_001 (BUG-320), the head. It has no SQLModel model, so this module describes it
as a Core table with the migration's columns (tests/test_r3_learning_b_bandit_tasks.py checks
that the two agree). The table is on a MetaData of its own: nothing creates it from here, and
alembic autogenerate does not see it.

Who writes what (workers/tasks/intelligence_tasks.py):
  persist_bandit_state (daily)       arm_states, total_pulls, last_updated, metadata; id and
                                     created_at when it adds a category's row. It deletes the
                                     row of a category no outcome is credited to any more
                                     (remove_other_categories): the table holds what the
                                     outcomes give, nothing older.
  weekly_convergence_check (Sunday)  converged_arm, convergence_confidence

Who reads it: the intelligence routes (api/v1/routes/intelligence.py: the experiment
statuses, a category's detail, the dashboard's health) and weekly_convergence_check.

arm_states holds, for each arm, ArmState.to_dict() without the per-arm times (strategy_name,
alpha, beta, mean, std, n_selections, n_rewards, n_updates, total_reward), plus the routes'
names for two of them: pulls (n_selections) and wins (n_rewards). The times are left out
because the state is rebuilt from the outcomes on every run: they would only say when.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import Column, DateTime, Double, Integer, MetaData, String, Table, delete, insert, select, update
from sqlalchemy.dialects.postgresql import JSONB

from .bandit import ThompsonSamplingBandit

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

    from .bandit import ArmState

# Columns as restore_tables_001 creates them (ie003's, convergence_confidence as Double).
# The Postgres server defaults are not repeated: every write here gives each NOT NULL column a value.
BANDIT_STATE = Table(
    "bandit_state",
    MetaData(),
    Column("id", String(36), primary_key=True),
    Column("category_id", String(255), nullable=False),  # unique index uq_bandit_state_category_id
    Column("arm_states", JSONB, nullable=False),
    Column("total_pulls", Integer, nullable=False),
    Column("converged_arm", String(100), nullable=True),
    Column("convergence_confidence", Double, nullable=True),
    Column("last_updated", DateTime(timezone=True), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("metadata", JSONB, nullable=True),
)

# Where a persisted posterior comes from (bandit_state.metadata["rebuilt_from"]).
REBUILT_FROM = "recommendation_outcomes"

# The probability that the winning arm is the best, estimated from this many draws of each
# arm's posterior, with a fixed seed so that one state always gives the same estimate.
CONVERGENCE_SAMPLES = 1000
CONVERGENCE_SEED = 0


# ──────────────────────────────────────────────────────────
# WRITING (persist_bandit_state)
# ──────────────────────────────────────────────────────────


def stored_arm(arm: ArmState) -> dict:
    """One arm as arm_states holds it."""
    stored = arm.to_dict()
    del stored["last_selected"], stored["last_updated"]
    stored["pulls"] = arm.n_selections
    stored["wins"] = arm.n_rewards
    return stored


def stored_category(bandit: ThompsonSamplingBandit, category: str) -> dict:
    """arm_states and total_pulls of one category of `bandit`."""
    arms = bandit.get_category_states(category)
    return {
        "arm_states": {name: stored_arm(arm) for name, arm in arms.items()},
        "total_pulls": sum(arm.n_selections for arm in arms.values()),
    }


async def save_bandit_state(db: AsyncSession, bandit: ThompsonSamplingBandit, *, now: datetime | None = None) -> int:
    """Write each category of `bandit`: update the category's row, or add one. Returns the
    number of categories written. Leaves converged_arm and convergence_confidence alone (the
    weekly check's), and does not commit."""
    categories = bandit.categories
    if not categories:
        return 0
    now = now or datetime.now(UTC)
    settings = bandit.to_dict()
    metadata = {
        "exploration_rate": settings["exploration_rate"],
        "default_alpha": settings["default_alpha"],
        "default_beta": settings["default_beta"],
        "rebuilt_from": REBUILT_FROM,
    }
    found = await db.execute(
        select(BANDIT_STATE.c.category_id, BANDIT_STATE.c.id).where(BANDIT_STATE.c.category_id.in_(categories))
    )
    existing = dict(found.all())

    for category in categories:
        values = {**stored_category(bandit, category), "last_updated": now, "metadata": metadata}
        if category in existing:
            await db.execute(update(BANDIT_STATE).where(BANDIT_STATE.c.id == existing[category]).values(**values))
        else:
            await db.execute(
                insert(BANDIT_STATE).values(id=str(uuid.uuid4()), category_id=category, created_at=now, **values)
            )
    return len(categories)


async def remove_other_categories(db: AsyncSession, keep: Collection[str]) -> int:
    """Delete the row of every category not in `keep` (all rows when it is empty): the
    categories the outcomes no longer give a posterior. Returns the number of rows deleted.
    No commit."""
    statement = delete(BANDIT_STATE)
    if keep:
        statement = statement.where(BANDIT_STATE.c.category_id.not_in(tuple(keep)))
    result = await db.execute(statement)
    return max(result.rowcount or 0, 0)


# ──────────────────────────────────────────────────────────
# READING (weekly_convergence_check)
# ──────────────────────────────────────────────────────────


async def load_bandit_state(db: AsyncSession) -> list[Any]:
    """Every row's category_id and arm_states, by category."""
    result = await db.execute(
        select(BANDIT_STATE.c.category_id, BANDIT_STATE.c.arm_states).order_by(BANDIT_STATE.c.category_id)
    )
    return list(result.all())


def restore_arms(arm_states: Any) -> dict[str, dict]:
    """The arms of one row, in ThompsonSamplingBandit.from_dict's shape.

    Reads ArmState.to_dict()'s names, or the routes' pulls and wins. Raises ValueError (or
    KeyError, TypeError) for a row with no arm, an arm that is not an object, or an alpha or
    beta that is not a finite positive number (a Beta distribution needs both).
    """
    if not isinstance(arm_states, Mapping) or not arm_states:
        raise ValueError("no arm")
    arms = {}
    for name, stored in arm_states.items():
        if not isinstance(stored, Mapping):
            raise TypeError("an arm is not an object")
        alpha, beta = float(stored["alpha"]), float(stored["beta"])
        if not (math.isfinite(alpha) and math.isfinite(beta) and alpha > 0 and beta > 0):
            raise ValueError("alpha and beta must be finite and positive")
        arms[str(name)] = {
            "strategy_name": str(name),
            "alpha": alpha,
            "beta": beta,
            "n_selections": int(stored.get("n_selections", stored.get("pulls", 0))),
            "n_rewards": int(stored.get("n_rewards", stored.get("wins", 0))),
            "n_updates": int(stored.get("n_updates", 0)),
            "total_reward": float(stored.get("total_reward", 0.0)),
        }
    return arms


def restore_bandit(rows: Iterable[Any]) -> tuple[ThompsonSamplingBandit | None, int]:
    """A bandit holding every readable row's arms, and the number of rows that were not.

    None when no row is readable.
    """
    categories: dict[str, dict] = {}
    unreadable = 0
    for row in rows:
        try:
            categories[row.category_id] = restore_arms(row.arm_states)
        except (KeyError, TypeError, ValueError):
            unreadable += 1
    if not categories:
        return None, unreadable
    arm_names = sorted({name for arms in categories.values() for name in arms})
    bandit = ThompsonSamplingBandit.from_dict({"arm_names": arm_names, "categories": categories}, seed=CONVERGENCE_SEED)
    return bandit, unreadable


def winning_probability(bandit: ThompsonSamplingBandit, category: str, winner: str) -> float:
    """The estimated probability that `winner` is the category's best arm (0-1)."""
    return bandit.get_probabilities(category, n_samples=CONVERGENCE_SAMPLES)[winner]


async def save_convergence(
    db: AsyncSession, category: str, converged_arm: str | None, confidence: float | None
) -> None:
    """Set the category's converged_arm and convergence_confidence (None and None: not converged). No commit."""
    await db.execute(
        update(BANDIT_STATE)
        .where(BANDIT_STATE.c.category_id == category)
        .values(converged_arm=converged_arm, convergence_confidence=confidence)
    )
