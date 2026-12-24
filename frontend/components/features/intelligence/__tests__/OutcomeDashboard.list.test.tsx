// frontend/components/features/intelligence/__tests__/OutcomeDashboard.list.test.tsx
//
// BUG-478: the Outcome Tracking card lists what GET /api/v1/outcomes/ answers. Its list request
// went to /api/v1/outcomes, without the slash: a 404 from the backend (redirect_slashes=False),
// so the card always showed its empty state.
//
// The real hooks, API functions and client run; msw answers like the backend.
//
// R5-A changed two expectations here: the header now counts the outcomes over every page
// ("2 outcomes"; it was "{n} recent outcomes", the at most 20 on the page), and a decision
// the backend leaves out shows as "Decision not recorded" (it was a blank cell).
// OutcomeDashboard.states.test.tsx covers the loading, error, empty and total states.
//
// R7-C changed three:
// - The lifts are sent as the backend stores them, a percentage (5.0 is +5%; see
//   OutcomeMeasurementService._calculate_lift). They were fractions (0.05), which only read
//   "+5.0%" because the card multiplied the lift by 100: the backend's 5.0 read "+500.0%".
// - An outcome without a measurement status (a backend without the BUG-478 backend half) reads
//   "Measurement status not recorded", not "Measuring": nothing says it is waiting for a window
//   (BUG-495; OutcomeDashboard.measurement.test.tsx covers every status).
// - The empty state's copy.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { OutcomeDashboard } from '@/components/features/intelligence/OutcomeDashboard';
import type { AccuracyStats } from '@/types/outcome';

const API = 'http://localhost:8000';
const EMPTY_STATE = /No outcomes recorded or measured in the last 30 days/;

const ACCURACY: AccuracyStats = {
  period_days: 30,
  total_outcomes: 2,
  positive_count: 1,
  negative_count: 1,
  neutral_count: 0,
  inconclusive_count: 0,
  overall_success_rate: '50.00',
  avg_outcome_score: '0.10',
  total_revenue_impact: '96.00',
  avg_revenue_change_percent: '8.00',
  by_rule_type: {},
  top_performing_rules: [],
  worst_performing_rules: [],
};

/** An outcome with the fields OutcomeResponse sent before the BUG-478 backend half. */
const SENT_BEFORE_BACKEND_HALF = {
  id: 'out-1',
  user_id: 'user-1',
  recommendation_id: 'rec-1',
  product_id: 'prod-1',
  rule_id: null,
  rule_type: null,
  price_before: '40.00',
  price_after: '36.00',
  price_change_percent: '-10.00',
  sales_count_before: 12,
  units_sold_before: 15,
  revenue_before: '600.00',
  sales_count_after: 14,
  units_sold_after: 18,
  revenue_after: '648.00',
  revenue_change: '48.00',
  revenue_change_percent: '8.00',
  units_change: 3,
  units_change_percent: '20.00',
  outcome_score: '0.65',
  outcome_label: 'positive',
  original_confidence: '0.82',
  price_applied_at: '2026-11-20T10:00:00Z',
  measurement_window_hours: 48,
  measured_at: '2026-11-22T10:00:00Z',
  created_at: '2026-11-20T10:05:00Z',
};

/** The same outcome with the BUG-478 backend half: every column, measured at 7 days. */
const SENT_WITH_BACKEND_HALF = {
  ...SENT_BEFORE_BACKEND_HALF,
  recommendation_source: 'rule_based',
  avg_daily_sales_before: '1.71',
  avg_daily_sales_after: '2.00',
  confidence_elasticity: 0.8,
  confidence_position: 0.5,
  confidence_urgency: 0.3,
  confidence_data_quality: 0.9,
  elasticity_estimate: -1.2,
  urgency_score: 0.4,
  sentiment_score: 0.6,
  competitive_position_index: 0.5,
  competitor_count: 4,
  data_completeness: 0.9,
  merchant_decision: 'modified',
  actual_price_set: '36.00',
  merchant_modification_percent: -5,
  decided_at: '2026-11-20T09:00:00Z',
  revenue_7d_after: '310.50',
  revenue_14d_after: null,
  revenue_30d_after: null,
  units_7d_after: 14,
  units_14d_after: null,
  units_30d_after: null,
  revenue_lift_7d: 5.0, // a percentage, as the backend stores it: +5%
  revenue_lift_14d: null,
  revenue_lift_30d: null,
  margin_before: null,
  margin_7d_after: null,
  margin_30d_after: null,
  margin_delta: null,
  scout_evidence: null,
  analyst_evidence: null,
  strategist_evidence: null,
  product_category: null,
  store_platform: null,
  measurement_status: 'measured_7d',
};

function pageOf(items: ReadonlyArray<object>) {
  return { items, total: items.length, page: 1, page_size: 20, total_pages: items.length > 0 ? 1 : 0 };
}

/** The list route (slash included) answers `listPage()`, the accuracy route ACCURACY; other paths 404. */
function backendAnswers(listPage: () => Response) {
  server.use(
    http.all(`${API}/api/v1/*`, ({ request }) => {
      const { pathname } = new URL(request.url);
      if (request.method === 'GET' && pathname === '/api/v1/outcomes/') return listPage();
      if (request.method === 'GET' && pathname === '/api/v1/outcomes/accuracy') return HttpResponse.json(ACCURACY);
      return HttpResponse.json({ detail: 'Not Found' }, { status: 404 });
    }),
  );
}

function renderDashboard() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
  }
  return render(<OutcomeDashboard days={30} />, { wrapper: Wrapper });
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('OutcomeDashboard outcome list (BUG-478)', () => {
  it('lists each outcome on the page', async () => {
    backendAnswers(() =>
      HttpResponse.json(
        pageOf([
          SENT_WITH_BACKEND_HALF,
          {
            ...SENT_WITH_BACKEND_HALF,
            id: 'out-2',
            outcome_label: 'negative',
            price_after: '44.00',
            price_change_percent: '10.00',
            merchant_decision: 'accepted',
            revenue_lift_7d: -2.0,
          },
        ]),
      ),
    );

    renderDashboard();

    // R5-A: the header counts the outcomes over every page ("{n} recent outcomes" before).
    expect(await screen.findByText('2 outcomes')).toBeTruthy();
    expect(screen.queryByText(EMPTY_STATE)).toBeNull();
    for (const text of ['$36.00', '$44.00', '-10.0%', '+10.0%', 'Modified', 'Accepted', '+5.0%', '-2.0%']) {
      expect(screen.getByText(text)).toBeTruthy();
    }
    expect(screen.queryByText('Decision not recorded')).toBeNull();
  });

  it('shows the empty state for an empty page', async () => {
    backendAnswers(() => HttpResponse.json(pageOf([])));

    renderDashboard();

    expect(await screen.findByText(EMPTY_STATE)).toBeTruthy();
    expect(screen.queryByText(/^(Latest .+ of .+ outcomes|[\d,]+ outcomes?)$/)).toBeNull();
  });

  it('shows the row of an outcome from a backend without the BUG-478 backend half, with no NaN', async () => {
    backendAnswers(() => HttpResponse.json(pageOf([SENT_BEFORE_BACKEND_HALF])));

    const { container } = renderDashboard();

    // Not "1 measured outcome": nothing says this outcome is measured.
    expect(await screen.findByText('1 outcome')).toBeTruthy();
    for (const text of ['$40.00', '$36.00', '-10.0%', '82% conf']) {
      expect(screen.getByText(text, { exact: false })).toBeTruthy();
    }
    // R5-A: the decision it leaves out is shown as not recorded, not as a blank cell.
    expect(screen.getByText('Decision not recorded')).toBeTruthy();
    // R7-C (BUG-495): so is the measurement status it leaves out. "Measuring" (as before) would
    // claim the outcome waits for a window; it may be rejected, failed or fully measured.
    expect(screen.getByText('Measurement status not recorded')).toBeTruthy();
    expect(screen.queryByText('Measuring')).toBeNull();
    expect(container.textContent).not.toMatch(/NaN|undefined/);
  });
});
