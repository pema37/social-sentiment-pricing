// frontend/lib/domain/__tests__/recommendation-review.test.ts

/**
 * What a recommendation's status, reviewer and dates say (fe-c, 2026-12-23).
 *
 * Review F6: the backend stores the merchant as reviewed_by, and when, when the merchant applies,
 * approves or rejects a recommendation. An automatic apply stores neither (approval_service.py
 * _mark_applied). From 2026-02-21 to 2026-12-23 both stored the time alone, and before that an
 * automatic apply stored the merchant too.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import {
  applyNoteOf,
  expiresSoon,
  expiryText,
  merchantDecision,
  reasonsForReview,
  recommendationStatusLabel,
  wasAppliedAutomatically,
  type AutomationSettings,
} from '@/lib/domain/recommendation-review';
import { apiRecommendation, type ApiRecommendation } from '@/components/features/pricing/__tests__/recommendation-api';
import type { RecommendationStatus } from '@/types';

const MERCHANT = 'user-1';
const REVIEWED = '2026-12-28T09:00:00Z';

const decided = (
  status: RecommendationStatus,
  reviewed_by: string | null,
  reviewed_at: string | null = reviewed_by && REVIEWED
) => ({ status, reviewed_by, reviewed_at });

describe('wasAppliedAutomatically', () => {
  it('is an applied recommendation that no merchant reviewed', () => {
    expect(wasAppliedAutomatically(decided('applied', null))).toBe(true);
    expect(wasAppliedAutomatically(decided('applied', MERCHANT))).toBe(false);
  });

  it.each(['pending', 'approved', 'auto_approved', 'rejected', 'expired'] as const)(
    'is never one that is %s: its price is not applied',
    (status) => {
      expect(wasAppliedAutomatically(decided(status, null))).toBe(false);
    }
  );

  it('is not claimed of a price with a time of review and nobody: the merchant may have approved it', () => {
    const recommendation = decided('applied', null, '2026-12-11T09:05:00Z');

    expect(wasAppliedAutomatically(recommendation)).toBe(false);
    expect(recommendationStatusLabel(recommendation)).toBe('Applied');
    expect(merchantDecision(recommendation)).toBeNull();
  });
});

describe('a price from the time when an automatic apply stored the merchant too', () => {
  const OLD = '2026-02-18T09:05:00Z';

  it('reads "Applied" and names nobody: it may have been the automation', () => {
    const recommendation = decided('applied', MERCHANT, OLD);

    expect(merchantDecision(recommendation)).toBeNull();
    expect(wasAppliedAutomatically(recommendation)).toBe(false);
    expect(recommendationStatusLabel(recommendation)).toBe('Applied');
  });

  it.each([
    ['approved', 'Approved by you'],
    ['rejected', 'Rejected by you'],
  ] as const)('one that is %s was always the merchant\'s decision: %s', (status, label) => {
    expect(merchantDecision(decided(status, MERCHANT, OLD))).toBe(label);
  });
});

describe('recommendationStatusLabel', () => {
  it.each([
    ['pending', null, 'Pending Review'],
    ['auto_approved', null, 'Auto-Approved'],
    ['approved', MERCHANT, 'Approved by you'],
    ['approved', null, 'Approved'], // its apply is running: the merchant is stored when it is done
    ['applied', MERCHANT, 'Applied'],
    ['applied', null, 'Applied automatically'],
    ['rejected', MERCHANT, 'Rejected by you'],
    ['expired', null, 'Expired'],
  ] as const)('%s, reviewed by %j: %s', (status, reviewed_by, label) => {
    expect(recommendationStatusLabel(decided(status, reviewed_by))).toBe(label);
  });

  it('shows a status it does not know as the API sends it', () => {
    const status = 'on_hold' as unknown as RecommendationStatus;
    expect(recommendationStatusLabel(decided(status, null))).toBe('on_hold');
  });
});

describe('merchantDecision', () => {
  it.each([
    ['approved', MERCHANT, 'Approved by you'],
    ['applied', MERCHANT, 'Approved by you'],
    ['rejected', MERCHANT, 'Rejected by you'],
    // Nobody reviewed it: the status says that the automation applied it.
    ['applied', null, null],
    // Back in review, or expired, after an earlier approval that did not go through.
    ['pending', MERCHANT, null],
    ['expired', MERCHANT, null],
    ['pending', null, null],
    ['auto_approved', null, null],
  ] as const)('%s, reviewed by %j: %j', (status, reviewed_by, label) => {
    expect(merchantDecision(decided(status, reviewed_by))).toBe(label);
  });
});

describe('applyNoteOf', () => {
  const NOTE = 'The last apply did not finish. Review and approve it again.';

  it('is the note of the backend on a recommendation that is back in review', () => {
    expect(applyNoteOf({ status: 'pending', rejection_reason: NOTE })).toBe(NOTE);
  });

  it.each([
    ['there is none', 'pending', null],
    ['it is blank', 'pending', '  '],
    ["the merchant rejected it, so the reason is the merchant's own", 'rejected', 'Too high'],
  ] as const)('is null when %s', (_label, status, rejection_reason) => {
    expect(applyNoteOf({ status, rejection_reason })).toBeNull();
  });
});

describe('why a pending recommendation waits for the merchant (BUG-906, BUG-907)', () => {
  // As the API sends them: every Decimal is text.
  const settings = (fields: object = {}) =>
    ({
      auto_approve_enabled: true,
      auto_approve_min_confidence: '0.70',
      auto_approve_max_increase: '5.00',
      auto_approve_max_decrease: '10.00',
      require_approval_above_price: null,
      ...fields,
    }) as unknown as AutomationSettings;
  /** One that passes each of the limits above. */
  const waiting = (fields: Partial<ApiRecommendation> = {}) =>
    apiRecommendation({ confidence_score: '0.70', change_percent: '5.00', current_price: '24.99', ...fields });

  it('names each limit of the merchant that it passes', () => {
    expect(reasonsForReview(waiting({ confidence_score: '0.69' }), settings())).toEqual([
      'Confidence below your minimum for automatic changes (70%)',
    ]);
    expect(reasonsForReview(waiting({ change_percent: '5.01' }), settings())).toEqual([
      'Increase above your limit for automatic changes (5%)',
    ]);
    expect(reasonsForReview(waiting({ change_percent: '-10.01' }), settings())).toEqual([
      'Decrease above your limit for automatic changes (10%)',
    ]);
    expect(reasonsForReview(waiting(), settings({ require_approval_above_price: '20.00' }))).toEqual([
      'Current price above your limit for automatic changes ($20.00)',
    ]);
    expect(reasonsForReview(waiting({ currency: 'EUR' }), settings({ require_approval_above_price: '20.00' }))).toEqual([
      'Current price above your limit for automatic changes (€20.00)',
    ]);
    expect(
      reasonsForReview(waiting({ confidence_score: '0.7049' }), settings({ auto_approve_min_confidence: '0.705' }))
    ).toEqual(['Confidence below your minimum for automatic changes (70.5%)']);
  });

  it('says nothing for one that is just within them', () => {
    expect(reasonsForReview(waiting(), settings())).toEqual([]);
    expect(reasonsForReview(waiting({ change_percent: '-10.00' }), settings())).toEqual([]);
    expect(reasonsForReview(waiting(), settings({ require_approval_above_price: '24.99' }))).toEqual([]);
  });

  it("shows what the engine flagged first, and that whatever the merchant's settings", () => {
    const flagged = waiting({
      confidence_score: '0.5',
      factors: { manual_review_required: { source: 'market_volatility', combined: 0.183, threshold: 0.15 } },
    });
    const volatile = 'Volatile market: 18.3% (review from 15.0%)';

    expect(reasonsForReview(flagged, settings())).toEqual([
      volatile,
      'Confidence below your minimum for automatic changes (70%)',
    ]);
    expect(reasonsForReview(flagged, settings({ auto_approve_enabled: false }))).toEqual([volatile]);
    expect(reasonsForReview(flagged, undefined)).toEqual([volatile]);
  });

  it('says that automatic changes took the price as far as they may, whatever the settings', () => {
    const flag = {
      source: 'total_change_exceeded',
      change_percent: 23.53,
      max_change_percent: 20,
      reference_price: 34,
      days: 30,
    };
    const flagged = waiting({ factors: { manual_review_required: flag } });

    expect(reasonsForReview(flagged, settings())).toEqual(['Total change in 30 days: +23.5% from $34.00 (limit 20.0%)']);
  });

  it.each(['approved', 'applied', 'rejected', 'expired'] as const)('gives no reason for one that is %s', (status) => {
    const decided = waiting({ status, confidence_score: '0.1', factors: { manual_review_required: true } });

    expect(reasonsForReview(decided, settings())).toEqual([]);
  });

  it('says first that Auto-Pricing is off for the product, while automatic approval is on', () => {
    const off = 'Auto-Pricing is off for this product';
    const waits = waiting({ confidence_score: '0.69' });

    expect(reasonsForReview(waiting(), settings(), false)).toEqual([off]);
    expect(reasonsForReview(waits, settings(), false)).toEqual([
      off,
      'Confidence below your minimum for automatic changes (70%)',
    ]);
    expect(reasonsForReview(waiting(), settings({ auto_approve_enabled: false }), false)).toEqual([]);
    expect(reasonsForReview(waiting(), undefined, false)).toEqual([]);
    expect(reasonsForReview(waiting(), settings(), true)).toEqual([]);
    expect(reasonsForReview(waiting(), settings(), undefined)).toEqual([]); // the product is not loaded
    expect(reasonsForReview(waiting({ status: 'applied' }), settings(), false)).toEqual([]);
  });

  it('gives no limit it cannot read', () => {
    const unreadable = settings({ auto_approve_min_confidence: undefined, auto_approve_max_increase: 'x' });

    expect(reasonsForReview(waiting({ confidence_score: '0.1', change_percent: '50' }), unreadable)).toEqual([]);
  });
});

describe('when a recommendation expires', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date('2026-12-23T12:00:00Z'));
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it.each([
    ['2026-12-23T17:00:00Z', 'Expires in about 5 hours', true],
    ['2026-12-24T11:59:00Z', 'Expires in about 24 hours', true],
    ['2026-12-24T12:01:00Z', 'Expires in 1 day', false],
    ['2026-12-23T10:00:00Z', 'Expired about 2 hours ago', true],
  ])('%s: %s, soon: %s', (validUntil, text, soon) => {
    expect(expiryText(validUntil)).toBe(text);
    expect(expiresSoon(validUntil)).toBe(soon);
  });

  it.each([null, undefined, '', 'garbage'])('%j is an unknown date, and not soon', (validUntil) => {
    expect(expiryText(validUntil)).toBe('Expires on an unknown date');
    expect(expiresSoon(validUntil)).toBe(false);
  });
});
