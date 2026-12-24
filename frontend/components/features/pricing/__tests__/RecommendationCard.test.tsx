// frontend/components/features/pricing/__tests__/RecommendationCard.test.tsx

/**
 * The review queue's card, with a recommendation shaped like the API's answer (fe-c, 2026-12-23).
 *
 * Review F3: the card read expires_at, which the API never sent (it sends valid_until), so every
 * pending card said "Expires N/A" and the expiring-soon colour never showed; formatRelativeTime,
 * which is for past times, would have said "Expires just now" for any date to come. The rule that
 * triggered the recommendation (triggered_rule_id) was not shown.
 *
 * Review F6: a price the automation applied looked like one the merchant approved. The API stores
 * the merchant as reviewed_by; an automatic apply stores nobody.
 *
 * The backend leaves a note on a recommendation it sent back to review (rejection_reason on a
 * pending one): the card, where the merchant decides, did not show it.
 *
 * BUG-907 (2026-12-24): nor did it say why the engine left a price to the merchant, and a pending
 * card had no way to the page that did.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { RecommendationCard } from '@/components/features/pricing/RecommendationCard';
import { apiRecommendation, type ApiRecommendation } from './recommendation-api';

const NOW = new Date('2026-12-23T12:00:00Z');
const SOON = 'text-orange-600';

function renderCard(fields: Partial<ApiRecommendation>) {
  render(<RecommendationCard recommendation={apiRecommendation(fields)} productName="Blue Mug" onApprove={vi.fn()} />);
}

/** The card's words on when the recommendation expires. */
const expiry = () => screen.getByText(/expire/i);

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(NOW);
});

afterEach(() => {
  vi.useRealTimers();
});

describe('when a pending recommendation expires', () => {
  it.each([
    ['in a few hours', '2026-12-23T17:00:00Z', 'Expires in about 5 hours', true],
    ['in some days', '2026-12-26T12:00:00Z', 'Expires in 3 days', false],
    ['already (the expiry task has not run yet)', '2026-12-23T10:00:00Z', 'Expired about 2 hours ago', true],
  ])('%s', (_when, valid_until, text, orange) => {
    renderCard({ valid_until });

    expect(expiry().textContent).toContain(text);
    expect(expiry().className.includes(SOON)).toBe(orange);
  });

  it.each([
    ['null', null],
    ['missing', undefined],
    ['empty', ''],
    ['not a date', 'garbage'],
  ])('reads as a sentence for a date that is %s, in the usual colour', (_label, valid_until) => {
    renderCard({ valid_until: valid_until as unknown as string });

    expect(expiry().textContent).toContain('Expires on an unknown date');
    expect(expiry().className).not.toContain(SOON);
  });

  it('is not said of a recommendation that was decided', () => {
    renderCard({ status: 'rejected', valid_until: '2026-12-23T17:00:00Z' });

    expect(screen.queryByText(/expire/i)).toBeNull();
  });
});

describe('the rule that triggered it', () => {
  it('is linked', () => {
    renderCard({ triggered_rule_id: 'rule-7' });

    expect(screen.getByRole('link', { name: /view rule/i }).getAttribute('href')).toBe('/pricing/rules/rule-7');
  });

  it('is not mentioned for a recommendation made without one', () => {
    renderCard({ triggered_rule_id: null });

    expect(screen.queryByText(/rule/i)).toBeNull();
  });
});

describe('the note of the backend on a recommendation it sent back to review', () => {
  const NOTE = 'The last apply did not finish. Review and approve it again.';

  it('shows where the merchant decides', () => {
    renderCard({ status: 'pending', rejection_reason: NOTE });

    expect(screen.getByText(NOTE)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Approve' })).toBeTruthy();
  });

  it('is not shown when there is none, nor for a recommendation that was decided', () => {
    renderCard({ status: 'pending', rejection_reason: null });
    renderCard({ status: 'rejected', rejection_reason: 'Too high for our customers' });

    expect(screen.queryByRole('note')).toBeNull();
  });
});

describe('why a pending recommendation waits for the merchant', () => {
  const FLAGGED = { manual_review_required: { source: 'market_volatility', combined: 0.183, threshold: 0.15 } };

  it('is said on the card', () => {
    renderCard({ factors: FLAGGED });

    expect(screen.getByText('Needs your review')).toBeTruthy();
    expect(screen.getByText('Volatile market: 18.3% (review from 15.0%)')).toBeTruthy();
  });

  it('is not said when there is no reason to give, nor once it is decided', () => {
    renderCard({});
    renderCard({ status: 'rejected', factors: FLAGGED });

    expect(screen.queryByText('Needs your review')).toBeNull();
  });
});

describe('the way to its own page', () => {
  it.each(['pending', 'applied'] as const)('is there for one that is %s', (status) => {
    const onView = vi.fn();
    render(<RecommendationCard recommendation={apiRecommendation({ status })} productName="Blue Mug" onView={onView} />);

    fireEvent.click(screen.getByRole('button', { name: 'View Details' }));

    expect(onView).toHaveBeenCalledWith('rec-1');
  });

  it('leaves Approve and Reject to a pending one', () => {
    const buttons = (status: 'pending' | 'applied') => {
      const { unmount } = render(
        <RecommendationCard
          recommendation={apiRecommendation({ status })}
          productName="Blue Mug"
          onApprove={vi.fn()}
          onReject={vi.fn()}
          onView={vi.fn()}
        />
      );
      const names = screen.getAllByRole('button').map((button) => button.textContent);
      unmount();
      return names;
    };

    expect(buttons('pending')).toEqual(['View Details', 'Reject', 'Approve']);
    expect(buttons('applied')).toEqual(['View Details']);
  });
});

describe('who decided', () => {
  it('says that a price was applied automatically when no merchant approved it', () => {
    renderCard({
      status: 'applied',
      reviewed_by: null,
      reviewed_at: null,
      applied_at: '2026-12-28T09:00:00Z',
      applied_to_platform: 'shopify',
    });

    expect(screen.getByText('Applied automatically')).toBeTruthy();
    expect(screen.queryByText(/approved by you/i)).toBeNull();
  });

  it('does not say who applied one of an older version, whenever that was: it stored only a time of review', () => {
    renderCard({
      status: 'applied',
      reviewed_by: null,
      reviewed_at: '2027-01-05T09:05:00Z',
      applied_at: '2027-01-05T09:05:00Z',
    });

    expect(screen.getByText('Applied')).toBeTruthy();
    expect(screen.queryByText(/automatically|by you/i)).toBeNull();
  });

  it('says that the merchant approved a price they approved', () => {
    renderCard({
      status: 'applied',
      reviewed_by: 'user-1',
      reviewed_at: '2026-12-23T09:00:00Z',
      applied_at: '2026-12-23T09:00:00Z',
      applied_to_platform: 'shopify',
    });

    expect(screen.getByText('Applied')).toBeTruthy();
    expect(screen.getByText('Approved by you')).toBeTruthy();
    expect(screen.queryByText(/automatically/i)).toBeNull();
  });

  it('says so of an approval whose price is not in the store yet, without calling it applied', () => {
    // applied_at on a recommendation that is not applied only marks an apply that is running.
    renderCard({ status: 'approved', reviewed_by: 'user-1', applied_at: '2026-12-23T11:59:00Z' });

    expect(screen.getByText('Approved by you')).toBeTruthy();
    expect(screen.queryByText(/applied/i)).toBeNull();
  });
});

describe("the API's Decimals, which come as text", () => {
  it('shows a price increase and a price cut as such', () => {
    renderCard({ change_percent: '5.00' });
    expect(screen.getByText('+5.0%').className).toContain('text-green-800');

    renderCard({ change_percent: '-12.50' });
    expect(screen.getByText('-12.5%').className).toContain('text-red-800');
  });

  it('shows the confidence and its band', () => {
    renderCard({ confidence_score: '0.72' });

    expect(screen.getByRole('meter').getAttribute('aria-label')).toBe('Confidence: 72% (Medium)');
  });
});
