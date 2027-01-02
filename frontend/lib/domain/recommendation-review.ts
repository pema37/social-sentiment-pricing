// frontend/lib/domain/recommendation-review.ts

/**
 * What a recommendation's status, reviewer and dates say to the merchant. Pure functions.
 *
 * Who decided (review F6, 2026-12-23): the backend stores the merchant as reviewed_by, and the time
 * as reviewed_at, when the merchant approves, applies or rejects a recommendation; an automatic apply
 * leaves neither (approval_service.py _mark_applied). From 2026-02-21 on an apply stored a time and
 * nobody: the merchant's own until 2026-12-16, an automatic one until 2026-12-23. Before that, an
 * automatic apply stored the merchant too.
 *
 * Whether the price is applied is the status's word alone: applied_at is also set while an apply
 * runs.
 */

import { formatCurrency } from '@/lib/utils';
import type { PriceRecommendation, PricingSettings } from '@/types';
import { formatTimeAgo, parseTimestamp } from './dates';
import { RECOMMENDATION_STATUS_LABELS } from './pricing';
import { manualReviewRows } from './recommendation-factors';

type Decision = Pick<PriceRecommendation, 'status' | 'reviewed_by' | 'reviewed_at'>;

const DAY_MS = 24 * 60 * 60 * 1000;

/**
 * A price applied before this day may name the merchant although the automation applied it: the code
 * did that until 2026-02-21 (2fb0083). Later versions named nobody until 2026-12-16, so no approval
 * by the merchant is hidden, whenever they were deployed. The date never needs to change.
 */
const REVIEWER_OF_AN_APPLY_IS_SURE_FROM = Date.UTC(2026, 11, 1);

/** The automation applied the price: no merchant approved it. False for one that is too old to tell. */
export function wasAppliedAutomatically({ status, reviewed_by, reviewed_at }: Decision): boolean {
  return status === 'applied' && !reviewed_by && !reviewed_at;
}

/**
 * The merchant's decision; null when there is none, when it no longer stands (back in review, expired),
 * or when nobody can tell any more who applied the price.
 */
export function merchantDecision({ status, reviewed_by, reviewed_at }: Decision): string | null {
  if (!reviewed_by) return null;
  if (status === 'applied') {
    const reviewed = parseTimestamp(reviewed_at);
    return reviewed && reviewed.getTime() < REVIEWER_OF_AN_APPLY_IS_SURE_FROM ? null : 'Approved by you';
  }
  if (status === 'approved') return 'Approved by you';
  return status === 'rejected' ? 'Rejected by you' : null;
}

/** The status, and who decided. Just "Applied" when the merchant approved it (merchantDecision says so), or nobody knows. */
export function recommendationStatusLabel(recommendation: Decision): string {
  const { status } = recommendation;
  if (wasAppliedAutomatically(recommendation)) return 'Applied automatically';
  const decision = status === 'applied' ? null : merchantDecision(recommendation);
  return decision ?? RECOMMENDATION_STATUS_LABELS[status] ?? status;
}

/**
 * Why the last apply of a pending recommendation failed, as the backend noted it when it sent the
 * recommendation back to review; null without a note. On a rejected one, rejection_reason is the
 * merchant's own reason.
 */
export function applyNoteOf({
  status,
  rejection_reason,
}: Pick<PriceRecommendation, 'status' | 'rejection_reason'>): string | null {
  return status === 'pending' && rejection_reason?.trim() ? rejection_reason : null;
}

/** What the automation needs to know of the merchant's settings. The API sends the numbers as text. */
export type AutomationSettings = Pick<
  PricingSettings,
  | 'auto_approve_enabled'
  | 'auto_approve_min_confidence'
  | 'auto_approve_max_increase'
  | 'auto_approve_max_decrease'
  | 'require_approval_above_price'
>;

/**
 * Which of the merchant's own limits keep a price from being applied automatically: the comparisons
 * of check_requires_approval (backend/services/pricing/settings_service.py) with the settings as
 * they are now. Its blackout hours are left out: they are about the time the price was made.
 */
function limitsPassed(
  { confidence_score, change_percent, current_price, currency }: PriceRecommendation,
  settings: AutomationSettings
): string[] {
  const change = Number(change_percent);
  const minimum = Number(settings.auto_approve_min_confidence);
  const increase = Number(settings.auto_approve_max_increase);
  const decrease = Number(settings.auto_approve_max_decrease);
  const price = Number(settings.require_approval_above_price ?? 0);
  const limit = (name: string, value: string) => `${name} your limit for automatic changes (${value})`;

  return [
    Number(confidence_score) < minimum &&
      `Confidence below your minimum for automatic changes (${Number((minimum * 100).toFixed(1))}%)`,
    change > 0 && change > increase && limit('Increase above', `${increase}%`),
    change < 0 && -change > decrease && limit('Decrease above', `${decrease}%`),
    price > 0 && Number(current_price) > price && limit('Current price above', formatCurrency(price, currency)),
  ].filter((text): text is string => typeof text === 'string');
}

/** The product's own switch: off for a new product, and nothing is applied automatically without it. */
export const AUTO_PRICING_IS_OFF = 'Auto-Pricing is off for this product';

/**
 * Why a pending recommendation waits for the merchant: with automatic approval on, that its product
 * is left out of it (`autoPricing` false; undefined when that is not known), then what the engine
 * flagged, then the merchant's own limits it passes. Empty when it is not pending, or when none of
 * them says anything (automatic approval is off; or the day's changes are used up, the product's
 * price changed a short while ago, or these are the blackout hours).
 */
export function reasonsForReview(
  recommendation: PriceRecommendation,
  settings?: AutomationSettings,
  autoPricing?: boolean
): string[] {
  if (recommendation.status !== 'pending') return [];
  return [
    ...(settings?.auto_approve_enabled && autoPricing === false ? [AUTO_PRICING_IS_OFF] : []),
    ...manualReviewRows(recommendation.factors).map(({ label, value }) => `${label}: ${value}`),
    ...(settings?.auto_approve_enabled ? limitsPassed(recommendation, settings) : []),
  ];
}

/** "Expires in about 5 hours", "Expired about 2 hours ago", or "Expires on an unknown date". */
export function expiryText(validUntil: unknown): string {
  const date = parseTimestamp(validUntil);
  const expired = date !== null && date.getTime() <= Date.now();
  return `${expired ? 'Expired' : 'Expires'} ${formatTimeAgo(date, 'on an unknown date')}`;
}

/** It expires within a day, or has expired already. An unreadable date is not soon. */
export function expiresSoon(validUntil: unknown): boolean {
  const date = parseTimestamp(validUntil);
  return date !== null && date.getTime() - Date.now() < DAY_MS;
}
