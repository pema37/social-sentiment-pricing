// frontend/app/(dashboard)/pricing/recommendations/[id]/__tests__/recommendation-timeline.test.tsx

/**
 * pricing OQ8: the recommendation detail page's Timeline showed "Applied <date>" whenever
 * applied_at was set. The backend now also sets applied_at when an apply starts (the claim
 * that keeps a second apply out), so a recommendation whose apply is running, or failed and
 * was released, read "Applied". The row is shown only for a recommendation whose status is
 * "applied".
 *
 * 2026-12-23 (fe-c, review F3 and F6): the recommendations are shaped like the API's (they named
 * rule_id and expires_at, which it never sent), and the row that read "Reviewed" says who decided.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, within, fireEvent } from '@testing-library/react';
import type { PriceRecommendation, RecommendationStatus } from '@/types';
import {
  apiRecommendation,
  type ApiRecommendation,
} from '@/components/features/pricing/__tests__/recommendation-api';

const mocks = vi.hoisted(() => ({
  recommendation: null as PriceRecommendation | null,
  push: vi.fn(),
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push, back: vi.fn() }),
  useParams: () => ({ id: 'rec-1' }),
}));

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }));

vi.mock('@/lib/hooks/use-pricing', () => ({
  useRecommendation: () => ({ data: mocks.recommendation, isLoading: false, isError: false, refetch: vi.fn() }),
  usePricingSettings: () => ({ data: undefined }),
  useApproveRecommendation: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useRejectRecommendation: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock('@/lib/hooks/use-products', () => ({
  useProduct: () => ({ data: undefined }),
}));

import RecommendationDetailPage from '@/app/(dashboard)/pricing/recommendations/[id]/page';

function recommendation(fields: Partial<ApiRecommendation>): PriceRecommendation {
  return apiRecommendation({
    valid_until: '2026-12-20T10:00:00Z',
    created_at: '2026-12-10T10:00:00Z',
    ...fields,
  });
}

/** The Timeline card's rows. */
function timeline() {
  const heading = screen.getByRole('heading', { name: 'Timeline' });
  return within(heading.parentElement as HTMLElement);
}

describe('RecommendationDetailPage timeline', () => {
  beforeEach(() => {
    mocks.push.mockReset();
  });

  it('shows when an applied recommendation was applied', () => {
    mocks.recommendation = recommendation({
      status: 'applied',
      reviewed_by: 'user-1',
      reviewed_at: '2026-12-11T09:00:00Z',
      applied_at: '2026-12-11T09:05:00Z',
    });

    render(<RecommendationDetailPage />);

    expect(timeline().getByText('Applied')).toBeTruthy();
    expect(timeline().getByText('Created')).toBeTruthy();
    expect(timeline().getByText('Approved by you')).toBeTruthy();
  });

  it.each<[string, RecommendationStatus]>([
    ['approved, its apply running or released', 'approved'],
    ['auto-approved', 'auto_approved'],
    ['pending', 'pending'],
    ['rejected', 'rejected'],
    ['expired', 'expired'],
  ])('does not say applied for a recommendation that is %s, whatever applied_at says', (_label, status) => {
    mocks.recommendation = recommendation({ status, applied_at: '2026-12-11T09:05:00Z' });

    render(<RecommendationDetailPage />);

    expect(timeline().queryByText('Applied')).toBeNull();
    expect(timeline().getByText('Created')).toBeTruthy();
    expect(timeline().getByText('Expires')).toBeTruthy();
  });

  it('shows no applied row for an applied recommendation without a date', () => {
    mocks.recommendation = recommendation({ status: 'applied', applied_at: null });

    render(<RecommendationDetailPage />);

    expect(timeline().queryByText('Applied')).toBeNull();
  });

  it('keeps the rest of the timeline: the rejection reason and the rule', () => {
    mocks.recommendation = recommendation({
      status: 'rejected',
      reviewed_at: '2026-12-11T09:00:00Z',
      rejection_reason: 'Too high for our customers',
      triggered_rule_id: 'rule-7',
    });

    render(<RecommendationDetailPage />);

    expect(timeline().getByText('Too high for our customers')).toBeTruthy();
    fireEvent.click(timeline().getByRole('button', { name: 'View Rule' }));
    expect(mocks.push).toHaveBeenCalledWith('/pricing/rules/rule-7');
  });
});
