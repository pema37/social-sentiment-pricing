// frontend/lib/domain/__tests__/recommendation-factors.test.ts

/**
 * What a recommendation's `factors` say, each in its own unit (review F4, 2026-12-23).
 *
 * The fixtures are what the backend stores (backend/services/pricing/): recommendation_service.py
 * and rule_evaluator.py for a rule, competitor_fallback.py for a recommendation made from a
 * competitor's price alone.
 */

import { describe, it, expect } from 'vitest';
import { factorGroups } from '@/lib/domain/recommendation-factors';

/** The rows of the group `title`, as [label, value]; none when there is no such group. */
function rows(factors: unknown, title: string): [string, string][] {
  const group = factorGroups(factors).find((candidate) => candidate.title === title);
  return (group?.rows ?? []).map((row) => [row.label, row.value]);
}

const SCORES = {
  overall: 0.72,
  components: {
    data_quality: { score: 0.6, weight: 0.25, factors: { mention_count_24h: 40, has_sentiment: true, competitor_count: 2 } },
    signal_agreement: { score: 0.9, weight: 0.25 },
    rule_confidence: { score: 0.8, weight: 0.2, rule_type: 'sentiment_threshold' },
    historical_accuracy: { score: 0.5, weight: 0.15 },
    market_stability: { score: 0.5, weight: 0.15, price_volatility: null, sentiment_volatility: null },
  },
};

describe('price impacts', () => {
  it('are percentages already for a recommendation of a rule', () => {
    const factors = {
      match_details: { rule_type: 'sentiment_threshold', sentiment_score: 0.55, threshold: 0.5, direction: 'above' },
      price_impacts: { sentiment: 0.5, volume: -1, viral: 5.0, trend: 0.04 },
      confidence_breakdown: SCORES,
    };

    expect(rows(factors, 'Price impact')).toEqual([
      ['Sentiment', '+0.5%'],
      ['Mention volume', '-1.0%'],
      ['Viral content', '+5.0%'],
      ['Trend', '+0.0%'],
    ]);
  });

  it.each([
    ['data_source', { data_source: 'competitor_only' }],
    ['the rule type', { match_details: { rule_type: 'competitor_fallback' } }],
  ])("are money for one made from a competitor's price alone (%s says so)", (_label, marker) => {
    expect(rows({ ...marker, price_impacts: { competitor: -0.75 } }, 'Price impact')).toEqual([
      ['Competitor', '-$0.75'],
    ]);
    expect(rows({ ...marker, price_impacts: { competitor: 1250 } }, 'Price impact')).toEqual([
      ['Competitor', '+$1,250.00'],
    ]);
  });
});

describe('what triggered it', () => {
  const triggered = (match_details: Record<string, unknown>) => rows({ match_details }, 'What triggered it');

  it('shows sentiment scores as scores, not as percentages', () => {
    expect(
      triggered({ rule_type: 'sentiment_threshold', sentiment_score: 0.55, threshold: 0.5, direction: 'above' })
    ).toEqual([
      ['Rule type', 'Sentiment Threshold'],
      ['Sentiment score (-1 to 1)', '0.55'],
      ['Threshold', '0.50'],
      ['Triggers when the score is', 'above'],
    ]);
  });

  it("shows a competitor's price in dollars and the rule's margin in percent, without the ids", () => {
    expect(
      triggered({
        rule_type: 'competitor_relative',
        competitor_id: 'c0a80101-0000-4000-8000-000000000001',
        competitor_price: 0.99,
        margin_percent: 0.5,
        price_position: 'below',
        matched_by: 'name',
        original_competitor_id: 'c0a80101-0000-4000-8000-000000000002',
      })
    ).toEqual([
      ['Rule type', 'Competitor Relative'],
      ['Competitor price', '$0.99'],
      ['Rule margin', '0.5%'],
      ['Price position', 'below'],
    ]);
  });

  it('shows a mention surge in mentions and times the usual', () => {
    expect(
      triggered({
        rule_type: 'volume_surge',
        mention_count_24h: 1200,
        baseline: 400,
        surge_ratio: 3.0,
        threshold_ratio: 0.5,
      })
    ).toEqual([
      ['Rule type', 'Volume Surge'],
      ['Mentions in 24 hours', '1,200'],
      ['Usual mentions per day', '400'],
      ['Surge', '3.0 times the usual'],
      ['Surge threshold', '0.5 times the usual'],
    ]);
  });

  it('shows viral reach and engagement as counts, and leaves out what was not measured', () => {
    expect(
      triggered({ rule_type: 'viral_detection', viral_reach: 12000, viral_engagement: 1, viral_sentiment: null })
    ).toEqual([
      ['Rule type', 'Viral Detection'],
      ['Reach', '12,000'],
      ['Votes and comments in 24 hours', '1'],
    ]);
  });

  it('shows the hours of a time rule', () => {
    const shown = triggered({
      rule_type: 'time_based',
      current_time: '2026-12-21T18:00:00+00:00',
      time_days: 'monday,friday',
      time_start: '09:00',
      time_end: null,
    });

    expect(shown.map(([label]) => label)).toEqual(['Rule type', 'Checked at', 'Days', 'From (UTC)']);
    expect(shown[1][1]).toContain('2026');
    expect(shown.slice(2).map(([, value]) => value)).toEqual(['monday,friday', '09:00']);
  });

  it("shows how far the merchant's price is from the competitor's", () => {
    expect(
      triggered({
        rule_type: 'competitor_fallback',
        competitor_id: null,
        competitor_price: 24.24,
        price_diff_pct: -0.8,
      })
    ).toEqual([
      ['Rule type', 'Competitor price (no rule)'],
      ['Competitor price', '$24.24'],
      ['Your price against it', '-0.8%'],
    ]);
  });

  it("shows prices that differ between the merchant's stores", () => {
    expect(
      triggered({
        rule_type: 'time_based',
        cross_platform_mismatch: {
          platforms: { shopify: 10, woocommerce: 12 },
          max_price: 12,
          min_price: 10,
          diff_percent: 20,
          warning: 'Product has inconsistent prices across platforms',
        },
      })
    ).toContainEqual(['Prices in your stores', 'Shopify $10.00, WooCommerce $12.00 (20.0% apart)']);
  });
});

describe('money', () => {
  // BUG-687: in dollars whatever the store sells in. The factors name the currency since.
  const IN_EUROS = {
    currency: 'EUR',
    match_details: {
      rule_type: 'competitor_fallback',
      competitor_price: 24.24,
      cross_platform_mismatch: { platforms: { shopify: 10 }, diff_percent: 20 },
    },
    price_impacts: { competitor: -0.75 },
    manual_review_required: {
      source: 'price_volatility',
      price: 0.2,
      threshold: 0.15,
      also: [{ source: 'total_change_exceeded', change_percent: -21.6, max_change_percent: 20, days: 30, reference_price: 50 }],
    },
  };

  it('is in the currency that the factors name, which is no factor itself', () => {
    expect(rows(IN_EUROS, 'What triggered it')).toEqual([
      ['Rule type', 'Competitor price (no rule)'],
      ['Competitor price', '€24.24'],
      ['Prices in your stores', 'Shopify €10.00 (20.0% apart)'],
    ]);
    expect(rows(IN_EUROS, 'Price impact')).toEqual([['Competitor', '-€0.75']]);
    expect(rows(IN_EUROS, 'Needs your review')).toContainEqual(['Total change in 30 days', '-21.6% from €50.00 (limit 20.0%)']);
    expect(rows(IN_EUROS, 'Other')).toEqual([]);
  });

  it.each([['none', null], ['something else', 7]])('is in dollars when they name %s', (_what, currency) => {
    expect(rows({ ...IN_EUROS, currency }, 'Price impact')).toEqual([['Competitor', '-$0.75']]);
    expect(rows({ ...IN_EUROS, currency }, 'Other')).toEqual([]);
  });
});

describe('the confidence', () => {
  it('shows its parts, scores from 0 to 1, as percentages', () => {
    expect(rows({ confidence_breakdown: SCORES }, 'Confidence')).toEqual([
      ['Data quality', '60%'],
      ['Signal agreement', '90%'],
      ['Rule confidence', '80%'],
      ['Past accuracy', '50%'],
      ['Market stability', '50%'],
    ]);
  });

  it("shows why it is lower for one made from a competitor's price alone", () => {
    expect(
      rows(
        {
          confidence_breakdown: {
            base_confidence: 0.65,
            reason: 'competitor_only',
            note: 'Lower confidence - based on competitor price only, no sentiment data',
          },
        },
        'Confidence'
      )
    ).toEqual([
      ['Base confidence', '65%'],
      ['Note', 'Lower confidence - based on competitor price only, no sentiment data'],
    ]);
  });
});

describe('why it needs the merchant', () => {
  const reasons = (manual_review_required: unknown) => rows({ manual_review_required }, 'Needs your review');

  it('shows volatilities, which are fractions, as percentages', () => {
    expect(reasons({ source: 'market_volatility', combined: 0.183, threshold: 0.15 })).toEqual([
      ['Volatile market', '18.3% (review from 15.0%)'],
    ]);
    expect(reasons({ source: 'price_volatility', price: 0.2, threshold: 0.15 })).toEqual([
      ['Volatile price', '20.0% (review from 15.0%)'],
    ]);
  });

  it("shows a change past the rule's limit, which is a percentage already, as it is", () => {
    expect(
      reasons({ source: 'max_change_exceeded', bound: 'min_price', change_percent: 0.8, max_change_percent: 0.5 })
    ).toEqual([["Your minimum price takes the change past the rule's limit", '+0.8% (limit 0.5%)']]);
  });

  it('shows a total change past the limit, and the price it is counted from', () => {
    const past = { source: 'total_change_exceeded', change_percent: -21.6, max_change_percent: 20, days: 30 };

    expect(reasons({ ...past, reference_price: 50 })).toEqual([
      ['Total change in 30 days', '-21.6% from $50.00 (limit 20.0%)'],
    ]);
    expect(reasons({ ...past, days: undefined })).toEqual([['Total change', 'for manual review']]);
  });

  it('shows every reason', () => {
    expect(
      reasons({
        source: 'market_volatility',
        combined: 0.2,
        threshold: 0.15,
        also: [{ source: 'max_change_exceeded', bound: 'max_price', change_percent: -30, max_change_percent: 10 }],
      })
    ).toEqual([
      ['Volatile market', '20.0% (review from 15.0%)'],
      ["Your maximum price takes the change past the rule's limit", '-30.0% (limit 10.0%)'],
    ]);
  });

  it('is said for a reason it does not know', () => {
    expect(reasons(true)).toEqual([['Flagged', 'for manual review']]);
  });
});

describe('everything else', () => {
  it('prints a number whose unit is not known as it is', () => {
    expect(rows({ sentiment_impact: 0.5, competitor_count: 3, is_trending: true }, 'Other')).toEqual([
      ['Sentiment impact', '0.50'],
      ['Competitor count', '3'],
      ['Is trending', 'Yes'],
    ]);
  });

  it("leaves out the engine's own records", () => {
    expect(
      factorGroups({
        data_source: 'rule_based',
        confidence_shadow: { confidence: 0.4, components: {} },
        scout_evidence: { data_completeness: 0.8 },
        analyst_evidence: null,
        strategist_evidence: { reasoning: 'x' },
        ie_status: 'completed',
        ie_calibrated_confidence: 0.7,
      })
    ).toEqual([]);
  });

  it.each([
    ['null', null],
    ['missing', undefined],
    ['text', 'n/a'],
    ['a list', [0.5]],
    ['empty', {}],
  ])('has nothing to show for factors that are %s', (_label, factors) => {
    expect(factorGroups(factors)).toEqual([]);
  });

  it('leaves out a part that is not what the backend sends', () => {
    expect(factorGroups({ price_impacts: null, match_details: 'n/a', confidence_breakdown: [], manual_review_required: false })).toEqual(
      []
    );
  });
});
