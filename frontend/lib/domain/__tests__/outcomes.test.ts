// frontend/lib/domain/__tests__/outcomes.test.ts
//
// BUG-495: the Outcome Tracking card showed "Measuring" for every outcome with no lift, whatever
// its measurement_status: a failed measurement, and a rejected, expired or never-decided
// recommendation (recorded as measured_30d with no window and zero sales), said "Measuring"
// forever. describeOutcomeMeasurement words each status as it is, from the shapes the backend
// stores (see lib/domain/outcomes.ts).
//
// Also: a lift is a percentage (the backend's _calculate_lift: 5.25 means +5.25%); the card
// multiplied it by 100 again, so a +5% lift read "+500.0%".
//
// R7-C (R5-A review): the card's labels, header and notices moved here from the component.

import { describe, it, expect } from 'vitest';
import {
  OUTCOME_WINDOWS,
  describeOutcomeMeasurement,
  formatLiftPercent,
  measurementKind,
  merchantDecisionText,
  noOutcomesText,
  outcomeCountText,
  outcomeResultView,
  refreshFailedText,
  type OutcomeMeasurementView,
} from '@/lib/domain/outcomes';
import type { MeasurementStatus, MerchantDecision, OutcomeCardData, OutcomeWindowData } from '@/types/outcome';

type Measurement = Pick<OutcomeCardData, 'measurementStatus' | 'merchantDecision' | 'measurementWindows'>;

/** A window as transformOutcomeToCard builds it: measured when it has a revenue figure. */
function win(window: OutcomeWindowData['window'], lift: number | null, measured = true): OutcomeWindowData {
  return { window, revenue: measured ? 100 : null, units: measured ? 4 : null, lift: measured ? lift : null, measured };
}

const NONE_MEASURED: OutcomeWindowData[] = [win('7d', null, false), win('14d', null, false), win('30d', null, false)];

function outcome(overrides: Partial<Measurement> = {}): Measurement {
  return { measurementStatus: 'decision_recorded', merchantDecision: 'accepted', measurementWindows: NONE_MEASURED, ...overrides };
}

function texts(view: OutcomeMeasurementView): string[] {
  return view.windows.map((w) => w.text);
}

describe('measurementKind', () => {
  it.each<[MeasurementStatus, boolean, string]>([
    ['awaiting_decision', false, 'awaiting_decision'],
    ['decision_recorded', false, 'measuring'],
    ['single_measured', false, 'measuring'],
    ['measured_7d', true, 'measuring'],
    ['measured_14d', true, 'measuring'],
    ['measured_30d', true, 'complete'],
    ['measured_30d', false, 'not_measured'],
    ['measurement_failed', false, 'failed'],
    ['measurement_failed', true, 'failed'],
  ])('reads %s (a window measured: %s) as %s', (status, anyWindowMeasured, kind) => {
    expect(measurementKind(status, anyWindowMeasured)).toBe(kind);
  });

  it.each([null, undefined, '', 'measured_60d', 'MEASURED_30D', 42, {}])(
    'reads a status the backend did not send or the card does not know (%s) as not recorded',
    (status) => {
      expect(measurementKind(status, false)).toBe('not_recorded');
      expect(measurementKind(status, true)).toBe('not_recorded');
    },
  );
});

describe('describeOutcomeMeasurement: outcomes still waiting for a window say "Measuring"', () => {
  it.each<MeasurementStatus>(['decision_recorded', 'single_measured'])(
    'an applied price not measured yet (%s): Measuring, every window pending',
    (status) => {
      const view = describeOutcomeMeasurement(outcome({ measurementStatus: status }));

      expect(view.kind).toBe('measuring');
      expect(view.liftCell).toEqual({ type: 'status', kind: 'measuring', label: 'Measuring', reason: null });
      expect(view.windows.map((w) => w.state)).toEqual(['pending', 'pending', 'pending']);
      expect(view.summary).toBe('7d: Pending, 14d: Pending, 30d: Pending');
    },
  );

  it('measured at 7 days: the 7-day lift, and the later windows pending', () => {
    const view = describeOutcomeMeasurement(
      outcome({ measurementStatus: 'measured_7d', measurementWindows: [win('7d', 5), win('14d', null, false), win('30d', null, false)] }),
    );

    expect(view.liftCell).toEqual({ type: 'lift', lift: { window: '7d', text: '+5.0%', direction: 'up' }, note: null });
    expect(texts(view)).toEqual(['7d: +5.0% lift', '14d: Pending', '30d: Pending']);
    expect(view.windows.map((w) => w.state)).toEqual(['up', 'pending', 'pending']);
  });

  it('measured at 14 days without a lift figure (no baseline): still Measuring, the windows measured', () => {
    const view = describeOutcomeMeasurement(
      outcome({ measurementStatus: 'measured_14d', measurementWindows: [win('7d', null), win('14d', null), win('30d', null, false)] }),
    );

    expect(view.liftCell).toEqual({ type: 'status', kind: 'measuring', label: 'Measuring', reason: null });
    expect(texts(view)).toEqual(['7d: Measured, no lift figure', '14d: Measured, no lift figure', '30d: Pending']);
  });

  it('awaiting a decision: says so, not Measuring; the windows are pending', () => {
    const view = describeOutcomeMeasurement(outcome({ measurementStatus: 'awaiting_decision', merchantDecision: 'pending' }));

    expect(view.liftCell).toEqual({ type: 'status', kind: 'awaiting_decision', label: 'Awaiting decision', reason: null });
    expect(view.windows.map((w) => w.state)).toEqual(['pending', 'pending', 'pending']);
  });
});

describe('describeOutcomeMeasurement: outcomes that will never be measured (BUG-495)', () => {
  it.each<[MerchantDecision, string]>([
    ['rejected', 'Recommendation rejected'],
    ['expired', 'Recommendation expired'],
    ['pending', 'No decision made'],
  ])('a %s recommendation, recorded as measured_30d with no window: Not measured, with why', (decision, reason) => {
    const view = describeOutcomeMeasurement(outcome({ measurementStatus: 'measured_30d', merchantDecision: decision }));

    expect(view.kind).toBe('not_measured');
    expect(view.liftCell).toEqual({ type: 'status', kind: 'not_measured', label: 'Not measured', reason });
    expect(view.windows.map((w) => w.state)).toEqual(['not_measured', 'not_measured', 'not_measured']);
    expect(view.summary).toBe('7d: Not measured, 14d: Not measured, 30d: Not measured');
  });

  it.each<[MerchantDecision | null]>([['accepted'], ['auto_applied'], [null]])(
    'measured_30d with no window and decision %s: Not measured, with no reason made up',
    (decision) => {
      const view = describeOutcomeMeasurement(outcome({ measurementStatus: 'measured_30d', merchantDecision: decision }));

      expect(view.liftCell).toEqual({ type: 'status', kind: 'not_measured', label: 'Not measured', reason: null });
    },
  );

  it('a decision value the card does not know (even an Object key) gives no reason', () => {
    for (const decision of ['escalated', 'toString', 'constructor', '__proto__']) {
      const view = describeOutcomeMeasurement(
        outcome({ measurementStatus: 'measured_30d', merchantDecision: decision as MerchantDecision }),
      );
      expect(view.liftCell).toEqual({ type: 'status', kind: 'not_measured', label: 'Not measured', reason: null });
    }
  });

  it('a failed measurement with nothing measured: Measurement failed, with why, and no window pending', () => {
    const view = describeOutcomeMeasurement(outcome({ measurementStatus: 'measurement_failed' }));

    expect(view.kind).toBe('failed');
    expect(view.liftCell).toEqual({
      type: 'status',
      kind: 'failed',
      label: 'Measurement failed',
      reason: "Couldn't get sales data",
    });
    expect(view.windows.map((w) => w.state)).toEqual(['not_measured', 'not_measured', 'not_measured']);
  });

  it('a measurement that failed after 7 days: the 7-day lift, noted as failed, and the rest not measured', () => {
    const view = describeOutcomeMeasurement(
      outcome({
        measurementStatus: 'measurement_failed',
        measurementWindows: [win('7d', -3.25), win('14d', null, false), win('30d', null, false)],
      }),
    );

    expect(view.liftCell).toEqual({
      type: 'lift',
      lift: { window: '7d', text: '-3.3%', direction: 'down' },
      note: 'Measurement failed',
    });
    expect(texts(view)).toEqual(['7d: -3.3% lift', '14d: Not measured', '30d: Not measured']);
  });
});

describe('describeOutcomeMeasurement: finished and unknown measurements', () => {
  it('fully measured: the 30-day lift, every window measured, no note', () => {
    const view = describeOutcomeMeasurement(
      outcome({ measurementStatus: 'measured_30d', measurementWindows: [win('7d', 5), win('14d', 8), win('30d', 12)] }),
    );

    expect(view.kind).toBe('complete');
    expect(view.liftCell).toEqual({ type: 'lift', lift: { window: '30d', text: '+12.0%', direction: 'up' }, note: null });
    expect(view.summary).toBe('7d: +5.0% lift, 14d: +8.0% lift, 30d: +12.0% lift');
  });

  it('prefers the longest window that has a lift', () => {
    const view = describeOutcomeMeasurement(
      outcome({ measurementStatus: 'measured_30d', measurementWindows: [win('7d', 5), win('14d', -1), win('30d', null)] }),
    );

    expect(view.liftCell).toMatchObject({ type: 'lift', lift: { window: '14d', text: '-1.0%' } });
    expect(texts(view)).toEqual(['7d: +5.0% lift', '14d: -1.0% lift', '30d: Measured, no lift figure']);
  });

  it('fully measured without any lift figure: says so, with no number', () => {
    const view = describeOutcomeMeasurement(
      outcome({ measurementStatus: 'measured_30d', measurementWindows: [win('7d', null), win('14d', null), win('30d', null)] }),
    );

    expect(view.liftCell).toEqual({
      type: 'status',
      kind: 'complete',
      label: 'No lift figure',
      reason: 'No baseline to compare with',
    });
    expect(view.windows.map((w) => w.state)).toEqual(['measured', 'measured', 'measured']);
  });

  it.each([null, 'measured_60d'])(
    'a status that is not recorded (%s): a placeholder, never Measuring; its windows are not recorded',
    (status) => {
      const view = describeOutcomeMeasurement(outcome({ measurementStatus: status as MeasurementStatus | null, merchantDecision: null }));

      expect(view.kind).toBe('not_recorded');
      expect(view.liftCell).toEqual({ type: 'not_recorded', text: 'Measurement status not recorded' });
      expect(view.summary).toBe('7d: Not recorded, 14d: Not recorded, 30d: Not recorded');
    },
  );

  it('a status that is not recorded still shows a lift a window has', () => {
    const view = describeOutcomeMeasurement(
      outcome({ measurementStatus: null, measurementWindows: [win('7d', 2), win('14d', null, false), win('30d', null, false)] }),
    );

    expect(view.liftCell).toEqual({ type: 'lift', lift: { window: '7d', text: '+2.0%', direction: 'up' }, note: null });
    expect(texts(view)).toEqual(['7d: +2.0% lift', '14d: Not recorded', '30d: Not recorded']);
  });
});

describe('describeOutcomeMeasurement: never a number that does not exist', () => {
  it('ignores a lift on a window that has no revenue figure (not measured)', () => {
    const notMeasuredWithLift: OutcomeWindowData = { window: '7d', revenue: null, units: null, lift: 4, measured: false };
    const view = describeOutcomeMeasurement(
      outcome({ measurementStatus: 'decision_recorded', measurementWindows: [notMeasuredWithLift, win('14d', null, false), win('30d', null, false)] }),
    );

    expect(view.liftCell).toMatchObject({ type: 'status', label: 'Measuring' });
    expect(view.summary).not.toMatch(/%/);
  });

  it('reads a lift that is not a finite number as no lift figure', () => {
    for (const lift of [Number.NaN, Number.POSITIVE_INFINITY]) {
      const view = describeOutcomeMeasurement(
        outcome({ measurementStatus: 'measured_30d', measurementWindows: [win('7d', lift), win('14d', null), win('30d', null)] }),
      );
      expect(view.liftCell).toMatchObject({ type: 'status', label: 'No lift figure' });
      expect(view.summary).not.toMatch(/NaN|Infinity|%/);
    }
  });

  it('always describes 7d, 14d and 30d in that order, whatever windows the outcome lists', () => {
    const view = describeOutcomeMeasurement(
      outcome({ measurementStatus: 'measured_14d', measurementWindows: [win('14d', 3), win('7d', 1)] }),
    );

    expect(view.windows.map((w) => w.window)).toEqual([...OUTCOME_WINDOWS]);
    expect(texts(view)).toEqual(['7d: +1.0% lift', '14d: +3.0% lift', '30d: Pending']);
    expect(describeOutcomeMeasurement(outcome({ measurementWindows: [] })).windows.map((w) => w.state)).toEqual([
      'pending',
      'pending',
      'pending',
    ]);
  });
});

describe('formatLiftPercent: the API sends a percentage', () => {
  it.each<[number, string, string]>([
    [5, '+5.0%', 'up'],
    [12.25, '+12.3%', 'up'],
    [-2, '-2.0%', 'down'],
    [-40, '-40.0%', 'down'],
    [150, '+150.0%', 'up'],
    [0, '0.0%', 'flat'],
    [0.04, '0.0%', 'flat'],
    [-0.04, '0.0%', 'flat'],
  ])('%s reads %s (%s)', (lift, text, direction) => {
    expect(formatLiftPercent(lift)).toEqual({ text, direction });
  });

  it('does not multiply the percentage by 100 again (the card read +5% as "+500.0%")', () => {
    expect(formatLiftPercent(5).text).not.toBe('+500.0%');
  });
});

describe('outcomeResultView', () => {
  it('words each label the backend sends', () => {
    expect(outcomeResultView('positive')).toEqual({ label: 'positive', text: 'Positive', variant: 'success' });
    expect(outcomeResultView('negative')).toEqual({ label: 'negative', text: 'Negative', variant: 'danger' });
    expect(outcomeResultView('neutral')).toEqual({ label: 'neutral', text: 'Neutral', variant: 'default' });
    expect(outcomeResultView('inconclusive')).toEqual({ label: 'inconclusive', text: 'Inconclusive', variant: 'warning' });
  });

  it.each([null, undefined, '', 'great', 'toString', 'constructor', 7])('gives null for %s', (label) => {
    expect(outcomeResultView(label)).toBeNull();
  });
});

describe('merchantDecisionText', () => {
  it.each<[MerchantDecision, string]>([
    ['accepted', 'Accepted'],
    ['modified', 'Modified'],
    ['rejected', 'Rejected'],
    ['auto_applied', 'Auto-applied'],
    ['expired', 'Expired'],
    ['pending', 'Pending'],
  ])('%s reads %s', (decision, text) => {
    expect(merchantDecisionText(decision)).toBe(text);
  });

  it.each([null, undefined, '', 'escalated', 'Accepted', 'toString', 'constructor', '__proto__', 1])(
    'gives null (not recorded) for %s, never blank or a function',
    (decision) => {
      expect(merchantDecisionText(decision)).toBeNull();
    },
  );
});

describe('outcomeCountText', () => {
  it('counts every outcome when the page holds fewer than the total', () => {
    expect(outcomeCountText(20, 134)).toBe('Latest 20 of 134 outcomes');
    expect(outcomeCountText(20, 1234)).toBe('Latest 20 of 1,234 outcomes');
  });

  it('counts the page when it holds them all, singular for one', () => {
    expect(outcomeCountText(1, 1)).toBe('1 outcome');
    expect(outcomeCountText(3, 3)).toBe('3 outcomes');
    expect(outcomeCountText(20, 20)).toBe('20 outcomes');
  });

  it('never says "of" a total below what it shows', () => {
    expect(outcomeCountText(2, 0)).toBe('2 outcomes');
  });

  it('never calls the outcomes measured', () => {
    expect(outcomeCountText(20, 134)).not.toMatch(/measured/i);
    expect(outcomeCountText(1, 1)).not.toMatch(/measured/i);
  });
});

describe('refreshFailedText', () => {
  it('says the outcomes shown were loaded earlier when there are some', () => {
    expect(refreshFailedText(3)).toBe("Couldn't refresh the outcome list. Showing the outcomes loaded earlier.");
  });

  it('does not claim outcomes were loaded earlier when the page loaded earlier was empty', () => {
    expect(refreshFailedText(0)).toBe("Couldn't refresh the outcome list.");
  });
});

describe('noOutcomesText', () => {
  it('says what the card lists, for the selected period', () => {
    expect(noOutcomesText(30).title).toBe('No outcomes recorded or measured in the last 30 days.');
    expect(noOutcomesText(90).title).toBe('No outcomes recorded or measured in the last 90 days.');
    expect(noOutcomesText(1).title).toBe('No outcomes recorded or measured in the last day.');
  });

  it('says when an outcome appears, and promises measurement only for applied prices', () => {
    const { body } = noOutcomesText(30);

    expect(body).toMatch(/recorded when a recommended price is applied to your store or you reject a recommendation/);
    expect(body).toMatch(/Sales after an applied price are measured about 7, 14 and 30 days later/);
    // The sales of WooCommerce stores are read too (BUG-933).
    expect(body).not.toMatch(/Shopify/);
    // The old copy said outcomes appear only once accepted AND measured: they appear at the decision.
    expect(body).not.toMatch(/appear after recommendations are accepted and measured/);
  });
});
