// frontend/lib/domain/confidence.ts

/**
 * The confidence bands of the pricing screens: High from 0.8, Medium from 0.6, Low below.
 *
 * Review F4 (2026-12-23): the recommendation card, the price suggestions and
 * toRecommendationDisplay each had cut-offs of their own, so one score read "Medium" on one screen
 * and "Low" on another. Not for other scores: how well a competitor's product matches, or how far
 * a mention's author is trusted.
 */

export type ConfidenceLevel = 'high' | 'medium' | 'low';

const HIGH_FROM = 0.8;
const MEDIUM_FROM = 0.6;

export const CONFIDENCE_LABELS: Record<ConfidenceLevel, string> = {
  high: 'High',
  medium: 'Medium',
  low: 'Low',
};

/** A confidence score as the API sends it (a Decimal as text, "0.72"), from 0 to 1; 0 when it is not a number. */
export function confidenceValue(score: number | string | null | undefined): number {
  const value = Number(score ?? 0);
  return Number.isNaN(value) ? 0 : Math.min(Math.max(value, 0), 1);
}

export function confidenceLevel(score: number | string | null | undefined): ConfidenceLevel {
  const value = confidenceValue(score);
  if (value >= HIGH_FROM) return 'high';
  return value >= MEDIUM_FROM ? 'medium' : 'low';
}
