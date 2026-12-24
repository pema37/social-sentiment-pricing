// frontend/app/(dashboard)/trends/analysis/__tests__/trend-analysis-page.test.tsx
//
// BUG-725: before any analysis had run, and after one that no model answered, the page said "No active
// risks. All clear!". Nobody had checked, and the card above may count open alerts.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import type { QuickStatsResponse, RiskAlert, TrendAnalysisResponse } from '@/types/trend-analysis';

const runAnalysis = vi.fn<() => Promise<TrendAnalysisResponse>>();

const STATS: QuickStatsResponse = {
  current_sentiment: 0.42,
  sentiment_trend: 'rising',
  sentiment_change_7d: 0.12,
  mentions_today: 3,
  mentions_7d: 21,
  volume_change_percent: 50,
  active_opportunities: 0,
  active_risks: 2,
  highest_risk_level: 'critical',
  trending_up: [],
  trending_down: [],
  last_updated: '2026-12-23T12:00:00Z',
};

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/lib/hooks/use-trend-analysis', () => ({
  useQuickStats: () => ({ data: STATS, isLoading: false, refetch: vi.fn() }),
  useRunTrendAnalysis: () => ({ mutateAsync: runAnalysis, isPending: false }),
  useGenerateInsight: () => ({ isPending: false }),
}));

import TrendAnalysisPage from '../page';

const NO_CHECK = 'No risk check yet';
const NO_RISK = 'No open risks from this analysis';

const RISK: RiskAlert = {
  risk_level: 'high',
  risk_type: 'sentiment',
  title: 'Mugs arrive chipped',
  description: 'Reviews mention chipped mugs.',
  affected_products: [],
  recommended_actions: [],
  detected_at: '2026-12-23T12:00:00Z',
  expires_at: null,
};

function analysis(found: Partial<TrendAnalysisResponse> = {}, model = 'gemini'): TrendAnalysisResponse {
  return {
    analysis_id: 'a-1',
    generated_at: '2026-12-23T12:00:00Z',
    market_sentiment: 'rising',
    market_sentiment_score: 12,
    predictions: [],
    opportunities: [],
    risks: [],
    insights: [
      {
        title: 'Market Analysis Summary',
        summary: 'Mentions doubled.',
        detailed_analysis: 'More people talk about mugs.',
        key_factors: [],
        data_points_analyzed: 40,
        generated_at: '2026-12-23T12:00:00Z',
        model_used: model,
      },
    ],
    executive_summary: 'Demand for mugs is rising.',
    recommended_actions: [],
    products_analyzed: 3,
    mentions_analyzed: 40,
    time_range_days: 30,
    ...found,
  };
}

/** Shows the page; with an answer, also runs the analysis that gives it. */
async function showPage(answer?: TrendAnalysisResponse) {
  render(<TrendAnalysisPage />);
  if (!answer) return;
  runAnalysis.mockResolvedValueOnce(answer);
  fireEvent.click(screen.getByText('Run AI Analysis', { selector: 'button' }));
  await screen.findByText('AI Analysis Results');
}

describe('the risks on the Trend analysis page', () => {
  beforeEach(() => runAnalysis.mockReset());

  it.each([
    ['before an analysis has run', undefined],
    ['when no model answered', analysis({}, 'fallback')],
    ['for an account without products', analysis({ products_analyzed: 0 })],
  ])('are not called clear %s', async (_case, answer) => {
    await showPage(answer);
    expect(screen.getByText(NO_CHECK)).toBeDefined();
    expect(screen.queryByText(/All clear|No active risks/)).toBeNull();
    expect(screen.queryByText(NO_RISK)).toBeNull();
  });

  it('are none when an analysis found none', async () => {
    await showPage(analysis());
    expect(screen.getByText(NO_RISK)).toBeDefined();
    expect(screen.queryByText(NO_CHECK)).toBeNull();
  });

  it('are none once the merchant has acknowledged them all', async () => {
    await showPage(analysis({ risks: [RISK] }));
    expect(screen.queryByText(NO_RISK)).toBeNull();
    fireEvent.click(screen.getByText('Acknowledge', { selector: 'button' }));
    expect(screen.getByText(NO_RISK)).toBeDefined();
    expect(screen.queryByText(RISK.title)).toBeNull();
  });
});
