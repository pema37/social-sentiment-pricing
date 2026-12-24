// frontend/components/features/intelligence/__tests__/OutcomeDashboard.measurement.test.tsx
//
// BUG-495: OutcomeRow never read measurement_status. Every outcome without a lift showed a clock
// and "Measuring", and grey "Pending" bars, including outcomes that will never be measured:
// - a rejected, expired or never-decided recommendation, which record_merchant_decision stores
//   as measured_30d at once, with zero sales and no window;
// - a failed measurement (measurement_failed: the store's sales could not be read; the task never
//   tries it again), before or after a window was measured.
// Each now reads as it is, and "Measuring" is left to outcomes still waiting for a window.
//
// Also found here: the lift the backend sends is a percentage (revenue_lift_7d 5.0 is +5%), and
// the card multiplied it by 100 again: a +5% lift read "+500.0%".
//
// The real hook, API functions and client run; msw answers with the shapes the backend stores
// (backend/services/pricing/outcome_service.py, outcome_measurement.py).

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { OutcomeDashboard } from '@/components/features/intelligence/OutcomeDashboard';
import type { AccuracyStats, MerchantDecision, RecommendationOutcome } from '@/types/outcome';

const API = 'http://localhost:8000';

const ACCURACY: AccuracyStats = {
  period_days: 30,
  total_outcomes: 1,
  positive_count: 0,
  negative_count: 0,
  neutral_count: 0,
  inconclusive_count: 1,
  overall_success_rate: '0.00',
  avg_outcome_score: '0.00',
  total_revenue_impact: '0.00',
  avg_revenue_change_percent: null,
  by_rule_type: {},
  top_performing_rules: [],
  worst_performing_rules: [],
};

const NO_WINDOW = {
  revenue_7d_after: null,
  revenue_14d_after: null,
  revenue_30d_after: null,
  units_7d_after: null,
  units_14d_after: null,
  units_30d_after: null,
  revenue_lift_7d: null,
  revenue_lift_14d: null,
  revenue_lift_30d: null,
} satisfies Partial<RecommendationOutcome>;

/**
 * An applied price as record_merchant_decision stores it (decision_recorded, zero sales until the
 * task reads them, no window), with `overrides`. The price went from $40.00 to $44.00 (+10%).
 */
function storedOutcome(overrides: Partial<RecommendationOutcome> = {}): RecommendationOutcome {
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
    sales_count_before: 0,
    units_sold_before: 0,
    revenue_before: '0.00',
    avg_daily_sales_before: '0.00',
    sales_count_after: 0,
    units_sold_after: 0,
    revenue_after: '0.00',
    avg_daily_sales_after: '0.00',
    revenue_change: '0.00',
    revenue_change_percent: null,
    units_change: 0,
    units_change_percent: null,
    outcome_score: '0.0000',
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
    ...NO_WINDOW,
    margin_before: null,
    margin_7d_after: null,
    margin_30d_after: null,
    margin_delta: null,
    scout_evidence: null,
    analyst_evidence: null,
    strategist_evidence: null,
    product_category: null,
    store_platform: 'shopify',
    measurement_status: 'decision_recorded',
    price_applied_at: '2026-11-20T10:00:00Z',
    measurement_window_hours: 0,
    measured_at: '2026-11-20T10:00:00Z',
    created_at: '2026-11-20T10:00:00Z',
    ...overrides,
  };
}

/** A recommendation the merchant did not apply: measured_30d at once, nothing measured (record_merchant_decision). */
function notApplied(decision: MerchantDecision): RecommendationOutcome {
  return storedOutcome({ merchant_decision: decision, measurement_status: 'measured_30d' });
}

/** The baseline the task records before the first window: 168 hours of $600 (outcome_service.record_baseline). */
const BASELINE = { revenue_before: '600.00', units_sold_before: 15, measurement_window_hours: 168 } satisfies Partial<RecommendationOutcome>;

function pageOf(items: ReadonlyArray<object>) {
  return { items, total: items.length, page: 1, page_size: 20, total_pages: 1 };
}

function backendSends(outcome: object) {
  server.use(
    http.all(`${API}/api/v1/*`, ({ request }) => {
      const { pathname } = new URL(request.url);
      if (request.method === 'GET' && pathname === '/api/v1/outcomes/') return HttpResponse.json(pageOf([outcome]));
      if (request.method === 'GET' && pathname === '/api/v1/outcomes/accuracy') return HttpResponse.json(ACCURACY);
      return HttpResponse.json({ detail: 'Not Found' }, { status: 404 });
    }),
  );
}

async function renderRow(outcome: object) {
  backendSends(outcome);
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  }
  const view = render(<OutcomeDashboard days={30} />, { wrapper: Wrapper });
  await screen.findByText('1 outcome');
  return view;
}

/** The measurement bars of the one row, as a screen reader gets them, and each bar's tooltip. */
function bars() {
  const graphic = screen.getByRole('img', { name: /^7d: / });
  return {
    name: graphic.getAttribute('aria-label'),
    titles: Array.from(graphic.children).map((bar) => bar.getAttribute('title')),
  };
}

/** Every percentage on the card: the price change and the confidence are always there. */
function percentages(container: HTMLElement): string[] {
  return container.textContent?.match(/[+-]?\d+(\.\d+)?%/g) ?? [];
}

const NO_LIFT = ['+10.0%', '82%'];

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('OutcomeDashboard: outcomes that will never be measured do not say "Measuring" (BUG-495)', () => {
  it.each<[MerchantDecision, string, string]>([
    ['rejected', 'Rejected', 'Recommendation rejected'],
    ['expired', 'Expired', 'Recommendation expired'],
    ['pending', 'Pending', 'No decision made'],
  ])('a %s recommendation (measured_30d, zero sales, no window) reads "Not measured"', async (decision, decisionText, reason) => {
    const { container } = await renderRow(notApplied(decision));

    // R9-F: the Lift column says "Not measured", and so does the Result column's dash (read out);
    // the Result column no longer shows the backend's "Inconclusive".
    expect(screen.getAllByText('Not measured')).toHaveLength(2);
    expect(screen.queryByText('Inconclusive')).toBeNull();
    expect(screen.getByText(reason)).toBeTruthy();
    expect(screen.getByText(decisionText)).toBeTruthy();
    expect(screen.queryByText('Measuring')).toBeNull();
    expect(bars()).toEqual({
      name: '7d: Not measured, 14d: Not measured, 30d: Not measured',
      titles: ['7d: Not measured', '14d: Not measured', '30d: Not measured'],
    });
    // Its zero sales are not shown as a lift, nor the outcome as fully measured.
    expect(percentages(container)).toEqual(NO_LIFT);
    expect(container.textContent).not.toMatch(/Fully measured/);
  });

  it('a failed measurement with nothing measured reads "Measurement failed", with why', async () => {
    const { container } = await renderRow(storedOutcome({ measurement_status: 'measurement_failed', measured_at: '2026-11-27T02:00:00Z' }));

    expect(screen.getByText('Measurement failed')).toBeTruthy();
    expect(screen.getByText("Couldn't get sales data")).toBeTruthy();
    expect(screen.queryByText('Measuring')).toBeNull();
    expect(bars().name).toBe('7d: Not measured, 14d: Not measured, 30d: Not measured');
    expect(percentages(container)).toEqual(NO_LIFT);
  });

  it('a measurement that failed after 7 days keeps the 7-day lift, says it failed, and leaves 14d and 30d not measured', async () => {
    await renderRow(
      storedOutcome({
        ...BASELINE,
        measurement_status: 'measurement_failed',
        revenue_7d_after: '627.00',
        units_7d_after: 16,
        revenue_lift_7d: 4.5,
      }),
    );

    expect(screen.getByText('+4.5%').parentElement?.textContent).toMatch(/^\+4\.5%\s*7d/);
    expect(screen.getByText('Measurement failed')).toBeTruthy();
    expect(screen.queryByText('Measuring')).toBeNull();
    expect(bars()).toEqual({
      name: '7d: +4.5% lift, 14d: Not measured, 30d: Not measured',
      titles: ['7d: +4.5% lift', '14d: Not measured', '30d: Not measured'],
    });
  });
});

describe('OutcomeDashboard: outcomes still waiting for a window say "Measuring"', () => {
  it('an applied price not measured yet (decision_recorded)', async () => {
    const { container } = await renderRow(storedOutcome());

    expect(screen.getByText('Measuring')).toBeTruthy();
    expect(bars().name).toBe('7d: Pending, 14d: Pending, 30d: Pending');
    expect(percentages(container)).toEqual(NO_LIFT);
  });

  it('a row from before the multi-window measurement (single_measured), due at 7 days', async () => {
    await renderRow(storedOutcome({ ...BASELINE, measurement_status: 'single_measured', measurement_window_hours: 48 }));

    expect(screen.getByText('Measuring')).toBeTruthy();
    expect(bars().name).toBe('7d: Pending, 14d: Pending, 30d: Pending');
  });

  it('an outcome awaiting the decision says so', async () => {
    await renderRow(storedOutcome({ measurement_status: 'awaiting_decision', merchant_decision: 'pending', decided_at: null }));

    expect(screen.getByText('Awaiting decision')).toBeTruthy();
    expect(screen.queryByText('Measuring')).toBeNull();
  });
});

describe('OutcomeDashboard: measured lifts, as the percentages the backend sends', () => {
  it('measured at 7 days: +5.0% for a lift of 5.0, not +500.0%', async () => {
    const { container } = await renderRow(
      storedOutcome({ ...BASELINE, measurement_status: 'measured_7d', revenue_7d_after: '630.00', units_7d_after: 16, revenue_lift_7d: 5.0 }),
    );

    expect(screen.getByText('+5.0%').parentElement?.textContent).toMatch(/^\+5\.0%\s*7d$/);
    expect(container.textContent).not.toMatch(/500\.0%/);
    expect(bars()).toEqual({
      name: '7d: +5.0% lift, 14d: Pending, 30d: Pending',
      titles: ['7d: +5.0% lift', '14d: Pending', '30d: Pending'],
    });
  });

  it('a fall in revenue: -40.0% for a lift of -40.0', async () => {
    await renderRow(
      storedOutcome({ ...BASELINE, measurement_status: 'measured_7d', revenue_7d_after: '360.00', units_7d_after: 9, revenue_lift_7d: -40.0 }),
    );

    expect(screen.getByText('-40.0%')).toBeTruthy();
    expect(bars().titles[0]).toBe('7d: -40.0% lift');
  });

  it('fully measured: the 30-day lift, every window measured', async () => {
    await renderRow(
      storedOutcome({
        ...BASELINE,
        outcome_label: 'positive',
        measurement_status: 'measured_30d',
        revenue_7d_after: '630.00',
        revenue_14d_after: '1296.00',
        revenue_30d_after: '2880.00',
        units_7d_after: 16,
        units_14d_after: 33,
        units_30d_after: 72,
        revenue_lift_7d: 5.0,
        revenue_lift_14d: 8.0,
        revenue_lift_30d: 12.0,
      }),
    );

    expect(screen.getByText('+12.0%').parentElement?.textContent).toMatch(/^\+12\.0%\s*30d$/);
    expect(screen.queryByText('Measuring')).toBeNull();
    expect(bars().name).toBe('7d: +5.0% lift, 14d: +8.0% lift, 30d: +12.0% lift');
  });

  it('fully measured without a baseline (no lift figure): says so, with no number', async () => {
    const { container } = await renderRow(
      storedOutcome({
        measurement_status: 'measured_30d',
        revenue_7d_after: '120.00',
        revenue_14d_after: '250.00',
        revenue_30d_after: '540.00',
        units_7d_after: 3,
        units_14d_after: 6,
        units_30d_after: 13,
      }),
    );

    expect(screen.getByText('No lift figure')).toBeTruthy();
    expect(screen.getByText('No baseline to compare with')).toBeTruthy();
    expect(screen.queryByText('Measuring')).toBeNull();
    expect(bars().name).toBe('7d: Measured, no lift figure, 14d: Measured, no lift figure, 30d: Measured, no lift figure');
    expect(percentages(container)).toEqual(NO_LIFT);
  });
});

describe('OutcomeDashboard: a status the card cannot read is not guessed', () => {
  function withoutKeys(outcome: RecommendationOutcome, keys: ReadonlyArray<keyof RecommendationOutcome>) {
    const sent: Record<string, unknown> = { ...outcome };
    for (const key of keys) Reflect.deleteProperty(sent, key);
    return sent;
  }

  it('a backend without the BUG-478 backend half (no status, decision or window): a dash, read out, not "Measuring"', async () => {
    const { container } = await renderRow(
      withoutKeys(storedOutcome({ ...BASELINE, measurement_window_hours: 48 }), [
        'merchant_decision',
        'measurement_status',
        ...(Object.keys(NO_WINDOW) as Array<keyof typeof NO_WINDOW>),
      ]),
    );

    const placeholder = screen.getByText('Measurement status not recorded');
    expect(placeholder.className).toContain('sr-only');
    expect(placeholder.parentElement?.querySelector('[aria-hidden="true"]')?.textContent).toBe('—');
    expect(screen.queryByText('Measuring')).toBeNull();
    expect(bars().name).toBe('7d: Not recorded, 14d: Not recorded, 30d: Not recorded');
    expect(container.textContent).not.toMatch(/undefined|NaN|null/);
  });

  it('a status value the card does not know reads the same way', async () => {
    await renderRow({ ...storedOutcome(), measurement_status: 'measured_60d' });

    expect(screen.getByText('Measurement status not recorded')).toBeTruthy();
    expect(screen.queryByText('Measuring')).toBeNull();
  });
});
