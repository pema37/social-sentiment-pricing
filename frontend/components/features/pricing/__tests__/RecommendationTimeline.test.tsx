// frontend/components/features/pricing/__tests__/RecommendationTimeline.test.tsx

/**
 * The detail page's Timeline, with a recommendation shaped like the API's answer (fe-c,
 * 2026-12-23).
 *
 * Docs pass F12 / review F3: it read rule_id and expires_at, which the API never sent, so the rule
 * link never showed and the expiry date read "N/A". The API sends triggered_rule_id and valid_until.
 *
 * Review F6: it labelled every reviewed_at "Reviewed", also when the automation applied the price
 * (until 2026-12-23 an automatic apply set reviewed_at too, but no reviewed_by).
 *
 * The note the backend leaves on a recommendation it sent back to review was called "Rejection
 * Reason", although nobody rejected it.
 */

import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { RecommendationTimeline } from '@/components/features/pricing/RecommendationTimeline';
import { apiRecommendation, type ApiRecommendation } from './recommendation-api';

const REVIEWED = '2026-12-27T18:00:00Z';
const APPLIED = '2026-12-28T18:00:00Z';

function renderTimeline(fields: Partial<ApiRecommendation>) {
  const onViewRule = vi.fn();
  render(<RecommendationTimeline recommendation={apiRecommendation(fields)} onViewRule={onViewRule} />);
  return onViewRule;
}

/** The value on the row called `label` (null when there is no such row). */
function row(label: string): string | null {
  return screen.queryByText(label)?.nextElementSibling?.textContent ?? null;
}

describe('RecommendationTimeline', () => {
  it('shows when the recommendation expires', () => {
    renderTimeline({ valid_until: '2026-12-24T18:00:00Z' });

    expect(row('Expires')).toBe('Dec 24, 2026');
  });

  it('opens the rule that triggered it', () => {
    const onViewRule = renderTimeline({ triggered_rule_id: 'rule-7' });

    fireEvent.click(screen.getByRole('button', { name: 'View Rule' }));

    expect(onViewRule).toHaveBeenCalledWith('rule-7');
  });

  it('has no rule for a recommendation made without one', () => {
    renderTimeline({ triggered_rule_id: null });

    expect(screen.queryByText('Triggered by Rule')).toBeNull();
  });

  it('says that the automation applied a price nobody approved, not that it was reviewed', () => {
    renderTimeline({ status: 'applied', reviewed_by: null, reviewed_at: null, applied_at: APPLIED });

    expect(row('Applied automatically')).toBe('Dec 28, 2026');
    expect(screen.queryByText('Reviewed')).toBeNull();
    expect(screen.queryByText('Approved by you')).toBeNull();
  });

  it("shows the merchant's approval as the merchant's, and when the price was applied", () => {
    renderTimeline({ status: 'applied', reviewed_by: 'user-1', reviewed_at: REVIEWED, applied_at: APPLIED });

    expect(row('Approved by you')).toBe('Dec 27, 2026');
    expect(row('Applied')).toBe('Dec 28, 2026');
    expect(screen.queryByText('Applied automatically')).toBeNull();
  });

  it("shows the merchant's rejection as the merchant's, with the reason", () => {
    renderTimeline({
      status: 'rejected',
      reviewed_by: 'user-1',
      reviewed_at: REVIEWED,
      rejection_reason: 'Too high for our customers',
    });

    expect(row('Rejected by you')).toBe('Dec 27, 2026');
    expect(row('Rejection Reason')).toBe('Too high for our customers');
  });

  it.each(['pending', 'approved', 'auto_approved', 'rejected', 'expired'] as const)(
    'does not call a recommendation that is %s applied, whatever applied_at says',
    (status) => {
      renderTimeline({ status, reviewed_by: 'user-1', applied_at: APPLIED });

      expect(screen.queryByText(/^applied/i)).toBeNull();
    }
  );

  it('does not call the note on a recommendation that is back in review a rejection', () => {
    renderTimeline({
      status: 'pending',
      rejection_reason: 'The last apply did not finish. Review and approve it again.',
    });

    expect(row('Last apply attempt')).toBe('The last apply did not finish. Review and approve it again.');
    expect(screen.queryByText('Rejection Reason')).toBeNull();
  });
});
