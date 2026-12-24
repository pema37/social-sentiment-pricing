// frontend/lib/domain/__tests__/trend-analysis.test.ts

import { describe, expect, it } from 'vitest';
import { hasLooked } from '../trend-analysis';
import type { TrendAnalysisResponse } from '@/types/trend-analysis';

/** An analysis of `products` products, summed up by `model` (null: the model gave no summary). */
function analysis(products: number, model: string | null): TrendAnalysisResponse {
  return {
    analysis_id: 'a-1',
    generated_at: '2026-12-23T12:00:00Z',
    market_sentiment: 'stable',
    market_sentiment_score: 0,
    predictions: [],
    opportunities: [],
    risks: [],
    insights: model
      ? [
          {
            title: 'Market Analysis Summary',
            summary: '',
            detailed_analysis: '',
            key_factors: [],
            data_points_analyzed: 0,
            generated_at: '2026-12-23T12:00:00Z',
            model_used: model,
          },
        ]
      : [],
    executive_summary: '',
    recommended_actions: [],
    products_analyzed: products,
    mentions_analyzed: 0,
    time_range_days: 30,
  };
}

describe('hasLooked: does an empty list of an analysis mean "none found"?', () => {
  it.each([
    ['a model read the products', analysis(3, 'gemini'), true],
    ['a model read them and gave no summary', analysis(3, null), true],
    ['no model answered', analysis(3, 'fallback'), false],
    ['the account has no product', analysis(0, 'gemini'), false],
    ['no analysis has run', null, false],
  ])('%s', (_case, given, looked) => {
    expect(hasLooked(given)).toBe(looked);
  });
});
