// frontend/lib/api/__tests__/trend-analysis.test.ts

/**
 * BUG-108: lib/api/trend-analysis.ts put its query values into the URL as they were
 * (`?use_model=${useModel}`, `?days=${days}&use_model=${useModel}`), and the product id into
 * the path the same way. A value holding a reserved character (& = # ? / +) then split into
 * other parameters or another path. Each value must reach the backend whole.
 *
 * The routes (backend/api/v1/routes/trend_analysis.py, mounted at /api/v1/trend-analysis):
 *   POST /analyze                    JSON body TrendAnalysisRequest {days, product_ids, use_model}
 *   POST /opportunity/{product_id}   query use_model (^(openai|gemini)$)
 *   POST /risks                      query use_model
 *   POST /insight                    query days (7..90), use_model
 *   GET  /quick-stats
 *
 * Every request is answered by msw and recorded as it went over the wire: method, path (as
 * sent, still percent-encoded), each query parameter in order, and the JSON body.
 */

import { describe, it, expect, expectTypeOf, vi, beforeEach, afterEach } from 'vitest';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { ApiError } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';
import {
  analyzeProductOpportunity,
  detectRisks,
  generateInsight,
  getQuickStats,
  runTrendAnalysis,
} from '@/lib/api/trend-analysis';
import type { operations } from '@/types/api-generated';

const API = 'http://localhost:8000';
const PRODUCT_ID = '6b0c2f4e-1a2b-4c3d-8e9f-0a1b2c3d4e5f';

/**
 * A model name holding the reserved characters of a query string. The functions take
 * 'openai' | 'gemini'; a wider string still reaches them from untyped callers, and is cast
 * here (string to the union) to send one.
 */
const HOSTILE_MODEL: string = 'gemini&days=90+1#frag';
const hostileModel = HOSTILE_MODEL as 'gemini';

interface Sent {
  method: string;
  path: string;
  query: [string, string][];
  body: unknown;
}

let sent: Sent[];

/** Answers every API request with `answer` and records it. */
function answerAll(answer: () => Response) {
  server.use(
    http.all(`${API}/api/v1/*`, async ({ request }) => {
      const url = new URL(request.url);
      const text = await request.text();
      sent.push({
        method: request.method,
        path: url.pathname,
        query: [...url.searchParams.entries()],
        body: text ? JSON.parse(text) : undefined,
      });
      return answer();
    })
  );
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  sent = [];
  answerAll(() => HttpResponse.json({}));
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('the query parameters are the ones the backend declares (compile-time, checked by tsc)', () => {
  it('opportunity and risks take use_model; insight takes days and use_model', () => {
    type Query<Op extends keyof operations> = NonNullable<operations[Op]['parameters']['query']>;
    expectTypeOf<
      keyof Query<'analyze_product_opportunity_api_v1_trend_analysis_opportunity__product_id__post'>
    >().toEqualTypeOf<'use_model'>();
    expectTypeOf<keyof Query<'detect_risks_api_v1_trend_analysis_risks_post'>>().toEqualTypeOf<'use_model'>();
    expectTypeOf<keyof Query<'generate_insight_api_v1_trend_analysis_insight_post'>>().toEqualTypeOf<
      'days' | 'use_model'
    >();
  });
});

describe('analyzeProductOpportunity: POST /api/v1/trend-analysis/opportunity/{product_id}', () => {
  it('sends use_model as a query parameter, gemini by default, and no body', async () => {
    await analyzeProductOpportunity(PRODUCT_ID);

    expect(sent).toEqual([
      {
        method: 'POST',
        path: `/api/v1/trend-analysis/opportunity/${PRODUCT_ID}`,
        query: [['use_model', 'gemini']],
        body: undefined,
      },
    ]);
  });

  it('sends the model asked for', async () => {
    await analyzeProductOpportunity(PRODUCT_ID, 'openai');

    expect(sent[0].query).toEqual([['use_model', 'openai']]);
  });

  it('sends a model name with reserved characters as one whole value', async () => {
    await analyzeProductOpportunity(PRODUCT_ID, hostileModel);

    expect(sent).toHaveLength(1);
    expect(sent[0].path).toBe(`/api/v1/trend-analysis/opportunity/${PRODUCT_ID}`);
    expect(sent[0].query).toEqual([['use_model', HOSTILE_MODEL]]);
  });

  it('encodes the product id as one path segment, so it cannot add a path or a query', async () => {
    await analyzeProductOpportunity('p/1?use_model=openai#x', 'gemini');

    expect(sent).toHaveLength(1);
    expect(sent[0].path).toBe('/api/v1/trend-analysis/opportunity/p%2F1%3Fuse_model%3Dopenai%23x');
    expect(sent[0].query).toEqual([['use_model', 'gemini']]);
  });

  it('rejects with the backend message when the product is not found', async () => {
    answerAll(() => HttpResponse.json({ detail: 'Product not found' }, { status: 404 }));

    const failure = await analyzeProductOpportunity(PRODUCT_ID).catch((e: unknown) => e);

    expect(failure).toBeInstanceOf(ApiError);
    expect(failure).toMatchObject({ status: 404, code: ErrorCodes.NOT_FOUND, message: 'Product not found' });
  });
});

describe('detectRisks: POST /api/v1/trend-analysis/risks', () => {
  it('sends use_model as a query parameter, gemini by default', async () => {
    await detectRisks();
    await detectRisks('openai');

    expect(sent).toEqual([
      { method: 'POST', path: '/api/v1/trend-analysis/risks', query: [['use_model', 'gemini']], body: undefined },
      { method: 'POST', path: '/api/v1/trend-analysis/risks', query: [['use_model', 'openai']], body: undefined },
    ]);
  });

  it('sends a model name with reserved characters as one whole value', async () => {
    await detectRisks(hostileModel);

    expect(sent).toHaveLength(1);
    expect(sent[0].path).toBe('/api/v1/trend-analysis/risks');
    expect(sent[0].query).toEqual([['use_model', HOSTILE_MODEL]]);
  });

  it('rejects with the backend message when detection fails', async () => {
    answerAll(() => HttpResponse.json({ detail: 'Risk detection failed: timeout' }, { status: 500 }));

    await expect(detectRisks()).rejects.toMatchObject({
      status: 500,
      code: ErrorCodes.SERVER_ERROR,
      message: 'Risk detection failed: timeout',
    });
  });
});

describe('generateInsight: POST /api/v1/trend-analysis/insight', () => {
  it('sends days and use_model as query parameters, 30 days and gemini by default', async () => {
    await generateInsight();
    await generateInsight(14, 'openai');

    expect(sent).toEqual([
      {
        method: 'POST',
        path: '/api/v1/trend-analysis/insight',
        query: [
          ['days', '30'],
          ['use_model', 'gemini'],
        ],
        body: undefined,
      },
      {
        method: 'POST',
        path: '/api/v1/trend-analysis/insight',
        query: [
          ['days', '14'],
          ['use_model', 'openai'],
        ],
        body: undefined,
      },
    ]);
  });

  it('keeps a model name with reserved characters from adding or changing parameters', async () => {
    await generateInsight(14, hostileModel);

    expect(sent).toHaveLength(1);
    expect(sent[0].query).toEqual([
      ['days', '14'],
      ['use_model', HOSTILE_MODEL],
    ]);
  });

  it('rejects with the backend validation error for days out of range', async () => {
    answerAll(() =>
      HttpResponse.json(
        {
          detail: [
            {
              type: 'greater_than_equal',
              loc: ['query', 'days'],
              msg: 'Input should be greater than or equal to 7',
              input: '3',
            },
          ],
        },
        { status: 422 }
      )
    );

    await expect(generateInsight(3)).rejects.toMatchObject({
      status: 422,
      code: ErrorCodes.VALIDATION_ERROR,
      fieldErrors: { days: ['Input should be greater than or equal to 7'] },
    });
    expect(sent[0].query).toEqual([
      ['days', '3'],
      ['use_model', 'gemini'],
    ]);
  });
});

describe('runTrendAnalysis: POST /api/v1/trend-analysis/analyze', () => {
  it('sends TrendAnalysisRequest as the JSON body, with the defaults, and no query', async () => {
    await runTrendAnalysis();

    expect(sent).toEqual([
      {
        method: 'POST',
        path: '/api/v1/trend-analysis/analyze',
        query: [],
        body: { days: 30, product_ids: null, use_model: 'gemini' },
      },
    ]);
  });

  it('sends the days and products asked for', async () => {
    await runTrendAnalysis({ days: 14, product_ids: [PRODUCT_ID] });

    expect(sent[0].body).toEqual({ days: 14, product_ids: [PRODUCT_ID], use_model: 'gemini' });
  });
});

describe('getQuickStats: GET /api/v1/trend-analysis/quick-stats', () => {
  it('sends no query and no body', async () => {
    await getQuickStats();

    expect(sent).toEqual([{ method: 'GET', path: '/api/v1/trend-analysis/quick-stats', query: [], body: undefined }]);
  });
});
