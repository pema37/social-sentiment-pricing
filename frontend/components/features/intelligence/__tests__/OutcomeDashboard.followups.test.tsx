// frontend/components/features/intelligence/__tests__/OutcomeDashboard.followups.test.tsx
//
// R9-F (R7-C follow-ups, BUG-495 follow-up):
// - The summary strip showed overall_success_rate as the API sends it, a percentage string
//   ("59.70"), without "%", and total_revenue_impact, a sum of money ("4210.00"), as it came. They
//   read "59.7%" and "+4,210.00" now, under "Revenue Impact ... (store currency)": the API does not say
//   the currency, so no symbol is invented.
// - When a refresh of the summary failed while figures were shown, the strip kept them without a
//   word; the list says so in the same case. The strip now does too, in its own live region.
// - Rows that never will be measured (rejected, expired, undecided) showed the backend's
//   "Inconclusive" in the Result column, which says a measurement happened. They show a dash read
//   out as "Not measured"; measured rows keep the backend's label.
//
// The real hooks, API functions and client run; msw answers like the backend.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { OutcomeDashboard } from '@/components/features/intelligence/OutcomeDashboard';
import type { AccuracyStats, RecommendationOutcome } from '@/types/outcome';

const API = 'http://localhost:8000';
const SUMMARY_REFRESH_FAILED = "Couldn't refresh the outcome summary. Showing the figures loaded earlier.";
const LIST_REFRESH_FAILED = /Couldn.t refresh the outcome list/;

const ACCURACY: AccuracyStats = {
  period_days: 30,
  total_outcomes: 134,
  positive_count: 80,
  negative_count: 30,
  neutral_count: 20,
  inconclusive_count: 4,
  overall_success_rate: '59.70',
  avg_outcome_score: '0.21',
  total_revenue_impact: '4210.00',
  avg_revenue_change_percent: '6.10',
  by_rule_type: {},
  top_performing_rules: [],
  worst_performing_rules: [],
};

/** An outcome measured at 7 days, labelled `outcome_label`; overrides on top. */
function sentOutcome(overrides: Partial<RecommendationOutcome> = {}): RecommendationOutcome {
  return {
    id: 'out-1',
    user_id: 'user-1',
    recommendation_id: 'rec-1',
    product_id: 'prod-1',
    rule_id: null,
    rule_type: null,
    recommendation_source: 'rule_based',
    price_before: '40.00',
    price_after: '44.00',
    price_change_percent: '10.00',
    sales_count_before: 12,
    units_sold_before: 15,
    revenue_before: '600.00',
    avg_daily_sales_before: '1.71',
    sales_count_after: 12,
    units_sold_after: 15,
    revenue_after: '600.00',
    avg_daily_sales_after: '1.71',
    revenue_change: '0.00',
    revenue_change_percent: '0.00',
    units_change: 0,
    units_change_percent: '0.00',
    outcome_score: '0.00',
    outcome_label: 'inconclusive',
    original_confidence: '0.82',
    confidence_elasticity: null,
    confidence_position: null,
    confidence_urgency: null,
    confidence_data_quality: null,
    elasticity_estimate: null,
    urgency_score: null,
    sentiment_score: null,
    competitive_position_index: null,
    competitor_count: null,
    data_completeness: null,
    merchant_decision: 'accepted',
    actual_price_set: '44.00',
    merchant_modification_percent: 0,
    decided_at: '2026-11-20T10:00:00Z',
    revenue_7d_after: '601.00',
    revenue_14d_after: null,
    revenue_30d_after: null,
    units_7d_after: 15,
    units_14d_after: null,
    units_30d_after: null,
    revenue_lift_7d: 0.17,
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
    store_platform: 'shopify',
    measurement_status: 'measured_7d',
    price_applied_at: '2026-11-20T10:00:00Z',
    measurement_window_hours: 168,
    measured_at: '2026-11-27T10:00:00Z',
    created_at: '2026-11-20T10:00:00Z',
    ...overrides,
  };
}

/** A rejected recommendation as record_merchant_decision stores it: measured_30d at once, nothing measured. */
function rejectedOutcome(): RecommendationOutcome {
  return sentOutcome({
    id: 'out-rejected',
    merchant_decision: 'rejected',
    measurement_status: 'measured_30d',
    outcome_label: 'inconclusive',
    revenue_before: '0.00',
    revenue_after: '0.00',
    revenue_7d_after: null,
    units_7d_after: null,
    revenue_lift_7d: null,
  });
}

function pageOf(items: ReadonlyArray<object>) {
  return { items, total: items.length, page: 1, page_size: 20, total_pages: 1 };
}

let summaryRequests = 0;

/** From now on the accuracy route answers `answerSummary()` and the list route `answerList()`. */
function backendAnswers(
  answerSummary: () => Response,
  answerList: () => Response = () => HttpResponse.json(pageOf([sentOutcome()])),
) {
  server.use(
    http.all(`${API}/api/v1/*`, ({ request }) => {
      const { pathname } = new URL(request.url);
      if (request.method === 'GET' && pathname === '/api/v1/outcomes/accuracy') {
        summaryRequests += 1;
        return answerSummary();
      }
      if (request.method === 'GET' && pathname === '/api/v1/outcomes/') return answerList();
      return HttpResponse.json({ detail: 'Not Found' }, { status: 404 });
    }),
  );
}

const fails = () => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 });

function newQueryClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
}

function renderDashboard(queryClient: QueryClient = newQueryClient()) {
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  }
  return render(<OutcomeDashboard days={30} />, { wrapper: Wrapper });
}

function summaryStrip() {
  return screen.getByRole('region', { name: 'Outcome summary' });
}

function outcomeList() {
  return screen.getByRole('region', { name: 'Outcome list' });
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  summaryRequests = 0;
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('OutcomeDashboard summary strip: what the figures are (R9-F)', () => {
  it('shows the success rate as a percentage and the revenue impact as an amount, inventing no currency', async () => {
    backendAnswers(() => HttpResponse.json(ACCURACY));

    renderDashboard();

    expect(await screen.findByText('59.7%')).toBeTruthy();
    expect(screen.getByText('+4,210.00')).toBeTruthy();
    expect(screen.getByText('Revenue Impact, First 7 Days (store currency)')).toBeTruthy();
    const strip = summaryStrip();
    // The bare API strings were shown before.
    expect(within(strip).queryByText('59.70')).toBeNull();
    expect(within(strip).queryByText('4210.00')).toBeNull();
    // No currency the API does not give.
    expect(strip.textContent).not.toMatch(/[$€£¥]|USD|EUR/);
  });

  it('shows a loss with a minus sign', async () => {
    backendAnswers(() => HttpResponse.json({ ...ACCURACY, total_revenue_impact: '-96.50' }));

    renderDashboard();

    expect(await screen.findByText('-96.50')).toBeTruthy();
  });

  it('shows dashes read out as "No conclusive outcomes yet", not "0.0%" and "0.00", when every outcome is inconclusive', async () => {
    backendAnswers(() =>
      HttpResponse.json({ ...ACCURACY, total_outcomes: 3, positive_count: 0, negative_count: 0, neutral_count: 0, inconclusive_count: 3, overall_success_rate: '0', avg_outcome_score: '0' }),
    );

    renderDashboard();

    // The success rate, and the average score (BUG-1099)
    expect(await screen.findAllByText('No conclusive outcomes yet')).toHaveLength(2);
    expect(within(summaryStrip()).queryByText('0.0%')).toBeNull();
    expect(within(summaryStrip()).queryByText('0')).toBeNull();
  });
});

describe('OutcomeDashboard summary strip: a refresh that fails while figures are shown (R9-F)', () => {
  it('keeps the figures and says so in a live region that was already there, empty, with a retry', async () => {
    const queryClient = newQueryClient();
    backendAnswers(() => HttpResponse.json(ACCURACY));
    renderDashboard(queryClient);
    expect(await screen.findByText('59.7%')).toBeTruthy();
    expect(await screen.findByText('1 outcome')).toBeTruthy();

    const before = within(summaryStrip())
      .queryAllByRole('status')
      .filter((region) => region.textContent === '');
    expect(before).toHaveLength(1);
    const liveRegion = before[0];
    expect(screen.queryByText(SUMMARY_REFRESH_FAILED)).toBeNull();

    backendAnswers(fails);
    await act(() => queryClient.refetchQueries());

    const message = await screen.findByText(SUMMARY_REFRESH_FAILED);
    expect(message).toBe(liveRegion);
    expect(liveRegion.querySelector('button')).toBeNull();
    // The figures loaded earlier stay, and the strip does not turn into the load error.
    expect(screen.getByText('59.7%')).toBeTruthy();
    expect(screen.getByText('+4,210.00')).toBeTruthy();
    expect(screen.queryByText(/Couldn.t load the outcome summary/)).toBeNull();
    // The list's refresh worked: no notice there.
    expect(within(outcomeList()).queryByText(LIST_REFRESH_FAILED)).toBeNull();

    backendAnswers(() => HttpResponse.json({ ...ACCURACY, overall_success_rate: '61.25' }));
    const requestsBefore = summaryRequests;
    const tryAgain = screen.getByRole('button', { name: 'Try again', description: SUMMARY_REFRESH_FAILED });
    tryAgain.focus();
    fireEvent.click(tryAgain);

    expect(document.activeElement).toBe(summaryStrip());
    expect(await screen.findByText('61.3%')).toBeTruthy();
    await waitFor(() => expect(liveRegion.textContent).toBe(''));
    expect(liveRegion.isConnected).toBe(true);
    expect(summaryRequests).toBe(requestsBefore + 1);
  });

  it('says nothing in the strip when only the list refresh fails', async () => {
    const queryClient = newQueryClient();
    backendAnswers(() => HttpResponse.json(ACCURACY));
    renderDashboard(queryClient);
    expect(await screen.findByText('1 outcome')).toBeTruthy();
    expect(await screen.findByText('59.7%')).toBeTruthy();

    backendAnswers(() => HttpResponse.json(ACCURACY), fails);
    await act(() => queryClient.refetchQueries());

    expect(await within(outcomeList()).findByText(LIST_REFRESH_FAILED)).toBeTruthy();
    expect(screen.queryByText(SUMMARY_REFRESH_FAILED)).toBeNull();
  });
});

describe('OutcomeDashboard Result column: outcomes that never will be measured (R9-F, BUG-495 follow-up)', () => {
  it('shows a dash read out as "Not measured" for a rejected recommendation, not "Inconclusive"', async () => {
    backendAnswers(() => HttpResponse.json(ACCURACY), () => HttpResponse.json(pageOf([rejectedOutcome()])));

    renderDashboard();
    expect(await screen.findByText('1 outcome')).toBeTruthy();

    const list = outcomeList();
    expect(within(list).queryByText('Inconclusive')).toBeNull();
    // The Result column's dash and the Lift column both say it.
    const notMeasured = within(list).getAllByText('Not measured');
    expect(notMeasured).toHaveLength(2);
    const resultDash = notMeasured.find((el) => el.className.includes('sr-only'));
    expect(resultDash).toBeTruthy();
    const visibleDash = resultDash?.previousElementSibling;
    expect(visibleDash?.textContent).toBe('—');
    expect(visibleDash?.getAttribute('aria-hidden')).toBe('true');
    expect(visibleDash?.getAttribute('title')).toBe('Not measured');
  });

  // R9-F review follow-up: record_merchant_decision stores every new outcome labelled
  // "inconclusive"; only a measured window relabels it.
  it('shows a dash read out as "Not measured yet" for an accepted price still waiting for its first window, not "Inconclusive"', async () => {
    const waiting = sentOutcome({
      id: 'out-waiting',
      measurement_status: 'decision_recorded',
      outcome_label: 'inconclusive',
      revenue_before: '0.00',
      revenue_after: '0.00',
      revenue_7d_after: null,
      units_7d_after: null,
      revenue_lift_7d: null,
    });
    backendAnswers(() => HttpResponse.json(ACCURACY), () => HttpResponse.json(pageOf([waiting])));

    renderDashboard();
    expect(await screen.findByText('1 outcome')).toBeTruthy();

    const list = outcomeList();
    expect(within(list).queryByText('Inconclusive')).toBeNull();
    expect(within(list).getByText('Measuring')).toBeTruthy();
    const resultDash = within(list).getByText('Not measured yet');
    expect(resultDash.className).toContain('sr-only');
    expect(resultDash.previousElementSibling?.textContent).toBe('—');
    expect(resultDash.previousElementSibling?.getAttribute('title')).toBe('Not measured yet');
  });

  it('keeps the backend label for a measured outcome, "Inconclusive" included', async () => {
    backendAnswers(
      () => HttpResponse.json(ACCURACY),
      () => HttpResponse.json(pageOf([sentOutcome(), sentOutcome({ id: 'out-2', outcome_label: 'positive', revenue_lift_7d: 5 })])),
    );

    renderDashboard();
    expect(await screen.findByText('2 outcomes')).toBeTruthy();

    const list = outcomeList();
    expect(within(list).getByText('Inconclusive')).toBeTruthy();
    expect(within(list).getByText('Positive')).toBeTruthy();
    expect(within(list).queryByText('Not measured')).toBeNull();
  });
});
