// frontend/lib/domain/outcomes.ts

/**
 * The words of the Outcome Tracking card (components/features/intelligence/OutcomeDashboard.tsx):
 * an outcome's result, the merchant's decision, how far its measurement got and its revenue lift,
 * and the card's header, notices and empty state. Pure functions.
 *
 * What the backend stores (services/pricing/outcome_service.py, outcome_measurement.py and
 * workers/tasks/outcome_measurement_tasks.py):
 * - A recommended price that is applied (accepted, modified or auto-applied) is recorded as
 *   decision_recorded. A daily task then measures the product's sales about 7, 14 and 30 days
 *   after the price was applied: measured_7d, measured_14d, then measured_30d. Rows from before
 *   the multi-window measurement are single_measured; they are measured at 7 days next.
 * - A rejected, expired or never-decided recommendation is recorded as measured_30d at once, with
 *   no window measured and zero sales: no price was applied, and nothing measures it later.
 * - When the store's sales cannot be read (no active store, an unlinked product), the
 *   task sets measurement_failed and never picks the outcome up again. Windows measured before
 *   keep their figures.
 * - awaiting_decision: no decision yet. Nothing is measured before a decision.
 * - A backend without the BUG-478 backend half sends neither the status nor the windows.
 *
 * A revenue lift (revenue_lift_7d, …) is a percentage: 5.25 means +5.25%
 * (OutcomeMeasurementService._calculate_lift).
 */

import type { AccuracyStats, MerchantDecision, OutcomeCardData, OutcomeLabel, OutcomeWindowData } from '@/types/outcome';

export type OutcomeWindow = OutcomeWindowData['window'];

/** The measurement windows, shortest first: the order of the card's bars. */
export const OUTCOME_WINDOWS: readonly OutcomeWindow[] = ['7d', '14d', '30d'];

/** Whether `key` is one of the table's own keys (not "toString", "constructor", …). */
function isKeyOf<T extends object>(table: T, key: unknown): key is keyof T {
  return typeof key === 'string' && Object.prototype.hasOwnProperty.call(table, key);
}

// ── Result (the outcome label) ──

export type OutcomeResultVariant = 'success' | 'danger' | 'default' | 'warning';

const RESULTS: Record<OutcomeLabel, { text: string; variant: OutcomeResultVariant }> = {
  positive: { text: 'Positive', variant: 'success' },
  negative: { text: 'Negative', variant: 'danger' },
  neutral: { text: 'Neutral', variant: 'default' },
  inconclusive: { text: 'Inconclusive', variant: 'warning' },
};

export interface OutcomeResultView {
  label: OutcomeLabel;
  text: string;
  variant: OutcomeResultVariant;
}

/** The Result badge of an outcome label; null for a label the card does not know. */
export function outcomeResultView(label: unknown): OutcomeResultView | null {
  return isKeyOf(RESULTS, label) ? { label, ...RESULTS[label] } : null;
}

/** What the Result column shows: the outcome label's badge, or a dash read out as `text`. */
export type OutcomeResultCell = { type: 'result'; result: OutcomeResultView } | { type: 'dash'; text: string };

export const RESULT_NOT_MEASURED = 'Not measured';
export const RESULT_NOT_MEASURED_YET = 'Not measured yet';
export const RESULT_NOT_RECORDED = 'Result not recorded';

/**
 * The Result column of an outcome (R9-F, BUG-495 follow-up). The backend stores every new outcome
 * labelled "inconclusive" (record_merchant_decision), and only a measured window relabels it; the
 * label "Inconclusive" says a measurement happened. So:
 * - an outcome that never will be measured (kind not_measured: a rejected, expired or undecided
 *   recommendation) is a dash read out as "Not measured", whatever its label;
 * - an "inconclusive" outcome with no window measured is a dash read out as "Not measured yet"
 *   while a window is still due (measuring, awaiting_decision), or "Not measured" when its
 *   measurement failed;
 * - every other outcome keeps the backend's label. A conclusive label with no window measured
 *   stays: record_outcome's own before/after comparison wrote it. Without a status (not_recorded,
 *   an older backend) nothing tells, so the label stays too.
 * A label the card does not know is a dash read out as "Result not recorded".
 */
export function outcomeResultCell(
  label: unknown,
  kind: OutcomeMeasurementKind,
  anyWindowMeasured: boolean,
): OutcomeResultCell {
  if (kind === 'not_measured') return { type: 'dash', text: RESULT_NOT_MEASURED };
  if (label === 'inconclusive' && !anyWindowMeasured) {
    if (kind === 'measuring' || kind === 'awaiting_decision') return { type: 'dash', text: RESULT_NOT_MEASURED_YET };
    if (kind === 'failed') return { type: 'dash', text: RESULT_NOT_MEASURED };
  }
  const result = outcomeResultView(label);
  return result ? { type: 'result', result } : { type: 'dash', text: RESULT_NOT_RECORDED };
}

// ── Decision ──

const DECISIONS: Record<MerchantDecision, string> = {
  accepted: 'Accepted',
  modified: 'Modified',
  rejected: 'Rejected',
  auto_applied: 'Auto-applied',
  expired: 'Expired',
  pending: 'Pending',
};

/** What the merchant decided, in words; null when the outcome does not say, or says something unknown. */
export function merchantDecisionText(decision: unknown): string | null {
  return isKeyOf(DECISIONS, decision) ? DECISIONS[decision] : null;
}

// ── Header ──

/**
 * The header's count: "Latest 20 of 134 outcomes", or "3 outcomes" / "1 outcome" when the page
 * holds them all. Not "measured": the list holds every outcome recorded or measured in the
 * window, including those not measured yet.
 */
export function outcomeCountText(shown: number, total: number): string {
  const count = (n: number) => n.toLocaleString('en-US');
  if (total > shown) return `Latest ${count(shown)} of ${count(total)} outcomes`;
  return `${count(shown)} ${shown === 1 ? 'outcome' : 'outcomes'}`;
}

// ── Lift ──

export type LiftDirection = 'up' | 'down' | 'flat';

/**
 * A revenue lift as the API sends it, a percentage, to one decimal: 5 is "+5.0%", -2 is "-2.0%".
 * A lift that rounds to zero is "0.0%", with no sign and no direction.
 */
export function formatLiftPercent(lift: number): { text: string; direction: LiftDirection } {
  const magnitude = Math.abs(lift).toFixed(1);
  if (Number(magnitude) === 0) return { text: '0.0%', direction: 'flat' };
  return lift > 0 ? { text: `+${magnitude}%`, direction: 'up' } : { text: `-${magnitude}%`, direction: 'down' };
}

export interface OutcomeLift {
  window: OutcomeWindow;
  text: string;
  direction: LiftDirection;
}

// ── Measurement ──

/**
 * How far an outcome's measurement got:
 * - measuring: decided, and waiting for its next window;
 * - awaiting_decision: nothing is measured before the merchant decides;
 * - complete: every window is done (measured_30d, with a window measured);
 * - not_measured: done without any window measured (a rejected, expired or undecided
 *   recommendation): it never will be;
 * - failed: the store's sales could not be read; it will not be tried again;
 * - not_recorded: the backend did not send a status, or sent one the card does not know.
 */
export type OutcomeMeasurementKind =
  | 'measuring'
  | 'awaiting_decision'
  | 'complete'
  | 'not_measured'
  | 'failed'
  | 'not_recorded';

/** The kind of a measurement status; `anyWindowMeasured` tells a finished measurement from none. */
export function measurementKind(status: unknown, anyWindowMeasured: boolean): OutcomeMeasurementKind {
  switch (status) {
    case 'awaiting_decision':
      return 'awaiting_decision';
    case 'decision_recorded':
    case 'single_measured':
    case 'measured_7d':
    case 'measured_14d':
      return 'measuring';
    case 'measured_30d':
      return anyWindowMeasured ? 'complete' : 'not_measured';
    case 'measurement_failed':
      return 'failed';
    default:
      return 'not_recorded';
  }
}

/** Why an outcome with nothing measured never will be, by the merchant's decision. */
const NOT_MEASURED_REASONS: Partial<Record<MerchantDecision, string>> = {
  rejected: 'Recommendation rejected',
  expired: 'Recommendation expired',
  pending: 'No decision made',
};

export const MEASUREMENT_FAILED = 'Measurement failed';
export const MEASUREMENT_STATUS_NOT_RECORDED = 'Measurement status not recorded';

/** What the Lift column shows for an outcome. */
export type OutcomeLiftCell =
  /** The lift of the longest window that has one; `note` says when the measurement stopped there. */
  | { type: 'lift'; lift: OutcomeLift; note: string | null }
  /** No lift to show: how far the measurement got, and why when the card knows. */
  | { type: 'status'; kind: Exclude<OutcomeMeasurementKind, 'not_recorded'>; label: string; reason: string | null }
  /** The status is not recorded: a dash, read out as `text`. */
  | { type: 'not_recorded'; text: string };

/**
 * One window's bar: its lift's direction, measured without a lift figure, pending (still to
 * come), not measured (never will be) or not recorded (no status to tell).
 */
export type OutcomeWindowState = LiftDirection | 'measured' | 'pending' | 'not_measured' | 'not_recorded';

export interface OutcomeWindowView {
  window: OutcomeWindow;
  state: OutcomeWindowState;
  /** The window in words: "7d: +5.0% lift", "14d: Pending", "30d: Not measured". */
  text: string;
}

export interface OutcomeMeasurementView {
  kind: OutcomeMeasurementKind;
  /** Whether any of the 7, 14 and 30-day windows is measured, with or without a lift figure. */
  anyWindowMeasured: boolean;
  liftCell: OutcomeLiftCell;
  /** 7d, 14d and 30d, in that order, whatever windows the outcome lists. */
  windows: OutcomeWindowView[];
  /** The windows in one line, for a screen reader: "7d: +5.0% lift, 14d: Pending, 30d: Pending". */
  summary: string;
}

const UNMEASURED_TEXT: Record<'pending' | 'not_measured' | 'not_recorded', string> = {
  pending: 'Pending',
  not_measured: 'Not measured',
  not_recorded: 'Not recorded',
};

function statusCell(kind: OutcomeMeasurementKind, decision: unknown): OutcomeLiftCell {
  switch (kind) {
    case 'measuring':
      return { type: 'status', kind, label: 'Measuring', reason: null };
    case 'awaiting_decision':
      return { type: 'status', kind, label: 'Awaiting decision', reason: null };
    case 'complete':
      return { type: 'status', kind, label: 'No lift figure', reason: 'No baseline to compare with' };
    case 'not_measured':
      return {
        type: 'status',
        kind,
        label: 'Not measured',
        reason: isKeyOf(NOT_MEASURED_REASONS, decision) ? (NOT_MEASURED_REASONS[decision] ?? null) : null,
      };
    case 'failed':
      return { type: 'status', kind, label: MEASUREMENT_FAILED, reason: "Couldn't get sales data" };
    case 'not_recorded':
      return { type: 'not_recorded', text: MEASUREMENT_STATUS_NOT_RECORDED };
  }
}

/**
 * How an outcome's measurement reads on the card: the Lift column and the window bars.
 * "Measuring" only for an outcome still waiting for a window; an outcome that never will be
 * measured says so, and why when the card knows. A lift is shown only from a measured window.
 */
export function describeOutcomeMeasurement(
  outcome: Pick<OutcomeCardData, 'measurementStatus' | 'merchantDecision' | 'measurementWindows'>,
): OutcomeMeasurementView {
  const measured = OUTCOME_WINDOWS.map((window) => {
    const data = outcome.measurementWindows.find((w) => w.window === window);
    const isMeasured = data?.measured === true;
    const lift = isMeasured && typeof data.lift === 'number' && Number.isFinite(data.lift) ? data.lift : null;
    return { window, isMeasured, lift };
  });
  const anyWindowMeasured = measured.some((w) => w.isMeasured);
  const kind = measurementKind(outcome.measurementStatus, anyWindowMeasured);
  const unmeasured =
    kind === 'measuring' || kind === 'awaiting_decision' ? 'pending' : kind === 'not_recorded' ? 'not_recorded' : 'not_measured';

  const windows = measured.map(({ window, isMeasured, lift }): OutcomeWindowView => {
    if (lift !== null) {
      const { text, direction } = formatLiftPercent(lift);
      return { window, state: direction, text: `${window}: ${text} lift` };
    }
    if (isMeasured) return { window, state: 'measured', text: `${window}: Measured, no lift figure` };
    return { window, state: unmeasured, text: `${window}: ${UNMEASURED_TEXT[unmeasured]}` };
  });

  const best = [...measured].reverse().find((w) => w.lift !== null);
  const liftCell: OutcomeLiftCell =
    best && best.lift !== null
      ? {
          type: 'lift',
          lift: { window: best.window, ...formatLiftPercent(best.lift) },
          note: kind === 'failed' ? MEASUREMENT_FAILED : null,
        }
      : statusCell(kind, outcome.merchantDecision);

  return { kind, anyWindowMeasured, liftCell, windows, summary: windows.map((w) => w.text).join(', ') };
}

// ── Summary strip (GET /api/v1/outcomes/accuracy) ──

/** A figure of the summary strip: its text, and what a screen reader hears instead when it is a dash. */
export interface SummaryFigure {
  text: string;
  /** Set only when `text` is a dash: what the dash means. */
  srText: string | null;
}

/** A dash, read out as `srText`. */
function dashFigure(srText: string): SummaryFigure {
  return { text: '—', srText };
}

/** A decimal the API sends as a string ("59.70") or a number; null for anything else, "" included. */
function decimalOf(value: unknown): number | null {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  if (typeof value !== 'string' || !value.trim()) return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

function twoDecimals(n: number): string {
  return n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}

/** Whether every outcome is inconclusive, or there is none: the API's rate and average are then "0". */
function hasNoConclusiveOutcome(stats: Pick<AccuracyStats, 'total_outcomes' | 'inconclusive_count'>): boolean {
  const total = decimalOf(stats.total_outcomes);
  const inconclusive = decimalOf(stats.inconclusive_count);
  return total !== null && inconclusive !== null && total - inconclusive <= 0;
}

/**
 * The strip's success rate (R9-F). The API sends `overall_success_rate` as a percentage string,
 * positive / conclusive × 100 to two decimals ("59.70"; outcome_service.get_accuracy_stats), and it
 * was shown without "%". It reads "59.7%" now.
 *
 * With no conclusive outcome (every outcome inconclusive, or none) the API sends "0", which would
 * read as "every outcome failed": it is a dash, read out as "No conclusive outcomes yet".
 */
export function formatSuccessRate(
  stats: Pick<AccuracyStats, 'overall_success_rate' | 'total_outcomes' | 'inconclusive_count'>,
): SummaryFigure {
  if (hasNoConclusiveOutcome(stats)) return dashFigure('No conclusive outcomes yet');
  const rate = decimalOf(stats.overall_success_rate);
  if (rate === null) return dashFigure('Success rate not recorded');
  return { text: `${rate.toLocaleString('en-US', { minimumFractionDigits: 1, maximumFractionDigits: 1 })}%`, srText: null };
}

/**
 * The strip's average score, -1 to 1, of the conclusive outcomes. FIXED (2026-12-29, BUG-1099): with
 * none it read "0.00", as if they had changed nothing. A dash now, like the success rate beside it.
 */
export function formatAverageScore(
  stats: Pick<AccuracyStats, 'avg_outcome_score' | 'total_outcomes' | 'inconclusive_count'>,
): SummaryFigure {
  if (hasNoConclusiveOutcome(stats)) return dashFigure('No conclusive outcomes yet');
  const score = decimalOf(stats.avg_outcome_score);
  if (score === null) return dashFigure('Average score not recorded');
  return { text: twoDecimals(score || 0), srText: null }; // "-0.00" is 0.00
}

/**
 * The strip's revenue impact (R9-F): `total_revenue_impact`, the sum of revenue in the 7 days after
 * a price change minus the 7 days before it, over the period's outcomes, a sum of money sent as a
 * string ("4210.00") and shown as it came. It reads "+4,210.00" now: signed, grouped, two decimals;
 * "0.00" when it rounds to zero. The API sends null while no outcome is measured (BUG-1158: "0.00").
 *
 * No currency symbol: the API does not say the currency. The revenue is the store's own sales, in
 * the store's currency, and nothing in the outcome, the product or this response records which it
 * is. The card's label says "store currency" instead. For products that sell in different
 * currencies the API sends null (BUG-1164): it added euros to dollars.
 */
export function formatRevenueImpact(value: unknown): SummaryFigure {
  if (value === null) return dashFigure('No sum: no revenue change measured in this period, or sales in different currencies');
  const amount = decimalOf(value);
  if (amount === null) return dashFigure('Revenue impact not recorded');
  const magnitude = twoDecimals(Math.abs(amount));
  if (Math.abs(amount) < 0.005) return { text: '0.00', srText: null };
  return { text: `${amount > 0 ? '+' : '-'}${magnitude}`, srText: null };
}

// ── Notices ──

/** The notice when a refresh failed: "loaded earlier" only when outcomes were loaded. */
export function refreshFailedText(shownCount: number): string {
  return shownCount > 0
    ? "Couldn't refresh the outcome list. Showing the outcomes loaded earlier."
    : "Couldn't refresh the outcome list.";
}

/**
 * The summary strip's notice when a refresh failed while figures are shown (R9-F): it kept the
 * old figures and said nothing, while the list said so.
 */
export const SUMMARY_REFRESH_FAILED = "Couldn't refresh the outcome summary. Showing the figures loaded earlier.";

/**
 * The empty state: what the card lists (outcomes recorded or measured in the selected period) and
 * when an outcome appears. It promises no measurement the backend does not make: a rejected
 * recommendation is not measured.
 */
export function noOutcomesText(days: number): { title: string; body: string } {
  const period = days === 1 ? 'the last day' : `the last ${days.toLocaleString('en-US')} days`;
  return {
    title: `No outcomes recorded or measured in ${period}.`,
    body:
      'An outcome is recorded when a recommended price is applied to your store or you reject a recommendation. ' +
      'Sales after an applied price are measured about 7, 14 and 30 days later.',
  };
}
