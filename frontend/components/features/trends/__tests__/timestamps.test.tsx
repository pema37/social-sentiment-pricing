// frontend/components/features/trends/__tests__/timestamps.test.tsx
//
// BUG-492: the trend cards printed API timestamps unguarded:
// - TrendAnalysisCard and AIInsightPanel: "Generated {new Date(generated_at).toLocaleString()}"
//   read "Generated Invalid Date" for a value that does not parse, and the 1970 epoch for null.
//   They now read "Generated at an unknown time".
// - RiskAlertCard: "Expires {new Date(expires_at).toLocaleDateString()}" read "Expires Invalid
//   Date"; it now reads "Expires on an unknown date" (a null expires_at still shows no expiry).
//   Its own "Detected 3h ago" counter fell through every check (NaN) to "Detected Just now" for a
//   detected_at that does not parse, and counted the days since 1970 for null; it now reads
//   "Detected at an unknown time".
// Valid timestamps read exactly as before.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { TrendAnalysisCard } from '../TrendAnalysisCard';
import { RiskAlertCard } from '../RiskAlertCard';
import { AIInsightPanel } from '../AIInsightPanel';
import type { AIInsight, RiskAlert, TrendAnalysisResponse } from '@/types/trend-analysis';

// The API may send anything in place of a timestamp, so the fixtures type them loosely.
type AnalysisFromApi = Omit<TrendAnalysisResponse, 'generated_at'> & { generated_at?: unknown };
type InsightFromApi = Omit<AIInsight, 'generated_at'> & { generated_at?: unknown };
type RiskFromApi = Omit<RiskAlert, 'detected_at' | 'expires_at'> & { detected_at?: unknown; expires_at?: unknown };

const VALID = '2026-12-10T12:00:00Z';

/** Values that are not a usable timestamp, and what the cards printed for them before. */
const UNREADABLE: ReadonlyArray<readonly [string, unknown]> = [
  ['"garbage" (it read "Invalid Date")', 'garbage'],
  ['an empty string', ''],
  ['null (it read the 1970 epoch)', null],
  ['a missing value', undefined],
];

function analysis(generatedAt: unknown): TrendAnalysisResponse {
  const fromApi: AnalysisFromApi = {
    analysis_id: 'a-1',
    generated_at: generatedAt,
    market_sentiment: 'rising',
    market_sentiment_score: 12,
    predictions: [],
    opportunities: [],
    risks: [],
    insights: [],
    executive_summary: 'Demand for mugs is rising.',
    recommended_actions: [],
    products_analyzed: 3,
    mentions_analyzed: 40,
    time_range_days: 30,
  };
  // The type promises a string timestamp; the API response does not.
  return fromApi as TrendAnalysisResponse;
}

function insight(generatedAt: unknown): AIInsight {
  const fromApi: InsightFromApi = {
    title: 'Mugs are trending',
    summary: 'Mentions doubled this week.',
    detailed_analysis: 'More people talk about mugs.',
    key_factors: [],
    data_points_analyzed: 1200,
    generated_at: generatedAt,
    model_used: 'gemini',
  };
  // The type promises a string timestamp; the API response does not.
  return fromApi as AIInsight;
}

function risk(detectedAt: unknown, expiresAt: unknown): RiskAlert {
  const fromApi: RiskFromApi = {
    risk_level: 'medium',
    risk_type: 'sentiment',
    title: 'Negative reviews',
    description: 'Reviews mention chipped mugs.',
    affected_products: [],
    recommended_actions: [],
    detected_at: detectedAt,
    expires_at: expiresAt,
  };
  // The type promises string timestamps; the API response does not.
  return fromApi as RiskAlert;
}

/** The "Generated …" line of a card. */
function generatedLine(): string | null {
  return screen.getByText(/^Generated/).textContent;
}

describe('TrendAnalysisCard "Generated" line', () => {
  it('prints a valid timestamp exactly as before', () => {
    render(<TrendAnalysisCard analysis={analysis(VALID)} />);
    expect(generatedLine()).toBe(`Generated ${new Date(VALID).toLocaleString()}`);
  });

  it.each(UNREADABLE)('reads "Generated at an unknown time" for %s', (_case, value) => {
    render(<TrendAnalysisCard analysis={analysis(value)} />);
    expect(generatedLine()).toBe('Generated at an unknown time');
    expect(screen.queryByText(/Invalid Date/)).toBeNull();
  });
});

describe('AIInsightPanel "Generated" line', () => {
  it('prints a valid timestamp exactly as before', () => {
    render(<AIInsightPanel insight={insight(VALID)} />);
    expect(generatedLine()).toBe(`Generated ${new Date(VALID).toLocaleString()}`);
  });

  it.each(UNREADABLE)('reads "Generated at an unknown time" for %s', (_case, value) => {
    render(<AIInsightPanel insight={insight(value)} />);
    expect(generatedLine()).toBe('Generated at an unknown time');
    expect(screen.queryByText(/Invalid Date/)).toBeNull();
  });
});

describe('RiskAlertCard footer', () => {
  const NOW = new Date('2026-12-11T18:00:00Z');

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(NOW);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  /** The footer line: "Detected … • Expires …". */
  function footer(): string | null {
    return screen.getByText(/^Detected/).textContent;
  }

  it('prints valid timestamps exactly as before', () => {
    render(<RiskAlertCard risk={risk('2026-12-11T15:00:00Z', '2026-12-20T12:00:00Z')} />);
    expect(footer()).toBe(`Detected 3h ago • Expires ${new Date('2026-12-20T12:00:00Z').toLocaleDateString()}`);
  });

  it('counts minutes, hours and days as before', () => {
    const { rerender } = render(<RiskAlertCard risk={risk('2026-12-11T17:59:30Z', null)} />);
    expect(footer()).toBe('Detected Just now');
    rerender(<RiskAlertCard risk={risk('2026-12-11T17:55:00Z', null)} />);
    expect(footer()).toBe('Detected 5m ago');
    rerender(<RiskAlertCard risk={risk('2026-12-09T17:00:00Z', null)} />);
    expect(footer()).toBe('Detected 2d ago');
  });

  it('shows no expiry for a risk without one, as before', () => {
    render(<RiskAlertCard risk={risk('2026-12-11T15:00:00Z', null)} />);
    expect(footer()).toBe('Detected 3h ago');
  });

  it.each([
    ['"garbage" (it read "Invalid Date")', 'garbage'],
    ['a blank string', ' '],
  ])('reads "Expires on an unknown date" for an expires_at of %s', (_case, value) => {
    render(<RiskAlertCard risk={risk('2026-12-11T15:00:00Z', value)} />);
    expect(footer()).toBe('Detected 3h ago • Expires on an unknown date');
  });

  it.each([
    ['"garbage" (it read "Just now")', 'garbage'],
    ['an empty string (it read "Just now")', ''],
    ['null (it counted the days since 1970)', null],
    ['a missing value', undefined],
  ])('reads "Detected at an unknown time" for a detected_at of %s', (_case, value) => {
    render(<RiskAlertCard risk={risk(value, null)} />);
    expect(footer()).toBe('Detected at an unknown time');
  });
});
