// frontend/components/features/sentiment/__tests__/timestamps.test.tsx
//
// BUG-492: the sentiment page's charts and mention cards printed API timestamps with
// new Date(timestamp).toLocaleDateString('en-US', ...), unguarded. A timestamp that does not
// parse came out as "Invalid Date", and null as the 1970 epoch ("Dec 31" west of UTC):
// - SentimentChart and MentionVolumeChart plotted such a point at an "Invalid Date" or "Dec 31"
//   tick. They now leave it out: on a time axis a point needs its date, and a point placed at a
//   made-up date reads as data for that day.
// - MentionCard's relative time fell through to "Invalid Date" (NaN fails every check), and
//   null showed "Dec 31". It now shows "Date unknown".
// Valid timestamps read exactly as before.
//
// recharts is replaced by a stand-in that lists the data it is given: happy-dom has no layout,
// so ResponsiveContainer would draw nothing, and the points are what these tests check.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { ReactNode } from 'react';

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
    BarChart: Chart,
    Line: Nothing,
    Bar: Nothing,
    XAxis: Nothing,
    YAxis: Nothing,
    CartesianGrid: Nothing,
    Tooltip: Nothing,
  };
});

import { SentimentChart } from '../sentiment-chart';
import { MentionVolumeChart } from '../mention-volume-chart';
import { MentionCard, type Mention } from '../mention-card';

interface Point {
  timestamp: string;
  score: number;
  mention_count: number;
}

// The API may send anything in place of a timestamp, so the fixtures type it loosely.
type PointFromApi = Omit<Point, 'timestamp'> & { timestamp?: unknown };
type MentionFromApi = Omit<Mention, 'collected_at'> & { collected_at?: unknown };

function fromApi(points: PointFromApi[]): Point[] {
  // The props promise string timestamps; the API response does not.
  return points as Point[];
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
const DAY = { month: 'short', day: 'numeric' } as const;

/** A timeline with two valid points around every kind of unreadable timestamp. */
const MIXED: PointFromApi[] = [
  { timestamp: DEC_10, score: 0.5, mention_count: 4 },
  { timestamp: null, score: 0.9, mention_count: 7 },
  { timestamp: 'garbage', score: -0.9, mention_count: 8 },
  { timestamp: '', score: 0.1, mention_count: 9 },
  { score: 0.2, mention_count: 10 }, // no timestamp at all
  { timestamp: DEC_12, score: -0.25, mention_count: 2 },
];

const UNREADABLE: PointFromApi[] = MIXED.filter((point) => point.timestamp !== DEC_10 && point.timestamp !== DEC_12);

function plottedPoints(): unknown[] {
  const list = screen.getByRole('list', { name: 'chart points' });
  return [...list.querySelectorAll('li')].map((item) => JSON.parse(item.textContent ?? 'null'));
}

describe('SentimentChart', () => {
  it('plots a valid point at its day, labelled exactly as before', () => {
    render(<SentimentChart data={fromApi([{ timestamp: DEC_10, score: 0.5, mention_count: 4 }])} />);

    expect(plottedPoints()).toEqual([{ date: new Date(DEC_10).toLocaleDateString('en-US', DAY), score: 0.5 }]);
    expect(plottedPoints()).toEqual([{ date: 'Dec 10', score: 0.5 }]);
  });

  it('leaves out the points whose timestamp is missing or does not parse', () => {
    render(<SentimentChart data={fromApi(MIXED)} />);

    expect(plottedPoints()).toEqual([
      { date: 'Dec 10', score: 0.5 },
      { date: 'Dec 12', score: -0.25 },
    ]);
    expect(screen.queryByText(/Invalid Date/)).toBeNull();
    expect(screen.queryByText(new RegExp(new Date(0).toLocaleDateString('en-US', DAY)))).toBeNull();
  });

  it('draws nothing when no point has a readable timestamp, as for an empty timeline', () => {
    const { container } = render(<SentimentChart data={fromApi(UNREADABLE)} />);
    expect(container.firstChild).toBeNull();
  });
});

describe('MentionVolumeChart', () => {
  it('plots a valid point at its day, labelled exactly as before', () => {
    render(<MentionVolumeChart data={fromApi([{ timestamp: DEC_12, score: 0, mention_count: 2 }])} />);

    expect(plottedPoints()).toEqual([{ date: new Date(DEC_12).toLocaleDateString('en-US', DAY), mentions: 2 }]);
    expect(plottedPoints()).toEqual([{ date: 'Dec 12', mentions: 2 }]);
  });

  it('leaves out the points whose timestamp is missing or does not parse', () => {
    render(<MentionVolumeChart data={fromApi(MIXED)} />);

    expect(plottedPoints()).toEqual([
      { date: 'Dec 10', mentions: 4 },
      { date: 'Dec 12', mentions: 2 },
    ]);
    expect(screen.queryByText(/Invalid Date/)).toBeNull();
  });

  it('draws nothing when no point has a readable timestamp, as for an empty timeline', () => {
    const { container } = render(<MentionVolumeChart data={fromApi(UNREADABLE)} />);
    expect(container.firstChild).toBeNull();
  });
});

describe('MentionCard', () => {
  const NOW = new Date('2026-12-11T18:00:00Z');

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(NOW);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  function mention(collectedAt: unknown): Mention {
    const fromApiMention: MentionFromApi = {
      id: 'm-1',
      content: 'Love this mug',
      source: 'twitter',
      author: null,
      author_followers: null,
      engagement_count: null,
      url: null,
      collected_at: collectedAt,
    };
    // The prop type promises a string; the API response does not.
    return fromApiMention as Mention;
  }

  function shownTime(collectedAt: unknown): string | null {
    const { container, unmount } = render(<MentionCard mention={mention(collectedAt)} />);
    const text = container.querySelector('time')?.textContent ?? null;
    unmount();
    return text;
  }

  it('shows a recent valid timestamp relative to now, as before', () => {
    expect(shownTime('2026-12-11T17:59:30Z')).toBe('Just now');
    expect(shownTime('2026-12-11T17:55:00Z')).toBe('5m ago');
    expect(shownTime('2026-12-11T15:00:00Z')).toBe('3h ago');
    expect(shownTime('2026-12-09T18:00:00Z')).toBe('2d ago');
  });

  it('shows the day of a valid timestamp a week or more ago, exactly as before', () => {
    const old = localNoon(11, 20);
    expect(shownTime(old)).toBe(new Date(old).toLocaleDateString('en-US', DAY));
    expect(shownTime(old)).toBe('Nov 20');
  });

  it('shows when the post was written, not when it was found', () => {
    const post = { ...mention('2026-12-11T17:59:30Z'), published_at: '2026-12-11T15:00:00Z' };
    const { container } = render(<MentionCard mention={post} />);
    const time = container.querySelector('time');
    expect(time?.textContent).toBe('3h ago');
    expect(time?.getAttribute('datetime')).toBe('2026-12-11T15:00:00Z');
  });

  it('names the year of a post of another year', () => {
    expect(shownTime(new Date(2024, 10, 20, 12).toISOString())).toBe('Nov 20, 2024');
  });

  it.each([
    ['null (it showed the 1970 epoch, "Dec 31")', null],
    ['"garbage" (it showed "Invalid Date")', 'garbage'],
    ['an empty string', ''],
    ['a missing collected_at', undefined],
  ])('shows "Date unknown" for %s', (_case, value) => {
    expect(shownTime(value)).toBe('Date unknown');
  });
});
