// frontend/lib/domain/__tests__/sentiment.test.ts

import { describe, it, expect } from 'vitest';
import { sentimentLabel, sentimentShares } from '../sentiment';
import type { SentimentSummary } from '@/types';

describe('sentimentLabel', () => {
  it.each([
    [1, 'Positive'],
    [0.3, 'Positive'],
    [0.05, 'Positive'],
    [0.049, 'Neutral'],
    [0, 'Neutral'],
    [-0.049, 'Neutral'],
    [-0.05, 'Negative'],
    [-1, 'Negative'],
    [null, 'No data'],
    [undefined, 'No data'],
  ])('calls %s "%s", by the limits of the API (0.05 and -0.05)', (score, label) => {
    expect(sentimentLabel(score)).toBe(label);
  });
});

describe('sentimentShares', () => {
  /** The API's summary of a product with these analyses. */
  function summary(positive: number, neutral: number, negative: number): SentimentSummary {
    const total = positive + neutral + negative;
    return {
      product_id: 'p-1',
      total_mentions: total,
      total_records: total,
      average_compound: '0.35',
      average_score: '0.35',
      positive_count: positive,
      neutral_count: neutral,
      negative_count: negative,
      label_distribution: { positive, neutral, negative },
      trend: null,
      period_start: null,
      period_end: null,
    };
  }

  it('gives the count and the whole percent of each kind, positive first', () => {
    expect(sentimentShares(summary(4, 1, 1))).toEqual([
      { kind: 'positive', count: 4, percent: 67 },
      { kind: 'neutral', count: 1, percent: 17 },
      { kind: 'negative', count: 1, percent: 17 },
    ]);
  });

  it('leaves out a kind without an analysis', () => {
    expect(sentimentShares(summary(0, 0, 3))).toEqual([{ kind: 'negative', count: 3, percent: 100 }]);
  });

  it.each([
    ['a product without an analysis', null],
    ['no answer yet', undefined],
    ['a summary that counts none', summary(0, 0, 0)],
  ])('is empty for %s', (_case, answer) => {
    expect(sentimentShares(answer)).toEqual([]);
  });
});
