"""
A column that may be empty and has a default stays empty when it is given None (2026-12-30).

In an INSERT SQLAlchemy leaves out a None whose column has a default, and the default goes in: pricing
settings made with blackout_hours_start=None got the hours 0 to 6 all the same, and a rule posted with
"volume_window_hours": null got 24. (The page's first save wrote its values in a second step since
2026-12-16, and was right.) The columns' types take a None as a value now: no change of the tables.
"""

import importlib

import pytest

# The first test pays for importing the whole application.
pytestmark = pytest.mark.timeout(300)

RULE = {
    "name": "Raise it",
    "applies_to_all_products": True,
    "rule_type": "volume_surge",
    "volume_threshold": 100,
    "action": "increase_percent",
    "action_value": "5.00",
}

# Set by the code alone, nobody empties it.
SET_BY_THE_CODE = {"pricing_rules.updated_at"}


async def _stored_again(row):
    """`row` as the database gives it back after its INSERT."""
    async with importlib.import_module("db.session").async_session() as db:
        db.add(row)
        await db.commit()
        db.expunge_all()
        return await db.get(type(row), row.id)


@pytest.mark.parametrize(
    ("given", "stored"),
    [
        pytest.param({"blackout_hours_start": None, "blackout_hours_end": None}, (None, None), id="emptied"),
        pytest.param({"blackout_hours_end": None}, (0, None), id="one emptied"),
        pytest.param({"blackout_hours_start": 22, "blackout_hours_end": 5}, (22, 5), id="hours"),
        pytest.param({}, (0, 6), id="not named"),
    ],
)
async def test_the_blackout_hours_are_stored_as_they_are_given(account, given, stored):
    models = importlib.import_module("models.pricing_settings")
    merchant = await account()

    settings = await _stored_again(models.PricingSettings(user_id=merchant.id, **given))

    assert (settings.blackout_hours_start, settings.blackout_hours_end) == stored


async def test_a_merchant_who_empties_them_in_the_first_save_has_none(api, account):
    merchant = await account()
    emptied = {"blackout_hours_start": None, "blackout_hours_end": None}

    saved = await api.patch("/api/v1/pricing/settings", json=emptied, headers=merchant.headers)
    read = await api.get("/api/v1/pricing/settings", headers=merchant.headers)

    assert (saved.status_code, read.status_code) == (200, 200)
    for answer in (saved.json(), read.json()):
        assert {name: answer[name] for name in emptied} == emptied


@pytest.mark.parametrize(
    ("given", "stored"),
    [({"volume_window_hours": None}, None), ({"volume_window_hours": 48}, 48), ({}, 24)],
    ids=["emptied", "48 hours", "not named"],
)
async def test_the_window_of_a_new_rule_is_stored_as_it_is_given(api, account, given, stored):
    merchant = await account()

    created = await api.post("/api/v1/pricing/rules", json={**RULE, **given}, headers=merchant.headers)
    read = await api.get(f"/api/v1/pricing/rules/{created.json()['id']}", headers=merchant.headers)

    assert (created.status_code, read.status_code) == (201, 200)
    assert [answer.json()["volume_window_hours"] for answer in (created, read)] == [stored, stored]


def test_no_other_column_puts_its_default_in_for_none(production):
    """A new one that may be empty and has a default needs Integer().evaluates_none(), or its like."""
    metadata = importlib.import_module("sqlmodel").SQLModel.metadata
    importlib.import_module("models")

    trapped = {
        f"{table.name}.{column.name}"
        for table in metadata.tables.values()
        for column in table.columns
        if column.nullable and column.default is not None and not column.type.should_evaluate_none
    }

    assert trapped == SET_BY_THE_CODE
