// frontend/components/features/intelligence/__tests__/timestamps.test.tsx
//
// BUG-492: DriftAlertsList (detected_at) and ExperimentStatusCard (last_updated) printed API
// timestamps with new Date(value).toLocaleDateString(), unguarded: "Invalid Date" for a value
// that does not parse, and the 1970 epoch ("12/31/1969" west of UTC) for null. They now
// show "Date unknown". The experiment row still shows no date when last_updated is null or
// empty, as before; valid timestamps read exactly as before.

import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { DriftAlertsList } from '../DriftAlertsList';
import { ExperimentStatusCard } from '../ExperimentStatusCard';
import type { DriftAlert, ExperimentStatus } from '@/types/intelligence';

// The API may send anything in place of a timestamp, so the fixtures type it loosely.
type DriftAlertFromApi = Omit<DriftAlert, 'detected_at'> & { detected_at?: unknown };
type ExperimentFromApi = Omit<ExperimentStatus, 'last_updated'> & { last_updated?: unknown };

const VALID = '2026-12-10T12:00:00Z';

function driftAlert(detectedAt: unknown): DriftAlert {
  const fromApi: DriftAlertFromApi = {
    alert_id: 'drift-1',
    category_id: 'mugs',
    drift_type: 'correlation_drop',
    severity: 'warning',
    metric_name: 'acceptance_rate',
    current_value: 0.3,
    threshold: 0.5,
    message: 'Acceptance rate dropped below threshold',
    detected_at: detectedAt,
    requires_action: false,
  };
  // The type promises a string timestamp; the API response does not.
  return fromApi as DriftAlert;
}

function experiment(lastUpdated: unknown): ExperimentStatus {
  const fromApi: ExperimentFromApi = {
    category_id: 'mugs',
    total_pulls: 125,
    converged: false,
    converged_arm: null,
    convergence_confidence: 0.85,
    arms: [{ arm_name: 'aggressive', alpha: 31, beta: 21, pulls: 50, wins: 30, expected_reward: 0.6, is_leader: true }],
    last_updated: lastUpdated,
    exploration_rate: 0.05,
  };
  // The type promises a string timestamp; the API response does not.
  return fromApi as ExperimentStatus;
}

/** The date in a drift alert's detail line ("metric: value (threshold) · date"). */
function driftDate(): string | null {
  const details = screen.getByText('Acceptance rate dropped below threshold').nextElementSibling;
  return details?.children[1]?.textContent ?? null;
}

/** The date next to an experiment's pull count, or null when the row shows none. */
function experimentDate(): string | null {
  const next = screen.getByText(/pulls$/).nextElementSibling;
  // The next element is the date when there is one, else the row's chevron icon.
  return next?.tagName.toLowerCase() === 'span' ? next.textContent : null;
}

describe('DriftAlertsList detected date', () => {
  it('prints a valid timestamp exactly as before', () => {
    render(<DriftAlertsList alerts={[driftAlert(VALID)]} />);
    expect(driftDate()).toBe(new Date(VALID).toLocaleDateString());
  });

  it.each([
    ['"garbage" (it showed "Invalid Date")', 'garbage'],
    ['an empty string (it showed "Invalid Date")', ''],
    ['null (it showed the 1970 epoch)', null],
    ['a missing detected_at', undefined],
  ])('shows "Date unknown" for %s', (_case, value) => {
    render(<DriftAlertsList alerts={[driftAlert(value)]} />);
    expect(driftDate()).toBe('Date unknown');
  });
});

describe('ExperimentStatusCard last updated date', () => {
  it('prints a valid timestamp exactly as before', () => {
    render(<ExperimentStatusCard experiments={[experiment(VALID)]} />);
    expect(experimentDate()).toBe(new Date(VALID).toLocaleDateString());
  });

  it.each([
    ['"garbage" (it showed "Invalid Date")', 'garbage'],
    ['a blank string (it showed "Invalid Date")', '  '],
  ])('shows "Date unknown" for %s', (_case, value) => {
    render(<ExperimentStatusCard experiments={[experiment(value)]} />);
    expect(experimentDate()).toBe('Date unknown');
  });

  it.each([
    ['null', null],
    ['an empty string', ''],
    ['a missing last_updated', undefined],
  ])('shows no date for %s, as before', (_case, value) => {
    render(<ExperimentStatusCard experiments={[experiment(value)]} />);
    expect(experimentDate()).toBeNull();
    expect(screen.queryByText(/Invalid Date|1969|1970/)).toBeNull();
  });
});
