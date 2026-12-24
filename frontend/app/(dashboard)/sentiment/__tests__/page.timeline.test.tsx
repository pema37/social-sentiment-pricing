// frontend/app/(dashboard)/sentiment/__tests__/page.timeline.test.tsx
//
// BUG-492 follow-up: SentimentChart and MentionVolumeChart leave out points whose timestamp
// cannot be read, and draw nothing when none is left. The page chose between its chart grid and
// its "No sentiment data yet" empty state on the raw timeline, so a timeline of unreadable
// points showed a blank grid. It now decides on the readable points, and "Total Mentions"
// counts the mentions of those points only (the figure says "Last N days", and equals the
// Mention Volume bars).
//
// The page's data hooks are mocked; the components are the real ones.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';

interface PointFromApi {
  timestamp: unknown;
  score: number;
  mention_count: number;
}

interface TrendAnswer {
  product_id: string | null;
  period_days: number;
  current_score: number | null;
  previous_score: number | null;
  change: number | null;
  trend: 'up' | 'down' | 'stable';
  timeline: PointFromApi[];
}

const mocks = vi.hoisted(() => {
  const state: { trend: TrendAnswer | undefined } = { trend: undefined };
  return state;
});

vi.mock('@/lib/hooks', () => ({
  useProducts: () => ({ data: undefined, isLoading: false }),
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

function trendWith(timeline: PointFromApi[]): TrendAnswer {
  return {
    product_id: null,
    period_days: 30,
    current_score: 0.4,
    previous_score: 0.3,
    change: 0.1,
    trend: 'up',
    timeline,
  };
}

function charts() {
  return {
    sentiment: screen.queryByRole('heading', { name: 'Sentiment Score Over Time' }),
    volume: screen.queryByRole('heading', { name: 'Mention Volume' }),
  };
}

const EMPTY_TITLE = 'No sentiment data yet';

beforeEach(() => {
  mocks.trend = undefined;
});

describe('SentimentPage timeline (BUG-492 follow-up)', () => {
  it('shows both charts and the total of readable points', () => {
    mocks.trend = trendWith([
      { timestamp: '2026-12-09T00:00:00Z', score: 0.2, mention_count: 3 },
      { timestamp: '2026-12-10T00:00:00Z', score: 0.4, mention_count: 4 },
    ]);

    render(<SentimentPage />);

    expect(charts().sentiment).not.toBeNull();
    expect(charts().volume).not.toBeNull();
    expect(screen.queryByText(EMPTY_TITLE)).toBeNull();
    expect(screen.getByLabelText('Total Mentions: 7')).toBeTruthy();
  });

  it('shows the empty state, not a blank grid, when every timestamp is unreadable', () => {
    mocks.trend = trendWith([
      { timestamp: 'garbage', score: 0.2, mention_count: 3 },
      { timestamp: null, score: 0.4, mention_count: 4 },
      { timestamp: '', score: 0.1, mention_count: 5 },
    ]);

    render(<SentimentPage />);

    expect(screen.getByText(EMPTY_TITLE)).toBeTruthy();
    expect(charts().sentiment).toBeNull();
    expect(charts().volume).toBeNull();
    expect(screen.getByLabelText('Total Mentions: 0')).toBeTruthy();
  });

  it('draws the readable points and counts only their mentions when some are unreadable', () => {
    mocks.trend = trendWith([
      { timestamp: 'garbage', score: 0.2, mention_count: 30 },
      { timestamp: '2026-12-10T00:00:00Z', score: 0.4, mention_count: 4 },
    ]);

    render(<SentimentPage />);

    expect(charts().sentiment).not.toBeNull();
    expect(charts().volume).not.toBeNull();
    expect(screen.queryByText(EMPTY_TITLE)).toBeNull();
    expect(screen.getByLabelText('Total Mentions: 4')).toBeTruthy();
  });

  it('keeps the empty state for an empty timeline', () => {
    mocks.trend = trendWith([]);

    render(<SentimentPage />);

    expect(screen.getByText(EMPTY_TITLE)).toBeTruthy();
    expect(charts().sentiment).toBeNull();
    expect(screen.getByLabelText('Total Mentions: 0')).toBeTruthy();
  });
});
