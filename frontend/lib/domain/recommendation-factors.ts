// frontend/lib/domain/recommendation-factors.ts

/**
 * What a recommendation's `factors` say, as rows the merchant can read. Pure functions.
 *
 * Review F4 (2026-12-23): the detail page printed every number between -1 and 1 times 100, as a
 * percentage. The backend stores each factor in a unit of its own (services/pricing/:
 * recommendation_service.py, rule_evaluator.py, competitor_fallback.py, confidence_calculator.py),
 * so each is listed here with its unit:
 *   - price impacts: percent of the price, or money when a competitor's price alone made it;
 *   - match details: scores from -1 to 1, money, percent, counts, or times the usual;
 *   - confidence scores and volatilities: fractions, so times 100.
 * Money is in the currency that the factors name (BUG-687). A number that is not listed is printed
 * as it is. The engine's own records (evidence, shadow scores, ids) are left out.
 */

import { formatCurrency, formatPercentage } from '@/lib/utils';
import { formatTimestamp } from './dates';
import { getPlatformConfig } from './integrations';
import { priceValue as numberOf } from './price-history';
import { RULE_TYPE_LABELS } from './pricing';

export interface FactorRow {
  label: string;
  value: string;
}

export interface FactorGroup {
  title: string;
  rows: FactorRow[];
}

type Fields = Record<string, unknown>;
/** The currency of a recommendation's prices: an ISO 4217 code, as far as it is known. */
type Currency = string | null | undefined;
/** A factor's value as text; null when it is missing or not what the backend sends. */
type Format = (value: unknown, currency?: Currency) => string | null;
type Labels = readonly (readonly [key: string, label: string, format: Format])[];

function fieldsOf(value: unknown): Fields {
  return value && typeof value === 'object' && !Array.isArray(value) ? (value as Fields) : {};
}

/** The rows of `labels` that `fields` has a value for. */
function rowsOf(fields: Fields, labels: Labels, currency?: Currency): FactorRow[] {
  return labels.flatMap(([key, label, format]) => {
    const value = format(fields[key], currency);
    return value === null ? [] : [{ label, value }];
  });
}

// ─── Units ───

const number =
  (print: (value: number, currency?: Currency) => string): Format =>
  (value, currency) => {
    const parsed = numberOf(value);
    return parsed === null ? null : print(parsed, currency);
  };

const count = number((value) => value.toLocaleString('en-US'));
const score = number((value) => value.toFixed(2));
const times = number((value) => `${value.toFixed(1)} times the usual`);
const money = number((value, currency) => formatCurrency(value, currency));
const signedMoney = number((value, currency) => `${value > 0 ? '+' : ''}${formatCurrency(value, currency)}`);
const percent = number((value) => `${value.toFixed(1)}%`);
const signedPercent = number((value) => formatPercentage(value));
/** 0.183 is 18.3%. */
const fraction = number((value) => `${(value * 100).toFixed(1)}%`);
/** 0.6 is 60%. */
const confidence = number((value) => `${Math.round(value * 100)}%`);
const text: Format = (value) => (typeof value === 'string' && value.trim() ? value : null);
const timestamp: Format = (value) => formatTimestamp(value, '') || null;
/** A value nothing is known about: a number as it is, never read as a percentage. */
const plain: Format = (value) => {
  if (typeof value === 'boolean') return value ? 'Yes' : 'No';
  if (typeof value === 'number') return Number.isInteger(value) ? count(value) : score(value);
  return text(value);
};

// ─── What triggered it (match_details) ───

const COMPETITOR_FALLBACK = 'competitor_fallback';

const ruleType: Format = (value) =>
  value === COMPETITOR_FALLBACK
    ? 'Competitor price (no rule)'
    : ((RULE_TYPE_LABELS as Record<string, string>)[String(value)] ?? text(value));

/** The product's price in each of its stores, when they differ: {platforms: {shopify: 10}, diff_percent}. */
const storePrices: Format = (value, currency) => {
  const { platforms, diff_percent } = fieldsOf(value);
  const prices = Object.entries(fieldsOf(platforms)).map(
    ([platform, price]) => `${getPlatformConfig(platform)?.name ?? platform} ${money(price, currency) ?? 'unknown'}`
  );
  return prices.length > 0 ? `${prices.join(', ')} (${percent(diff_percent) ?? 'far'} apart)` : null;
};

const MATCH_DETAILS: Labels = [
  ['rule_type', 'Rule type', ruleType],
  ['sentiment_score', 'Sentiment score (-1 to 1)', score],
  ['threshold', 'Threshold', score],
  ['direction', 'Triggers when the score is', text],
  ['competitor_price', 'Competitor price', money],
  ['price_diff_pct', 'Your price against it', signedPercent],
  ['margin_percent', 'Rule margin', percent],
  ['price_position', 'Price position', text],
  ['mention_count_24h', 'Mentions in 24 hours', count],
  ['baseline', 'Usual mentions per day', count],
  ['surge_ratio', 'Surge', times],
  ['threshold_ratio', 'Surge threshold', times],
  ['viral_reach', 'Reach', count],
  ['viral_engagement', 'Votes and comments in 24 hours', count],
  ['viral_sentiment', 'Sentiment score (-1 to 1)', score],
  ['current_time', 'Checked at', timestamp],
  ['time_days', 'Days', text],
  ['time_start', 'From (UTC)', text],
  ['time_end', 'Until (UTC)', text],
  ['cross_platform_mismatch', 'Prices in your stores', storePrices],
];

// ─── Price impact (price_impacts) ───

const IMPACT_LABELS: Record<string, string> = {
  sentiment: 'Sentiment',
  volume: 'Mention volume',
  viral: 'Viral content',
  trend: 'Trend',
  competitor: 'Competitor',
};

/** The currency that the factors name; recommendations from before BUG-687 name none. */
function currencyOf(factors: Fields): Currency {
  return text(factors.currency);
}

function impactRows(factors: Fields): FactorRow[] {
  // competitor_fallback.py stores the change itself, as money; a rule's impacts are percentages.
  const competitorOnly =
    factors.data_source === 'competitor_only' ||
    fieldsOf(factors.match_details).rule_type === COMPETITOR_FALLBACK;
  const impacts = fieldsOf(factors.price_impacts);
  return rowsOf(
    impacts,
    Object.keys(impacts).map((key) => [
      key,
      IMPACT_LABELS[key] ?? labelOf(key),
      competitorOnly ? signedMoney : signedPercent,
    ]),
    currencyOf(factors)
  );
}

// ─── Why it needs the merchant (manual_review_required) ───

function reviewRow(reason: Fields, currency: Currency): FactorRow {
  const against = (value: string | null, limitName: string, limit: string | null) =>
    value === null || limit === null ? 'for manual review' : `${value} (${limitName} ${limit})`;

  switch (reason.source) {
    case 'market_volatility': // from before 2027-01-02: posts that disagreed held a change back too
      return {
        label: 'Volatile market',
        value: against(fraction(reason.combined), 'review from', fraction(reason.threshold)),
      };
    case 'price_volatility':
      return {
        label: 'Volatile price',
        value: against(fraction(reason.price), 'review from', fraction(reason.threshold)),
      };
    case 'max_change_exceeded':
      return {
        label: `Your ${reason.bound === 'min_price' ? 'minimum' : 'maximum'} price takes the change past the rule's limit`,
        value: against(signedPercent(reason.change_percent), 'limit', percent(reason.max_change_percent)),
      };
    case 'total_change_exceeded': {
      const [days, change, start] = [count(reason.days), signedPercent(reason.change_percent), money(reason.reference_price, currency)];
      return {
        label: days === null ? 'Total change' : `Total change in ${days} days`,
        value: against(change && start && `${change} from ${start}`, 'limit', percent(reason.max_change_percent)),
      };
    }
    default:
      return { label: 'Flagged', value: 'for manual review' };
  }
}

/** One row for the flag, and one for each further reason it carries (`also`). */
function reviewRows(flag: unknown, currency: Currency): FactorRow[] {
  if (!flag) return [];
  const reason = fieldsOf(flag);
  const also = Array.isArray(reason.also) ? reason.also.flatMap((further) => reviewRows(further, currency)) : [];
  return [reviewRow(reason, currency), ...also];
}

/** Why the engine left the price to the merchant, whatever their settings; none when it did not. */
export function manualReviewRows(factors: unknown): FactorRow[] {
  const fields = fieldsOf(factors);
  return reviewRows(fields.manual_review_required, currencyOf(fields));
}

// ─── The confidence and its parts (confidence_breakdown) ───

const CONFIDENCE_PARTS = [
  ['data_quality', 'Data quality'],
  ['signal_agreement', 'Signal agreement'],
  ['rule_confidence', 'Rule confidence'],
  ['historical_accuracy', 'Past accuracy'],
  ['market_stability', 'Market stability'],
] as const;

function confidenceRows(breakdown: Fields): FactorRow[] {
  const components = fieldsOf(breakdown.components);
  return [
    ...CONFIDENCE_PARTS.flatMap(([key, label]) =>
      rowsOf(fieldsOf(components[key]), [['score', label, confidence]])
    ),
    ...rowsOf(breakdown, [
      ['base_confidence', 'Base confidence', confidence],
      ['note', 'Note', text],
    ]),
  ];
}

// ─── All of them ───

const LISTED_ABOVE = ['match_details', 'price_impacts', 'manual_review_required', 'confidence_breakdown', 'currency'];
const INTERNAL = /^(data_source|confidence_shadow|ie_.*|.*_evidence)$/;

/** "sentiment_impact" as a label: "Sentiment impact". */
function labelOf(key: string): string {
  const words = key.replace(/_/g, ' ');
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** The factors of a recommendation in groups, without those that have nothing to show. */
export function factorGroups(factors: unknown): FactorGroup[] {
  const fields = fieldsOf(factors);
  const others = Object.keys(fields).filter((key) => !LISTED_ABOVE.includes(key) && !INTERNAL.test(key));

  return [
    { title: 'What triggered it', rows: rowsOf(fieldsOf(fields.match_details), MATCH_DETAILS, currencyOf(fields)) },
    { title: 'Price impact', rows: impactRows(fields) },
    { title: 'Needs your review', rows: manualReviewRows(factors) },
    { title: 'Confidence', rows: confidenceRows(fieldsOf(fields.confidence_breakdown)) },
    { title: 'Other', rows: rowsOf(fields, others.map((key) => [key, labelOf(key), plain])) },
  ].filter((group) => group.rows.length > 0);
}
