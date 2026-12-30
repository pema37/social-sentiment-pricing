// frontend/lib/api/__tests__/sentiment.test.ts

/**
 * BUG-113: what lib/api/sentiment.ts sends, checked against the backend routes
 * (backend/api/v1/routes/sentiment/analysis.py and retrieval.py).
 *
 * Both analyze routes read the body as SentimentAnalyzeRequest (backend/schemas/sentiment.py):
 *   text    required, at least one character
 *   source  optional, defaults to "manual"; an analyzer name ("gemini", "openai", "vader") is a 422
 *   author  optional, may be null
 *   url     optional, may be null
 * and use_ai as a query parameter (default false). The app's AnalyzeRequest names the text
 * `content`, so analyze() renames it; product_id goes in the path and use_ai in the query.
 *
 * Every request is answered by msw and recorded as it went over the wire: method, path (as
 * sent, still percent-encoded), each query parameter in order, and the JSON body.
 */

import { describe, it, expect, expectTypeOf, vi, beforeEach, afterEach } from 'vitest';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { ApiError } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';
import { sentimentApi, type AnalyzeOnlyRequest, type SentimentAnalyzeBody } from '@/lib/api/sentiment';
import type { components, operations } from '@/types/api-generated';
import type { AnalyzeRequest, SentimentSource, SentimentSummary } from '@/types';

const API = 'http://localhost:8000';
const PRODUCT_ID = '6b0c2f4e-1a2b-4c3d-8e9f-0a1b2c3d4e5f';

// An answer of both analyze routes (SentimentResponse).
const ANALYZED = {
  sentiment_id: '0d1c2b3a-4f5e-4d6c-8b7a-9f8e7d6c5b4a',
  text: 'Love the new colour',
  sentiment_score: 0.64,
  sentiment_label: 'very_positive',
  confidence: 0.81,
  emotions: { positive: 0.6, negative: 0, neutral: 0.4 },
  topics: [],
  is_sarcastic: false,
  ai_powered: false,
};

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
  answerAll(() => HttpResponse.json(ANALYZED));
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('the analyze body is the backend SentimentAnalyzeRequest (compile-time, checked by tsc)', () => {
  it('has exactly the fields of SentimentAnalyzeRequest', () => {
    type Backend = components['schemas']['SentimentAnalyzeRequest'];
    expectTypeOf<keyof SentimentAnalyzeBody>().toEqualTypeOf<keyof Backend>();
    expectTypeOf<SentimentAnalyzeBody['text']>().toEqualTypeOf<Backend['text']>();
    expectTypeOf<SentimentAnalyzeBody['author']>().toEqualTypeOf<Backend['author']>();
    expectTypeOf<SentimentAnalyzeBody['url']>().toEqualTypeOf<Backend['url']>();
    // The backend accepts any short string but an analyzer name; a SentimentSource is never one.
    expectTypeOf<NonNullable<SentimentAnalyzeBody['source']>>().toEqualTypeOf<SentimentSource>();
    expectTypeOf<SentimentSource>().toExtend<Backend['source']>();
  });

  it('use_ai is the only query parameter of both analyze routes', () => {
    type AnalyzeOnlyQuery = NonNullable<operations['analyze_text_api_v1_sentiment_analyze_post']['parameters']['query']>;
    type AnalyzeQuery = NonNullable<
      operations['analyze_and_save_api_v1_sentiment_analyze__product_id__post']['parameters']['query']
    >;
    expectTypeOf<keyof AnalyzeOnlyQuery>().toEqualTypeOf<'use_ai'>();
    expectTypeOf<keyof AnalyzeQuery>().toEqualTypeOf<'use_ai'>();
    expectTypeOf<keyof AnalyzeOnlyRequest>().toEqualTypeOf<'text' | 'source' | 'use_ai'>();
  });
});

describe('sentimentApi.analyze: POST /api/v1/sentiment/analyze/{product_id}', () => {
  const REQUEST: AnalyzeRequest = {
    product_id: PRODUCT_ID,
    content: 'Love the new colour',
    source: 'reddit',
    author: 'u/mug_fan',
    url: 'https://reddit.com/r/mugs/1',
    use_ai: true,
  };

  it('sends the content as `text` with the backend field names only, and use_ai in the query', async () => {
    const answer = await sentimentApi.analyze(REQUEST);

    expect(sent).toEqual([
      {
        method: 'POST',
        path: `/api/v1/sentiment/analyze/${PRODUCT_ID}`,
        query: [['use_ai', 'true']],
        body: {
          text: 'Love the new colour',
          source: 'reddit',
          author: 'u/mug_fan',
          url: 'https://reddit.com/r/mugs/1',
        },
      },
    ]);
    expect(answer).toEqual(ANALYZED);
  });

  it('sends source "manual" (the backend default) and no author, url or use_ai when not given', async () => {
    await sentimentApi.analyze({ product_id: PRODUCT_ID, content: 'Arrived broken' });

    expect(sent).toEqual([
      {
        method: 'POST',
        path: `/api/v1/sentiment/analyze/${PRODUCT_ID}`,
        query: [],
        body: { text: 'Arrived broken', source: 'manual' },
      },
    ]);
  });

  it('sends no use_ai when it is false (the route defaults it to false)', async () => {
    await sentimentApi.analyze({ ...REQUEST, use_ai: false });

    expect(sent).toHaveLength(1);
    expect(sent[0].query).toEqual([]);
  });

  it('sends a null author and url as null (the backend accepts None)', async () => {
    await sentimentApi.analyze({ ...REQUEST, author: null, url: null });

    expect(sent[0].body).toEqual({ text: 'Love the new colour', source: 'reddit', author: null, url: null });
  });

  it('encodes the product id as one path segment, so it cannot add a path or a query', async () => {
    await sentimentApi.analyze({ ...REQUEST, product_id: '../products?use_ai=false', use_ai: true });

    expect(sent).toHaveLength(1);
    expect(sent[0].path).toBe('/api/v1/sentiment/analyze/..%2Fproducts%3Fuse_ai%3Dfalse');
    expect(sent[0].query).toEqual([['use_ai', 'true']]);
  });

  it('rejects with the backend validation error when the backend refuses the body', async () => {
    answerAll(() =>
      HttpResponse.json(
        {
          detail: [
            { type: 'string_too_short', loc: ['body', 'text'], msg: 'String should have at least 1 character', input: '' },
          ],
        },
        { status: 422 }
      )
    );

    const failure = await sentimentApi.analyze({ product_id: PRODUCT_ID, content: '' }).catch((e: unknown) => e);

    expect(failure).toBeInstanceOf(ApiError);
    expect(failure).toMatchObject({
      status: 422,
      code: ErrorCodes.VALIDATION_ERROR,
      message: 'String should have at least 1 character',
      fieldErrors: { text: ['String should have at least 1 character'] },
    });
    expect(sent[0].body).toEqual({ text: '', source: 'manual' });
  });

  it('rejects with the backend message when the product is not found', async () => {
    answerAll(() => HttpResponse.json({ detail: 'Product not found' }, { status: 404 }));

    await expect(sentimentApi.analyze(REQUEST)).rejects.toMatchObject({
      status: 404,
      code: ErrorCodes.NOT_FOUND,
      message: 'Product not found',
    });
  });
});

describe('sentimentApi.analyzeOnly: POST /api/v1/sentiment/analyze', () => {
  it('sends text and source, and use_ai in the query', async () => {
    const answer = await sentimentApi.analyzeOnly({ text: 'Too pricey', source: 'twitter', use_ai: true });

    expect(sent).toEqual([
      {
        method: 'POST',
        path: '/api/v1/sentiment/analyze',
        query: [['use_ai', 'true']],
        body: { text: 'Too pricey', source: 'twitter' },
      },
    ]);
    expect(answer).toEqual(ANALYZED);
  });

  it('sends only the text when nothing else is given (the backend defaults source and use_ai)', async () => {
    await sentimentApi.analyzeOnly({ text: 'Too pricey' });

    expect(sent).toEqual([{ method: 'POST', path: '/api/v1/sentiment/analyze', query: [], body: { text: 'Too pricey' } }]);
  });

  it('rejects with the backend message when the request fails', async () => {
    answerAll(() => HttpResponse.json({ detail: 'Rate limit exceeded' }, { status: 429 }));

    await expect(sentimentApi.analyzeOnly({ text: 'Too pricey' })).rejects.toMatchObject({
      status: 429,
      code: ErrorCodes.RATE_LIMIT,
    });
  });
});

describe('sentimentApi.getSummary: GET /api/v1/sentiment/product/{product_id}/summary', () => {
  const SUMMARY: SentimentSummary = {
    product_id: PRODUCT_ID,
    total_mentions: 4,
    total_records: 4,
    average_compound: '0.35',
    average_score: '0.35',
    positive_count: 3,
    negative_count: 1,
    neutral_count: 0,
    label_distribution: { positive: 3, negative: 1, neutral: 0 },
    trend: null,
    period_start: null,
    period_end: null,
  };

  it('gives the counts of the product', async () => {
    answerAll(() => HttpResponse.json(SUMMARY));

    await expect(sentimentApi.getSummary(PRODUCT_ID)).resolves.toEqual(SUMMARY);
    expect(sent).toEqual([
      { method: 'GET', path: `/api/v1/sentiment/product/${PRODUCT_ID}/summary`, query: [], body: undefined },
    ]);
  });

  it('gives null for a product without an analysis (404)', async () => {
    answerAll(() => HttpResponse.json({ detail: 'No sentiment data found' }, { status: 404 }));

    await expect(sentimentApi.getSummary(PRODUCT_ID)).resolves.toBeNull();
  });

  it.each([403, 500])('rejects on a %s: that is no answer', async (status) => {
    answerAll(() => HttpResponse.json({ detail: 'Refused' }, { status }));

    await expect(sentimentApi.getSummary(PRODUCT_ID)).rejects.toMatchObject({ status });
  });
});

describe('sentimentApi reads', () => {
  it('getByProduct: GET /api/v1/sentiment/product/{product_id} without a body', async () => {
    answerAll(() => HttpResponse.json({ items: [], total: 0, page: 1, page_size: 20, total_pages: 0 }));

    await sentimentApi.getByProduct(PRODUCT_ID);

    expect(sent).toEqual([
      { method: 'GET', path: `/api/v1/sentiment/product/${PRODUCT_ID}`, query: [], body: undefined },
    ]);
  });

  it('getMentions: GET /api/v1/sentiment/mentions/{product_id} with page and page_size', async () => {
    answerAll(() => HttpResponse.json({ items: [], total: 0, page: 2, page_size: 50, total_pages: 0 }));

    await sentimentApi.getMentions(PRODUCT_ID, { page: 2, page_size: 50 });

    expect(sent).toEqual([
      {
        method: 'GET',
        path: `/api/v1/sentiment/mentions/${PRODUCT_ID}`,
        query: [
          ['page', '2'],
          ['page_size', '50'],
        ],
        body: undefined,
      },
    ]);
  });

  it('getAIStatus: GET /api/v1/sentiment/ai-status', async () => {
    answerAll(() => HttpResponse.json({ ai_available: false, openai_available: false, features: [] }));

    await sentimentApi.getAIStatus();

    expect(sent).toEqual([{ method: 'GET', path: '/api/v1/sentiment/ai-status', query: [], body: undefined }]);
  });
});
