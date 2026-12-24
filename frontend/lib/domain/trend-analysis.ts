// frontend/lib/domain/trend-analysis.ts

import type { TrendAnalysisResponse } from '@/types/trend-analysis';

/**
 * Whether the analysis looked at the merchant's data at all (BUG-725). Only then does its empty list
 * of risks mean that it found none: it is empty too for an account without products, and when no
 * model answered (the API then calls the model "fallback").
 */
export function hasLooked(analysis: TrendAnalysisResponse | null): boolean {
  return !!analysis && analysis.products_analyzed > 0 && analysis.insights[0]?.model_used !== 'fallback';
}
