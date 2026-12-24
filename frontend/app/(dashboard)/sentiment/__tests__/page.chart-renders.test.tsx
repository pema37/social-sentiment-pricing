// frontend/app/(dashboard)/sentiment/__tests__/page.chart-renders.test.tsx
//
// BUG-492 follow-up: SentimentChart and MentionVolumeChart are memo() components, so page state
// that does not concern them (the Analyze modal, the platform filter) must not redraw them.
// The page filters the timeline to its readable points; done on every render, that gave the
// charts a new array each time, so both redrew.
//
// The page's data hooks and recharts are mocked; the page's components are the real ones.

import type { ReactNode } from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';

const mocks = vi.hoisted(() => ({
  trend: { timeline: [] as unknown[] },
  lineData: [] as unknown[],
  barData: [] as unknown[],
}));

vi.mock('recharts', () => {
  const Nothing = () => null;
  return {
    ResponsiveContainer: ({ children }: { children?: ReactNode }) => <>{children}</>,
    LineChart: ({ data }: { data: unknown }) => {
      mocks.lineData.push(data);
      return null;
    },
    BarChart: ({ data }: { data: unknown }) => {
      mocks.barData.push(data);
      return null;
    },
    Line: Nothing,
    Bar: Nothing,
    XAxis: Nothing,
    YAxis: Nothing,
    CartesianGrid: Nothing,
    Tooltip: Nothing,
  };
});

vi.mock('@/lib/hooks', () => ({
  useProducts: () => ({ data: undefined, isLoading: false }),
  // The same answer object on every render, as React Query gives it.
  useSentimentTrend: () => ({ data: mocks.trend, isLoading: false, error: null }),
  useMentions: () => ({ data: undefined, isLoading: false }),
  useDashboardOverview: () => ({ data: undefined }),
  useAnalyzeSentiment: () => ({
    mutateAsync: vi.fn(),
    reset: vi.fn(),
    isError: false,
    isSuccess: false,
    isPending: false,
    data: undefined,
    error: null,
  }),
}));

import SentimentPage from '@/app/(dashboard)/sentiment/page';

const POINTS = [
  { timestamp: 'garbage', score: 0.2, mention_count: 30 },
  { timestamp: '2026-12-10T12:00:00Z', score: 0.4, mention_count: 4 },
];

beforeEach(() => {
  mocks.trend = { timeline: POINTS };
  mocks.lineData.length = 0;
  mocks.barData.length = 0;
});

describe('SentimentPage chart renders (BUG-492 follow-up)', () => {
  it('does not redraw the charts when the Analyze modal opens', () => {
    render(<SentimentPage />);
    expect(mocks.lineData).toHaveLength(1);
    expect(mocks.barData).toHaveLength(1);

    fireEvent.click(screen.getByRole('button', { name: '+ Analyze Text' }));

    // The page did render again: the modal is open.
    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(mocks.lineData).toHaveLength(1);
    expect(mocks.barData).toHaveLength(1);
  });

  it('redraws the charts and the total when a new timeline arrives', () => {
    const { rerender } = render(<SentimentPage />);
    expect(screen.getByLabelText('Total Mentions: 4')).toBeTruthy();

    mocks.trend = {
      timeline: [...POINTS, { timestamp: '2026-12-11T12:00:00Z', score: 0.5, mention_count: 6 }],
    };
    rerender(<SentimentPage />);

    expect(screen.getByLabelText('Total Mentions: 10')).toBeTruthy();
    expect(mocks.lineData.at(-1)).toHaveLength(2);
    expect(mocks.barData.at(-1)).toHaveLength(2);
  });
});
