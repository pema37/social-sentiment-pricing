// frontend/app/(dashboard)/pricing/recommendations/[id]/__tests__/recommendation-page.test.tsx

/**
 * The recommendation detail page, with a recommendation shaped like the API's answer (fe-c,
 * 2026-12-23).
 *
 * Review F4: Contributing Factors multiplied every number between -1 and 1 by 100 and called it a
 * percentage. The price impacts are percentages already (+0.5% read "50.0%"), and those of a
 * recommendation made from a competitor's price alone are dollars.
 *
 * Review F6: a price the automation applied read "Applied", as if the merchant had approved it.
 *
 * The note of the backend on a recommendation it sent back to review was only in the Timeline, as
 * a "Rejection Reason", not next to the Approve button.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import type { PriceRecommendation } from '@/types';
import {
  apiRecommendation,
  type ApiRecommendation,
} from '@/components/features/pricing/__tests__/recommendation-api';

const mocks = vi.hoisted(() => ({
  recommendation: null as PriceRecommendation | null,
  product: { data: undefined, isError: false } as { data?: { name: string }; isError: boolean },
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
  useParams: () => ({ id: 'rec-1' }),
}));

vi.mock('@/lib/hooks/use-pricing', () => ({
  useRecommendation: () => ({ data: mocks.recommendation, isLoading: false, isError: false, refetch: vi.fn() }),
  useApproveRecommendation: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useRejectRecommendation: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock('@/lib/hooks/use-products', () => ({
  useProduct: () => mocks.product,
}));

import RecommendationDetailPage from '@/app/(dashboard)/pricing/recommendations/[id]/page';

function showPage(fields: Partial<ApiRecommendation>) {
  mocks.recommendation = apiRecommendation(fields);
  render(<RecommendationDetailPage />);
}

/** The card with the heading `name`. */
function card(name: string) {
  return within(screen.getByRole('heading', { name }).parentElement as HTMLElement);
}

/** The value beside `label` in Contributing Factors. */
const factor = (label: string) => card('Contributing Factors').getByText(label).nextElementSibling?.textContent;

beforeEach(() => {
  mocks.product = { data: undefined, isError: false };
});

describe('Contributing Factors', () => {
  it('shows a price impact, which is a percentage already, as it is', () => {
    showPage({ factors: { price_impacts: { sentiment: 0.5, volume: -0.25, viral: 5 } } });

    expect(factor('Sentiment')).toBe('+0.5%');
    expect(factor('Mention volume')).toBe('-0.3%');
    expect(factor('Viral content')).toBe('+5.0%');
    expect(screen.queryByText(/50\.0%/)).toBeNull();
  });

  it("shows the impact of a competitor's price in dollars when nothing else made the price", () => {
    showPage({
      factors: {
        match_details: { rule_type: 'competitor_fallback', competitor_price: 24.24, price_diff_pct: 3.09 },
        price_impacts: { competitor: -0.75 },
        data_source: 'competitor_only',
      },
    });

    expect(factor('Competitor')).toBe('-$0.75');
  });

  it('says so when there is nothing to show', () => {
    showPage({ factors: {} });

    expect(screen.getByText('No detailed factors available.')).toBeTruthy();
  });
});

describe('the status', () => {
  it('says that a price was applied automatically when no merchant approved it', () => {
    showPage({ status: 'applied', reviewed_by: null, applied_at: '2026-12-28T18:00:00Z' });

    // The badge at the top, and the Timeline's row.
    expect(screen.getAllByText('Applied automatically')).toHaveLength(2);
  });

  it('says that the merchant approved a price they approved', () => {
    showPage({
      status: 'applied',
      reviewed_by: 'user-1',
      reviewed_at: '2026-12-20T18:00:00Z',
      applied_at: '2026-12-21T18:00:00Z',
    });

    expect(screen.getAllByText('Applied')).toHaveLength(2);
    expect(screen.getAllByText('Approved by you')).toHaveLength(2);
    expect(screen.queryByText(/automatically/i)).toBeNull();
  });
});

describe('when the recommendation was created', () => {
  it.each([
    ['null', null],
    ['not a date', 'garbage'],
  ])('reads as a sentence for a date that is %s', (_label, created_at) => {
    showPage({ created_at: created_at as unknown as string });

    expect(screen.getByText('Created on an unknown date')).toBeTruthy();
  });
});

describe('a recommendation that waits for the merchant', () => {
  it('shows the note the backend left on it next to the Approve button', () => {
    const note = 'The last apply did not finish. Review and approve it again.';
    showPage({ status: 'pending', rejection_reason: note });

    const action = card('Pending Action Required');
    expect(action.getByText(note)).toBeTruthy();
    expect(action.getByRole('button', { name: 'Approve' })).toBeTruthy();
  });
});

describe('the product name', () => {
  it('does not keep loading for a product that could not be loaded', () => {
    mocks.product = { data: undefined, isError: true };
    showPage({});

    expect(screen.getByText('Product name unavailable')).toBeTruthy();
    expect(screen.queryByText('Loading...')).toBeNull();
  });
});
