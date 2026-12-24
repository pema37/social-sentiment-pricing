// frontend/components/features/trends/__tests__/QuickStatsGrid.test.tsx
//
// BUG-659: the cards showed the change of the sentiment, a difference of two scores, as a percentage,
// and "Potential impact: $0" for every merchant. A week without an earlier one read "+0.0%".

import { afterEach, describe, expect, it } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { QuickStatsGrid } from '../QuickStatsGrid';
import type { QuickStatsResponse } from '@/types/trend-analysis';

const STATS: QuickStatsResponse = {
  current_sentiment: 0.42,
  sentiment_trend: 'falling',
  sentiment_change_7d: -0.6,
  mentions_today: 2,
  mentions_7d: 14,
  volume_change_percent: 100,
  active_opportunities: 3,
  active_risks: 1,
  highest_risk_level: 'high',
  trending_up: ['Balm'],
  trending_down: ['Serum'],
  last_updated: '2026-12-23T12:00:00Z',
};

const show = (changes: Partial<QuickStatsResponse> = {}) =>
  render(<QuickStatsGrid data={{ ...STATS, ...changes }} />);

afterEach(cleanup);

describe('QuickStatsGrid', () => {
  it('shows the sentiment and its change in points of the score', () => {
    show();
    expect(screen.getByText('+0.42')).toBeTruthy();
    expect(screen.getByText('-0.60 from last week')).toBeTruthy();
    expect(screen.getByText('+100.0% vs last week')).toBeTruthy();
  });

  it('says so when there is no earlier week', () => {
    show({ sentiment_change_7d: null, volume_change_percent: null });
    expect(screen.getAllByText('No earlier week to compare with')).toHaveLength(2);
    expect(screen.queryByText(/from last week|vs last week/)).toBeNull();
  });

  it('names what the counts are, and no invented amount', () => {
    const { container } = show();
    expect(screen.getByText('Price recommendations waiting for you')).toBeTruthy();
    expect(screen.getByText('high')).toBeTruthy();
    expect(container.textContent).not.toContain('$');
  });

  it('shows no risk as all clear', () => {
    show({ active_risks: 0, highest_risk_level: 'low' });
    expect(screen.getByText('All clear!')).toBeTruthy();
  });
});
