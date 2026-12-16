// frontend/lib/api/__tests__/outcomes.test.ts
//
// BUG-107: the outcome transformers must tell "measured, and the value is zero" apart from
// "not measured". A revenue of "0" is a measured zero, not a missing value.
//
// The backend's OutcomeResponse (backend/schemas/pricing.py) did not send the multi-window,
// confidence-decomposition, decision, status or evidence fields until the BUG-478 backend half,
// so from a backend without that change they arrive as `undefined`, not `null`. The
// transformers must treat an absent field like `null`.
//
// BUG-478: outcomesApi.list asked for /api/v1/outcomes?days=…&limit=…. The route is
// GET /api/v1/outcomes/ (backend/api/v1/routes/pricing/outcomes.py, mounted at /api/v1/outcomes
// by main.py, which sets redirect_slashes=False: without the slash the request is a 404). It
// pages with page and page_size (schemas/common.py PaginationParams), not limit/offset, and
// answers one page, {items, total, page, page_size, total_pages}, not an array.
// The list tests run the real API client; msw answers like the backend's routing and records
// each request as it went over the wire.

import { describe, it, expect, expectTypeOf, vi, beforeEach, afterEach } from 'vitest';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { ApiError } from '@/lib/api/client';
import {
  outcomesApi,
  transformOutcomeToCard,
  transformOutcomePageToCards,
  getBestLift,
  getMeasurementProgress,
  formatConfidenceBreakdown,
  getCalibrationIndicator,
} from '@/lib/api/outcomes';
import type {
  RecommendationOutcome,
  ConfidenceCalibration,
  MeasurementStatus,
  MerchantDecision,
  OutcomeCardData,
  OutcomeCardPage,
  OutcomeListParams,
  OutcomePage,
  OutcomeWindowData,
  ScoutEvidence,
} from '@/types/outcome';
import type { components, operations } from '@/types/api-generated';

// ── Fixtures ──

/** A fully measured outcome: every window has revenue, units and lift. */
function makeOutcome(overrides: Partial<RecommendationOutcome> = {}): RecommendationOutcome {
  return {
    id: 'out-1',
    user_id: 'user-1',
    recommendation_id: 'rec-1',
    product_id: 'prod-1',
    rule_id: null,
    rule_type: null,
    recommendation_source: 'full_pipeline',
    price_before: '20.00',
    price_after: '22.00',
    price_change_percent: '10.00',
    sales_count_before: 10,
    units_sold_before: 12,
    revenue_before: '240.00',
    avg_daily_sales_before: '1.43',
    sales_count_after: 11,
    units_sold_after: 13,
    revenue_after: '286.00',
    avg_daily_sales_after: '1.57',
    revenue_change: '46.00',
    revenue_change_percent: '19.17',
    units_change: 1,
    units_change_percent: '8.33',
    outcome_score: '0.75',
    outcome_label: 'positive',
    original_confidence: '0.82',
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
    merchant_decision: 'accepted',
    actual_price_set: '22.00',
    merchant_modification_percent: null,
    decided_at: '2026-11-01T10:00:00Z',
    revenue_7d_after: '310.50',
    revenue_14d_after: '640.25',
    revenue_30d_after: '1320.75',
    units_7d_after: 14,
    units_14d_after: 29,
    units_30d_after: 60,
    revenue_lift_7d: 0.05,
    revenue_lift_14d: 0.08,
    revenue_lift_30d: 0.12,
    margin_before: '0.300',
    margin_7d_after: '0.320',
    margin_30d_after: '0.330',
    margin_delta: 0.02,
    scout_evidence: null,
    analyst_evidence: null,
    strategist_evidence: null,
    product_category: 'apparel',
    store_platform: 'shopify',
    measurement_status: 'measured_30d',
    price_applied_at: '2026-11-01T10:00:00Z',
    measurement_window_hours: 720,
    measured_at: '2026-12-01T10:00:00Z',
    created_at: '2026-11-01T10:00:00Z',
    ...overrides,
  };
}

/** The outcome as the API sends it when the backend leaves `keys` out of the payload. */
function withoutKeys(outcome: RecommendationOutcome, keys: ReadonlyArray<keyof RecommendationOutcome>): RecommendationOutcome {
  const copy: RecommendationOutcome = { ...outcome };
  for (const key of keys) Reflect.deleteProperty(copy, key);
  return copy;
}

const WINDOW_KEYS = [
  'revenue_7d_after',
  'revenue_14d_after',
  'revenue_30d_after',
  'units_7d_after',
  'units_14d_after',
  'units_30d_after',
  'revenue_lift_7d',
  'revenue_lift_14d',
  'revenue_lift_30d',
] as const satisfies ReadonlyArray<keyof RecommendationOutcome>;

function windowOf(outcome: RecommendationOutcome, window: OutcomeWindowData['window']): OutcomeWindowData {
  const found = transformOutcomeToCard(outcome).measurementWindows.find((w) => w.window === window);
  if (!found) throw new Error(`no ${window} window`);
  return found;
}

type WindowCase = [OutcomeWindowData['window'], Partial<RecommendationOutcome>];

// ── transformOutcomeToCard: revenue per window ──

describe('transformOutcomeToCard — revenue windows (BUG-107)', () => {
  const zeroRevenue: WindowCase[] = [
    ['7d', { revenue_7d_after: '0' }],
    ['14d', { revenue_14d_after: '0' }],
    ['30d', { revenue_30d_after: '0' }],
  ];

  it.each(zeroRevenue)('keeps a zero revenue ("0") in the %s window as 0 and marks it measured', (window, overrides) => {
    const w = windowOf(makeOutcome(overrides), window);
    expect(w.revenue).toBe(0);
    expect(w.measured).toBe(true);
  });

  const zeroWithDecimals: WindowCase[] = [
    ['7d', { revenue_7d_after: '0.00' }],
    ['14d', { revenue_14d_after: '0.00' }],
    ['30d', { revenue_30d_after: '0.00' }],
  ];

  it.each(zeroWithDecimals)('keeps a zero revenue ("0.00") in the %s window as 0', (window, overrides) => {
    const w = windowOf(makeOutcome(overrides), window);
    expect(w.revenue).toBe(0);
    expect(w.measured).toBe(true);
  });

  it('keeps a zero revenue that arrives as the JSON number 0 as 0 and marks it measured', () => {
    // The type says string, but a Decimal reaches the browser as a number from any route that
    // returns a dict (FastAPI's jsonable_encoder). The string "0" is truthy in JavaScript; the
    // number 0 is not, and a truthy check turned it into "not measured".
    const decoded: RecommendationOutcome = JSON.parse(
      JSON.stringify({ ...makeOutcome(), revenue_7d_after: 0, revenue_14d_after: 0, revenue_30d_after: 0 }),
    );
    const card = transformOutcomeToCard(decoded);
    expect(card.measurementWindows.map((w) => [w.window, w.revenue, w.measured])).toEqual([
      ['7d', 0, true],
      ['14d', 0, true],
      ['30d', 0, true],
    ]);
  });

  it('parses measured decimal revenue strings', () => {
    const card = transformOutcomeToCard(makeOutcome());
    expect(card.measurementWindows).toEqual([
      { window: '7d', revenue: 310.5, units: 14, lift: 0.05, measured: true },
      { window: '14d', revenue: 640.25, units: 29, lift: 0.08, measured: true },
      { window: '30d', revenue: 1320.75, units: 60, lift: 0.12, measured: true },
    ]);
  });

  it('keeps a measured window with zero revenue, zero units and zero lift as zeros', () => {
    const w = windowOf(makeOutcome({ revenue_7d_after: '0', units_7d_after: 0, revenue_lift_7d: 0 }), '7d');
    expect(w).toEqual({ window: '7d', revenue: 0, units: 0, lift: 0, measured: true });
  });

  const notMeasured: WindowCase[] = [
    ['7d', { revenue_7d_after: null, units_7d_after: null, revenue_lift_7d: null }],
    ['14d', { revenue_14d_after: null, units_14d_after: null, revenue_lift_14d: null }],
    ['30d', { revenue_30d_after: null, units_30d_after: null, revenue_lift_30d: null }],
  ];

  it.each(notMeasured)('keeps null for the %s window when it has not been measured', (window, overrides) => {
    const w = windowOf(makeOutcome(overrides), window);
    expect(w).toEqual({ window, revenue: null, units: null, lift: null, measured: false });
  });

  it('treats windows the API left out of the payload as not measured, with null values', () => {
    const card = transformOutcomeToCard(withoutKeys(makeOutcome(), WINDOW_KEYS));
    expect(card.measurementWindows).toEqual([
      { window: '7d', revenue: null, units: null, lift: null, measured: false },
      { window: '14d', revenue: null, units: null, lift: null, measured: false },
      { window: '30d', revenue: null, units: null, lift: null, measured: false },
    ]);
  });

  it('does not turn an unreadable revenue value into NaN', () => {
    const card = transformOutcomeToCard(makeOutcome({ revenue_7d_after: 'n/a', revenue_14d_after: '' }));
    const [d7, d14] = card.measurementWindows;
    expect(d7.revenue).toBeNull();
    expect(d7.measured).toBe(false);
    expect(d14.revenue).toBeNull();
    expect(d14.measured).toBe(false);
  });
});

// ── transformOutcomeToCard: other nullable fields ──

describe('transformOutcomeToCard — confidence and evidence', () => {
  it('uses null for confidence components the API left out', () => {
    const card = transformOutcomeToCard(
      withoutKeys(makeOutcome(), [
        'confidence_elasticity',
        'confidence_position',
        'confidence_urgency',
        'confidence_data_quality',
      ]),
    );
    expect(card.confidenceBreakdown).toEqual({ elasticity: null, position: null, urgency: null, dataQuality: null });
  });

  it('keeps zero confidence components as 0', () => {
    const card = transformOutcomeToCard(
      makeOutcome({ confidence_elasticity: 0, confidence_position: 0, confidence_urgency: 0, confidence_data_quality: 0 }),
    );
    expect(card.confidenceBreakdown).toEqual({ elasticity: 0, position: 0, urgency: 0, dataQuality: 0 });
  });

  it('has no evidence when the evidence fields are null', () => {
    expect(transformOutcomeToCard(makeOutcome()).hasEvidence).toBe(false);
  });

  it('has no evidence when the API left the evidence fields out', () => {
    const outcome = withoutKeys(makeOutcome(), ['scout_evidence', 'analyst_evidence', 'strategist_evidence']);
    expect(transformOutcomeToCard(outcome).hasEvidence).toBe(false);
  });

  it('has evidence when any agent evidence is present', () => {
    const scout: ScoutEvidence = {
      product_id: 'prod-1',
      scouted_at: '2026-11-01T09:00:00Z',
      competitors: [],
      competitor_count: 0,
      our_price: '20.00',
      our_position: null,
      competitive_position_index: null,
      sentiment: null,
      data_completeness: 0.5,
      data_sources: [],
      data_gaps: [],
      scout_version: '2',
      processing_time_ms: null,
    };
    expect(transformOutcomeToCard(makeOutcome({ scout_evidence: scout })).hasEvidence).toBe(true);
  });
});

// ── getBestLift ──

describe('getBestLift', () => {
  it('prefers the longest measured window', () => {
    expect(getBestLift(makeOutcome())).toEqual({ lift: 0.12, window: '30d' });
  });

  it('keeps a zero lift as a measured lift', () => {
    expect(getBestLift(makeOutcome({ revenue_lift_30d: 0 }))).toEqual({ lift: 0, window: '30d' });
  });

  it('falls back to the next window when a longer one is null', () => {
    expect(getBestLift(makeOutcome({ revenue_lift_30d: null }))).toEqual({ lift: 0.08, window: '14d' });
  });

  it('skips windows the API left out of the payload', () => {
    const outcome = withoutKeys(makeOutcome(), ['revenue_lift_30d', 'revenue_lift_14d']);
    expect(getBestLift(outcome)).toEqual({ lift: 0.05, window: '7d' });
  });

  it('returns no lift when no window has been measured', () => {
    const nulls = makeOutcome({ revenue_lift_7d: null, revenue_lift_14d: null, revenue_lift_30d: null });
    expect(getBestLift(nulls)).toEqual({ lift: null, window: 'none' });

    const absent = withoutKeys(makeOutcome(), ['revenue_lift_7d', 'revenue_lift_14d', 'revenue_lift_30d']);
    expect(getBestLift(absent)).toEqual({ lift: null, window: 'none' });
  });
});

// ── formatConfidenceBreakdown ──

describe('formatConfidenceBreakdown', () => {
  it('lists every present component, weakest first, and keeps 0 as weak', () => {
    const rows = formatConfidenceBreakdown(makeOutcome({ confidence_urgency: 0 }));
    expect(rows.map((r) => [r.component, r.value, r.status])).toEqual([
      ['urgency', 0, 'weak'],
      ['position', 0.5, 'moderate'],
      ['elasticity', 0.8, 'strong'],
      ['data_quality', 0.9, 'strong'],
    ]);
  });

  it('leaves out components that are null or that the API left out', () => {
    const outcome = withoutKeys(makeOutcome({ confidence_position: null }), [
      'confidence_urgency',
      'confidence_data_quality',
    ]);
    const rows = formatConfidenceBreakdown(outcome);
    expect(rows).toEqual([{ component: 'elasticity', value: 0.8, label: 'Elasticity', status: 'strong' }]);
  });
});

// ── getCalibrationIndicator ──

describe('getCalibrationIndicator', () => {
  const base: ConfidenceCalibration = {
    sample_size: 20,
    pearson_r: 0.75,
    calibration_status: 'well_calibrated',
    component_calibration: {},
    avg_confidence: 0.7,
    avg_lift: 0.04,
  };

  it('rates a zero correlation as poorly calibrated, not as missing', () => {
    expect(getCalibrationIndicator({ ...base, pearson_r: 0, calibration_status: 'poorly_calibrated' })).toEqual({
      color: 'orange',
      label: 'Poorly calibrated',
      description: 'r = 0.000 — confidence scores need work',
    });
  });

  it('reports an error instead of crashing when pearson_r is null or missing', () => {
    expect(getCalibrationIndicator({ ...base, pearson_r: null }).label).toBe('Error');

    const withoutR: ConfidenceCalibration = { ...base };
    Reflect.deleteProperty(withoutR, 'pearson_r');
    expect(getCalibrationIndicator(withoutR)).toEqual({
      color: 'gray',
      label: 'Error',
      description: 'Could not calculate correlation',
    });
  });
});

// ── outcomesApi.list / listPage: GET /api/v1/outcomes/ (BUG-478) ──

const API = 'http://localhost:8000';
const LIST_URL = `${API}/api/v1/outcomes/`;
const PRODUCT_ID = '6b0c2f4e-1a2b-4c3d-8e9f-0a1b2c3d4e5f';
const RULE_ID = '9d8c7b6a-5f4e-4d3c-8b2a-1f0e9d8c7b6a';

/** A request as it went over the wire. */
interface Sent {
  method: string;
  url: string;
}

let sent: Sent[] = [];

/**
 * Answers like the backend. With redirect_slashes=False only GET /api/v1/outcomes/, slash
 * included, reaches list_outcomes, which answers `answer()`; any other path is a 404.
 */
function backendAnswers(answer: () => Response) {
  server.use(
    http.all(`${API}/api/v1/*`, ({ request }) => {
      sent.push({ method: request.method, url: request.url });
      const { pathname } = new URL(request.url);
      if (request.method === 'GET' && pathname === '/api/v1/outcomes/') return answer();
      return HttpResponse.json({ detail: 'Not Found' }, { status: 404 });
    }),
  );
}

/** A page as list_outcomes answers it (backend PaginatedResponse[OutcomeResponse]). */
function pageOf(
  items: ReadonlyArray<object>,
  pagination: Partial<{ total: number; page: number; page_size: number; total_pages: number }> = {},
) {
  return { items, total: items.length, page: 1, page_size: 20, total_pages: items.length > 0 ? 1 : 0, ...pagination };
}

/** The fields OutcomeResponse sent before the BUG-478 backend half (backend/schemas/pricing.py). */
const FIELDS_SENT_BEFORE_BACKEND_HALF = [
  'id',
  'user_id',
  'recommendation_id',
  'product_id',
  'rule_id',
  'rule_type',
  'price_before',
  'price_after',
  'price_change_percent',
  'sales_count_before',
  'units_sold_before',
  'revenue_before',
  'sales_count_after',
  'units_sold_after',
  'revenue_after',
  'revenue_change',
  'revenue_change_percent',
  'units_change',
  'units_change_percent',
  'outcome_score',
  'outcome_label',
  'original_confidence',
  'price_applied_at',
  'measurement_window_hours',
  'measured_at',
  'created_at',
] as const satisfies ReadonlyArray<keyof RecommendationOutcome>;

/** The outcome as a backend without the BUG-478 backend half sends it: those fields only. */
function asSentBeforeBackendHalf(outcome: RecommendationOutcome): Record<string, unknown> {
  return Object.fromEntries(FIELDS_SENT_BEFORE_BACKEND_HALF.map((key) => [key, outcome[key]]));
}

const UNMEASURED_WINDOWS: OutcomeWindowData[] = [
  { window: '7d', revenue: null, units: null, lift: null, measured: false },
  { window: '14d', revenue: null, units: null, lift: null, measured: false },
  { window: '30d', revenue: null, units: null, lift: null, measured: false },
];

// The route as types/api-generated.ts (from the backend's openapi.json) describes it.
type ListOutcomes = operations['list_outcomes_api_v1_outcomes__get'];
type ListQuery = NonNullable<ListOutcomes['parameters']['query']>;
type ListAnswer = ListOutcomes['responses'][200]['content']['application/json'];

describe('outcome list types against the generated contract of the route (BUG-478)', () => {
  // Checked by the type checker (tsc); expectTypeOf does nothing at run time.
  it('names the query parameters as the route does, apart from the older limit', () => {
    expectTypeOf<Exclude<keyof OutcomeListParams, 'limit'>>().toEqualTypeOf<keyof ListQuery>();
    expectTypeOf<NonNullable<OutcomeListParams['outcome_label']>>().toExtend<NonNullable<ListQuery['outcome_label']>>();
  });

  it('reads the page fields the route answers, and declares every field of its items', () => {
    expectTypeOf<keyof OutcomePage>().toEqualTypeOf<keyof ListAnswer>();
    expectTypeOf<keyof components['schemas']['OutcomeResponse']>().toExtend<keyof RecommendationOutcome>();
  });
});

describe('outcomesApi list route (BUG-478)', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    sent = [];
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  describe('outcomesApi.list — request', () => {
    it('asks for the list route with its trailing slash, and sends no parameter the caller left out', async () => {
      backendAnswers(() => HttpResponse.json(pageOf([])));

      await outcomesApi.list();

      expect(sent).toEqual([{ method: 'GET', url: LIST_URL }]);
    });

    it("sends the dashboard's days and limit as days and page_size", async () => {
      backendAnswers(() => HttpResponse.json(pageOf([])));

      await outcomesApi.list({ days: 30, limit: 20 });

      expect(sent).toEqual([{ method: 'GET', url: `${LIST_URL}?days=30&page_size=20` }]);
    });

    it('sends every filter and the page under the names the route reads', async () => {
      backendAnswers(() => HttpResponse.json(pageOf([])));

      await outcomesApi.list({
        product_id: PRODUCT_ID,
        rule_id: RULE_ID,
        outcome_label: 'negative',
        days: 90,
        page: 3,
        page_size: 50,
      });

      expect(sent).toEqual([
        {
          method: 'GET',
          url: `${LIST_URL}?product_id=${PRODUCT_ID}&rule_id=${RULE_ID}&outcome_label=negative&days=90&page=3&page_size=50`,
        },
      ]);
    });

    it('uses page_size rather than limit when a caller gives both', async () => {
      backendAnswers(() => HttpResponse.json(pageOf([])));

      await outcomesApi.list({ page_size: 50, limit: 10 });

      expect(sent.map((request) => request.url)).toEqual([`${LIST_URL}?page_size=50`]);
    });

    it('sends a filter value holding reserved characters as one value', async () => {
      backendAnswers(() => HttpResponse.json(pageOf([])));

      await outcomesApi.list({ product_id: 'a&page=9#x' });

      expect(sent).toHaveLength(1);
      expect([...new URL(sent[0].url).searchParams.entries()]).toEqual([['product_id', 'a&page=9#x']]);
    });
  });

  describe('outcomesApi.list — answer', () => {
    it('returns the outcomes on the page', async () => {
      const first = makeOutcome({ id: 'out-1' });
      const second = makeOutcome({ id: 'out-2', outcome_label: 'negative', revenue_lift_30d: -0.04 });
      backendAnswers(() => HttpResponse.json(pageOf([first, second], { total: 41, total_pages: 3 })));

      await expect(outcomesApi.list({ days: 30, limit: 20 })).resolves.toEqual([first, second]);
    });

    it('returns no outcomes for an empty page', async () => {
      backendAnswers(() => HttpResponse.json(pageOf([])));

      await expect(outcomesApi.list({ days: 30, limit: 20 })).resolves.toEqual([]);
    });

    it('rejects with the status when the route answers an error, instead of returning no outcomes', async () => {
      backendAnswers(() =>
        HttpResponse.json(
          {
            detail: [
              {
                type: 'less_than_equal',
                loc: ['query', 'page_size'],
                msg: 'Input should be less than or equal to 100',
                input: '500',
              },
            ],
          },
          { status: 422 },
        ),
      );

      const failure = outcomesApi.list({ page_size: 500 });

      await expect(failure).rejects.toBeInstanceOf(ApiError);
      await expect(failure).rejects.toMatchObject({ status: 422 });
      expect(sent.map((request) => request.url)).toEqual([`${LIST_URL}?page_size=500`]);
    });
  });

  describe('outcomesApi.listPage — the page with its pagination', () => {
    it('returns items, total, page, page_size and total_pages as the route sends them', async () => {
      const outcome = makeOutcome();
      backendAnswers(() =>
        HttpResponse.json(pageOf([outcome], { total: 41, page: 2, page_size: 20, total_pages: 3 })),
      );

      await expect(outcomesApi.listPage({ days: 60, page: 2 })).resolves.toEqual({
        items: [outcome],
        total: 41,
        page: 2,
        page_size: 20,
        total_pages: 3,
      });
      expect(sent).toEqual([{ method: 'GET', url: `${LIST_URL}?days=60&page=2` }]);
    });

    it('returns an empty page as it is', async () => {
      backendAnswers(() => HttpResponse.json(pageOf([])));

      await expect(outcomesApi.listPage()).resolves.toEqual({
        items: [],
        total: 0,
        page: 1,
        page_size: 20,
        total_pages: 0,
      });
      expect(sent).toEqual([{ method: 'GET', url: LIST_URL }]);
    });

    it('rejects with the status when the route answers an error', async () => {
      backendAnswers(() => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 }));

      await expect(outcomesApi.listPage({ days: 30 })).rejects.toMatchObject({ status: 500 });
    });
  });

  describe('cards from a page of the list route', () => {
    it('turns each outcome on the page into a card', async () => {
      backendAnswers(() => HttpResponse.json(pageOf([makeOutcome()])));

      const cards = (await outcomesApi.list({ days: 30, limit: 20 })).map(transformOutcomeToCard);

      const expected: OutcomeCardData = {
        id: 'out-1',
        productId: 'prod-1',
        outcomeLabel: 'positive',
        outcomeScore: 0.75,
        priceChange: { from: 20, to: 22, percent: 10 },
        confidence: 0.82,
        confidenceBreakdown: { elasticity: 0.8, position: 0.5, urgency: 0.3, dataQuality: 0.9 },
        merchantDecision: 'accepted',
        measurementWindows: [
          { window: '7d', revenue: 310.5, units: 14, lift: 0.05, measured: true },
          { window: '14d', revenue: 640.25, units: 29, lift: 0.08, measured: true },
          { window: '30d', revenue: 1320.75, units: 60, lift: 0.12, measured: true },
        ],
        measurementStatus: 'measured_30d',
        appliedAt: '2026-11-01T10:00:00Z',
        hasEvidence: false,
      };
      expect(cards).toEqual([expected]);
    });

    it('gives no cards for an empty page', async () => {
      backendAnswers(() => HttpResponse.json(pageOf([])));

      expect((await outcomesApi.list({ days: 30, limit: 20 })).map(transformOutcomeToCard)).toEqual([]);
    });

    it('keeps the fields a backend without the BUG-478 backend half does not send at null, with no NaN', async () => {
      backendAnswers(() => HttpResponse.json(pageOf([asSentBeforeBackendHalf(makeOutcome())])));

      const outcomes = await outcomesApi.list({ days: 30, limit: 20 });
      const [card] = outcomes.map(transformOutcomeToCard);

      expect(card.measurementWindows).toEqual(UNMEASURED_WINDOWS);
      expect(card.confidenceBreakdown).toEqual({ elasticity: null, position: null, urgency: null, dataQuality: null });
      expect(card.hasEvidence).toBe(false);
      expect(outcomes.map(getBestLift)).toEqual([{ lift: null, window: 'none' }]);
      expect(formatConfidenceBreakdown(outcomes[0])).toEqual([]);
      // The fields that are sent still read as numbers.
      expect([card.outcomeScore, card.priceChange, card.confidence]).toEqual([0.75, { from: 20, to: 22, percent: 10 }, 0.82]);
      // The decision and the measurement status are not guessed: null (not recorded) until the
      // backend sends them, never undefined (R5-A, BUG-478 follow-up).
      expect(card.merchantDecision).toBeNull();
      expect(card.measurementStatus).toBeNull();
      expect(getMeasurementProgress(card.measurementStatus)).toEqual({ label: 'Not recorded', percent: 0, color: 'gray' });
    });
  });

  describe('transformOutcomePageToCards — the cards with the total (R5-A)', () => {
    it('turns a page into its cards and keeps the total over every page', async () => {
      const first = makeOutcome({ id: 'out-1' });
      const second = makeOutcome({ id: 'out-2', outcome_label: 'negative' });
      backendAnswers(() => HttpResponse.json(pageOf([first, second], { total: 134, total_pages: 67 })));

      const cardPage = transformOutcomePageToCards(await outcomesApi.listPage({ days: 30, limit: 20 }));

      expect(cardPage).toEqual({ cards: [transformOutcomeToCard(first), transformOutcomeToCard(second)], total: 134 });
    });

    it('gives no cards and a total of 0 for an empty page', async () => {
      backendAnswers(() => HttpResponse.json(pageOf([])));

      expect(transformOutcomePageToCards(await outcomesApi.listPage())).toEqual({ cards: [], total: 0 });
    });
  });
});

describe('transformOutcomePageToCards — a total the dashboard can show', () => {
  const page = (total: unknown, count = 2): OutcomePage =>
    JSON.parse(
      JSON.stringify({
        items: Array.from({ length: count }, (_, i) => makeOutcome({ id: `out-${i + 1}` })),
        total,
        page: 1,
        page_size: 20,
        total_pages: 1,
      }),
    );

  it('never counts fewer outcomes than the page holds', () => {
    expect(transformOutcomePageToCards(page(0)).total).toBe(2);
    expect(transformOutcomePageToCards(page(1)).total).toBe(2);
    expect(transformOutcomePageToCards(page(-5)).total).toBe(2);
  });

  it('counts the cards when the answer has no usable total, rather than NaN', () => {
    expect(transformOutcomePageToCards(page(undefined)).total).toBe(2);
    expect(transformOutcomePageToCards(page(null)).total).toBe(2);
    expect(transformOutcomePageToCards(page('many')).total).toBe(2);
  });

  it('keeps a total above the count on the page as it is', () => {
    expect(transformOutcomePageToCards(page(2)).total).toBe(2);
    expect(transformOutcomePageToCards(page(41)).total).toBe(41);
  });
});

describe('getMeasurementProgress', () => {
  it('says "Not recorded" for a status the backend did not send', () => {
    const notRecorded = { label: 'Not recorded', percent: 0, color: 'gray' };
    expect(getMeasurementProgress(null)).toEqual(notRecorded);
    expect(getMeasurementProgress(undefined)).toEqual(notRecorded);
  });

  it('keeps the labels of the statuses it knows', () => {
    expect(getMeasurementProgress('measured_7d')).toEqual({ label: '7-day measured', percent: 50, color: 'yellow' });
    expect(getMeasurementProgress('measurement_failed')).toEqual({ label: 'Measurement failed', percent: 0, color: 'red' });
  });
});

describe('the card type: decision and status may be absent (R5-A, BUG-478 follow-up)', () => {
  // Checked by the type checker (tsc); expectTypeOf does nothing at run time.
  it('types the decision and the measurement status as nullable', () => {
    expectTypeOf<OutcomeCardData['merchantDecision']>().toEqualTypeOf<MerchantDecision | null>();
    expectTypeOf<OutcomeCardData['measurementStatus']>().toEqualTypeOf<MeasurementStatus | null>();
    expectTypeOf<OutcomeCardPage>().toEqualTypeOf<{ cards: OutcomeCardData[]; total: number }>();
  });
});
