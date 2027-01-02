// frontend/components/features/dashboard/__tests__/PendingRecommendations.timestamps.test.tsx
//
// BUG-481: the dashboard's Pending Recommendations widget showed
// formatDistanceToNow(new Date(recommendation.created_at), { addSuffix: true }) for each one. A
// missing, empty or unparseable created_at threw RangeError "Invalid time value" (date-fns 4) and
// took the /dashboard page down; a null one showed "almost 57 years ago" (the 1970 epoch). Such a
// recommendation now reads "Date unknown" and the others still show.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import type { PriceRecommendation } from '@/types/pricing';
import { PendingRecommendations } from '../PendingRecommendations';

// The API can send created_at as anything whatever the type says, so the fixture allows it.
type RecommendationFromApi = Omit<PriceRecommendation, 'created_at'> & { created_at: unknown };

const NOW = new Date('2026-12-11T18:00:00Z');
const CREATED = '2026-12-10T09:30:00Z'; // a day and a half before NOW

function recommendationWith(createdAt: unknown, id = 'rec-1'): PriceRecommendation {
  const fromApi: RecommendationFromApi = {
    id,
    user_id: 'user-1',
    product_id: 'prod-1',
    triggered_rule_id: null,
    current_price: '20.00',
    recommended_price: '22.00',
    currency: null,
    change_percent: '10.00',
    confidence_score: '0.8',
    reasoning: 'Competitors raised their prices',
    factors: {},
    status: 'pending',
    requires_approval: true,
    reviewed_by: null,
    reviewed_at: null,
    rejection_reason: null,
    applied_at: null,
    applied_to_platform: null,
    valid_until: '2026-12-12T09:30:00Z',
    created_at: createdAt,
  };
  // The widget's prop type promises a string created_at; the API response does not.
  return fromApi as PriceRecommendation;
}

/** The row (a link to the recommendation's page) for `id`. */
function rowFor(id: string): HTMLElement {
  const row = screen
    .getAllByRole('link')
    .find((link) => link.getAttribute('href') === `/pricing/recommendations/${id}`);
  if (!row) throw new Error(`no row for ${id}`);
  return row;
}

describe('PendingRecommendations created_at (BUG-481)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(NOW);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it.each([
    ['null', null],
    ['missing', undefined],
    ['an empty string', ''],
    ['not a date', 'garbage'],
    ['an ISO string with out-of-range fields', '2026-13-45T99:00:00Z'],
  ])('shows "Date unknown" when created_at is %s, and the others still show', (_case, createdAt) => {
    render(
      <PendingRecommendations
        recommendations={[recommendationWith(createdAt, 'rec-bad'), recommendationWith(CREATED, 'rec-good')]}
      />
    );

    const bad = rowFor('rec-bad');
    within(bad).getByText('$22.00');
    within(bad).getByText('+10.0%');
    within(bad).getByText('Date unknown');
    expect(within(bad).queryByText(/ago$/)).toBeNull();
    within(rowFor('rec-good')).getByText('1 day ago');
  });

  it('shows how long ago a valid created_at was', () => {
    render(<PendingRecommendations recommendations={[recommendationWith('2026-12-11T15:00:00Z')]} />);

    within(rowFor('rec-1')).getByText('about 3 hours ago');
    expect(screen.queryByText('Date unknown')).toBeNull();
  });
});
