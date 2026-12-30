"""
Three answers of the pricing routes that were wrong (round 3d, step misc, 2026-12-23; docs
finding F12; the last one 2026-12-30, BUG-1139).

  * GET /pricing/stats: auto_approval_ratio was 0.0 for every merchant.
    ApprovalService.get_approval_stats() counts the recommendations by the value of their
    status ("auto_approved", "approved") and looked the two counts up by the member's name
    ("AUTO_APPROVED", "APPROVED"), which is never a key of the counts.
  * REQUIRES_REVIEW, an automatic apply that a check leaves for the merchant, had no status
    and no text of its own in the routes' answers: 400 "This recommendation could not be
    processed. Please try again.", as for a code nobody knows. It is a refusal like the
    others now: 409, and a text that says what to do.
  * GET /pricing/recommendations/stats: an average change of exactly 0 was answered as none.

The routes, the services and the database (in-memory SQLite) are those of
tests/test_r3b_apply_b_settings_route.py; its fixtures are imported from there, so the tests'
parameters of the same names are no redefinition. Nothing leaves the process.
"""

# ruff: noqa: F811

import importlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.user import User
from tests.test_r3b_apply_b_settings_route import (  # noqa: F401  fixtures and helpers
    ROUTES_PACKAGE,
    _mock_core_config,
    _mock_core_logging,
    a_merchant,
    api,
    app,
    session_factory,
)

# The first test pays for importing the models, the database layer and the services.
pytestmark = pytest.mark.timeout(300)

PENDING, APPLIED = RecommendationStatus.PENDING, RecommendationStatus.APPLIED
APPROVED, AUTO_APPROVED = RecommendationStatus.APPROVED, RecommendationStatus.AUTO_APPROVED

NEEDS_REVIEW = "This price change was not applied automatically. Review the recommendation, then approve or reject it."


# ---------------------------------------------------------------------------
# GET /pricing/stats: automatic approvals against the merchant's own
# ---------------------------------------------------------------------------


async def recommendations(
    session_factory, user_id: UUID, *statuses: RecommendationStatus, days_ago: float = 1, price: str = "39.20"
) -> None:
    """One recommendation of the merchant for each of `statuses`, made `days_ago`."""
    made = datetime.now(UTC) - timedelta(days=days_ago)
    async with session_factory() as db:
        for status in statuses:
            db.add(
                PriceRecommendation(
                    id=uuid4(),
                    user_id=user_id,
                    product_id=uuid4(),
                    current_price=Decimal("40.00"),
                    recommended_price=Decimal(price),
                    change_percent=Decimal("-2.00"),
                    confidence_score=Decimal("0.80"),
                    reasoning="Competitors lowered their prices.",
                    status=status,
                    valid_until=made + timedelta(days=2),
                    created_at=made,
                )
            )
        await db.commit()


async def stats(api, user_id: UUID, **parameters) -> dict:
    api.user_id = user_id
    response = await api.client.get("/api/v1/pricing/stats", params=parameters)
    assert response.status_code == 200, response.text
    return response.json()


async def test_the_ratio_is_the_automatic_approvals_among_all_approvals(api, session_factory):
    merchant, another = await a_merchant(session_factory), await a_merchant(session_factory)
    await recommendations(
        session_factory, merchant.user_id, AUTO_APPROVED, AUTO_APPROVED, AUTO_APPROVED, APPROVED, PENDING, APPLIED
    )
    # neither counts: another merchant's, and one older than the 30 days asked for by default
    await recommendations(session_factory, another.user_id, APPROVED, APPROVED)
    await recommendations(session_factory, merchant.user_id, APPROVED, days_ago=40)

    answer = await stats(api, merchant.user_id)

    assert answer["auto_approval_ratio"] == 0.75
    # the keys and the shape of the answer are what they were
    assert answer == {
        "total": 6,
        "by_status": {"pending": 1, "auto_approved": 3, "approved": 1, "rejected": 0, "applied": 1, "expired": 0},
        "avg_confidence_applied": pytest.approx(0.8),
        "auto_approval_ratio": 0.75,
    }


@pytest.mark.parametrize(
    ("statuses", "ratio"),
    [
        pytest.param([AUTO_APPROVED, AUTO_APPROVED], 1.0, id="only automatic approvals"),
        pytest.param([APPROVED, APPROVED], 0.0, id="only the merchant's own"),
        pytest.param([PENDING, APPLIED], 0.0, id="no approval"),
        pytest.param([], 0.0, id="no recommendation"),
    ],
)
async def test_the_ratio_of_one_kind_of_approval_and_of_none(api, session_factory, statuses, ratio):
    merchant = await a_merchant(session_factory)
    await recommendations(session_factory, merchant.user_id, *statuses)

    assert (await stats(api, merchant.user_id))["auto_approval_ratio"] == ratio


async def test_the_days_asked_for_decide_what_the_ratio_counts(api, session_factory):
    merchant = await a_merchant(session_factory)
    await recommendations(session_factory, merchant.user_id, AUTO_APPROVED)
    await recommendations(session_factory, merchant.user_id, APPROVED, days_ago=40)

    assert (await stats(api, merchant.user_id, days=30))["auto_approval_ratio"] == 1.0
    assert (await stats(api, merchant.user_id, days=60))["auto_approval_ratio"] == 0.5


# ---------------------------------------------------------------------------
# GET /pricing/recommendations/stats: the averages
# ---------------------------------------------------------------------------


async def test_an_average_change_of_exactly_0_is_an_average(app, session_factory):
    merchant = await a_merchant(session_factory)
    for price in ("44.00", "36.00"):  # 10 % up and 10 % down
        await recommendations(session_factory, merchant.user_id, PENDING, price=price)
    routes = importlib.import_module(f"{ROUTES_PACKAGE}._list_endpoints")

    async with session_factory() as db:
        answer = await routes.get_recommendation_stats(None, 30, db, await db.get(User, merchant.user_id))

    assert (answer["avg_confidence"], answer["avg_price_change_percent"]) == (0.8, 0.0)


# ---------------------------------------------------------------------------
# REQUIRES_REVIEW: a refusal like the others
# ---------------------------------------------------------------------------


def test_an_automatic_apply_that_needs_the_merchant_answers_409_and_says_so(app):
    check = "Global cooldown: this product's price was changed less than 24 hours ago."

    answer = app.helpers.approval_error_to_http(app.ApprovalError(check, "REQUIRES_REVIEW"))

    assert answer.status_code == 409
    assert answer.detail == {"message": NEEDS_REVIEW, "error_code": "REQUIRES_REVIEW"}


def test_both_maps_of_the_routes_know_the_code(app):
    assert app.helpers.ERROR_CODE_TO_STATUS["REQUIRES_REVIEW"] == 409
    assert app.helpers.ERROR_CODE_TO_MESSAGE["REQUIRES_REVIEW"] == NEEDS_REVIEW
    # every code with a status has a text, and the other way round
    without_a_status = set(app.helpers.ERROR_CODE_TO_MESSAGE) - set(app.helpers.ERROR_CODE_TO_STATUS)
    assert set(app.helpers.ERROR_CODE_TO_STATUS) <= set(app.helpers.ERROR_CODE_TO_MESSAGE)
    assert without_a_status <= {"UNEXPECTED_ERROR"}  # a failure note's code: no route raises it


def test_the_other_refusals_answer_as_before(app):
    """The new text is the routes' own: the shared texts, a bound's own message and the text for
    an unknown code come out as they did."""
    answers = {
        code: app.helpers.approval_error_to_http(app.ApprovalError("The service's own message.", code))
        for code in ("APPLY_IN_PROGRESS", "OUT_OF_BOUNDS", "SOMETHING_NEW")
    }

    assert {code: (answer.status_code, answer.detail["message"]) for code, answer in answers.items()} == {
        "APPLY_IN_PROGRESS": (
            409,
            "This recommendation is already being applied. Refresh in a moment to see the result.",
        ),
        "OUT_OF_BOUNDS": (422, "The service's own message."),
        "SOMETHING_NEW": (400, "This recommendation could not be processed. Please try again."),
    }
