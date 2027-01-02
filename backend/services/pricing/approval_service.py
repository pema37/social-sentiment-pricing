"""
Approval Service - Core approval workflow and price application.

FIX (2025-01-07): Made auto_approve_and_apply() atomic - single commit at the end.
FIX (2025-01-25): Extracted e-commerce push to EcommercePushService.
FIX (2025-01-25): Now pushes to ALL active platforms, not just the first one.
FIX (2026-01-27): Fixed _check_daily_limit() bug - was returning False when no settings exist.
FIX (2026-01-27): Added clearer error messages for common failure scenarios.
FIX (2026-02-17): Wired intelligence environment feedback loop — record_merchant_decision()
                   called on apply_price(), auto_approve_and_apply(), and reject().
FIX (2026-02-21): Restored missing auto_approve_and_apply() method — was lost during
                   2026-02-17 modularization refactor. This caused all auto-approval
                   attempts to silently fail with AttributeError, leaving recommendations
                   stuck in PENDING status. See BUG-002/003 in audit report.
FIX (2026-12-10): apply_price() and auto_approve_and_apply() now send a price_update
                   WebSocket event once the new price is committed (best effort).
FIX (2026-12-10): process_auto_approvals() no longer reads the recommendations or the
                   settings after a failed push: the push's rollback expired them, and the
                   read raised MissingGreenlet, which ended the batch (every later
                   recommendation stayed PENDING) and made the calling route answer 500.
                   The event's change_percent, and the PriceHistory row's, are computed
                   from the two prices they report (see _history_change_percent).
FIX (2026-12-11): Every apply without the merchant runs one check, on the product and the
                   pricing settings as the database holds them then (_automatic_apply_refusal):
                   the product's Auto-Pricing opt-in, its price unchanged since the
                   recommendation was made, and SettingsService.check_requires_approval() with
                   the change the apply would make. A recommendation it refuses is left for the
                   merchant (REQUIRES_REVIEW). Until then process_auto_approvals() checked the
                   confidence and the change limits only, on the recommendation's own figures,
                   and the auto-apply after generation checked nothing at apply time.
FIX (2026-12-11): Every apply, the merchant's included, checks the min/max bounds as they are
                   then before any store is called (OUT_OF_BOUNDS, see _check_bounds).
FIX (2026-12-11): BUG-321 - an apply claims the recommendation with a conditional UPDATE,
                   committed before any store is called (see _claim): a double click, a retry
                   after a failed commit or a second worker no longer pushes the same
                   recommendation twice. A failed push gives the claim back.
FIX (2026-12-11): Applying clears rejection_reason (an earlier auto-approval failure note).
                   A failure note is written only on a PENDING recommendation, cut to the
                   column's 500 characters. An unexpected error is reported by its type only.
                   The PriceHistory change_percent always fits its column, and the row is
                   written before any store is called.
FIX (2026-12-11, round 2b):
  - pricing-r3-3: an apply that stops before any store is called gives its claim back,
    cancelled (asyncio.CancelledError, which is not an Exception: Celery's soft time limit,
    a deploy) or failed, at the claim's own commit and at the refresh after it included
    (that refresh was outside the guarded block). Once a store may have the price, the
    claim stays: recover_expired_claims() gives it back after APPLY_CLAIM_LEASE, as PENDING
    with CLAIM_RECOVERED_NOTE, and no automatic path applies such a recommendation again.
  - pricing-r3-5: the automatic checks refuse a product whose price is volatile (the
    confidence calculator's measure, on the product's PriceHistory): high-volatility
    signals are for the merchant to review (CLAUDE.md guardrails).
  - pricing-r3-7: apply_price(automatic=True) takes only a recommendation never claimed;
    the automatic checks also refuse an expired recommendation.
  - pricing-r3-8: reject() writes only a PENDING recommendation and the APPLIED write only
    the apply's own claim (conditional UPDATEs checked by their row counts). A recommendation
    changed during its apply is left as it is: APPLY_CONFLICT, the new price kept.
  - pricing-r3-11: the merchant's Approve is recorded as "accepted" (was "auto_applied").
  - pricing-r3-1: applied_to_platform is stored cut to its column's 50 characters.
  - The daily-limit text no longer points to a setting the pricing settings page lacks.
FIX (2026-12-11, round 2b fix pass, after review):
  - apply_price(automatic=True) checks the daily limit of price changes, as every other
    automatic path does (the stuck-recommendation task applied past it), and sends a
    recommendation refused before its claim (the bounds, the product) back to the merchant
    too: it stayed AUTO_APPROVED and was tried again every run.
  - A failed automatic apply of a merchant's APPROVED recommendation keeps the approval
    (it went back to PENDING, unlike a refused one).
  - A failed push's ApprovalError carries a fixed text, not the store's own answer, which
    process_auto_approvals() stored in its failure note and returned in its failures list
    (see _push_failure_message).
FIX (2026-12-16, push-a): a push the store refused for its rate limit (Shopify's THROTTLED,
  a 429; EcommercePushService's STORE_RATE_LIMITED) fails the apply with STORE_RATE_LIMITED and
  the push service's fixed text, which says to try again later; it was ALL_PLATFORMS_FAILED
  ("Failed to update price in your store"). As for every failed push, the claim is given
  back and nothing is recorded as applied.
FIX (2026-12-16, apply-b):
  - Review F2: the daily limit of price changes (max_auto_changes_per_day) holds back
    automatic applies only, and counts only those (applied without the merchant: no
    reviewed_by). The merchant's Approve ran it, and its 4th approval of a day was refused;
    every merchant apply now stores the merchant as reviewed_by (POST ./apply did not).
  - process_auto_approvals() notes a failed apply, and returns it, with what the pricing
    routes answer for the error's code (services/pricing/approval_messages.py, one text per
    code, shared with the routes), and logs the code: it used the error's own message.
FIX (2026-12-23, cross): what one apply does not see of another that is still running. Its price
  and history row are committed only once the stores have the price; until then the others see
  its claim, which no check read.
  - An automatic apply is refused while another recommendation of the product is being applied
    (being_applied). Two of them ran side by side, both inside the global cooldown; and after
    an apply that died past its push, the next one was made at once.
  - The daily limit counts the automatic applies in progress, and the automatic applies of one
    merchant check and claim one at a time (_lock_automatic_applies): jobs that ran side by
    side applied more changes than the limit.
  - An apply reads the product's price again, under a lock on its row, before it changes it
    (_hold_price), and an automatic one stops when it is not the price its checks saw. A price
    the merchant pushes is committed once the stores have it, and carries no claim: an
    automatic apply that ran meanwhile wrote its own price over it, in the stores too, inside
    the global cooldown.
  - A recommendation the daily limit holds back stays PENDING without a failure note, as those
    the other automatic checks refuse (AUTOMATIC_REFUSALS): the merchant was shown a failed
    apply, and the job counted one.
  - An error met on the way is logged by its type only.
FIX (2026-12-24, BUG-930, BUG-913):
  - Once every store has the price, only a transaction that is lost undoes the apply: the claim is
    given back and the error is METADATA_FLUSH_FAILED ("The store took the new price, but ..."),
    also when the commit fails (it left the claim, and the merchant read a generic error). A
    commit that went through although its answer was lost is an apply like any other.
  - The error of a push that some stores took names those stores (_push_failure_message).
FIX (2026-12-29, BUG-923): the automatic checks refuse a change that ends too far from the price it
  started from (services/pricing/total_change.py): each limit held for one change only, so daily
  cuts added up without end.
FIX (2026-12-29, BUG-520): and one that ends below the merchant's minimum margin, which nothing read.
"""

import contextlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import and_, or_, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError
from sqlmodel import func, select

from models.price_history import ChangeReason, PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule
from models.pricing_settings import PricingSettings
from models.product import Product
from models.recommendation_outcome import MerchantDecision
from services.integration.store_turns import store_turn
from services.pricing.confidence_calculator import ConfidenceCalculator
from services.pricing.price_events import emit_price_changed, price_change_percent
from services.pricing.recommendation_helpers import margin_floor
from services.pricing.settings_service import SettingsService
from services.pricing.total_change import MAX_TOTAL_CHANGE_PERCENT, TOTAL_CHANGE_DAYS, total_change_review

logger = logging.getLogger(__name__)

# price_history.change_percent is NUMERIC(5, 2) NOT NULL (alembic 388bc29ec2d1).
_HISTORY_CHANGE_PERCENT_LIMIT = Decimal("999.99")

# price_recommendations.rejection_reason is VARCHAR(500).
_REJECTION_REASON_MAX_LENGTH = 500

# price_recommendations.applied_to_platform is VARCHAR(50).
_APPLIED_TO_PLATFORM_MAX_LENGTH = 50

# How long an apply's claim on a recommendation keeps every other apply out (see
# ApprovalService._claim). Far longer than a push takes (each store call gives up after a
# few retries, at most a few minutes per linked store), so a claim this old was left by an
# apply that died between its push and its last commit.
APPLY_CLAIM_LEASE = timedelta(minutes=30)

# The note recover_expired_claims() leaves on a recommendation whose apply never finished
# (the store may have the new price). The automatic checks refuse a recommendation that
# carries it: only the merchant applies it again.
CLAIM_RECOVERED_NOTE = "The last apply did not finish. Review and approve it again."

# Why the automatic checks refuse a product whose price is volatile (pricing-r3-5).
HIGH_VOLATILITY_REFUSAL = "High price volatility: this change needs your review."

# Why the automatic checks refuse a recommendation flagged for manual review when it was made
# (factors["manual_review_required"], BUG-325): a fixed text, whatever the flag says.
MANUAL_REVIEW_REFUSAL = "Flagged for manual review: this change needs your review."

# The PriceHistory change reasons (ChangeReason values) of a price change made through ActualPrice,
# which start the merchant's global cooldown (review C1, C-M1, E2; see global_cooldown): an applied
# recommendation, automatic or approved by the merchant (RECOMMENDATION_APPLIED), a price the
# merchant pushed or set in ActualPrice (MANUAL: the push routes, PricePushService, a product
# edit), and the reasons of price changes ActualPrice makes that no code writes yet
# (COMPETITOR_RESPONSE, SCHEDULED, ROLLBACK). Not SYNC (a price read from the store: ActualPrice
# changed nothing), IMPORT (a product import) or INITIAL (a product's first price).
COOLDOWN_CHANGE_REASONS = frozenset(
    reason.value
    for reason in (
        ChangeReason.RECOMMENDATION_APPLIED,
        ChangeReason.MANUAL,
        ChangeReason.COMPETITOR_RESPONSE,
        ChangeReason.SCHEDULED,
        ChangeReason.ROLLBACK,
    )
)

# Why the automatic checks refuse a change inside the global cooldown: fixed texts and the
# cooldown's length (cooldown_refusal), after a price change made through ActualPrice and after the
# merchant's rejection of a recommendation for the product. Quiet refusals, like the blackout
# window's.
COOLDOWN_REFUSAL = "Global cooldown: this product's price was changed less than {hours} ago."
COOLDOWN_AFTER_REJECTION_REFUSAL = (
    "Global cooldown: a recommendation for this product was rejected less than {hours} ago."
)

# The longest global cooldown honoured (about 100 years). The pricing settings schema puts no
# bound on global_cooldown_hours, and a longer one would take the time it is counted from past the
# earliest date there is (OverflowError).
_MAX_COOLDOWN_HOURS = Decimal(24 * 366 * 100)

# Why the automatic checks refuse a recommendation while another one of its product is being
# applied (being_applied): a fixed text. A quiet refusal, like the cooldown's.
BEING_APPLIED_REFUSAL = "Another recommendation for this product is being applied."

# Why the automatic checks refuse a change that ends too far from the price it started from
# (total_change_review, BUG-923): a fixed text. A quiet refusal, like the cooldown's.
TOTAL_CHANGE_REFUSAL = (
    f"Total change: this takes the price more than {MAX_TOTAL_CHANGE_PERCENT}% away from the price of "
    f"{TOTAL_CHANGE_DAYS} days ago, or from the last one since then that you set or your store sent."
)

# Why the automatic checks refuse a price below the merchant's minimum margin (margin_floor,
# BUG-520): a fixed text. A quiet refusal, like the cooldown's.
MIN_MARGIN_REFUSAL = "Minimum margin: this price is below the product's cost plus your minimum margin."

_APPROVED_STATUSES = (RecommendationStatus.APPROVED, RecommendationStatus.AUTO_APPROVED)

# The codes of a recommendation that may not be applied without the merchant now: the automatic
# checks refuse it, or the day's automatic changes are used up. Nothing failed: it stays PENDING
# without a failure note, and a later batch applies it if every check passes then.
AUTOMATIC_REFUSALS = ("REQUIRES_REVIEW", "DAILY_LIMIT_REACHED")

# What process_auto_approvals() leaves alone without a failure note: the recommendation may not
# be applied without the merchant now, another apply is applying it, it is no longer PENDING
# (applied, rejected or expired since the batch read it), or it was changed while this
# apply pushed its price (its new state, and its note, are another's).
_SKIPPED_WITHOUT_NOTE = (*AUTOMATIC_REFUSALS, "APPLY_IN_PROGRESS", "INVALID_STATUS", "APPLY_CONFLICT")


def _finite_decimal(value: Any) -> Decimal | None:
    """value as a finite Decimal (a float through its shortest text); None for no number."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return number if number.is_finite() else None


def _is_past(moment: Any) -> bool:
    """Whether `moment` (a datetime; a naive one is read as UTC) is before now. False for none."""
    if not isinstance(moment, datetime):
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment < datetime.now(UTC)


def _push_failure_message(error_code: str, message: str, push: dict | None = None) -> str:
    """
    What the ApprovalError of a failed push says (round 2b fix pass): what the pricing routes
    answer for its code (approval_messages.approval_error_message), never the push's own
    message, which can carry the store's answer or an exception's text ("Platform push failed:
    shopify: ..."). apply-b (2026-12-16): the texts are approval_messages' (they
    were copied here), and a code with no text of its own gets its generic text. BUG-913: followed
    by the stores that took the price in `push`, the push's result, when some did.
    """
    # Imported here, as EcommercePushService is: approval_messages imports the push service.
    from services.pricing.approval_messages import approval_error_message
    from services.pricing.ecommerce_push_service import name_stores_that_took_the_price

    return name_stores_that_took_the_price(approval_error_message(error_code, message), push or {})


def _history_change_percent(old_price, new_price, recommendation_change_percent) -> Decimal:
    """
    change_percent for the PriceHistory row of an applied recommendation: the change from
    the row's old_price to its new_price, within what the column holds (+-999.99).

    Until 2026-12-10 the row took the recommendation's change_percent, computed against the
    price when the recommendation was generated; when the price had changed since, the row
    contradicted its own old and new prices. The recommendation's figure is still used where
    there is no old price (zero) to compute against. Until 2026-12-11 a figure beyond the
    column's range was written as it was (a computed one was replaced by the
    recommendation's, which could be beyond it too), and the database refused the row.
    """
    change = price_change_percent(old_price, new_price)
    if change is None:
        change = _finite_decimal(recommendation_change_percent) or Decimal("0")
    change = max(-_HISTORY_CHANGE_PERCENT_LIMIT, min(_HISTORY_CHANGE_PERCENT_LIMIT, change))
    return change.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


async def reload_after_failed_apply(
    db: AsyncSession, recommendation_id: UUID, product_id: UUID, error: Exception | None = None
) -> None:
    """
    After an auto-apply that failed or was refused: roll back what it left, then load the
    recommendation and its product again, so that the caller can go on reading its own objects.

    error: what the apply right after a generation raised. A failure is noted on the recommendation,
    as process_auto_approvals() notes it: until 2026-12-31 the merchant saw a pending recommendation
    without a word of the failed push.

    A claim given back (after a failed push, or for a price that changed after the checks) rolls
    the session back, which expires every instance loaded in it, and reading an attribute of an
    expired instance outside the session's own calls raises MissingGreenlet. An apply that raised
    instead may have left the new price pending (the next commit in the session would have
    written it) or a failed transaction. The callers commit the recommendation before they
    auto-apply it, so the rollback discards nothing of theirs. session.get() reloads an expired
    instance in place, so the caller's objects are current again. Never raises.
    """
    from services.pricing.approval_messages import approval_error_message

    try:
        await db.rollback()
        code, message = (error.error_code, error.message) if isinstance(error, ApprovalError) else (None, None)
        if error is not None and code not in _SKIPPED_WITHOUT_NOTE:
            text = approval_error_message(code or "UNEXPECTED_ERROR", message)
            await ApprovalService(db)._note_auto_approval_failure(recommendation_id, f"Auto-approval failed: {text}")
        await db.get(PriceRecommendation, recommendation_id)
        await db.get(Product, product_id)
    except Exception as e:
        logger.warning(f"Could not reload recommendation {recommendation_id} after a failed apply: {type(e).__name__}")


def global_cooldown(settings: Any) -> timedelta | None:
    """
    The merchant's global cooldown (PricingSettings.global_cooldown_hours, 24 by default; "Global
    Cooldown (hours)" on the pricing settings page), or None for none.

    For that long after a price change of a product made through ActualPrice
    (COOLDOWN_CHANGE_REASONS), or after the merchant rejected a recommendation for it
    (rejected_since), no automatic apply changes the product's price (_automatic_apply_refusal)
    and no scheduled generation recommends a new one (RecommendationService._held_back_by_cooldown).
    0, None, a negative value and anything that is not a number mean no cooldown; a value past
    _MAX_COOLDOWN_HOURS counts as that.
    """
    hours = _finite_decimal(getattr(settings, "global_cooldown_hours", None))
    if hours is None or hours <= 0:
        return None
    return timedelta(hours=float(min(hours, _MAX_COOLDOWN_HOURS)))


def cooldown_refusal(cooldown: timedelta, *, after_rejection: bool = False) -> str:
    """
    COOLDOWN_REFUSAL, or with after_rejection COOLDOWN_AFTER_REJECTION_REFUSAL, for `cooldown`
    ("24 hours", "1 hour", "1.5 hours").
    """
    hours = cooldown.total_seconds() / 3600
    template = COOLDOWN_AFTER_REJECTION_REFUSAL if after_rejection else COOLDOWN_REFUSAL
    return template.format(hours="1 hour" if hours == 1 else f"{hours:g} hours")


def price_changed_refusal(then: Any, now: Any) -> str:
    """Why no automatic apply takes a recommendation made at the price `then`: it is `now` another."""
    return f"The product's price changed since this recommendation was made ({then} then, {now} now)"


async def changed_through_actualprice_since(db: AsyncSession, product_id: UUID, user_id: UUID, since: datetime) -> bool:
    """
    Whether the product's price was changed through ActualPrice after `since`: a PriceHistory row
    of one of COOLDOWN_CHANGE_REASONS, recorded under `user_id` (its owner: every writer of
    PriceHistory records the owner). Reads one id at most.
    """
    result = await db.execute(
        select(PriceHistory.id)
        .where(
            PriceHistory.product_id == product_id,
            PriceHistory.user_id == user_id,
            PriceHistory.change_reason.in_(sorted(COOLDOWN_CHANGE_REASONS)),
            PriceHistory.created_at > since,
        )
        .limit(1)
    )
    return result.first() is not None


async def rejected_since(db: AsyncSession, product_id: UUID, user_id: UUID, since: datetime) -> bool:
    """
    Whether the merchant rejected a recommendation for the product after `since`: a REJECTED
    recommendation of the product under `user_id` (its owner) whose reviewed_at is later
    (ApprovalService.reject, the only writer of REJECTED, writes it). Reads one id at most.
    """
    result = await db.execute(
        select(PriceRecommendation.id)
        .where(
            PriceRecommendation.product_id == product_id,
            PriceRecommendation.user_id == user_id,
            PriceRecommendation.status == RecommendationStatus.REJECTED,
            PriceRecommendation.reviewed_at > since,
        )
        .limit(1)
    )
    return result.first() is not None


async def being_applied(db: AsyncSession, product_id: UUID, user_id: UUID, *, besides: UUID | None = None) -> bool:
    """
    Whether a recommendation of the product under `user_id` (its owner), other than `besides`, is
    being applied: it carries an apply's claim (ApprovalService._claim), the merchant's or an
    automatic one's. The product's price is about to change, or the store has the new one already;
    the price history shows it only once the apply has ended. The claim of an apply that died
    counts too, until recover_expired_claims() gives it back. Reads one id at most.
    """
    statement = select(PriceRecommendation.id).where(
        PriceRecommendation.product_id == product_id,
        PriceRecommendation.user_id == user_id,
        PriceRecommendation.status.in_(_APPROVED_STATUSES),
        PriceRecommendation.applied_at.is_not(None),
    )
    if besides is not None:
        statement = statement.where(PriceRecommendation.id != besides)
    return (await db.execute(statement.limit(1))).first() is not None


class ApprovalError(Exception):
    """Custom exception for approval failures with error codes."""

    def __init__(self, message: str, error_code: str = "APPROVAL_ERROR"):
        self.message = message
        self.error_code = error_code
        super().__init__(self.message)


class ApprovalService:
    """Handles recommendation approval, rejection, and price application."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def approve(self, recommendation_id: UUID, user_id: UUID, auto: bool = False) -> PriceRecommendation:
        """
        Approve a recommendation (manual approval only).

        For auto-approval with immediate application, use auto_approve_and_apply() instead.

        NOTE: No outcome is recorded here. The decision isn't final until
        apply_price() runs — the price hasn't changed yet, so there's
        nothing to measure. Outcome is recorded when price is actually applied.
        """
        recommendation = await self._get_recommendation(recommendation_id, user_id)

        if recommendation.status != RecommendationStatus.PENDING:
            raise ApprovalError(f"Cannot approve recommendation with status: {recommendation.status}", "INVALID_STATUS")

        if recommendation.valid_until < datetime.now(UTC):
            recommendation.status = RecommendationStatus.EXPIRED
            await self._save_decision(recommendation)
            raise ApprovalError("This recommendation has expired. Please generate a new one.", "RECOMMENDATION_EXPIRED")

        recommendation.status = RecommendationStatus.AUTO_APPROVED if auto else RecommendationStatus.APPROVED
        recommendation.reviewed_by = user_id
        recommendation.reviewed_at = datetime.now(UTC)
        await self._save_decision(recommendation)
        await self.db.refresh(recommendation)

        return recommendation

    async def _save_decision(self, recommendation: PriceRecommendation) -> None:
        """Commit the new status; NOT_FOUND when the recommendation was deleted meanwhile, with its product."""
        self.db.add(recommendation)
        try:
            await self.db.commit()
        except StaleDataError as e:
            await self.db.rollback()
            raise ApprovalError("Recommendation not found", "NOT_FOUND") from e

    async def reject(self, recommendation_id: UUID, user_id: UUID, reason: str | None = None) -> PriceRecommendation:
        """
        Reject a PENDING recommendation.

        pricing-r3-8 (2026-12-11): written with a conditional UPDATE (still PENDING), checked
        by its row count. Until then the rejection was written by primary key whatever had
        happened since the recommendation was read: an apply that claimed it meanwhile went
        on to push the price, and then marked it APPLIED over the rejection. Now that reject
        is refused (APPLY_IN_PROGRESS, or INVALID_STATUS once applied).
        """
        recommendation = await self._get_recommendation(recommendation_id, user_id)

        if recommendation.status != RecommendationStatus.PENDING:
            raise self._status_error(recommendation, "reject")

        result = await self.db.execute(
            update(PriceRecommendation)
            .where(
                PriceRecommendation.id == recommendation_id,
                PriceRecommendation.user_id == user_id,
                PriceRecommendation.status == RecommendationStatus.PENDING,
            )
            .values(
                status=RecommendationStatus.REJECTED,
                reviewed_by=user_id,
                reviewed_at=datetime.now(UTC),
                rejection_reason=reason,
            )
            .execution_options(synchronize_session=False)
        )
        if result.rowcount != 1:
            raise await self._claim_refused(recommendation_id, "reject")
        await self.db.commit()
        await self.db.refresh(recommendation)

        # ── Intelligence Environment: record rejection ──
        # No price change to measure, but we track the decision for
        # merchant pattern analysis → Strategist guardrail calibration.
        await self._record_decision(
            recommendation_id=recommendation_id,
            user_id=user_id,
            merchant_decision=MerchantDecision.REJECTED.value,
        )

        return recommendation

    async def apply_price(
        self, recommendation_id: UUID, user_id: UUID, *, automatic: bool = False
    ) -> PriceRecommendation:
        """
        Apply an approved recommendation - update product and push to e-commerce.

        Use this for approved recommendations (POST /recommendations/{id}/apply).
        For the approve-and-apply flow, use auto_approve_and_apply() instead.

        automatic: True when no merchant asked for this apply (the stuck-recommendation task
        applying AUTO_APPROVED recommendations). The automatic checks run first
        (_automatic_apply_refusal), then the daily limit of automatic price changes
        (max_auto_changes_per_day), as on every other automatic path. Only a recommendation
        never claimed is applied (an expired claim is recover_expired_claims()'s). A
        recommendation refused (REQUIRES_REVIEW, DAILY_LIMIT_REACHED, OUT_OF_BOUNDS,
        PRODUCT_NOT_FOUND) or whose apply fails goes back to the merchant: an AUTO_APPROVED
        one to PENDING; a merchant's APPROVED one keeps its approval.
        False (the merchant's POST /recommendations/{id}/apply): the applied recommendation
        stores the merchant as reviewed_by (apply-b, 2026-12-16), so the daily limit, which
        counts the applies made without the merchant, does not count it.

        Order: status -> product -> automatic checks and daily limit -> min/max bounds ->
        claim (committed, see _claim) -> the price read again, its row locked (_hold_price) ->
        new price + history row -> push to every linked store -> APPLIED, committed (see
        _complete_apply). A failed push reverts the price and gives the claim back; so does an
        automatic apply whose price changed after its checks (REQUIRES_REVIEW). An automatic
        apply holds the merchant's lock from the product to the claim (_lock_automatic_applies).

        Round 2b fix pass: an automatic apply checks the daily limit (it applied past it); a
        refusal before the claim other than the automatic checks' (the bounds, the product)
        sends the recommendation back to the merchant too (it stayed AUTO_APPROVED, and the
        stuck-recommendation task tried it again every run); and a failed automatic apply of
        a merchant's APPROVED recommendation no longer takes its approval away.
        """
        async with store_turn(self.db):
            return await self._apply_in_turn(recommendation_id, user_id, automatic=automatic)

    async def _apply_in_turn(self, recommendation_id: UUID, user_id: UUID, *, automatic: bool) -> PriceRecommendation:
        """apply_price's work. Its locks keep a connection while the stores answer."""
        recommendation = await self._get_recommendation(recommendation_id, user_id)

        if recommendation.status not in _APPROVED_STATUSES:
            raise self._status_error(recommendation, "apply")

        # Read now: the claim's commit expires the instance.
        back_to_pending = automatic and recommendation.status == RecommendationStatus.AUTO_APPROVED

        try:
            if automatic:
                await self._lock_automatic_applies(user_id)

            product = await self._load_product(recommendation.product_id)
            if not product:
                raise ApprovalError("Product not found", "PRODUCT_NOT_FOUND")

            if automatic:
                refusal = await self._automatic_apply_refusal(recommendation, product)
                if refusal:
                    logger.info(f"Recommendation {recommendation_id} not applied automatically: {refusal}")
                    raise ApprovalError(refusal, "REQUIRES_REVIEW")
                allowed, reason = await self._check_daily_limit(user_id)
                if not allowed:
                    raise ApprovalError(reason, "DAILY_LIMIT_REACHED")

            await self._check_bounds(recommendation, product)
            claimed_at = await self._claim(
                recommendation_id, user_id, automatic=automatic, back_to_pending=back_to_pending
            )
        except ApprovalError:
            if automatic:
                await self._return_to_review(recommendation_id)  # its commit ends the lock too
            raise

        old_price, new_price, push = await self._push_claimed_price(
            recommendation, product, user_id, claimed_at, automatic=automatic, back_to_pending=back_to_pending
        )

        # ── Intelligence Environment: the decision is recorded once the price is applied,
        # for feedback loop measurement at 7d/14d/30d windows.
        await self._complete_apply(
            recommendation,
            user_id,
            claimed_at,
            push,
            old_price,
            new_price,
            decision=MerchantDecision.AUTO_APPLIED.value if automatic else MerchantDecision.ACCEPTED.value,
            back_to_pending=back_to_pending,
            reviewed_by=None if automatic else user_id,
        )
        return recommendation

    # ──────────────────────────────────────────────────────────────────────
    # AUTO-APPROVE AND APPLY (RESTORED 2026-02-21)
    # ──────────────────────────────────────────────────────────────────────
    # This method was lost during the 2026-02-17 modularization refactor.
    # Without it, all callers (process_auto_approvals, _approval_endpoints,
    # recommendation_service, competitor_fallback) hit AttributeError,
    # silently caught by their try/except blocks. Recommendations stayed
    # PENDING forever.
    # ──────────────────────────────────────────────────────────────────────

    async def auto_approve_and_apply(
        self,
        recommendation_id: UUID,
        user_id: UUID,
        *,
        automatic: bool = True,
    ) -> PriceRecommendation:
        """
        Approve AND apply a PENDING recommendation.

        automatic: True (the default) for the callers that apply without the merchant: the
        daily limit of automatic price changes (max_auto_changes_per_day) and the automatic
        checks run first (_automatic_apply_refusal), and a recommendation they refuse stays
        PENDING, untouched (DAILY_LIMIT_REACHED, REQUIRES_REVIEW). So does one whose product's
        price has changed since those checks (REQUIRES_REVIEW), but its claim is given back in a
        session rolled back, as a failed push's is: the caller loads its objects again
        (reload_after_failed_apply). False for the merchant's own Approve button
        (POST /recommendations/{id}/approve): none of these runs, and the applied
        recommendation stores the merchant as reviewed_by.

        apply-b (2026-12-16, review F2): the daily limit ran for the merchant's Approve too, and
        counted every recommendation applied that day: with the default limit of 3, the
        merchant's 4th approval of a day was refused (429, "Try again tomorrow"). It now holds
        back automatic applies only, and counts only those (see _check_daily_limit).

        Order: daily limit (automatic only) -> status and expiry -> product -> automatic checks
        -> min/max bounds -> claim (PENDING -> AUTO_APPROVED / APPROVED, committed, see _claim)
        -> the price read again, its row locked (_hold_price) -> new price + history row -> push
        to every linked store -> APPLIED, committed. A failed push reverts the price and gives
        the claim back: the recommendation is PENDING again. An automatic apply holds the
        merchant's lock from the daily limit to the claim (_lock_automatic_applies).

        Called by:
          - self.process_auto_approvals()
          - _approval_endpoints.py (the merchant's "approve & apply" button, automatic=False)
          - recommendation_service.py (post-generation auto-apply)
          - competitor_fallback.py (fallback pricing auto-apply)
        """
        async with store_turn(self.db):
            return await self._approve_and_apply_in_turn(recommendation_id, user_id, automatic=automatic)

    async def _approve_and_apply_in_turn(
        self, recommendation_id: UUID, user_id: UUID, *, automatic: bool
    ) -> PriceRecommendation:
        """auto_approve_and_apply's work. Its locks keep a connection while the stores answer."""
        try:
            # Step 0: the daily limit of automatic price changes, first (never the merchant's Approve)
            if automatic:
                await self._lock_automatic_applies(user_id)
                allowed, reason = await self._check_daily_limit(user_id)
                if not allowed:
                    raise ApprovalError(reason, "DAILY_LIMIT_REACHED")
            recommendation = await self._get_recommendation(recommendation_id, user_id)

            if recommendation.status != RecommendationStatus.PENDING:
                raise self._status_error(recommendation, "auto-apply")

            if recommendation.valid_until < datetime.now(UTC):
                recommendation.status = RecommendationStatus.EXPIRED
                self.db.add(recommendation)
                await self.db.commit()
                raise ApprovalError("Recommendation has expired", "RECOMMENDATION_EXPIRED")

            product = await self._load_product(recommendation.product_id)
            if not product:
                raise ApprovalError("Product not found", "PRODUCT_NOT_FOUND")

            # Step 1: The checks, on the product and the settings as stored now
            if automatic:
                refusal = await self._automatic_apply_refusal(recommendation, product)
                if refusal:
                    logger.info(f"Recommendation {recommendation_id} left for review: {refusal}")
                    raise ApprovalError(refusal, "REQUIRES_REVIEW")

            await self._check_bounds(recommendation, product)

            # Step 2: Claim it, so that no other apply pushes it too
            claimed_at = await self._claim(
                recommendation_id,
                user_id,
                approve_as=RecommendationStatus.AUTO_APPROVED if automatic else RecommendationStatus.APPROVED,
            )
        except ApprovalError:
            if automatic:
                # Ends the lock. Not a rollback, which expires what the caller goes on reading.
                await self.db.commit()
            raise

        # Step 3: New price and history row, then push to ALL active e-commerce platforms.
        # A failed push reverts the price, gives the claim back and raises.
        old_price, new_price, push = await self._push_claimed_price(
            recommendation, product, user_id, claimed_at, automatic=automatic, back_to_pending=True
        )

        # Step 4: Mark as Applied ONLY after successful push, in one commit with the price and
        # its history row. Step 5: record the decision for the feedback loop: the merchant's
        # own Approve is "accepted" (pricing-r3-11: until 2026-12-11 "auto_applied").
        await self._complete_apply(
            recommendation,
            user_id,
            claimed_at,
            push,
            old_price,
            new_price,
            decision=MerchantDecision.AUTO_APPLIED.value if automatic else MerchantDecision.ACCEPTED.value,
            back_to_pending=True,
            reviewed=not automatic,
            reviewed_by=None if automatic else user_id,
        )
        logger.info(
            f"Auto-approved and applied recommendation {recommendation_id}: ${old_price} -> ${new_price} on {push.get('platform')}"
        )
        return recommendation

    async def process_auto_approvals(
        self, user_id: UUID, keep_going: Callable[[], bool] = lambda: True, begin_at: float = 0
    ) -> list[PriceRecommendation]:
        """
        Apply every PENDING recommendation of the user that may be applied without them, the
        oldest first.

        The hourly job has a minute for them (2026-12-29): it ends the round when `keep_going` says
        no before the next one, and begins it `begin_at` (0 to 1) of the list further on, another
        place each hour. From the oldest on every time, old ones that are refused each hour would
        keep the newer ones from ever being looked at.

        Each one goes through the automatic checks (_automatic_apply_refusal) on its product
        and the settings as stored now; those they refuse are left PENDING, untouched, for
        the merchant. The others are auto-approved and applied (auto_approve_and_apply), until
        the daily limit is reached: those it holds back are left PENDING, untouched, too.

        Failures are recorded on the recommendation's rejection_reason field so
        they surface in the UI.  The list of successfully applied recommendations
        is returned; callers can check self.last_auto_approval_failures for
        details on any that failed. Both say what the pricing routes answer for the
        ApprovalError's code (approval_messages.approval_error_message: the code's fixed text,
        OUT_OF_BOUNDS's own message, else one generic text), and the log line names the code.
        Round 2b fix pass: a failed push's message is a fixed text, not the store's own answer,
        which POST /recommendations/process-auto-approvals returned. apply-b (2026-12-16): the
        note and the list carried the error's own message (the push service's "Product not
        linked to any active platform", the daily limit's count), and the log line too.
        Any other exception gives UNEXPECTED_ERROR's text; when the recommendation is not known
        to be PENDING after it, the list says instead that the store may already have the price
        (2026-12-23: the commit after the push can fail, and the list said "could not apply").

        Returns:
            List of recommendations that were successfully auto-applied.

        A failed push rolls the session back (auto_approve_and_apply), which expires every
        instance loaded in it: the settings, the pending recommendations, and the caller's
        own objects. Until 2026-12-10 the loop read them afterwards (rec.id in the except
        branch), which raised MissingGreenlet: the batch ended at the first failed push, and
        the calling route answered 500. The loop now works from plain values read up front,
        and the recommendations it returns are loaded again at the end.
        """
        # Imported here, as EcommercePushService is: approval_messages imports the push service.
        from services.pricing.approval_messages import STORE_MAY_HAVE_THE_PRICE_MESSAGE, approval_error_message

        self.last_auto_approval_failures: list[dict] = []

        settings = await self._get_user_settings(user_id)

        if not settings or not settings.auto_approve_enabled:
            logger.info(f"Auto-approval disabled for user {user_id}")
            return []

        # Get all pending recommendations for this user
        stmt = (
            select(PriceRecommendation)
            .where(PriceRecommendation.user_id == user_id)
            .where(PriceRecommendation.status == RecommendationStatus.PENDING)
            .where(PriceRecommendation.valid_until >= datetime.now(UTC))
            .order_by(PriceRecommendation.created_at, PriceRecommendation.id)
        )
        result = await self.db.execute(stmt)
        pending = [(rec.id, rec.product_id) for rec in result.scalars().all()]

        if not pending:
            logger.info(f"No pending recommendations for user {user_id}")
            return []

        applied_ids: list[UUID] = []

        begin = int(len(pending) * begin_at)
        for rec_id, product_id in pending[begin:] + pending[:begin]:
            if not keep_going():
                break
            try:
                if not await self._may_apply_automatically(rec_id):
                    continue
                await self.auto_approve_and_apply(rec_id, user_id)
                applied_ids.append(rec_id)
            except ApprovalError as e:
                if e.error_code in _SKIPPED_WITHOUT_NOTE:
                    logger.info(f"Auto-approval skipped {rec_id}: [{e.error_code}] {e.message}")
                    continue
                # The code only: a failed push is logged already (_push_claimed_price).
                logger.warning(f"Auto-approval failed for {rec_id}: [{e.error_code}]")
                text = approval_error_message(e.error_code, e.message)
                await self._note_auto_approval_failure(rec_id, f"Auto-approval failed: {text}")
                self.last_auto_approval_failures.append(
                    {
                        "recommendation_id": str(rec_id),
                        "product_id": str(product_id),
                        "error_code": e.error_code,
                        "error": text,
                    }
                )
                continue
            except Exception:
                # The exception's text can carry SQL and its parameters: never returned.
                logger.exception(f"Unexpected error auto-approving {rec_id}")
                text = approval_error_message("UNEXPECTED_ERROR")
                if not await self._note_auto_approval_failure(rec_id, f"Auto-approval failed: {text}"):
                    # Its claim stands, it is APPLIED, or nobody knows: a store may have the price.
                    text = STORE_MAY_HAVE_THE_PRICE_MESSAGE
                self.last_auto_approval_failures.append(
                    {
                        "recommendation_id": str(rec_id),
                        "product_id": str(product_id),
                        "error_code": "UNEXPECTED_ERROR",
                        "error": text,
                    }
                )
                continue

        # A failure after an apply expired the applied recommendations too: session.get()
        # reloads an expired instance (and returns a current one as it is).
        applied: list[PriceRecommendation] = []
        for rec_id in applied_ids:
            rec = await self.db.get(PriceRecommendation, rec_id)
            if rec is not None:
                applied.append(rec)

        logger.info(
            f"Auto-approval complete for user {user_id}: "
            f"{len(applied)}/{len(pending)} applied, "
            f"{len(self.last_auto_approval_failures)} failed"
        )
        return applied

    async def _may_apply_automatically(self, recommendation_id: UUID) -> bool:
        """
        Whether process_auto_approvals() should try the recommendation: still PENDING, and
        passing the automatic checks. auto_approve_and_apply() checks again, under the
        merchant's lock (_lock_automatic_applies); checking first takes the lock only for a
        recommendation that may be applied.

        BUG-1118 (2027-01-01): nor one whose product still has no store to take the price, which an
        earlier round has noted on it. Each took 12 of the hourly job's 60 seconds, every hour.
        """
        from services.pricing.approval_messages import approval_error_message
        from services.pricing.ecommerce_push_service import has_store

        recommendation = await self.db.get(PriceRecommendation, recommendation_id)
        if recommendation is None or recommendation.status != RecommendationStatus.PENDING:
            return False
        not_linked = f"Auto-approval failed: {approval_error_message('NO_ACTIVE_INTEGRATION_LINK')}"
        if recommendation.rejection_reason == not_linked and not await has_store(self.db, recommendation.product_id):
            return False
        product = await self._load_product(recommendation.product_id)
        refusal = await self._automatic_apply_refusal(recommendation, product)
        if refusal:
            logger.debug(f"Skipping {recommendation_id}: {refusal}")
            return False
        return True

    async def _note_auto_approval_failure(self, recommendation_id: UUID, reason: str) -> bool:
        """
        Store why an auto-approval failed in the recommendation's rejection_reason, for the UI.
        Returns whether the recommendation is PENDING: False when it is not, or cannot be read.

        The session is rolled back first, discarding whatever the failed apply left (a push
        that raised instead of reporting its failure leaves the new price pending; a failed
        commit leaves a transaction to roll back). The recommendation is then loaded again by
        id, since the instance read before is expired, and the note is committed at once:
        until 2026-12-10 it was only flushed, and the next failed push's rollback, or the end
        of the request, discarded it. Never raises: the batch goes on.

        Only on a recommendation still PENDING (until 2026-12-11 the note also replaced the
        merchant's own rejection reason, or landed on a recommendation another apply had
        applied), and cut to the column's 500 characters (a failure on many stores reads
        longer).
        """
        pending = False
        try:
            await self.db.rollback()
            recommendation = await self.db.get(PriceRecommendation, recommendation_id)
            if recommendation is not None and recommendation.status == RecommendationStatus.PENDING:
                pending = True
                recommendation.rejection_reason = reason[:_REJECTION_REASON_MAX_LENGTH]
                self.db.add(recommendation)
                await self.db.commit()
        except Exception as e:
            logger.warning(
                f"Could not store the auto-approval failure of recommendation {recommendation_id}: {type(e).__name__}"
            )
            with contextlib.suppress(Exception):
                await self.db.rollback()
        return pending

    # ──────────────────────────────────────────────
    # CHECKS AND THE CLAIM (2026-12-11)
    # ──────────────────────────────────────────────

    async def _lock_automatic_applies(self, user_id: UUID) -> None:
        """
        Let the merchant's automatic applies check and claim one at a time (cross, 2026-12-23): a
        lock on their pricing settings row, held until this transaction ends, which is the
        claim's commit, or the refusal's. The daily limit and being_applied() count the claims of
        the applies in progress: two jobs that both checked before either had claimed would both
        go on.

        No store is called under the lock, and the merchant's own applies do not wait for it.
        Without a settings row there is nothing to lock, and nothing is applied automatically
        (SettingsService.check_requires_approval).
        """
        await self.db.execute(select(PricingSettings.id).where(PricingSettings.user_id == user_id).with_for_update())

    async def _load_product(self, product_id: UUID) -> Product | None:
        """The product as the database holds it now, not as this session loaded it before."""
        return await self.db.get(Product, product_id, populate_existing=True)

    async def _hold_price(self, product_id: UUID) -> Decimal:
        """
        The product's price as the database holds it now, with its row locked until this
        transaction ends: nobody else changes the price before this apply has (cross, 2026-12-23).

        Another transaction can have changed it since this apply read it: the merchant's own push
        (POST /integrations/{id}/push-price holds the row from its first write, calls the stores
        and commits then; nobody sees its price before), a sync, or an apply of another
        recommendation. One that still holds the row is waited for, as the change of the price
        would wait for it.

        The lock is the one that change takes (FOR NO KEY UPDATE). FOR UPDATE would also keep out
        every new row that refers to the product, for as long as the stores are called.
        """
        product = await self.db.get(Product, product_id, populate_existing=True, with_for_update={"key_share": True})
        if product is None:
            raise ApprovalError("Product not found", "PRODUCT_NOT_FOUND")
        return product.current_price

    async def _automatic_apply_refusal(
        self, recommendation: PriceRecommendation, product: Product | None
    ) -> str | None:
        """
        Why this recommendation may not be applied without the merchant, or None if it may.

        The one check of every automatic apply path (process_auto_approvals, the auto-apply
        after generation through auto_approve_and_apply, apply_price(automatic=True)). It
        reads `product` as loaded by _load_product and the settings as stored now:

          * the product is opted in to Auto-Pricing (Product.auto_pricing_enabled, off by
            default: "Users should explicitly opt-in to automatic price changes");
          * its price is still the one the recommendation was made at: a price changed since
            (by the merchant, a sync or another apply) makes the recommendation's change a
            different one, which nobody checked. It is compared once more, under a lock, before
            the new price is written (_push_claimed_price);
          * SettingsService.check_requires_approval() with the change the apply would make
            from that price: auto-approval on, confidence, the increase and decrease limits,
            the high-value threshold and blackout hours;
          * (2026-12-11, round 2b) the recommendation has not expired, and does not carry
            CLAIM_RECOVERED_NOTE: an apply of it stopped once a store may have had the
            price, so only the merchant applies it again (recover_expired_claims);
          * (2026-12-11, round 2b, pricing-r3-5) the product's price is not volatile
            (_price_is_volatile): "High-volatility signals: flag for manual review — do not
            auto-apply" (CLAUDE.md);
          * (2026-12-16, BUG-325) the recommendation is not flagged for manual review: its
            factors carry no "manual_review_required" (_flagged_for_manual_review), which
            generation writes for a highly volatile market (with requires_approval, which no
            automatic path reads: they decide from the settings as stored now). Refused with
            MANUAL_REVIEW_REFUSAL whatever the flag says. The two volatility checks agree: the
            flag is written at the calculator's threshold on the combined volatility or on the
            price alone, and the check here measures the price again, at the same threshold, on
            the same rows (the history recorded under the product's owner);
          * (2026-12-16, review C1/C-M1/E2) the merchant's global cooldown
            (PricingSettings.global_cooldown_hours) does not hold the product's price
            (_cooldown_refusal): within it, the price was not changed through ActualPrice (a
            PriceHistory row of COOLDOWN_CHANGE_REASONS; a price read from the store, SYNC, does
            not count), and (2026-12-21) the merchant did not reject a recommendation for the
            product. Refused with cooldown_refusal()'s fixed text: the recommendation stays
            PENDING, and a later batch may apply it once the cooldown is over, if every check
            passes then. The merchant's own Approve does not come here;
          * (2026-12-23, cross) no other recommendation of the product is being applied
            (being_applied), whatever the cooldown: the price is about to change. Refused with
            BEING_APPLIED_REFUSAL. Checked first, and `product` is loaded again after it: an
            apply that ended since it was loaded changed its price;
          * (2026-12-29, BUG-923) the new price stays within MAX_TOTAL_CHANGE_PERCENT of the price
            it started from, or comes back towards it (total_change_review). Generation flags a
            change past it; here for the recommendations of before that day, and for a start that
            is another one by now;
          * (2026-12-29, BUG-520) the new price keeps the merchant's minimum margin on the product's
            cost (margin_floor), both as stored now, or does not lower a price that is below it
            already. Refused with MIN_MARGIN_REFUSAL.
        """
        if product is None:
            return "Product not found"
        if await being_applied(self.db, product.id, recommendation.user_id, besides=recommendation.id):
            return BEING_APPLIED_REFUSAL
        product = await self._load_product(product.id)
        if product is None:
            return "Product not found"
        if recommendation.rejection_reason == CLAIM_RECOVERED_NOTE:
            return "The last apply of this recommendation did not finish: only the merchant may apply it again"
        if self._flagged_for_manual_review(recommendation.factors):
            return MANUAL_REVIEW_REFUSAL
        if _is_past(recommendation.valid_until):
            return "This recommendation has expired"
        if not product.auto_pricing_enabled:
            return "Auto-Pricing is off for this product"
        if product.current_price != recommendation.current_price:
            return price_changed_refusal(recommendation.current_price, product.current_price)
        change = price_change_percent(product.current_price, recommendation.recommended_price)
        if change is None:
            return "The product has no current price to compare the recommended price with"
        settings = await self._get_user_settings(recommendation.user_id)
        confidence = _finite_decimal(recommendation.confidence_score) or Decimal("0")
        if SettingsService(self.db).check_requires_approval(product, change, confidence, settings):
            return "This change needs the merchant's approval under the pricing settings"
        floor = margin_floor(product, settings.min_margin_percent)
        if floor is not None and recommendation.recommended_price < min(floor, product.current_price):
            return MIN_MARGIN_REFUSAL
        cooldown_refused = await self._cooldown_refusal(product, settings)
        if cooldown_refused is not None:
            return cooldown_refused
        if await self._price_is_volatile(product):
            return HIGH_VOLATILITY_REFUSAL
        if await total_change_review(self.db, product, recommendation.recommended_price) is not None:
            return TOTAL_CHANGE_REFUSAL
        return None

    async def _cooldown_refusal(self, product: Product, settings: PricingSettings | None) -> str | None:
        """
        cooldown_refusal()'s text while the merchant's global cooldown holds the product's price
        (review C1/C-M1/E2), else None: within it, the price was changed through ActualPrice, or
        (2026-12-21) the merchant rejected a recommendation for the product. After a rejection the
        scheduled generation recommends nothing, but the merchant's own Generate does
        (RecommendationService.generate_recommendation, requested_by_merchant=True): without this
        check the price they had just rejected could be recommended again and applied at once.
        Reads what is recorded under the product's owner, as _price_is_volatile does.
        """
        cooldown = global_cooldown(settings)
        if cooldown is None:
            return None
        since = datetime.now(UTC) - cooldown
        if await changed_through_actualprice_since(self.db, product.id, product.user_id, since):
            return cooldown_refusal(cooldown)
        if await rejected_since(self.db, product.id, product.user_id, since):
            return cooldown_refusal(cooldown, after_rejection=True)
        return None

    @staticmethod
    def _flagged_for_manual_review(factors: Any) -> bool:
        """
        Whether a recommendation's factors carry the manual-review flag (BUG-325): the key
        "manual_review_required" with any value but None or False (an empty object or a text
        counts: a flag is never read as a pass). Factors that are not an object carry no flag.
        """
        if not isinstance(factors, dict) or "manual_review_required" not in factors:
            return False
        flag = factors["manual_review_required"]
        return flag is not None and flag is not False

    async def _price_is_volatile(self, product: Product) -> bool:
        """
        Whether the product's price is volatile now (pricing-r3-5), measured again at apply time:
        a recommendation made before the price swung carries no flag. The confidence
        calculator's measure (ConfidenceCalculator.measure_volatility, as generation reads it):
        the coefficient of variation of the product's prices recorded under its owner in the
        last 14 days (fewer than 3 changes measure nothing), at the calculator's high-volatility
        threshold (15 %). The price alone, which is what is about to change: generation weighs
        the sentiment too, and flags either reading (see _automatic_apply_refusal).
        """
        volatility = await ConfidenceCalculator(self.db).measure_volatility(
            product.id, user_id=product.user_id, include_sentiment=False
        )
        return volatility.price_is_high

    async def _check_bounds(self, recommendation: PriceRecommendation, product: Product) -> None:
        """
        Refuse (OUT_OF_BOUNDS) a recommended price outside the min/max bounds as they are now:
        the bounds of the rule that triggered the recommendation where it sets them, else the
        product's (BoundaryEnforcer's choice when the price was generated). The bounds can
        change after a recommendation is made; no store is sent a price outside them.
        """
        rule = None
        if recommendation.triggered_rule_id is not None:
            rule = await self.db.get(PricingRule, recommendation.triggered_rule_id, populate_existing=True)
        min_price = (rule.min_price if rule is not None else None) or product.min_price
        max_price = (rule.max_price if rule is not None else None) or product.max_price
        price = recommendation.recommended_price
        if (min_price is not None and price < min_price) or (max_price is not None and price > max_price):
            raise ApprovalError(
                f"The recommended price {price} is outside the current price bounds "
                f"(min {min_price if min_price is not None else 'none'}, "
                f"max {max_price if max_price is not None else 'none'}). "
                "Generate a new recommendation, or change the bounds.",
                "OUT_OF_BOUNDS",
            )

    @staticmethod
    def _claimed(recommendation: PriceRecommendation) -> bool:
        """Whether an apply holds a live claim on the recommendation (see _claim)."""
        applied_at = recommendation.applied_at
        if recommendation.status not in _APPROVED_STATUSES or not isinstance(applied_at, datetime):
            return False
        if applied_at.tzinfo is None:
            applied_at = applied_at.replace(tzinfo=UTC)
        return applied_at >= datetime.now(UTC) - APPLY_CLAIM_LEASE

    def _status_error(self, recommendation: PriceRecommendation, action: str) -> ApprovalError:
        """The error for a recommendation whose status does not allow `action`."""
        if self._claimed(recommendation):
            return ApprovalError(
                "This recommendation is already being applied. Refresh in a moment to see the result.",
                "APPLY_IN_PROGRESS",
            )
        return ApprovalError(f"Cannot {action} recommendation with status: {recommendation.status}", "INVALID_STATUS")

    async def _claim(
        self,
        recommendation_id: UUID,
        user_id: UUID,
        *,
        approve_as: RecommendationStatus | None = None,
        automatic: bool = False,
        back_to_pending: bool = False,
    ) -> datetime:
        """
        Claim the recommendation for this apply before any store is called (BUG-321): a
        conditional UPDATE that only one apply can make, committed at once.

        approve_as given (auto_approve_and_apply): PENDING -> approve_as, applied_at = the
        claim's time; the merchant's own (APPROVED) sets reviewed_at too, which stays when the claim
        is given back: they have answered (OutcomeService.record_expired). None (apply_price):
        applied_at = the claim's time on an APPROVED or AUTO_APPROVED recommendation, unless
        another apply holds a live claim on it; for an automatic apply_price, only on one never
        claimed (round 2b: after a claim that expired the store may have the price already;
        recover_expired_claims() hands such a recommendation to the merchant). applied_at stays
        NULL until a recommendation is claimed; set on one that is not yet APPLIED, it marks the
        claim. back_to_pending: a claim given back here (see below) sets PENDING too, as one
        approve_as made always does.

        While claimed, every other apply is refused (APPLY_IN_PROGRESS, or INVALID_STATUS
        once the status has moved on), and so are approve() and reject(), which take PENDING
        recommendations only. A failed push, or an apply that stops before any store is
        called, gives the claim back (_release_claim); so does a claim whose commit fails or
        is cancelled (round 2b: the commit may have gone through). If the process dies once
        a store may have the new price, the claim stays: no apply takes the recommendation
        until the claim is older than APPLY_CLAIM_LEASE (the merchant's apply_price can then
        claim it again, and recover_expired_claims() gives it back as PENDING). Returns the
        claim's time, which identifies it.
        """
        claimed_at = datetime.now(UTC)
        statement = update(PriceRecommendation).where(
            PriceRecommendation.id == recommendation_id,
            PriceRecommendation.user_id == user_id,
        )
        if approve_as is not None:
            answered = {"reviewed_at": claimed_at} if approve_as == RecommendationStatus.APPROVED else {}
            statement = statement.where(PriceRecommendation.status == RecommendationStatus.PENDING).values(
                status=approve_as, applied_at=claimed_at, **answered
            )
        elif automatic:
            statement = statement.where(
                PriceRecommendation.status.in_(_APPROVED_STATUSES),
                PriceRecommendation.applied_at.is_(None),
            ).values(applied_at=claimed_at)
        else:
            statement = statement.where(
                PriceRecommendation.status.in_(_APPROVED_STATUSES),
                or_(
                    PriceRecommendation.applied_at.is_(None),
                    PriceRecommendation.applied_at < claimed_at - APPLY_CLAIM_LEASE,
                ),
            ).values(applied_at=claimed_at)
        result = await self.db.execute(statement.execution_options(synchronize_session=False))
        if result.rowcount != 1:
            raise await self._claim_refused(recommendation_id)
        try:
            await self.db.commit()
        except GeneratorExit:
            raise  # the coroutine is being closed: nothing can be awaited any more
        except BaseException:
            # The commit may have reached the database (a cancellation while waiting for its
            # answer). No store has been called: give the claim back, if it was made.
            await self._release_claim(
                recommendation_id, claimed_at, back_to_pending=approve_as is not None or back_to_pending
            )
            raise
        return claimed_at

    async def _claim_refused(self, recommendation_id: UUID, action: str = "apply") -> ApprovalError:
        """The error for a conditional write the recommendation refused (an apply's claim, a
        reject): what holds the recommendation now."""
        recommendation = await self.db.get(PriceRecommendation, recommendation_id, populate_existing=True)
        if recommendation is None:
            return ApprovalError("Recommendation not found", "NOT_FOUND")
        return self._status_error(recommendation, action)

    async def recover_expired_claims(self) -> int:
        """
        Give back the claims older than APPLY_CLAIM_LEASE (round 2b, pricing-r3-3/r3-7): each
        was left by an apply that stopped once a store may have had the new price (the
        process died or was cancelled between the push and the commit that marks the
        recommendation APPLIED). The recommendation goes back to PENDING, unclaimed, with
        CLAIM_RECOVERED_NOTE, for the merchant: the automatic checks refuse a recommendation
        that carries the note. Its price and history row were never committed.

        One conditional UPDATE per claim, on the claim read (status APPROVED or
        AUTO_APPROVED, applied_at unchanged): a claim taken again or given back meanwhile is
        left alone. Committed. Returns how many claims were given back. Run by the
        stuck-recommendation task (workers/tasks/pricing_tasks.py) every 15 minutes.
        """
        expired = (
            await self.db.execute(
                select(PriceRecommendation.id, PriceRecommendation.applied_at).where(
                    PriceRecommendation.status.in_(_APPROVED_STATUSES),
                    PriceRecommendation.applied_at.is_not(None),
                    PriceRecommendation.applied_at < datetime.now(UTC) - APPLY_CLAIM_LEASE,
                )
            )
        ).all()
        recovered = 0
        for recommendation_id, claimed_at in expired:
            result = await self.db.execute(
                update(PriceRecommendation)
                .where(
                    PriceRecommendation.id == recommendation_id,
                    PriceRecommendation.status.in_(_APPROVED_STATUSES),
                    PriceRecommendation.applied_at == claimed_at,
                )
                .values(status=RecommendationStatus.PENDING, applied_at=None, rejection_reason=CLAIM_RECOVERED_NOTE)
                .execution_options(synchronize_session=False)
            )
            if result.rowcount == 1:
                recovered += 1
                logger.warning(
                    f"Recommendation {recommendation_id}: the apply that claimed it at {claimed_at.isoformat()} "
                    "never finished (the store may have the new price); back to PENDING for the merchant"
                )
        await self.db.commit()
        return recovered

    async def _release_claim(self, recommendation_id: UUID, claimed_at: datetime, *, back_to_pending: bool) -> None:
        """
        Give back this apply's claim after its push failed, or after it stopped before any
        store was called, so that the recommendation can be applied again: applied_at back to
        NULL and, for auto_approve_and_apply() and an automatic apply_price() of an
        AUTO_APPROVED recommendation, the status back to PENDING. Rolls back first what the
        failed apply left (the new price, the history row). Only this apply's own claim
        (applied_at = claimed_at) is given back. Never raises an Exception: the apply's own
        error is what the caller reports.
        """
        values: dict[str, Any] = {"applied_at": None}
        if back_to_pending:
            values["status"] = RecommendationStatus.PENDING
        # On a connection lost while the stores were called the rollback raises, and leaves the
        # session usable: the claim is given back on a new connection.
        with contextlib.suppress(Exception):
            await self.db.rollback()
        try:
            await self.db.execute(
                update(PriceRecommendation)
                .where(
                    PriceRecommendation.id == recommendation_id,
                    PriceRecommendation.status.in_(_APPROVED_STATUSES),
                    PriceRecommendation.applied_at == claimed_at,
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            await self.db.commit()
        except Exception as e:
            logger.warning(f"Could not give back the claim on recommendation {recommendation_id}: {type(e).__name__}")
            with contextlib.suppress(Exception):
                await self.db.rollback()

    async def _return_to_review(self, recommendation_id: UUID) -> None:
        """
        Send an AUTO_APPROVED recommendation that the automatic checks now refuse back to
        PENDING, for the merchant to review, unless it is claimed. A merchant's APPROVED one
        keeps its approval. A claim that expired is left to recover_expired_claims(), which
        notes it (round 2b: until then it went back to PENDING here, without the note that
        keeps the automatic paths from applying it again). Never raises.
        """
        try:
            await self.db.execute(
                update(PriceRecommendation)
                .where(
                    PriceRecommendation.id == recommendation_id,
                    PriceRecommendation.status == RecommendationStatus.AUTO_APPROVED,
                    PriceRecommendation.applied_at.is_(None),
                )
                .values(status=RecommendationStatus.PENDING, applied_at=None)
                .execution_options(synchronize_session=False)
            )
            await self.db.commit()
        except Exception as e:
            logger.warning(f"Could not return recommendation {recommendation_id} to review: {type(e).__name__}")
            with contextlib.suppress(Exception):
                await self.db.rollback()

    async def _push_claimed_price(
        self,
        recommendation: PriceRecommendation,
        product: Product,
        user_id: UUID,
        claimed_at: datetime,
        *,
        automatic: bool,
        back_to_pending: bool,
    ) -> tuple[Decimal, Decimal, dict]:
        """
        Set the product's new price, write its PriceHistory row and push the price to every
        linked store, for a claimed recommendation. Returns (old price, new price, the push's result).

        The price it replaces is read again first, under a lock on the product's row
        (_hold_price). automatic: when it is not the price the automatic checks saw (the one
        `product` carries), nothing is changed, and REQUIRES_REVIEW is raised. The merchant's own
        apply replaces whatever price it is now, and the history row names that one.

        Nothing is committed here. On that refusal, a failed push (VARIANT_PRICES_DIFFER
        included: nothing was pushed), or an error before the stores answered, the price is
        reverted, the claim given back (_release_claim) and the error raised. A failed push's
        ApprovalError says what _push_failure_message() gives for its code (round 2b fix pass:
        not the push's own message, which can carry the store's answer).

        pricing-r3-3 (round 2b): an apply stopped otherwise (asyncio.CancelledError, which
        is not an Exception, when Celery's soft time limit fires or the process shuts down)
        gives the claim back too while no store has been called, the refresh after the claim
        included (it ran outside this block until then). Once a store may have the new
        price, the claim stays, for recover_expired_claims() to hand the recommendation to
        the merchant.
        """
        recommendation_id = recommendation.id
        old_price = checked_price = product.current_price
        store_called = False
        try:
            from services.pricing.ecommerce_push_service import EcommercePushService, record_stores_to_reconnect

            # The recommendation as the claim left it.
            await self.db.refresh(recommendation)
            old_price = await self._hold_price(product.id)
            if automatic and old_price != checked_price:
                raise ApprovalError(price_changed_refusal(checked_price, old_price), "REQUIRES_REVIEW")
            new_price = recommendation.recommended_price
            product.current_price = new_price
            product.updated_at = datetime.now(UTC)
            self.db.add(product)
            self.db.add(
                PriceHistory(
                    user_id=user_id,
                    product_id=product.id,
                    old_price=old_price,
                    new_price=new_price,
                    change_percent=_history_change_percent(old_price, new_price, recommendation.change_percent),
                    change_reason=ChangeReason.RECOMMENDATION_APPLIED.value,
                    recommendation_id=recommendation_id,
                )
            )
            # Written now, before any store has the new price: a row the database refuses
            # fails the apply here, not at the commit after the push.
            await self.db.flush()

            store_called = True  # from here on, a store may have the new price
            platform_result = await EcommercePushService(self.db).push_price(product)
        except Exception:
            # push_price() reports a store's failure in its result: what it raises comes
            # from this side, and the claim is given back.
            product.current_price = old_price
            await self._release_claim(recommendation_id, claimed_at, back_to_pending=back_to_pending)
            raise
        except GeneratorExit:
            product.current_price = old_price
            raise  # the coroutine is being closed: nothing can be awaited any more
        except BaseException:
            product.current_price = old_price
            if store_called:
                logger.error(
                    f"The apply of recommendation {recommendation_id} stopped while the store was being called: "
                    f"it stays claimed until recover_expired_claims() hands it back (after {APPLY_CLAIM_LEASE})"
                )
            else:
                await self._release_claim(recommendation_id, claimed_at, back_to_pending=back_to_pending)
            raise

        if not platform_result.get("success"):
            # CRITICAL: Revert price, roll back, give the claim back
            product.current_price = old_price
            self.db.add(product)
            await self._release_claim(recommendation_id, claimed_at, back_to_pending=back_to_pending)
            await record_stores_to_reconnect(self.db, platform_result)

            error_msg = platform_result.get("error") or "Unknown error pushing to platform"
            error_code = platform_result.get("error_code") or "PLATFORM_PUSH_FAILED"
            # Codes only, our own words: the message can hold the store's text (BUG-711). No other line says it of
            # a store paused, disconnected or deleted since its links were chosen, or of an unsupported platform.
            at_the_stores = dict.fromkeys(
                f"{detail['platform']}: {detail.get('error_code')}"
                for detail in platform_result.get("details") or []
                if not detail["success"]
            )
            why = " ".join((f"[{error_code}]", ", ".join(at_the_stores))).strip()
            logger.error(f"Price push failed for recommendation {recommendation_id}: {why}")
            raise ApprovalError(_push_failure_message(error_code, error_msg, platform_result), error_code)

        return old_price, new_price, platform_result

    async def _mark_applied(
        self,
        recommendation: PriceRecommendation,
        claimed_at: datetime,
        platform: str | None,
        *,
        reviewed: bool = False,
        reviewed_by: UUID | None = None,
    ) -> bool:
        """
        Mark the recommendation APPLIED, in the transaction that holds its new price and
        history row (not committed here): a conditional UPDATE, on this apply's own claim
        (status APPROVED or AUTO_APPROVED, applied_at = claimed_at). False when the
        recommendation no longer carries it (pricing-r3-8, round 2b: until then the write
        went by primary key whatever had happened since, a claim given back by
        recover_expired_claims() included).

        reviewed: this apply is the merchant's approval too (approve-and-apply), so reviewed_at
        is its time; their apply of an approved one keeps the approval's, if that has one.
        reviewed_by: the merchant who made this apply, stored when given; an automatic apply
        gives none, and the daily limit of automatic changes counts the applied recommendations
        without one (_check_daily_limit). It leaves no reviewed_at either, not even that of an
        approval whose price no store took (_claim); until 2026-12-23 it set one: the pricing
        screens call an applied recommendation with neither of the two automatic
        (frontend/lib/domain/recommendation-review.ts), and say nothing of the older ones.
        applied_to_platform is cut to its column's 50 characters (pricing-r3-1: a longer
        value failed the commit after the store had the new price).
        """
        now = datetime.now(UTC)
        values: dict[str, Any] = {
            "status": RecommendationStatus.APPLIED,
            "applied_at": now,
            "applied_to_platform": platform[:_APPLIED_TO_PLATFORM_MAX_LENGTH] if platform else None,
            "rejection_reason": None,  # an earlier failure note no longer applies
        }
        if reviewed_by is None:
            values["reviewed_at"] = None
        else:
            values["reviewed_by"] = reviewed_by
            values["reviewed_at"] = now if reviewed else func.coalesce(PriceRecommendation.reviewed_at, now)
        result = await self.db.execute(
            update(PriceRecommendation)
            .where(
                PriceRecommendation.id == recommendation.id,
                PriceRecommendation.status.in_(_APPROVED_STATUSES),
                PriceRecommendation.applied_at == claimed_at,
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        return result.rowcount == 1

    async def _complete_apply(
        self,
        recommendation: PriceRecommendation,
        user_id: UUID,
        claimed_at: datetime,
        push: dict,
        old_price: Decimal,
        new_price: Decimal,
        *,
        decision: str,
        back_to_pending: bool,
        reviewed: bool = False,
        reviewed_by: UUID | None = None,
    ) -> None:
        """
        After a successful push: mark the recommendation APPLIED (_mark_applied) and commit
        it with the new price and the history row, then send the price_update event and
        record the decision (`decision`, a MerchantDecision value) for the feedback loop.

        BUG-930: when that cannot be committed, the claim is given back (back_to_pending: as
        _release_claim takes it) and METADATA_FLUSH_FAILED is raised, unless the recommendation is
        APPLIED after all: only the answer to the commit was lost. The links' push data that `push`
        could not write is written after the commit, best effort (record_links_after_commit).

        If the recommendation was changed while its price was pushed (its claim given back,
        or taken by another apply), it is left as it is: the new price and its history row
        are committed anyway, since the store has the price, the event is sent, and
        APPLY_CONFLICT is raised.
        """
        from services.pricing.ecommerce_push_service import METADATA_FLUSH_FAILED, record_links_after_commit

        recommendation_id, product_id = recommendation.id, recommendation.product_id
        try:
            marked = await self._mark_applied(
                recommendation, claimed_at, push.get("platform"), reviewed=reviewed, reviewed_by=reviewed_by
            )
            # One commit: price + history row (+ status, when marked) together.
            await self.db.commit()
        except (SQLAlchemyError, OSError) as e:  # OSError: a connection lost below the driver
            logger.error(
                f"Recommendation {recommendation_id}: every store took the new price, but it could not be "
                f"committed ({type(e).__name__})"
            )
            await self._release_claim(recommendation_id, claimed_at, back_to_pending=back_to_pending)
            if not await self._is_applied(recommendation_id, product_id):
                raise ApprovalError(_push_failure_message(METADATA_FLUSH_FAILED, ""), METADATA_FLUSH_FAILED) from e
            marked = True

        if not await record_links_after_commit(self.db, push):
            await reload_after_failed_apply(self.db, recommendation_id, product_id)

        if not marked:
            logger.critical(
                f"Recommendation {recommendation_id} changed while its price was pushed: the store and the product "
                f"have the new price ({old_price} -> {new_price}), but the recommendation was not marked applied"
            )
            await emit_price_changed(product_id, user_id, old_price, new_price, recommendation_id=recommendation_id)
            raise ApprovalError(
                "The store has the new price, but this recommendation changed while it was being applied.",
                "APPLY_CONFLICT",
            )

        await self.db.refresh(recommendation)
        await emit_price_changed(product_id, user_id, old_price, new_price, recommendation_id=recommendation_id)
        await self._record_decision(
            recommendation_id=recommendation_id,
            user_id=user_id,
            merchant_decision=decision,
            actual_price_set=new_price,
            price_applied_in=push.get("applied_in"),
        )

    async def _is_applied(self, recommendation_id: UUID, product_id: UUID) -> bool:
        """Whether the recommendation is stored as APPLIED, read (with its product) after a failed
        commit. False when it cannot be read. Never raises an Exception."""
        await reload_after_failed_apply(self.db, recommendation_id, product_id)
        try:
            recommendation = await self.db.get(PriceRecommendation, recommendation_id, populate_existing=True)
            return recommendation is not None and recommendation.status == RecommendationStatus.APPLIED
        except Exception:
            return False

    async def _get_recommendation(self, recommendation_id: UUID, user_id: UUID) -> PriceRecommendation:
        """Get recommendation and verify ownership."""
        recommendation = await self.db.get(PriceRecommendation, recommendation_id)

        if not recommendation:
            raise ApprovalError("Recommendation not found", "NOT_FOUND")

        if recommendation.user_id != user_id:
            raise ApprovalError("Recommendation not found", "NOT_FOUND")

        return recommendation

    async def _get_user_settings(self, user_id: UUID) -> PricingSettings | None:
        """Get user's pricing settings, as stored now (not as this session loaded them before)."""
        stmt = (
            select(PricingSettings).where(PricingSettings.user_id == user_id).execution_options(populate_existing=True)
        )
        result = await self.db.execute(stmt)
        return result.scalars().first()

    async def _check_daily_limit(self, user_id: UUID) -> tuple[bool, str]:
        """
        Check if user has reached daily auto-change limit.

        Returns:
            tuple[bool, str]: (is_within_limit, message)

        FIX (2026-01-27): Previously returned False when no settings exist,
        which blocked ALL approvals. Now returns True (no limit) in that case.

        apply-b (2026-12-16, review F2): the limit (max_auto_changes_per_day) is on automatic
        applies, and only the automatic paths check it. It counts the recommendations applied
        today (UTC) without the merchant: those stored with no reviewed_by. Every apply the
        merchant makes stores their id there (the Approve button, POST ./apply); until now every
        applied recommendation was counted, the merchant's own approvals included. A
        recommendation the merchant approved and applied before this fix was deployed stores
        none, so it counts on the day of the deploy only.

        cross (2026-12-23): and the automatic applies in progress (AUTO_APPROVED, claimed), one
        that died until its claim is given back included: each may have changed its price in the
        store. An apply that failed has given its claim back, and does not count.
        """
        settings = await self._get_user_settings(user_id)

        # FIX: No settings means no limit configured - allow unlimited approvals
        if not settings:
            logger.debug(f"No pricing settings for user {user_id}, allowing unlimited approvals")
            return True, "OK"

        # If limit is 0 or negative, treat as unlimited
        if settings.max_auto_changes_per_day <= 0:
            return True, "OK"

        today_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)

        applied_today = and_(
            PriceRecommendation.status == RecommendationStatus.APPLIED,
            PriceRecommendation.applied_at >= today_start,
        )
        in_progress = and_(
            PriceRecommendation.status == RecommendationStatus.AUTO_APPROVED,
            PriceRecommendation.applied_at.is_not(None),
        )
        stmt = (
            select(func.count(PriceRecommendation.id))
            .where(PriceRecommendation.user_id == user_id)
            .where(or_(applied_today, in_progress))
            .where(PriceRecommendation.reviewed_by.is_(None))
        )
        result = await self.db.execute(stmt)
        count = result.scalar() or 0

        limit = settings.max_auto_changes_per_day

        if count >= limit:
            # Round 2b (pricing-r3-12): the pricing settings page has no field for this limit
            # (max_auto_changes_per_day), so the text no longer sends the merchant there. For
            # the logs: every automatic path leaves the recommendation alone (AUTOMATIC_REFUSALS).
            return False, f"Daily limit of automatic price changes reached ({count}/{limit} today)."

        return True, "OK"

    async def get_approval_stats(self, user_id: UUID, days: int = 30) -> dict:
        """
        Counts of the recommendations made for a user in the last `days`.

        auto_approval_ratio: of those that are decided (approved, applied or rejected), the share
        approved without the merchant, 0.0 to 1.0; 0.0 when none is decided. One that waits, or
        expired, is not decided.
        """
        since = datetime.now(UTC) - timedelta(days=days)

        # Total recommendations
        stmt_total = (
            select(func.count(PriceRecommendation.id))
            .where(PriceRecommendation.user_id == user_id)
            .where(PriceRecommendation.created_at >= since)
        )
        result = await self.db.execute(stmt_total)
        total = result.scalar() or 0

        # By status
        by_status: dict[str, int] = {}
        for status in RecommendationStatus:
            try:
                status_value = status.value if hasattr(status, "value") else str(status)
                stmt = (
                    select(func.count(PriceRecommendation.id))
                    .where(PriceRecommendation.user_id == user_id)
                    .where(PriceRecommendation.status == status)
                    .where(PriceRecommendation.created_at >= since)
                )
                result = await self.db.execute(stmt)
                count = result.scalar() or 0
                by_status[status_value] = count
            except Exception:
                continue

        # Average confidence of applied
        stmt_conf = (
            select(func.avg(PriceRecommendation.confidence_score))
            .where(PriceRecommendation.user_id == user_id)
            .where(PriceRecommendation.status == RecommendationStatus.APPLIED)
            .where(PriceRecommendation.created_at >= since)
        )
        result = await self.db.execute(stmt_conf)
        avg_confidence = result.scalar()
        avg_confidence_applied: float | None = float(avg_confidence) if avg_confidence else None

        # An automatic apply stores no reviewer and no time (_mark_applied). One with a time alone is
        # from before 2026-12-23, and nobody can tell who made it: it counts on neither side.
        stmt_unnamed = (
            select(func.count(PriceRecommendation.id))
            .where(PriceRecommendation.user_id == user_id)
            .where(PriceRecommendation.status == RecommendationStatus.APPLIED)
            .where(PriceRecommendation.created_at >= since)
            .where(PriceRecommendation.reviewed_by.is_(None))
        )
        unnamed = (await self.db.execute(stmt_unnamed)).scalar() or 0
        applied_automatically = (
            await self.db.execute(stmt_unnamed.where(PriceRecommendation.reviewed_at.is_(None)))
        ).scalar() or 0

        decided_statuses = (*_APPROVED_STATUSES, RecommendationStatus.APPLIED, RecommendationStatus.REJECTED)
        decided = sum(by_status.get(status.value, 0) for status in decided_statuses)
        decided -= unnamed - applied_automatically
        automatic = by_status.get(RecommendationStatus.AUTO_APPROVED.value, 0) + applied_automatically
        auto_approval_ratio = automatic / decided if decided > 0 else 0.0

        return {
            "total": total,
            "by_status": by_status,
            "avg_confidence_applied": avg_confidence_applied,
            "auto_approval_ratio": auto_approval_ratio,
        }

    # ──────────────────────────────────────────────
    # INTELLIGENCE ENVIRONMENT: FEEDBACK LOOP HOOK
    # ──────────────────────────────────────────────

    async def _record_decision(
        self,
        recommendation_id: UUID,
        user_id: UUID,
        merchant_decision: str,
        actual_price_set: Decimal | None = None,
        price_applied_in: dict | None = None,
    ) -> None:
        """
        Fire-and-forget: record merchant decision for the intelligence
        environment feedback loop. Failures are logged, never raised.

        Uses lazy import (same pattern as EcommercePushService) to
        avoid circular imports.
        """
        try:
            from services.pricing.outcome_service import OutcomeService

            outcome_svc = OutcomeService(self.db)
            await outcome_svc.record_merchant_decision(
                recommendation_id=recommendation_id,
                user_id=user_id,
                merchant_decision=merchant_decision,
                actual_price_set=actual_price_set,
                price_applied_in=price_applied_in,
            )
        except Exception as e:
            logger.warning(f"Failed to record outcome for recommendation {recommendation_id}: {type(e).__name__}")
