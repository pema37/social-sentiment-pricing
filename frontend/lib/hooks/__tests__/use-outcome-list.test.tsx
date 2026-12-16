// frontend/lib/hooks/__tests__/use-outcome-list.test.tsx
//
// BUG-478: the outcome list hooks read GET /api/v1/outcomes/, which answers one page,
// {items, total, page, page_size, total_pages}. Their API is unchanged: useOutcomes gives the
// outcomes on the page, useOutcomeCards gives them as cards, useProductBestLift the best lift
// among them, and the `limit` their callers pass goes out as page_size.
//
// The real outcomesApi and API client run. msw answers like the backend's routing (FastAPI with
// redirect_slashes=False: /api/v1/outcomes without the slash is a 404) and records each request.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { useOutcomeCardPage, useOutcomeCards, useOutcomes, useProductBestLift } from '@/lib/hooks/use-outcomes';
import type { RecommendationOutcome } from '@/types/outcome';

const API = 'http://localhost:8000';
const LIST_URL = `${API}/api/v1/outcomes/`;
const PRODUCT_ID = '6b0c2f4e-1a2b-4c3d-8e9f-0a1b2c3d4e5f';

let requested: string[] = [];

/** Answers GET /api/v1/outcomes/ (slash included) with `answer()`; any other path is a 404. */
function backendAnswers(answer: () => Response) {
  server.use(
    http.all(`${API}/api/v1/*`, ({ request }) => {
      requested.push(`${request.method} ${request.url}`);
      if (request.method === 'GET' && new URL(request.url).pathname === '/api/v1/outcomes/') return answer();
      return HttpResponse.json({ detail: 'Not Found' }, { status: 404 });
    }),
  );
}

function pageOf(items: ReadonlyArray<object>) {
  return { items, total: items.length, page: 1, page_size: 20, total_pages: items.length > 0 ? 1 : 0 };
}

/** An outcome measured at 7 days, as the list route sends it with the BUG-478 backend half. */
function sentOutcome(overrides: Partial<RecommendationOutcome> = {}): RecommendationOutcome {
  return {
    id: 'out-1',
    user_id: 'user-1',
    recommendation_id: 'rec-1',
    product_id: PRODUCT_ID,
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

function createWrapper() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
  };
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  requested = [];
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('useOutcomeCards (BUG-478)', () => {
  it("reads the page OutcomeDashboard asks for and gives its outcomes as cards", async () => {
    const outcomes = [sentOutcome(), sentOutcome({ id: 'out-2', outcome_label: 'negative', revenue_lift_7d: -0.03 })];
    backendAnswers(() => HttpResponse.json(pageOf(outcomes)));

    const { result } = renderHook(() => useOutcomeCards({ days: 30, limit: 20 }), { wrapper: createWrapper() });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(requested).toEqual([`GET ${LIST_URL}?days=30&page_size=20`]);
    expect(result.current.data?.map((card) => [card.id, card.outcomeLabel, card.priceChange, card.measurementWindows[0]])).toEqual([
      ['out-1', 'positive', { from: 40, to: 36, percent: -10 }, { window: '7d', revenue: 310.5, units: 14, lift: 0.05, measured: true }],
      ['out-2', 'negative', { from: 40, to: 36, percent: -10 }, { window: '7d', revenue: 310.5, units: 14, lift: -0.03, measured: true }],
    ]);
  });

  it('gives no cards for an empty page', async () => {
    backendAnswers(() => HttpResponse.json(pageOf([])));

    const { result } = renderHook(() => useOutcomeCards({ days: 30, limit: 20 }), { wrapper: createWrapper() });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual([]);
  });

  it('reports an error, with no cards, when the route answers an error', async () => {
    backendAnswers(() => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 }));

    const { result } = renderHook(() => useOutcomeCards({ days: 30, limit: 20 }), { wrapper: createWrapper() });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data).toBeUndefined();
    expect(requested).toEqual([`GET ${LIST_URL}?days=30&page_size=20`]);
  });
});

// The dashboard's header counts every outcome the route has, not the 20 on the page: the page's
// total comes with the cards (R5-A, after BUG-478).
describe('useOutcomeCardPage (the cards with the total of the list route)', () => {
  it('gives the cards on the page with how many outcomes there are over every page', async () => {
    const outcomes = [sentOutcome(), sentOutcome({ id: 'out-2', outcome_label: 'negative', revenue_lift_7d: -0.03 })];
    backendAnswers(() => HttpResponse.json({ ...pageOf(outcomes), total: 134, total_pages: 7 }));

    const { result } = renderHook(() => useOutcomeCardPage({ days: 30, limit: 20 }), { wrapper: createWrapper() });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(requested).toEqual([`GET ${LIST_URL}?days=30&page_size=20`]);
    expect(result.current.data?.total).toBe(134);
    expect(result.current.data?.cards.map((card) => [card.id, card.outcomeLabel, card.merchantDecision])).toEqual([
      ['out-1', 'positive', 'accepted'],
      ['out-2', 'negative', 'accepted'],
    ]);
  });

  it('gives no cards and a total of 0 for an empty page', async () => {
    backendAnswers(() => HttpResponse.json(pageOf([])));

    const { result } = renderHook(() => useOutcomeCardPage({ days: 30, limit: 20 }), { wrapper: createWrapper() });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual({ cards: [], total: 0 });
  });

  it('reports an error, with no page, when the route answers an error', async () => {
    backendAnswers(() => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 }));

    const { result } = renderHook(() => useOutcomeCardPage({ days: 30, limit: 20 }), { wrapper: createWrapper() });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data).toBeUndefined();
  });

  it('keeps its own cache entry: useOutcomeCards still gives an array for the same query', async () => {
    backendAnswers(() => HttpResponse.json({ ...pageOf([sentOutcome()]), total: 41, total_pages: 3 }));
    const params = { days: 30, limit: 20 };

    const { result } = renderHook(() => ({ cards: useOutcomeCards(params), page: useOutcomeCardPage(params) }), {
      wrapper: createWrapper(),
    });

    await waitFor(() => expect(result.current.cards.isSuccess && result.current.page.isSuccess).toBe(true));
    expect(result.current.cards.data?.map((card) => card.id)).toEqual(['out-1']);
    expect(result.current.page.data?.total).toBe(41);
    expect(result.current.page.data?.cards.map((card) => card.id)).toEqual(['out-1']);
  });
});

describe('useOutcomes (BUG-478)', () => {
  it('gives the outcomes on the page as a list', async () => {
    const outcomes = [sentOutcome(), sentOutcome({ id: 'out-2' })];
    backendAnswers(() => HttpResponse.json(pageOf(outcomes)));

    const { result } = renderHook(() => useOutcomes({ product_id: PRODUCT_ID, days: 90, limit: 10 }), {
      wrapper: createWrapper(),
    });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual(outcomes);
    expect(requested).toEqual([`GET ${LIST_URL}?product_id=${PRODUCT_ID}&days=90&page_size=10`]);
  });
});

describe('useProductBestLift (BUG-478)', () => {
  it('finds the best lift among the outcomes on the page', async () => {
    backendAnswers(() =>
      HttpResponse.json(pageOf([sentOutcome(), sentOutcome({ id: 'out-2', revenue_lift_30d: 0.12 })])),
    );

    const { result } = renderHook(() => useProductBestLift(PRODUCT_ID), { wrapper: createWrapper() });

    await waitFor(() => expect(result.current.outcomeCount).toBe(2));
    expect(result.current).toEqual({ lift: 0.12, window: '30d', outcomeCount: 2 });
    expect(requested).toEqual([`GET ${LIST_URL}?product_id=${PRODUCT_ID}&days=90&page_size=10`]);
  });

  it('has no lift when the backend does not send the lift fields', async () => {
    const withoutLifts: Record<string, unknown> = { ...sentOutcome() };
    for (const key of ['revenue_lift_7d', 'revenue_lift_14d', 'revenue_lift_30d']) Reflect.deleteProperty(withoutLifts, key);
    backendAnswers(() => HttpResponse.json(pageOf([withoutLifts])));

    const { result } = renderHook(() => useProductBestLift(PRODUCT_ID), { wrapper: createWrapper() });

    await waitFor(() => expect(result.current.outcomeCount).toBe(1));
    expect(result.current).toEqual({ lift: null, window: 'none', outcomeCount: 1 });
  });
});
