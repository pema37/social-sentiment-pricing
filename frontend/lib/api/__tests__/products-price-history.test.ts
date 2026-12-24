// frontend/lib/api/__tests__/products-price-history.test.ts

/**
 * Until 2026-12-21, PriceHistoryEntry (types/product.ts) declared `price` and
 * `source`, which GET /api/v1/products/{id}/price-history never sends. The route (backend
 * api/v1/routes/products.py, PriceHistoryEntry) answers each change as
 * {id, product_id, old_price, new_price, change_percent, change_reason, recommendation_id,
 * revenue_before, revenue_after, revenue_impact, created_at}, newest first, its Decimals as
 * text. The type is that shape now; the compile-time checks below tie it to the OpenAPI schema
 * (types/api-generated.ts), so `tsc --noEmit` fails when the two part.
 */

import { describe, it, expect, expectTypeOf, vi, beforeEach, afterEach } from 'vitest';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { productsApi } from '@/lib/api';
import type { PriceHistoryEntry } from '@/types';
import type { components } from '@/types/api-generated';

const API = 'http://localhost:8000';

/** One change as the route sends it. */
const ROW = {
  id: '6c1f0d1e-8b7a-4d43-9a43-0d5b2f9b1a01',
  product_id: 'p-1',
  old_price: '24.99',
  new_price: '29.99',
  change_percent: '20.01',
  change_reason: 'recommendation_applied',
  recommendation_id: '0f0e4c38-2b39-4b54-9d3c-7a1d2a6f5c11',
  revenue_before: null,
  revenue_after: null,
  revenue_impact: null,
  created_at: '2026-12-10T09:30:00Z',
};

describe('PriceHistoryEntry', () => {
  it('is the shape the route sends (the OpenAPI schema PriceHistoryEntry)', () => {
    type Backend = components['schemas']['PriceHistoryEntry'];
    expectTypeOf<PriceHistoryEntry>().toEqualTypeOf<Backend>();
    expectTypeOf<keyof PriceHistoryEntry>().toEqualTypeOf<
      | 'id'
      | 'product_id'
      | 'old_price'
      | 'new_price'
      | 'change_percent'
      | 'change_reason'
      | 'recommendation_id'
      | 'revenue_before'
      | 'revenue_after'
      | 'revenue_impact'
      | 'created_at'
    >();
    // A row the route sends is a PriceHistoryEntry.
    expectTypeOf(ROW).toExtend<PriceHistoryEntry>();
  });
});

describe('productsApi.getPriceHistory', () => {
  let requests: URL[];

  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    requests = [];
    server.use(
      http.get(`${API}/api/v1/products/p-1/price-history`, ({ request }) => {
        requests.push(new URL(request.url));
        return HttpResponse.json([ROW]);
      })
    );
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("asks for the product's history with the params given, and returns the rows as sent", async () => {
    const rows = await productsApi.getPriceHistory('p-1', { limit: 10, days: 30 });

    expect(requests).toHaveLength(1);
    expect(requests[0].searchParams.get('limit')).toBe('10');
    expect(requests[0].searchParams.get('days')).toBe('30');
    expect(rows).toEqual([ROW]);
    expectTypeOf(rows).toEqualTypeOf<PriceHistoryEntry[]>();
  });

  it('sends no params when none are given', async () => {
    await productsApi.getPriceHistory('p-1');

    expect(requests).toHaveLength(1);
    expect(requests[0].search).toBe('');
  });
});
