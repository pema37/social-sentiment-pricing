// frontend/lib/domain/__tests__/outcomes.summary.test.ts
//
// R9-F (R7-C follow-ups):
// - The summary strip showed overall_success_rate, a percentage string ("59.70"), without "%", and
//   total_revenue_impact, a sum of money ("4210.00"), as it came. formatSuccessRate and
//   formatRevenueImpact word them. The API does not say the currency, so none is invented.
// - Rows that never will be measured (rejected, expired, undecided: kind not_measured) showed the
//   backend's "Inconclusive" in the Result column, which says a measurement happened.
//   outcomeResultCell gives them a dash read out as "Not measured".
// - The strip's failed-refresh notice.
//
// BUG-1099: without a conclusive outcome the average score read "0.00", beside a dash for the rate.

import { describe, it, expect } from 'vitest';
import {
  RESULT_NOT_MEASURED,
  RESULT_NOT_MEASURED_YET,
  RESULT_NOT_RECORDED,
  describeOutcomeMeasurement,
  SUMMARY_REFRESH_FAILED,
  formatAverageScore,
  formatRevenueImpact,
  formatSuccessRate,
  outcomeResultCell,
  outcomeResultView,
  type OutcomeMeasurementKind,
} from '@/lib/domain/outcomes';

const rateOf = (overall_success_rate: string, total_outcomes = 10, inconclusive_count = 2) =>
  formatSuccessRate({ overall_success_rate, total_outcomes, inconclusive_count });

describe('formatSuccessRate', () => {
  it('shows the API percentage with "%", to one decimal', () => {
    expect(rateOf('59.70')).toEqual({ text: '59.7%', srText: null });
    expect(rateOf('100.00')).toEqual({ text: '100.0%', srText: null });
    expect(rateOf('33.33')).toEqual({ text: '33.3%', srText: null });
    expect(rateOf('0.00')).toEqual({ text: '0.0%', srText: null });
  });

  it('never shows the bare number the strip showed before', () => {
    expect(rateOf('59.70').text).not.toBe('59.70');
  });

  it('is a dash, read out, when no outcome was conclusive (the API then sends "0")', () => {
    expect(rateOf('0', 4, 4)).toEqual({ text: '—', srText: 'No conclusive outcomes yet' });
    expect(rateOf('0', 0, 0)).toEqual({ text: '—', srText: 'No conclusive outcomes yet' });
  });

  it('is a dash, read out, for a rate it cannot read', () => {
    for (const bad of ['', '  ', 'n/a', 'NaN', 'Infinity']) {
      expect(rateOf(bad)).toEqual({ text: '—', srText: 'Success rate not recorded' });
    }
  });
});

describe('formatAverageScore', () => {
  const scoreOf = (avg_outcome_score: string, total_outcomes = 10, inconclusive_count = 2) =>
    formatAverageScore({ avg_outcome_score, total_outcomes, inconclusive_count });

  it('shows the score with two decimals', () => {
    expect(scoreOf('0.21')).toEqual({ text: '0.21', srText: null });
    expect(scoreOf('-0.4')).toEqual({ text: '-0.40', srText: null });
    expect(scoreOf('0.00')).toEqual({ text: '0.00', srText: null });
    expect(scoreOf('-0.00')).toEqual({ text: '0.00', srText: null });
  });

  it('is a dash, read out, when no outcome was conclusive (the API then sends "0")', () => {
    expect(scoreOf('0', 4, 4)).toEqual({ text: '—', srText: 'No conclusive outcomes yet' });
    expect(scoreOf('0', 0, 0)).toEqual({ text: '—', srText: 'No conclusive outcomes yet' });
  });

  it('is a dash, read out, for a score it cannot read', () => {
    expect(scoreOf('')).toEqual({ text: '—', srText: 'Average score not recorded' });
  });
});

describe('formatRevenueImpact', () => {
  it('shows a signed, grouped amount with two decimals and no currency symbol', () => {
    expect(formatRevenueImpact('4210.00')).toEqual({ text: '+4,210.00', srText: null });
    expect(formatRevenueImpact('-96.5')).toEqual({ text: '-96.50', srText: null });
    expect(formatRevenueImpact('1234567.891')).toEqual({ text: '+1,234,567.89', srText: null });
    expect(formatRevenueImpact(12)).toEqual({ text: '+12.00', srText: null });
  });

  it('invents no currency: no symbol or code in the text', () => {
    for (const value of ['4210.00', '-96.50', '0.00']) {
      expect(formatRevenueImpact(value).text).toMatch(/^[+-]?[\d,]+\.\d\d$/);
    }
  });

  it('is "0.00", with no sign, when it rounds to zero', () => {
    expect(formatRevenueImpact('0.00')).toEqual({ text: '0.00', srText: null });
    expect(formatRevenueImpact('0')).toEqual({ text: '0.00', srText: null });
    expect(formatRevenueImpact('-0.004')).toEqual({ text: '0.00', srText: null });
    expect(formatRevenueImpact('0.004')).toEqual({ text: '0.00', srText: null });
  });

  it('is a dash, read out, for an amount it cannot read', () => {
    for (const bad of [undefined, '', 'abc', 'NaN', Number.POSITIVE_INFINITY, {}]) {
      expect(formatRevenueImpact(bad)).toEqual({ text: '—', srText: 'Revenue impact not recorded' });
    }
  });

  it('is a dash, not "0.00", while no outcome is measured (BUG-1158)', () => {
    expect(formatRevenueImpact(null)).toEqual({ text: '—', srText: 'No sum: no revenue change measured in this period, or sales in different currencies' });
  });
});

describe('outcomeResultCell', () => {
  it('is a dash read out as "Not measured" for an outcome that never will be measured, whatever its label', () => {
    for (const label of ['inconclusive', 'positive', 'negative', 'neutral', 'unknown', null]) {
      expect(outcomeResultCell(label, 'not_measured', false)).toEqual({ type: 'dash', text: RESULT_NOT_MEASURED });
    }
    expect(RESULT_NOT_MEASURED).toBe('Not measured');
  });

  const measuredKinds: OutcomeMeasurementKind[] = ['measuring', 'complete', 'failed', 'not_recorded'];

  it.each(measuredKinds)('keeps the backend label for kind %s once a window is measured', (kind) => {
    expect(outcomeResultCell('inconclusive', kind, true)).toEqual({ type: 'result', result: outcomeResultView('inconclusive') });
    expect(outcomeResultCell('positive', kind, true)).toEqual({ type: 'result', result: outcomeResultView('positive') });
  });

  it('is a dash read out as "Result not recorded" for a label the card does not know', () => {
    expect(outcomeResultCell('constructor', 'complete', true)).toEqual({ type: 'dash', text: RESULT_NOT_RECORDED });
    expect(outcomeResultCell(undefined, 'measuring', true)).toEqual({ type: 'dash', text: 'Result not recorded' });
  });

  // R9-F review follow-up: record_merchant_decision stores every new outcome labelled
  // "inconclusive", and only a measured window relabels it. So an applied price in its first 7
  // days, an undecided recommendation and a failed measurement read "Inconclusive" with nothing
  // measured.
  it('is a dash read out as "Not measured yet" for an inconclusive outcome still waiting for its first window', () => {
    expect(outcomeResultCell('inconclusive', 'measuring', false)).toEqual({ type: 'dash', text: RESULT_NOT_MEASURED_YET });
    expect(outcomeResultCell('inconclusive', 'awaiting_decision', false)).toEqual({ type: 'dash', text: RESULT_NOT_MEASURED_YET });
    expect(RESULT_NOT_MEASURED_YET).toBe('Not measured yet');
  });

  it('is a dash read out as "Not measured" for an inconclusive outcome whose measurement failed before any window', () => {
    expect(outcomeResultCell('inconclusive', 'failed', false)).toEqual({ type: 'dash', text: RESULT_NOT_MEASURED });
  });

  it("keeps a conclusive label with no window measured: record_outcome's own comparison wrote it", () => {
    for (const kind of ['measuring', 'awaiting_decision', 'failed'] as const) {
      expect(outcomeResultCell('positive', kind, false)).toEqual({ type: 'result', result: outcomeResultView('positive') });
      expect(outcomeResultCell('negative', kind, false)).toEqual({ type: 'result', result: outcomeResultView('negative') });
      expect(outcomeResultCell('neutral', kind, false)).toEqual({ type: 'result', result: outcomeResultView('neutral') });
    }
  });

  it('keeps the label when the backend sends no status to tell (not_recorded)', () => {
    expect(outcomeResultCell('inconclusive', 'not_recorded', false)).toEqual({ type: 'result', result: outcomeResultView('inconclusive') });
  });

  it('still says "Result not recorded" for an unknown label with nothing measured', () => {
    expect(outcomeResultCell('bogus', 'measuring', false)).toEqual({ type: 'dash', text: RESULT_NOT_RECORDED });
  });
});

describe('describeOutcomeMeasurement anyWindowMeasured', () => {
  const base = { measurementStatus: 'decision_recorded', merchantDecision: 'accepted' } as const;

  it('is false with no window measured, true once one is, lift or not', () => {
    expect(describeOutcomeMeasurement({ ...base, measurementWindows: [] }).anyWindowMeasured).toBe(false);
    expect(
      describeOutcomeMeasurement({ ...base, measurementWindows: [{ window: '7d', revenue: null, units: null, measured: false, lift: null }] }).anyWindowMeasured,
    ).toBe(false);
    expect(
      describeOutcomeMeasurement({ ...base, measurementStatus: 'measured_7d', measurementWindows: [{ window: '7d', revenue: 600, units: 15, measured: true, lift: null }] })
        .anyWindowMeasured,
    ).toBe(true);
    expect(
      describeOutcomeMeasurement({ ...base, measurementStatus: 'measured_7d', measurementWindows: [{ window: '7d', revenue: 615, units: 15, measured: true, lift: 2.5 }] })
        .anyWindowMeasured,
    ).toBe(true);
  });
});

describe('SUMMARY_REFRESH_FAILED', () => {
  it('says the refresh failed and that the figures are the earlier ones', () => {
    expect(SUMMARY_REFRESH_FAILED).toBe("Couldn't refresh the outcome summary. Showing the figures loaded earlier.");
  });
});
