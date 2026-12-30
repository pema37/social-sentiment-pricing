// frontend/app/(dashboard)/trends/analysis/__tests__/trend-analysis-page.test.tsx
//
// BUG-725: before any analysis had run, and after one that no model answered, the page said "No active
// risks. All clear!". Nobody had checked, and the card above may count open alerts.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, cleanup, render, screen, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { PricingOpportunity, QuickStatsResponse, RiskAlert, TrendAnalysisResponse } from '@/types/trend-analysis';
import type { User } from '@/types/user';

const runAnalysis = vi.fn<() => Promise<TrendAnalysisResponse>>();
const { push, toast } = vi.hoisted(() => ({ push: vi.fn(), toast: { success: vi.fn(), info: vi.fn(), error: vi.fn() } }));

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

vi.mock('next/navigation', () => ({ useRouter: () => ({ push }) }));
vi.mock('sonner', () => ({ toast }));
vi.mock('@/lib/hooks/use-trend-analysis', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/hooks/use-trend-analysis')>()),
  useQuickStats: () => ({ data: STATS, isLoading: false, refetch: vi.fn() }),
  useRunTrendAnalysis: () => ({ mutateAsync: runAnalysis, isPending: false }),
  useGenerateInsight: () => ({ isPending: false }),
}));

import { useAuthStore } from '@/lib/stores/auth-store';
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

let queryClient: QueryClient;
beforeEach(() => {
  queryClient = new QueryClient();
});

const openPage = () =>
  render(
    <QueryClientProvider client={queryClient}>
      <TrendAnalysisPage />
    </QueryClientProvider>
  );

/** Shows the page; with an answer, also runs the analysis that gives it. */
async function showPage(answer?: TrendAnalysisResponse) {
  openPage();
  if (!answer) return;
  runAnalysis.mockResolvedValueOnce(answer);
  fireEvent.click(screen.getByText('Run AI Analysis', { selector: 'button' }));
  await screen.findByText('AI Analysis Results');
}

describe('TrendAnalysisPage: its header', () => {
  it('offers no Export or Configure: they did nothing', () => {
    openPage();

    expect(screen.getByRole('button', { name: 'Refresh' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /export|configure/i })).toBeNull();
  });
});

describe('a price the analysis suggests', () => {
  const MUG: PricingOpportunity = {
    opportunity_type: 'price_increase',
    product_id: 'p-9',
    product_name: 'Blue Mug',
    current_price: '20.00',
    suggested_price: '24.00',
    expected_impact: '+5%',
    confidence: 'high',
    confidence_score: 80,
    reasoning: 'People ask for it.',
    valid_until: '2026-12-30T12:00:00Z',
    triggers: [],
  };

  it('opens the product, and does not call that applying the price', async () => {
    await showPage(analysis({ opportunities: [MUG] }));

    expect(screen.queryByRole('button', { name: /apply/i })).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Open Product' }));

    expect(push).toHaveBeenCalledWith('/products/p-9');
    expect(toast.success).not.toHaveBeenCalled();
  });

  it('is still there when the merchant comes back from the product, without the ones dismissed', async () => {
    // Each analysis counts against the AI call limit, and may answer differently.
    await showPage(analysis({ opportunities: [MUG, { ...MUG, product_id: 'p-10', product_name: 'Red Plate' }] }));
    fireEvent.click(screen.getAllByRole('button', { name: /dismiss/i })[1]);
    const runs = runAnalysis.mock.calls.length;

    cleanup();
    openPage();

    expect(screen.getByText('Blue Mug')).toBeTruthy();
    expect(screen.getByText('AI Analysis Results')).toBeTruthy();
    expect(screen.queryByText('Red Plate')).toBeNull();
    expect(runAnalysis).toHaveBeenCalledTimes(runs);
  });

  it('is worked out again for the same days, or for others chosen then', async () => {
    await showPage(analysis({ time_range_days: 90 }));
    cleanup();
    openPage();
    const refresh = async () => {
      runAnalysis.mockResolvedValueOnce(analysis({ time_range_days: 90 }));
      await act(async () => fireEvent.click(screen.getAllByRole('button', { name: 'Refresh' })[1])); // the card's
    };

    await refresh();
    expect(runAnalysis).toHaveBeenLastCalledWith({ days: 90, use_model: 'gemini' });
    fireEvent.change(screen.getByRole('combobox', { name: 'Analysis Period' }), { target: { value: '7' } });
    await refresh();
    expect(runAnalysis).toHaveBeenLastCalledWith({ days: 7, use_model: 'gemini' });
  });

  it('is not shown to another account that signs in while the analysis runs', async () => {
    let answer: (result: TrendAnalysisResponse) => void = () => undefined;
    runAnalysis.mockReturnValueOnce(new Promise((resolve) => (answer = resolve)));
    useAuthStore.setState({ user: { id: 'u-1' } as User });
    openPage();
    fireEvent.click(screen.getByText('Run AI Analysis', { selector: 'button' }));

    cleanup();
    queryClient.clear(); // as Sign Out does
    useAuthStore.setState({ user: { id: 'u-2' } as User });
    openPage();
    await act(async () => answer(analysis({ opportunities: [MUG] })));

    expect(screen.queryByText('Blue Mug')).toBeNull();
    expect(screen.queryByText('AI Analysis Results')).toBeNull();
  });
});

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
    expect(await screen.findByText(NO_RISK)).toBeDefined();
    expect(screen.queryByText(RISK.title)).toBeNull();
  });
});
