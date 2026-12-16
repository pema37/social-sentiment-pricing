/**
 * Trend Analysis API Client
 * API functions for the AI trend analysis feature.
 *
 * Query values go through the client's `params` (URLSearchParams encodes each one) and a path
 * id through encodeURIComponent, so no value can add or change a parameter or a path (BUG-108).
 */

import { api, apiClient } from './client';
import type {
  TrendAnalysisRequest,
  TrendAnalysisResponse,
  PricingOpportunity,
  RiskDetectionResponse,
  AIInsight,
  QuickStatsResponse,
} from '@/types/trend-analysis';

const BASE_URL = '/api/v1/trend-analysis';

/**
 * Run comprehensive AI trend analysis.
 */
export async function runTrendAnalysis(
  request: TrendAnalysisRequest = {}
): Promise<TrendAnalysisResponse> {
  return api.post<TrendAnalysisResponse>(`${BASE_URL}/analyze`, {
    days: request.days ?? 30,
    product_ids: request.product_ids ?? null,
    use_model: request.use_model ?? 'gemini',
  });
}

/**
 * Analyze a specific product for pricing opportunities.
 */
export async function analyzeProductOpportunity(
  productId: string,
  useModel: 'openai' | 'gemini' = 'gemini'
): Promise<PricingOpportunity> {
  return apiClient<PricingOpportunity>(`${BASE_URL}/opportunity/${encodeURIComponent(productId)}`, {
    method: 'POST',
    params: { use_model: useModel },
  });
}

/**
 * Detect risks across all products.
 */
export async function detectRisks(
  useModel: 'openai' | 'gemini' = 'gemini'
): Promise<RiskDetectionResponse> {
  return apiClient<RiskDetectionResponse>(`${BASE_URL}/risks`, {
    method: 'POST',
    params: { use_model: useModel },
  });
}

/**
 * Generate a market insight report.
 */
export async function generateInsight(
  days: number = 30,
  useModel: 'openai' | 'gemini' = 'gemini'
): Promise<AIInsight> {
  return apiClient<AIInsight>(`${BASE_URL}/insight`, {
    method: 'POST',
    params: { days, use_model: useModel },
  });
}

/**
 * Get quick stats for the dashboard.
 */
export async function getQuickStats(): Promise<QuickStatsResponse> {
  return api.get<QuickStatsResponse>(`${BASE_URL}/quick-stats`);
}

// Query keys re-exported from centralized registry
// See: lib/api/query-keys.ts



