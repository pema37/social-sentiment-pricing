// frontend/components/features/pricing/__tests__/recommendation-api.ts

/**
 * Test data for the pricing screens, shaped like the backend's answers:
 *   - a recommendation: backend/schemas/pricing.py PriceRecommendationResponse (triggered_rule_id
 *     and valid_until, every Decimal as text), typed by the generated schema;
 *   - the list: backend/api/v1/routes/pricing/_list_endpoints.py (a status filter, page and
 *     page_size of at most 100, newest first).
 */

import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import type { components } from '@/types/api-generated';
import type { PriceRecommendation } from '@/types';

export const API = 'http://localhost:8000';

export type ApiRecommendation = components['schemas']['PriceRecommendationResponse'];

/** A pending recommendation as the API sends it, with `fields` in place of its own. */
export function apiRecommendation(fields: Partial<ApiRecommendation> = {}): PriceRecommendation {
  const sent: ApiRecommendation = {
    id: 'rec-1',
    user_id: 'user-1',
    product_id: 'prod-1',
    triggered_rule_id: null,
    current_price: '24.99',
    recommended_price: '26.24',
    currency: null,
    change_percent: '5.00',
    confidence_score: '0.72',
    reasoning: 'Competitors raised their prices.',
    factors: {},
    status: 'pending',
    requires_approval: true,
    valid_until: '2099-12-25T10:00:00Z',
    reviewed_by: null,
    reviewed_at: null,
    rejection_reason: null,
    applied_at: null,
    applied_to_platform: null,
    created_at: '2026-12-23T10:00:00Z',
    ...fields,
  };
  // The generated schema calls factors optional; the backend always sends it.
  return sent as PriceRecommendation;
}

/** Serves GET /pricing/recommendations from `stored()` (newest first). Returns the queries asked, as they come. */
export function serveRecommendations(stored: () => PriceRecommendation[]): URLSearchParams[] {
  const asked: URLSearchParams[] = [];
  server.use(
    http.get(`${API}/api/v1/pricing/recommendations`, ({ request }) => {
      const query = new URL(request.url).searchParams;
      asked.push(query);
      const status = query.get('status');
      const page = Number(query.get('page') ?? 1);
      const pageSize = Number(query.get('page_size') ?? 20);
      if (page < 1 || pageSize < 1 || pageSize > 100) {
        return HttpResponse.json({ detail: 'out of range' }, { status: 422 });
      }
      const matching = stored().filter((recommendation) => !status || recommendation.status === status);
      return HttpResponse.json({
        items: matching.slice((page - 1) * pageSize, page * pageSize),
        total: matching.length,
        page,
        page_size: pageSize,
        total_pages: Math.ceil(matching.length / pageSize),
      });
    })
  );
  return asked;
}

/**
 * Serves GET /products/{id} for the products of `names` (404 for any other); Auto-Pricing is on unless
 * the name ends in "(off)". Returns the ids asked, as they come.
 */
export function serveProductsById(names: Record<string, string>): string[] {
  const asked: string[] = [];
  server.use(
    http.get(`${API}/api/v1/products/:id`, ({ params }) => {
      const id = String(params.id);
      asked.push(id);
      return id in names
        ? HttpResponse.json({
            id,
            name: names[id],
            sku: `SKU-${id}`,
            current_price: '24.99',
            auto_pricing_enabled: !names[id].endsWith('(off)'),
          })
        : HttpResponse.json({ detail: 'Product not found' }, { status: 404 });
    })
  );
  return asked;
}
