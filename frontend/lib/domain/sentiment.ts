// frontend/lib/domain/sentiment.ts
// What the sentiment page says about scores and analyses (BUG-1121).

import type { SentimentSummary } from '@/types';

export type SentimentKind = 'positive' | 'neutral' | 'negative';

/**
 * The API's limits for a positive and a negative score (_compound_to_label in
 * backend/api/v1/routes/sentiment/retrieval.py). Other ones here would call a product "Neutral"
 * next to a chart of nothing but positive analyses.
 */
const POSITIVE_FROM = 0.05;
const NEGATIVE_FROM = -0.05;

export const SENTIMENT_NAMES: Record<SentimentKind, string> = {
  positive: 'Positive',
  neutral: 'Neutral',
  negative: 'Negative',
};

function sentimentKind(score: number): SentimentKind {
  if (score >= POSITIVE_FROM) return 'positive';
  return score <= NEGATIVE_FROM ? 'negative' : 'neutral';
}

/** The word for a score from -1 to 1; "No data" without one. */
export function sentimentLabel(score: number | null | undefined): string {
  return score === null || score === undefined ? 'No data' : SENTIMENT_NAMES[sentimentKind(score)];
}

// A type, not an interface: the chart takes records, and an interface is none to TypeScript.
export type SentimentShare = {
  kind: SentimentKind;
  count: number;
  /** Of all the product's analyses, in whole percent. */
  percent: number;
};

/** The kinds that a product's analyses have, positive first: none without an analysis. */
export function sentimentShares(summary: SentimentSummary | null | undefined): SentimentShare[] {
  if (!summary) return [];
  const counts: [SentimentKind, number][] = [
    ['positive', summary.positive_count],
    ['neutral', summary.neutral_count],
    ['negative', summary.negative_count],
  ];
  const total = counts.reduce((sum, [, count]) => sum + count, 0);
  return counts
    .filter(([, count]) => count > 0)
    .map(([kind, count]) => ({ kind, count, percent: Math.round((count / total) * 100) }));
}
