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
    (see _push_failure_message); the answer is logged.
"""

import contextlib
import logging
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from sqlalchemy import or_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import func, select

from models.price_history import ChangeReason, PriceHistory
from models.price_recommendation import PriceRecommendation, RecommendationStatus
from models.pricing_rule import PricingRule
from models.pricing_settings import PricingSettings
from models.product import Product
from models.recommendation_outcome import MerchantDecision
from services.pricing.confidence_calculator import ConfidenceCalculator
from services.pricing.price_events import emit_price_changed, price_change_percent
from services.pricing.settings_service import SettingsService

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

_APPROVED_STATUSES = (RecommendationStatus.APPROVED, RecommendationStatus.AUTO_APPROVED)

# What the ApprovalError of a failed push says (round 2b fix pass). The push service's message
# is kept where it is a fixed text of its own (these codes). Any other message can carry the
# store's own answer or an exception's text ("Platform push failed: shopify: ..."), which
# process_auto_approvals() showed the merchant in its failure note and its failures list: it
# is logged, and the error says what the routes answer for the code
# (api/v1/routes/pricing/_helpers.py, ERROR_CODE_TO_MESSAGE).
_PUSH_FIXED_MESSAGE_CODES = frozenset(
    {"NO_ACTIVE_INTEGRATION_LINK", "VARIANT_PRICES_DIFFER", "METADATA_FLUSH_FAILED", "EXCEPTION"}
)
_PUSH_RECONNECT_MESSAGE = (
    "Your store refused ActualPrice's credentials. Reconnect your store in Settings → Integrations."
)
_PUSH_FAILED_MESSAGE = "Failed to update price in your store. Please try again."

# What process_auto_approvals() leaves alone without a failure note: the recommendation is
# the merchant's to review, another apply is applying it, it is no longer PENDING
# (applied, rejected or expired since the batch read it), or it was changed while this
# apply pushed its price (its new state, and its note, are another's).
_SKIPPED_WITHOUT_NOTE = ("REQUIRES_REVIEW", "APPLY_IN_PROGRESS", "INVALID_STATUS", "APPLY_CONFLICT")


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


def _push_failure_message(error_code: str, message: str) -> str:
    """What the ApprovalError of a failed push says: `message` (the push service's) for the
    codes in _PUSH_FIXED_MESSAGE_CODES, else a fixed text (the store's answer is logged)."""
    if error_code in _PUSH_FIXED_MESSAGE_CODES:
        return message
    if error_code == "CREDENTIALS_INVALID_RECONNECT_REQUIRED":
        return _PUSH_RECONNECT_MESSAGE
    return _PUSH_FAILED_MESSAGE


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


async def reload_after_failed_apply(db: AsyncSession, recommendation_id: UUID, product_id: UUID) -> None:
    """
    After a failed auto-apply: roll back what it left, then load the recommendation and its
    product again, so that the caller can go on reading its own objects.

    A failed push rolls the session back, which expires every instance loaded in it, and
    reading an attribute of an expired instance outside the session's own calls raises
    MissingGreenlet. An apply that raised instead may have left the new price pending (the
    next commit in the session would have written it) or a failed transaction. The callers
    commit the recommendation before they auto-apply it, so the rollback discards nothing
    of theirs. session.get() reloads an expired instance in place, so the caller's objects
    are current again. Never raises.
    """
    try:
        await db.rollback()
        await db.get(PriceRecommendation, recommendation_id)
        await db.get(Product, product_id)
    except Exception as e:
        logger.warning(f"Could not reload recommendation {recommendation_id} after a failed apply: {e!r}")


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
            self.db.add(recommendation)
            await self.db.commit()
            raise ApprovalError("This recommendation has expired. Please generate a new one.", "RECOMMENDATION_EXPIRED")

        recommendation.status = RecommendationStatus.AUTO_APPROVED if auto else RecommendationStatus.APPROVED
        recommendation.reviewed_by = user_id
        recommendation.reviewed_at = datetime.now(UTC)

        self.db.add(recommendation)
        await self.db.commit()
        await self.db.refresh(recommendation)

        return recommendation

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
        (_automatic_apply_refusal), then the daily limit of price changes
        (max_auto_changes_per_day), as on every other automatic path. Only a recommendation
        never claimed is applied (an expired claim is recover_expired_claims()'s). A
        recommendation refused before its claim (REQUIRES_REVIEW, DAILY_LIMIT_REACHED,
        OUT_OF_BOUNDS, PRODUCT_NOT_FOUND) or whose apply fails goes back to the merchant: an
        AUTO_APPROVED one to PENDING; a merchant's APPROVED one keeps its approval.

        Order: status -> product -> automatic checks and daily limit -> min/max bounds ->
        claim (committed, see _claim) -> new price + history row -> push to every linked
        store -> APPLIED, committed (see _complete_apply). A failed push reverts the price and
        gives the claim back.

        Round 2b fix pass: an automatic apply checks the daily limit (it applied past it); a
        refusal before the claim other than the automatic checks' (the bounds, the product)
        sends the recommendation back to the merchant too (it stayed AUTO_APPROVED, and the
        stuck-recommendation task tried it again every run); and a failed automatic apply of
        a merchant's APPROVED recommendation no longer takes its approval away.
        """
        recommendation = await self._get_recommendation(recommendation_id, user_id)

        if recommendation.status not in _APPROVED_STATUSES:
            raise self._status_error(recommendation, "apply")

        # Read now: the claim's commit expires the instance.
        back_to_pending = automatic and recommendation.status == RecommendationStatus.AUTO_APPROVED

        try:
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
        except ApprovalError:
            if automatic:
                await self._return_to_review(recommendation_id)
            raise

        claimed_at = await self._claim(recommendation_id, user_id, automatic=automatic, back_to_pending=back_to_pending)
        old_price, new_price, platform = await self._push_claimed_price(
            recommendation, product, user_id, claimed_at, back_to_pending=back_to_pending
        )

        # ── Intelligence Environment: the decision is recorded once the price is applied,
        # for feedback loop measurement at 7d/14d/30d windows.
        await self._complete_apply(
            recommendation,
            user_id,
            claimed_at,
            platform,
            old_price,
            new_price,
            decision=MerchantDecision.AUTO_APPLIED.value if automatic else MerchantDecision.ACCEPTED.value,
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
        automatic checks run first (_automatic_apply_refusal), and a recommendation they
        refuse stays PENDING, untouched (REQUIRES_REVIEW). False for the merchant's own
        Approve button (POST /recommendations/{id}/approve).

        Order: daily limit -> status and expiry -> product -> automatic checks -> min/max
        bounds -> claim (PENDING -> AUTO_APPROVED / APPROVED, committed, see _claim) -> new
        price + history row -> push to every linked store -> APPLIED, committed. A failed
        push reverts the price and gives the claim back: the recommendation is PENDING again.

        Called by:
          - self.process_auto_approvals()
          - _approval_endpoints.py (the merchant's "approve & apply" button, automatic=False)
          - recommendation_service.py (post-generation auto-apply)
          - competitor_fallback.py (fallback pricing auto-apply)
        """
        # Step 0: Check daily auto-approval limit FIRST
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

        # Step 3: New price and history row, then push to ALL active e-commerce platforms.
        # A failed push reverts the price, gives the claim back and raises.
        old_price, new_price, platform = await self._push_claimed_price(
            recommendation, product, user_id, claimed_at, back_to_pending=True
        )

        # Step 4: Mark as Applied ONLY after successful push, in one commit with the price and
        # its history row. Step 5: record the decision for the feedback loop: the merchant's
        # own Approve is "accepted" (pricing-r3-11: until 2026-12-11 "auto_applied").
        await self._complete_apply(
            recommendation,
            user_id,
            claimed_at,
            platform,
            old_price,
            new_price,
            decision=MerchantDecision.AUTO_APPLIED.value if automatic else MerchantDecision.ACCEPTED.value,
            reviewed=True,
            reviewed_by=None if automatic else user_id,
        )
        logger.info(
            f"Auto-approved and applied recommendation {recommendation_id}: ${old_price} -> ${new_price} on {platform}"
        )
        return recommendation

    async def process_auto_approvals(self, user_id: UUID) -> list[PriceRecommendation]:
        """
        Apply every PENDING recommendation of the user that may be applied without them.

        Each one goes through the automatic checks (_automatic_apply_refusal) on its product
        and the settings as stored now; those they refuse are left PENDING, untouched, for
        the merchant. The others are auto-approved and applied (auto_approve_and_apply).

        Failures are recorded on the recommendation's rejection_reason field so
        they surface in the UI.  The list of successfully applied recommendations
        is returned; callers can check self.last_auto_approval_failures for
        details on any that failed. Both carry the ApprovalError's message: for a failed
        push a fixed text (round 2b fix pass, see _push_failure_message), not the store's
        own answer, which POST /recommendations/process-auto-approvals returned.

        Returns:
            List of recommendations that were successfully auto-applied.

        A failed push rolls the session back (auto_approve_and_apply), which expires every
        instance loaded in it: the settings, the pending recommendations, and the caller's
        own objects. Until 2026-12-10 the loop read them afterwards (rec.id in the except
        branch), which raised MissingGreenlet: the batch ended at the first failed push, and
        the calling route answered 500. The loop now works from plain values read up front,
        and the recommendations it returns are loaded again at the end.
        """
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
        )
        result = await self.db.execute(stmt)
        pending = [(rec.id, rec.product_id) for rec in result.scalars().all()]

        if not pending:
            logger.info(f"No pending recommendations for user {user_id}")
            return []

        applied_ids: list[UUID] = []

        for rec_id, product_id in pending:
            try:
                if not await self._may_apply_automatically(rec_id):
                    continue
                await self.auto_approve_and_apply(rec_id, user_id)
                applied_ids.append(rec_id)
            except ApprovalError as e:
                if e.error_code in _SKIPPED_WITHOUT_NOTE:
                    logger.info(f"Auto-approval skipped {rec_id}: [{e.error_code}] {e.message}")
                    continue
                logger.warning(f"Auto-approval failed for {rec_id}: [{e.error_code}] {e.message}")
                await self._note_auto_approval_failure(rec_id, f"Auto-approval failed: {e.message}")
                self.last_auto_approval_failures.append(
                    {
                        "recommendation_id": str(rec_id),
                        "product_id": str(product_id),
                        "error_code": e.error_code,
                        "error": e.message,
                    }
                )
                continue
            except Exception as exc:
                # The exception's text can carry SQL and its parameters: logged, never returned.
                logger.exception(f"Unexpected error auto-approving {rec_id}")
                await self._note_auto_approval_failure(rec_id, f"Auto-approval error: {type(exc).__name__}")
                self.last_auto_approval_failures.append(
                    {
                        "recommendation_id": str(rec_id),
                        "product_id": str(product_id),
                        "error_code": "UNEXPECTED_ERROR",
                        "error": f"Unexpected error ({type(exc).__name__})",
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
        passing the automatic checks. auto_approve_and_apply() checks again; checking first
        keeps its earlier errors (the daily limit's) off the recommendations that were never
        to be applied automatically.
        """
        recommendation = await self.db.get(PriceRecommendation, recommendation_id)
        if recommendation is None or recommendation.status != RecommendationStatus.PENDING:
            return False
        product = await self._load_product(recommendation.product_id)
        refusal = await self._automatic_apply_refusal(recommendation, product)
        if refusal:
            logger.debug(f"Skipping {recommendation_id}: {refusal}")
            return False
        return True

    async def _note_auto_approval_failure(self, recommendation_id: UUID, reason: str) -> None:
        """
        Store why an auto-approval failed in the recommendation's rejection_reason, for the UI.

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
        try:
            await self.db.rollback()
            recommendation = await self.db.get(PriceRecommendation, recommendation_id)
            if recommendation is not None and recommendation.status == RecommendationStatus.PENDING:
                recommendation.rejection_reason = reason[:_REJECTION_REASON_MAX_LENGTH]
                self.db.add(recommendation)
                await self.db.commit()
        except Exception as e:
            logger.warning(f"Could not store the auto-approval failure of recommendation {recommendation_id}: {e!r}")
            with contextlib.suppress(Exception):
                await self.db.rollback()

    # ──────────────────────────────────────────────
    # CHECKS AND THE CLAIM (2026-12-11)
    # ──────────────────────────────────────────────

    async def _load_product(self, product_id: UUID) -> Product | None:
        """The product as the database holds it now, not as this session loaded it before."""
        return await self.db.get(Product, product_id, populate_existing=True)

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
            different one, which nobody checked;
          * SettingsService.check_requires_approval() with the change the apply would make
            from that price: auto-approval on, confidence, the increase and decrease limits,
            the high-value threshold and blackout hours;
          * (2026-12-11, round 2b) the recommendation has not expired, and does not carry
            CLAIM_RECOVERED_NOTE: an apply of it stopped once a store may have had the
            price, so only the merchant applies it again (recover_expired_claims);
          * (2026-12-11, round 2b, pricing-r3-5) the product's price is not volatile
            (_price_is_volatile): "High-volatility signals: flag for manual review — do not
            auto-apply" (CLAUDE.md).
        """
        if product is None:
            return "Product not found"
        if recommendation.rejection_reason == CLAIM_RECOVERED_NOTE:
            return "The last apply of this recommendation did not finish: only the merchant may apply it again"
        if _is_past(recommendation.valid_until):
            return "This recommendation has expired"
        if not product.auto_pricing_enabled:
            return "Auto-Pricing is off for this product"
        if product.current_price != recommendation.current_price:
            return (
                f"The product's price changed since this recommendation was made "
                f"({recommendation.current_price} then, {product.current_price} now)"
            )
        change = price_change_percent(product.current_price, recommendation.recommended_price)
        if change is None:
            return "The product has no current price to compare the recommended price with"
        settings = await self._get_user_settings(recommendation.user_id)
        confidence = _finite_decimal(recommendation.confidence_score) or Decimal("0")
        if SettingsService(self.db).check_requires_approval(product, change, confidence, settings):
            return "This change needs the merchant's approval under the pricing settings"
        if await self._price_is_volatile(product.id):
            return HIGH_VOLATILITY_REFUSAL
        return None

    async def _price_is_volatile(self, product_id: UUID) -> bool:
        """
        Whether the product's price is volatile now (pricing-r3-5): the confidence
        calculator's measure of price volatility, measured here because the confidence score
        stored with a recommendation does not carry it (the calculator is given no session
        when recommendations are generated, BUG-325). That is the coefficient of variation of
        the product's prices in PriceHistory over the last 14 days (fewer than 3 changes
        count as stable), at the calculator's own high-volatility threshold (15 %). Its
        market-stability score also weighs sentiment; the automatic checks take the price
        alone, which is what is about to change.
        """
        volatility = await ConfidenceCalculator(self.db)._calculate_price_volatility(product_id)
        return volatility >= ConfidenceCalculator.HIGH_VOLATILITY_THRESHOLD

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
        claim's time. None (apply_price): applied_at = the claim's time on an APPROVED or
        AUTO_APPROVED recommendation, unless another apply holds a live claim on it; for an
        automatic apply_price, only on one never claimed (round 2b: after a claim that
        expired the store may have the price already; recover_expired_claims() hands such a
        recommendation to the merchant). applied_at stays NULL until a recommendation is
        claimed; set on one that is not yet APPLIED, it marks the claim. back_to_pending: a
        claim given back here (see below) sets PENDING too, as one approve_as made always does.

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
            statement = statement.where(PriceRecommendation.status == RecommendationStatus.PENDING).values(
                status=approve_as, applied_at=claimed_at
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
        try:
            await self.db.rollback()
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
            logger.warning(f"Could not give back the claim on recommendation {recommendation_id}: {e!r}")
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
            logger.warning(f"Could not return recommendation {recommendation_id} to review: {e!r}")
            with contextlib.suppress(Exception):
                await self.db.rollback()

    async def _push_claimed_price(
        self,
        recommendation: PriceRecommendation,
        product: Product,
        user_id: UUID,
        claimed_at: datetime,
        *,
        back_to_pending: bool,
    ) -> tuple[Decimal, Decimal, str | None]:
        """
        Set the product's new price, write its PriceHistory row and push the price to every
        linked store, for a claimed recommendation. Returns (old price, new price, platform).

        Nothing is committed here. On a failed push (VARIANT_PRICES_DIFFER included: nothing
        was pushed), or an error before the stores answered, the price is reverted, the claim
        given back (_release_claim) and the error raised. A failed push's ApprovalError says
        what _push_failure_message() gives for its code (round 2b fix pass: the push's own
        message, which can carry the store's answer, is logged instead).

        pricing-r3-3 (round 2b): an apply stopped otherwise (asyncio.CancelledError, which
        is not an Exception, when Celery's soft time limit fires or the process shuts down)
        gives the claim back too while no store has been called, the refresh after the claim
        included (it ran outside this block until then). Once a store may have the new
        price, the claim stays, for recover_expired_claims() to hand the recommendation to
        the merchant.
        """
        recommendation_id = recommendation.id
        old_price = product.current_price
        store_called = False
        try:
            from services.pricing.ecommerce_push_service import EcommercePushService

            # The recommendation as the claim left it.
            await self.db.refresh(recommendation)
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

            error_msg = platform_result.get("error") or "Unknown error pushing to platform"
            error_code = platform_result.get("error_code") or "PLATFORM_PUSH_FAILED"
            logger.error(f"Price push failed for recommendation {recommendation_id}: [{error_code}] {error_msg}")
            raise ApprovalError(_push_failure_message(error_code, error_msg), error_code)

        return old_price, new_price, platform_result.get("platform")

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

        reviewed: set reviewed_at too (an approve-and-apply), and reviewed_by when given.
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
        if reviewed:
            values["reviewed_at"] = now
        if reviewed_by is not None:
            values["reviewed_by"] = reviewed_by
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
        platform: str | None,
        old_price: Decimal,
        new_price: Decimal,
        *,
        decision: str,
        reviewed: bool = False,
        reviewed_by: UUID | None = None,
    ) -> None:
        """
        After a successful push: mark the recommendation APPLIED (_mark_applied) and commit
        it with the new price and the history row, then send the price_update event and
        record the decision (`decision`, a MerchantDecision value) for the feedback loop.

        If the recommendation was changed while its price was pushed (its claim given back,
        or taken by another apply), it is left as it is: the new price and its history row
        are committed anyway, since the store has the price, the event is sent, and
        APPLY_CONFLICT is raised.
        """
        recommendation_id, product_id = recommendation.id, recommendation.product_id
        marked = await self._mark_applied(
            recommendation, claimed_at, platform, reviewed=reviewed, reviewed_by=reviewed_by
        )
        # One commit: price + history row (+ status, when marked) together.
        await self.db.commit()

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
        )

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

        stmt = (
            select(func.count(PriceRecommendation.id))
            .where(PriceRecommendation.user_id == user_id)
            .where(PriceRecommendation.status == RecommendationStatus.APPLIED)
            .where(PriceRecommendation.applied_at >= today_start)
        )
        result = await self.db.execute(stmt)
        count = result.scalar() or 0

        limit = settings.max_auto_changes_per_day

        if count >= limit:
            # Round 2b (pricing-r3-12): the pricing settings page has no field for this limit
            # (max_auto_changes_per_day), so the text no longer sends the merchant there.
            return False, f"Daily limit reached ({count}/{limit} price changes today). Try again tomorrow."

        return True, "OK"

    async def get_approval_stats(self, user_id: UUID, days: int = 30) -> dict:
        """Get approval statistics for a user."""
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

        # Auto vs manual ratio
        auto = by_status.get("AUTO_APPROVED", 0)
        manual = by_status.get("APPROVED", 0)
        auto_approval_ratio = float(auto) / float(auto + manual) if (auto + manual) > 0 else 0.0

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
            )
        except Exception as e:
            logger.warning(f"Failed to record outcome for recommendation {recommendation_id}: {e}")
