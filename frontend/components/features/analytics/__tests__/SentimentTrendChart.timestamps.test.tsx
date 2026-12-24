// frontend/components/features/analytics/__tests__/SentimentTrendChart.timestamps.test.tsx
//
// BUG-492: the analytics "Sentiment Trend" chart labelled each point with
// new Date(point.timestamp).toLocaleDateString('en-US', { month: 'short', day: 'numeric' }),
// unguarded: a timestamp that does not parse was plotted at "Invalid Date", and null at "Dec 31"
// (the 1970 epoch west of UTC). Such a point is now left out of the line: on a time
// axis a point needs its date. When no point is left, the card says "No sentiment data
// available", as for an empty timeline. Valid points are labelled exactly as before.
//
// recharts is replaced by a stand-in that lists the data it is given (happy-dom has no layout,
// so ResponsiveContainer would draw nothing).

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { ReactNode } from 'react';
import type { SentimentDataPoint, SentimentTrend } from '@/types/sentiment';

const mocks = vi.hoisted(() => ({ trend: { data: undefined as unknown } }));

vi.mock('@/lib/hooks/use-analytics', () => ({
  useSentimentTrend: () => ({ data: mocks.trend.data, isLoading: false }),
}));

vi.mock('recharts', () => {
  function Chart({ data }: { data: object[] }) {
    return (
      <ol aria-label="chart points">
        {data.map((point, i) => (
          <li key={i}>{JSON.stringify(point)}</li>
        ))}
      </ol>
    );
  }
  function Container({ children }: { children?: ReactNode }) {
    return <>{children}</>;
  }
  const Nothing = () => null;
  return {
    ResponsiveContainer: Container,
    LineChart: Chart,
    Line: Nothing,
    XAxis: Nothing,
    YAxis: Nothing,
    CartesianGrid: Nothing,
    Tooltip: Nothing,
    ReferenceLine: Nothing,
  };
});

import { SentimentTrendChart } from '../SentimentTrendChart';

// The API may send anything in place of a timestamp, so the fixtures type it loosely.
type PointFromApi = Omit<SentimentDataPoint, 'timestamp'> & { timestamp?: unknown };

function trendWith(timeline: PointFromApi[]): SentimentTrend {
  return {
    product_id: null,
    period_days: 30,
    current_score: 0.4,
    previous_score: 0.3,
    change: 0.1,
    trend: 'up',
    // The type promises string timestamps; the API response does not.
    timeline: timeline as SentimentDataPoint[],
  };
}

/**
 * Noon on the given 2026 day in the runner's time zone, as the API sends a timestamp (UTC ISO
 * 8601). Its local day is that day in every zone (UTC-12 to UTC+14), so the literal labels below
 * hold wherever the tests run; a fixed instant such as noon UTC is the next day east of UTC+11.
 */
function localNoon(month: number, day: number): string {
  return new Date(2026, month - 1, day, 12).toISOString();
}

const DEC_10 = localNoon(12, 10);
/** As Pydantic sends it: microseconds and a "+00:00" offset. */
const DEC_12 = localNoon(12, 12).replace(/\.\d{3}Z$/, '.123456+00:00');

const UNREADABLE: PointFromApi[] = [
  { timestamp: null, score: 0.9, mention_count: 7 },
  { timestamp: 'garbage', score: -0.9, mention_count: 8 },
  { timestamp: '', score: 0.1, mention_count: 9 },
  { score: 0.2, mention_count: 10 }, // no timestamp at all
];

function plottedPoints(): unknown[] {
  const list = screen.getByRole('list', { name: 'chart points' });
  return [...list.querySelectorAll('li')].map((item) => JSON.parse(item.textContent ?? 'null'));
}

describe('SentimentTrendChart timestamps', () => {
  beforeEach(() => {
    mocks.trend.data = undefined;
  });

  it('labels a valid point exactly as before', () => {
    mocks.trend.data = trendWith([{ timestamp: DEC_12, score: -0.25, mention_count: 2 }]);
    render(<SentimentTrendChart />);

    const label = new Date(DEC_12).toLocaleDateString('en-US', { month: 'short', day: 'numeric' });
    expect(plottedPoints()).toEqual([{ date: label, score: -0.25, mentions: 2 }]);
    expect(label).toBe('Dec 12');
  });

  it('leaves out the points whose timestamp is missing or does not parse', () => {
    mocks.trend.data = trendWith([
      { timestamp: DEC_10, score: 0.5, mention_count: 4 },
      ...UNREADABLE,
      { timestamp: DEC_12, score: -0.25, mention_count: 2 },
    ]);
    render(<SentimentTrendChart />);

    expect(plottedPoints()).toEqual([
      { date: 'Dec 10', score: 0.5, mentions: 4 },
      { date: 'Dec 12', score: -0.25, mentions: 2 },
    ]);
    expect(screen.queryByText(/Invalid Date/)).toBeNull();
    // Nor the 1970 epoch's day ("Dec 31" in the Americas, "Jan 1" from UTC eastwards).
    expect(
      screen.queryByText(new RegExp(new Date(0).toLocaleDateString('en-US', { month: 'short', day: 'numeric' })))
    ).toBeNull();
  });

  it('says there is no data when no point has a readable timestamp, as for an empty timeline', () => {
    mocks.trend.data = trendWith(UNREADABLE);
    render(<SentimentTrendChart />);

    expect(screen.queryByRole('list', { name: 'chart points' })).toBeNull();
    expect(screen.getByText('No sentiment data available')).toBeTruthy();
  });
});
