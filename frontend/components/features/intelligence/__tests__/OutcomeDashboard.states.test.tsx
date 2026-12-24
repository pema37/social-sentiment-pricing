// frontend/components/features/intelligence/__tests__/OutcomeDashboard.states.test.tsx
//
// BUG-491: the Outcome Tracking card read only isLoading and data from its list hook. A failed
// list request (the 404 of BUG-478, a 5xx, a network failure) left data undefined and isLoading
// false, so the card showed its empty state, "No measured outcomes yet": merchants were told they
// had no outcomes when the request had failed (query errors are not toasted, see app/providers.tsx).
// The card now has four distinct states: loading, error (with a retry), empty and the list, and a
// list still shown after a failed refresh says so.
//
// BUG-478 follow-up: a backend without the BUG-478 backend half leaves merchant_decision and
// measurement_status out of the list. The Decision cell shows a dash, read out as
// "Decision not recorded", instead of nothing.
//
// The header counts the outcomes over every page (the total the list route sends), not the at most
// 20 on the page: "Latest 20 of 134 outcomes". It does not call them measured: the route counts
// every outcome whose measured_at is in the window, and the backend sets measured_at when it
// records the merchant's decision, so outcomes not measured yet (shown as "Measuring") count too.
//
// R7-C (R5-A review): the loading status has text a screen reader reads; the refresh-failed
// message goes into a live region that is already in the page, empty, so it is announced; after
// "Try again" the focus stays in the outcome list instead of dropping to the page; a refresh that
// fails over an empty page no longer says it shows "the outcomes loaded earlier"; and the empty
// state says what the card lists and when an outcome appears (it said outcomes appear once
// accepted and measured: they appear at the decision, and a rejected one is never measured).
//
// The real hook, API functions and client run; msw answers like the backend.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { OutcomeDashboard } from '@/components/features/intelligence/OutcomeDashboard';
import type { AccuracyStats, RecommendationOutcome } from '@/types/outcome';

const API = 'http://localhost:8000';
const LIST_URL = `${API}/api/v1/outcomes/`;
// R7-C: the empty state's new copy (it was "No measured outcomes yet. Outcomes appear after
// recommendations are accepted and measured at 7/14/30 day windows.").
const EMPTY_STATE = /No outcomes recorded or measured in the last 30 days/;
const LIST_FAILED = /Couldn.t load your outcomes/;
const REFRESH_FAILED = /Couldn.t refresh the outcome list/;
/** The header's count, in either of its forms. */
const COUNT_HEADER = /^(Latest [\d,]+ of [\d,]+ outcomes|[\d,]+ outcomes?)$/;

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

/** An outcome measured at 7 days, as the list route sends it with the BUG-478 backend half. */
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
    price_after: '36.00',
    price_change_percent: '-10.00',
    sales_count_before: 12,
    units_sold_before: 15,
    revenue_before: '600.00',
    avg_daily_sales_before: '1.71',
    sales_count_after: 14,
    units_sold_after: 18,
    revenue_after: '648.00',
    avg_daily_sales_after: '2.00',
    revenue_change: '48.00',
    revenue_change_percent: '8.00',
    units_change: 3,
    units_change_percent: '20.00',
    outcome_score: '0.65',
    outcome_label: 'positive',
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
    actual_price_set: null,
    merchant_modification_percent: null,
    decided_at: null,
    revenue_7d_after: '310.50',
    revenue_14d_after: null,
    revenue_30d_after: null,
    units_7d_after: 14,
    units_14d_after: null,
    units_30d_after: null,
    revenue_lift_7d: 0.05,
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
    price_applied_at: '2026-11-20T10:00:00Z',
    measurement_window_hours: 48,
    measured_at: '2026-11-27T10:00:00Z',
    created_at: '2026-11-20T10:05:00Z',
    ...overrides,
  };
}

/** `count` outcomes with ids out-1, out-2, … */
function outcomes(count: number): RecommendationOutcome[] {
  return Array.from({ length: count }, (_, i) => sentOutcome({ id: `out-${i + 1}` }));
}

/** A page as list_outcomes answers it; the total is the number of items unless given. */
function pageOf(items: ReadonlyArray<object>, total = items.length) {
  return { items, total, page: 1, page_size: 20, total_pages: Math.ceil(total / 20) };
}

const failures: Array<[string, () => Response]> = [
  ['a 404, the BUG-478 failure', () => HttpResponse.json({ detail: 'Not Found' }, { status: 404 })],
  ['a 500', () => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 })],
  ['a network failure', () => HttpResponse.error()],
];

let listRequests: string[] = [];

/**
 * From now on GET /api/v1/outcomes/ (slash included) answers `answerList()` and the accuracy route
 * ACCURACY; any other path is a 404. A later call replaces the earlier answers.
 */
function backendAnswers(answerList: () => Response | Promise<Response>) {
  server.use(
    http.all(`${API}/api/v1/*`, ({ request }) => {
      const { pathname } = new URL(request.url);
      if (request.method === 'GET' && pathname === '/api/v1/outcomes/') {
        listRequests.push(request.url);
        return answerList();
      }
      if (request.method === 'GET' && pathname === '/api/v1/outcomes/accuracy') return HttpResponse.json(ACCURACY);
      return HttpResponse.json({ detail: 'Not Found' }, { status: 404 });
    }),
  );
}

function newQueryClient() {
  return new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
}

function renderDashboard(queryClient: QueryClient = newQueryClient()) {
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  }
  return render(<OutcomeDashboard days={30} />, { wrapper: Wrapper });
}

function loadingIndicator() {
  return screen.queryByRole('status', { name: 'Loading outcomes' });
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  listRequests = [];
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('OutcomeDashboard: a failed list request (BUG-491)', () => {
  it.each(failures)('shows an error with a retry, not the empty state, after %s', async (_, failure) => {
    backendAnswers(failure);

    renderDashboard();

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toMatch(LIST_FAILED);
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
    expect(screen.queryByText(EMPTY_STATE)).toBeNull();
    expect(loadingIndicator()).toBeNull();
    expect(screen.queryByText(COUNT_HEADER)).toBeNull();
    expect(listRequests).toEqual([`${LIST_URL}?days=30&page_size=20`]);
  });

  it('asks for the list again on Try again, and shows the outcomes when it loads', async () => {
    backendAnswers(() => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 }));
    renderDashboard();
    const tryAgain = await screen.findByRole('button', { name: 'Try again' });

    backendAnswers(() => HttpResponse.json(pageOf(outcomes(2))));
    fireEvent.click(tryAgain);

    expect(await screen.findByText('2 outcomes')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(screen.getAllByText('$36.00')).toHaveLength(2);
    expect(listRequests).toEqual([`${LIST_URL}?days=30&page_size=20`, `${LIST_URL}?days=30&page_size=20`]);
  });

  it('shows the error again when the retry fails too', async () => {
    backendAnswers(() => HttpResponse.json({ detail: 'Not Found' }, { status: 404 }));
    renderDashboard();

    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }));

    await waitFor(() => expect(listRequests).toHaveLength(2));
    expect((await screen.findByRole('alert')).textContent).toMatch(LIST_FAILED);
    expect(screen.queryByText(EMPTY_STATE)).toBeNull();
  });

  it('keeps the outcomes it has when a later refresh fails, says so, and offers a retry', async () => {
    const queryClient = newQueryClient();
    backendAnswers(() => HttpResponse.json(pageOf(outcomes(1))));
    renderDashboard(queryClient);
    expect(await screen.findByText('1 outcome')).toBeTruthy();

    backendAnswers(() => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 }));
    await act(() => queryClient.refetchQueries());

    expect(await screen.findByText(REFRESH_FAILED)).toBeTruthy();
    expect(screen.getByText('1 outcome')).toBeTruthy();
    expect(screen.getByText('$36.00')).toBeTruthy();
    expect(screen.queryByText(LIST_FAILED)).toBeNull();

    backendAnswers(() => HttpResponse.json(pageOf(outcomes(3))));
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));

    expect(await screen.findByText('3 outcomes')).toBeTruthy();
    await waitFor(() => expect(screen.queryByText(REFRESH_FAILED)).toBeNull());
  });
});

describe('OutcomeDashboard: loading and empty states (BUG-491)', () => {
  it('shows only the loading state while the list request is pending', async () => {
    let answer: () => void = () => {};
    const answered = new Promise<void>((resolve) => {
      answer = resolve;
    });
    backendAnswers(async () => {
      await answered;
      return HttpResponse.json(pageOf(outcomes(1)));
    });

    renderDashboard();

    expect(await screen.findByRole('status', { name: 'Loading outcomes' })).toBeTruthy();
    await waitFor(() => expect(listRequests).toHaveLength(1));
    expect(screen.queryByText(EMPTY_STATE)).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(screen.queryByText(COUNT_HEADER)).toBeNull();

    answer();

    expect(await screen.findByText('1 outcome')).toBeTruthy();
    expect(loadingIndicator()).toBeNull();
  });

  it('shows the empty state, and no error, for an empty page', async () => {
    backendAnswers(() => HttpResponse.json(pageOf([])));

    renderDashboard();

    expect(await screen.findByText(EMPTY_STATE)).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(screen.queryByText(REFRESH_FAILED)).toBeNull();
    expect(loadingIndicator()).toBeNull();
    expect(screen.queryByText(COUNT_HEADER)).toBeNull();
  });

  // R7-C: the copy said "Outcomes appear after recommendations are accepted and measured at 7/14/30
  // day windows". An outcome is recorded when a price is applied or a recommendation rejected, and
  // only applied prices are measured (outcome_service.record_merchant_decision,
  // outcome_measurement_tasks._fetch_sales_between).
  it('says what the card lists and when an outcome appears, promising no measurement the backend does not make', async () => {
    backendAnswers(() => HttpResponse.json(pageOf([])));

    renderDashboard();

    expect(await screen.findByText('No outcomes recorded or measured in the last 30 days.')).toBeTruthy();
    expect(
      screen.getByText(
        'An outcome is recorded when a recommended price is applied to your store or you reject a recommendation. ' +
          'Sales after an applied price are measured about 7, 14 and 30 days later.',
      ),
    ).toBeTruthy();
    expect(screen.queryByText(/No measured outcomes yet|appear after recommendations are accepted and measured/)).toBeNull();
  });
});

describe('OutcomeDashboard: what a screen reader gets from the list states (R7-C, R5-A review)', () => {
  /**
   * The live region a failed refresh writes to: in the page, empty, while nothing has failed.
   * Only the list's: since R9-F the summary strip has its own (OutcomeDashboard.followups.test.tsx).
   */
  function emptyLiveRegions() {
    return within(outcomeList())
      .queryAllByRole('status')
      .filter((region) => region.textContent === '');
  }

  function outcomeList() {
    return screen.getByRole('region', { name: 'Outcome list' });
  }

  it('gives the loading status text, not only a label', async () => {
    let answer: () => void = () => {};
    const answered = new Promise<void>((resolve) => {
      answer = resolve;
    });
    backendAnswers(async () => {
      await answered;
      return HttpResponse.json(pageOf(outcomes(1)));
    });

    renderDashboard();

    const status = await screen.findByRole('status', { name: 'Loading outcomes' });
    const text = status.querySelector('.sr-only');
    expect(text?.textContent).toBe('Loading outcomes…');
    expect(status.textContent).toBe('Loading outcomes…');

    answer();
    expect(await screen.findByText('1 outcome')).toBeTruthy();
  });

  it('writes a failed refresh into a live region that was already there, empty', async () => {
    const queryClient = newQueryClient();
    backendAnswers(() => HttpResponse.json(pageOf(outcomes(1))));
    renderDashboard(queryClient);
    expect(await screen.findByText('1 outcome')).toBeTruthy();

    const before = emptyLiveRegions();
    expect(before).toHaveLength(1);
    const liveRegion = before[0];

    backendAnswers(() => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 }));
    await act(() => queryClient.refetchQueries());

    const message = await screen.findByText(REFRESH_FAILED);
    expect(message).toBe(liveRegion);
    expect(liveRegion.getAttribute('role')).toBe('status');
    // The button is not in the live region: only the message is announced.
    expect(liveRegion.querySelector('button')).toBeNull();

    backendAnswers(() => HttpResponse.json(pageOf(outcomes(2))));
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));

    expect(await screen.findByText('2 outcomes')).toBeTruthy();
    await waitFor(() => expect(liveRegion.textContent).toBe(''));
    expect(liveRegion.isConnected).toBe(true);
  });

  it('keeps the focus in the outcome list after Try again in the error state, instead of dropping it to the page', async () => {
    backendAnswers(() => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 }));
    renderDashboard();
    const tryAgain = await screen.findByRole('button', { name: 'Try again' });
    tryAgain.focus();
    expect(document.activeElement).toBe(tryAgain);

    let answer: () => void = () => {};
    const answered = new Promise<void>((resolve) => {
      answer = resolve;
    });
    backendAnswers(async () => {
      await answered;
      return HttpResponse.json(pageOf(outcomes(2)));
    });
    fireEvent.click(tryAgain);

    // The button is gone while the list loads again; the focus is on the list, not on the page.
    expect(await screen.findByRole('status', { name: 'Loading outcomes' })).toBeTruthy();
    expect(tryAgain.isConnected).toBe(false);
    expect(document.activeElement).toBe(outcomeList());
    expect(document.activeElement).not.toBe(document.body);

    answer();
    expect(await screen.findByText('2 outcomes')).toBeTruthy();
    expect(document.activeElement).toBe(outcomeList());
  });

  it('keeps the focus in the outcome list after Try again on a failed refresh', async () => {
    const queryClient = newQueryClient();
    backendAnswers(() => HttpResponse.json(pageOf(outcomes(1))));
    renderDashboard(queryClient);
    expect(await screen.findByText('1 outcome')).toBeTruthy();
    backendAnswers(() => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 }));
    await act(() => queryClient.refetchQueries());
    const tryAgain = await screen.findByRole('button', { name: 'Try again' });
    tryAgain.focus();

    backendAnswers(() => HttpResponse.json(pageOf(outcomes(3))));
    fireEvent.click(tryAgain);

    expect(document.activeElement).toBe(outcomeList());
    expect(await screen.findByText('3 outcomes')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull();
    expect(document.activeElement).toBe(outcomeList());
  });

  it('does not say it shows outcomes loaded earlier when the page loaded earlier was empty', async () => {
    const queryClient = newQueryClient();
    backendAnswers(() => HttpResponse.json(pageOf([])));
    renderDashboard(queryClient);
    expect(await screen.findByText(EMPTY_STATE)).toBeTruthy();

    backendAnswers(() => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 }));
    await act(() => queryClient.refetchQueries());

    expect(await screen.findByText("Couldn't refresh the outcome list.")).toBeTruthy();
    expect(screen.queryByText(/Showing the outcomes loaded earlier/)).toBeNull();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
  });
});

describe('OutcomeDashboard: how many outcomes there are (total of the list route)', () => {
  it.each([
    [134, 'Latest 20 of 134 outcomes'],
    [1234, 'Latest 20 of 1,234 outcomes'],
  ])('counts all %i outcomes, not just the 20 on the page', async (total, header) => {
    backendAnswers(() => HttpResponse.json(pageOf(outcomes(20), total)));

    renderDashboard();

    expect(await screen.findByText(header)).toBeTruthy();
    expect(screen.getAllByText('$36.00')).toHaveLength(20);
    expect(listRequests).toEqual([`${LIST_URL}?days=30&page_size=20`]);
  });

  it.each([
    [1, '1 outcome'],
    [3, '3 outcomes'],
    [20, '20 outcomes'],
  ])('says there are %i outcomes when the page holds them all', async (count, header) => {
    backendAnswers(() => HttpResponse.json(pageOf(outcomes(count))));

    renderDashboard();

    expect(await screen.findByText(header)).toBeTruthy();
    expect(screen.queryByText(/^Latest /)).toBeNull();
  });

  it('never counts fewer outcomes than it shows, whatever the total says', async () => {
    backendAnswers(() => HttpResponse.json(pageOf(outcomes(2), 0)));

    renderDashboard();

    expect(await screen.findByText('2 outcomes')).toBeTruthy();
  });

  // The list route counts outcomes by measured_at, which the backend sets when it records the
  // merchant's decision (status decision_recorded, no window measured yet), so the count also holds
  // outcomes that are still "Measuring". The header must not call them measured.
  it('does not call the outcomes measured when they are not measured yet', async () => {
    const notMeasuredYet = sentOutcome({
      measurement_status: 'decision_recorded',
      revenue_7d_after: null,
      units_7d_after: null,
      revenue_lift_7d: null,
    });
    backendAnswers(() => HttpResponse.json(pageOf([notMeasuredYet])));

    renderDashboard();

    expect(await screen.findByText('1 outcome')).toBeTruthy();
    expect(screen.getByText('Measuring')).toBeTruthy();
    expect(screen.queryByText(/measured outcome/i)).toBeNull();
  });
});

describe('OutcomeDashboard: decision and status a backend may leave out (BUG-478 follow-up)', () => {
  /** The outcome as a backend without the BUG-478 backend half sends it: no decision, no status. */
  function withoutDecisionAndStatus(outcome: RecommendationOutcome): Record<string, unknown> {
    const sent: Record<string, unknown> = { ...outcome };
    Reflect.deleteProperty(sent, 'merchant_decision');
    Reflect.deleteProperty(sent, 'measurement_status');
    return sent;
  }

  it('shows a dash read out as "Decision not recorded" for a decision the backend left out', async () => {
    backendAnswers(() => HttpResponse.json(pageOf([withoutDecisionAndStatus(sentOutcome())])));

    const { container } = renderDashboard();

    const placeholder = await screen.findByText('Decision not recorded');
    expect(placeholder.className).toContain('sr-only');
    const cell = placeholder.parentElement;
    expect(cell?.textContent).toBe('—Decision not recorded');
    expect(cell?.querySelector('[aria-hidden="true"]')?.textContent).toBe('—');
    expect(screen.getByText('1 outcome')).toBeTruthy();
    expect(container.textContent).not.toMatch(/undefined|NaN|null/);
  });

  it('shows the decision when the backend sends it, with no placeholder', async () => {
    backendAnswers(() =>
      HttpResponse.json(
        pageOf([sentOutcome(), sentOutcome({ id: 'out-2', merchant_decision: 'auto_applied' })]),
      ),
    );

    renderDashboard();

    expect(await screen.findByText('Accepted')).toBeTruthy();
    expect(screen.getByText('Auto-applied')).toBeTruthy();
    expect(screen.queryByText('Decision not recorded')).toBeNull();
  });

  it('shows a decision the backend sends as null as not recorded too', async () => {
    const sent: Record<string, unknown> = { ...sentOutcome(), merchant_decision: null, measurement_status: null };
    backendAnswers(() => HttpResponse.json(pageOf([sent])));

    const { container } = renderDashboard();

    expect(await screen.findByText('Decision not recorded')).toBeTruthy();
    expect(container.textContent).not.toMatch(/undefined|NaN|null/);
  });
});
