// frontend/types/__tests__/recommendation-contract.test.ts

/**
 * PriceRecommendation is what the API sends (backend/schemas/pricing.py
 * PriceRecommendationResponse). It named rule_id and expires_at, which the API never sent
 * (triggered_rule_id and valid_until), so every screen that read them showed nothing or "N/A"
 * (review F3, 2026-12-23). Checked by `tsc --noEmit`, like api-contracts.test.ts.
 */

import { describe, it, expectTypeOf } from 'vitest';
import type { components } from '@/types/api-generated';
import type { PriceRecommendation } from '@/types';

type Backend = components['schemas']['PriceRecommendationResponse'];

/**
 * change_percent is text in the answer, like every Decimal, and still typed number (see
 * types/pricing.ts). The generated schema calls factors optional; the backend always sends it.
 */
type Different = 'change_percent' | 'factors';

describe('PriceRecommendation matches the backend PriceRecommendationResponse', () => {
  it('has its fields', () => {
    expectTypeOf<keyof PriceRecommendation>().toEqualTypeOf<keyof Backend>();
  });

  it('with their types', () => {
    expectTypeOf<Omit<PriceRecommendation, Different>>().toEqualTypeOf<Omit<Backend, Different>>();
  });
});
