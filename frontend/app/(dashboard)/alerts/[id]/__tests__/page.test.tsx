// frontend/app/(dashboard)/alerts/[id]/__tests__/page.test.tsx
//
// BUG-114: the alert detail page handed created_at, acknowledged_at and resolved_at straight to
// date-fns: format(new Date(value), 'PPp') and formatDistanceToNow(new Date(value)). A missing,
// empty or unparseable value makes an Invalid Date, date-fns throws RangeError "Invalid time
// value", and the whole page crashed. A null created_at did not crash but was worse than useless:
// new Date(null) is the 1970 epoch, shown as "Jan 1, 1970, 12:00 AM (almost 57 years ago)" in
// UTC.
// Such a date now reads "Unknown" and the rest of the alert still shows.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { format } from 'date-fns';
import type { Alert } from '@/types/alert';

// The API can send created_at as null whatever the Alert type says, so the fixture allows it.
type AlertFromApi = Omit<Alert, 'created_at'> & { created_at: string | null };

const mocks = vi.hoisted(() => ({
  alert: undefined as unknown,
  error: null as Error | null,
  refetch: vi.fn(),
}));

vi.mock('next/navigation', () => ({
  useParams: () => ({ id: 'alert-1' }),
}));

vi.mock('@/lib/hooks/use-alerts', () => ({
  useAlert: () => ({ data: mocks.alert, isLoading: false, error: mocks.error, isFetching: false, refetch: mocks.refetch }),
  useAcknowledgeAlert: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useResolveAlert: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

import { ApiError } from '@/lib/api/client';
import AlertDetailPage from '../page';

const NOW = new Date('2026-12-11T18:00:00Z');
const CREATED = '2026-12-10T09:30:00Z'; // a day and a half before NOW

function alertWith(overrides: Partial<AlertFromApi>): AlertFromApi {
  return {
    id: 'alert-1',
    user_id: 'user-1',
    configuration_id: null,
    alert_type: 'sentiment_drop',
    severity: 'high',
    title: 'Sentiment dropped',
    message: 'Sentiment for Test Product fell 30% in 24 hours',
    product_id: null,
    competitor_id: null,
    recommendation_id: null,
    data: {},
    status: 'pending',
    channels_sent: ['in_app'],
    channels_failed: [],
    created_at: CREATED,
    sent_at: null,
    acknowledged_at: null,
    acknowledged_by: null,
    resolved_at: null,
    ...overrides,
  };
}

/** The text of the metadata value under this label, or null when the page has no such row. */
function detail(label: string): string | null {
  const term = screen.queryByText(label, { selector: 'dt' });
  return term ? (term.nextElementSibling?.textContent ?? '') : null;
}

/** The page still shows the alert itself. */
function expectAlertShown() {
  screen.getByRole('heading', { level: 1, name: 'Sentiment dropped' });
  screen.getByText('Sentiment for Test Product fell 30% in 24 hours');
}

describe('AlertDetailPage with a missing or unparseable date (BUG-114)', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(NOW);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it.each([
    ['null', null],
    ['missing', undefined],
    ['an empty string', ''],
    ['not a date', 'not-a-date'],
  ])('shows Unknown when created_at is %s', (_case, createdAt) => {
    mocks.alert = alertWith({ created_at: createdAt });

    render(<AlertDetailPage />);

    expectAlertShown();
    expect(detail('Created')).toBe('Unknown');
  });

  it('shows Unknown when acknowledged_at is not a date', () => {
    mocks.alert = alertWith({ status: 'acknowledged', acknowledged_at: '2026-13-45T99:00:00Z' });

    render(<AlertDetailPage />);

    expectAlertShown();
    expect(detail('Acknowledged')).toBe('Unknown');
    expect(detail('Created')).toBe(`${format(new Date(CREATED), 'PPp')}(1 day ago)`);
  });

  it('shows Unknown when resolved_at is not a date', () => {
    mocks.alert = alertWith({
      status: 'resolved',
      acknowledged_at: '2026-12-10T10:00:00Z',
      resolved_at: 'yesterday',
    });

    render(<AlertDetailPage />);

    expectAlertShown();
    expect(detail('Resolved')).toBe('Unknown');
    expect(detail('Acknowledged')).toBe(format(new Date('2026-12-10T10:00:00Z'), 'PPp'));
  });
});

describe('AlertDetailPage with valid dates', () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(NOW);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('shows each date, and how long ago the alert was created', () => {
    const acknowledged = '2026-12-10T10:15:00Z';
    const resolved = '2026-12-11T08:00:00Z';
    mocks.alert = alertWith({
      status: 'resolved',
      acknowledged_at: acknowledged,
      resolved_at: resolved,
    });

    render(<AlertDetailPage />);

    expect(detail('Created')).toBe(`${format(new Date(CREATED), 'PPp')}(1 day ago)`);
    expect(detail('Acknowledged')).toBe(format(new Date(acknowledged), 'PPp'));
    expect(detail('Resolved')).toBe(format(new Date(resolved), 'PPp'));
  });

  it('has no Acknowledged or Resolved row while those dates are null', () => {
    mocks.alert = alertWith({});

    render(<AlertDetailPage />);

    expect(detail('Created')).toBe(`${format(new Date(CREATED), 'PPp')}(1 day ago)`);
    expect(detail('Acknowledged')).toBeNull();
    expect(detail('Resolved')).toBeNull();
  });
});

// Since 2026-12-30.
describe('AlertDetailPage: what became of the alert', () => {
  beforeEach(() => {
    mocks.error = null;
    mocks.refetch.mockReset();
  });
  afterEach(() => {
    mocks.error = null;
  });

  it('names its type, and the channels that did not take it', () => {
    mocks.alert = alertWith({ alert_type: 'price_applied', channels_failed: ['slack'] });
    render(<AlertDetailPage />);
    expect(screen.getByText('Price Applied')).toBeTruthy();
    expect(detail('Not delivered')).toBe('Slack: not sent. Check the webhook address in Alert Settings.');
  });

  it('keeps the alert when a reload fails, says so and can try again', () => {
    mocks.alert = alertWith({});
    mocks.error = new ApiError(503, 'Service unavailable');
    render(<AlertDetailPage />);
    expectAlertShown();
    expect(screen.getByRole('alert').textContent).toContain('This page could not be updated');
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(mocks.refetch).toHaveBeenCalledTimes(1);
  });

  it('says that a deleted alert is gone, and offers nothing for it', () => {
    mocks.alert = alertWith({});
    mocks.error = new ApiError(404, 'Alert not found');
    render(<AlertDetailPage />);
    expect(screen.getByText('This alert no longer exists.')).toBeTruthy();
    expect(screen.queryByRole('button')).toBeNull();
  });
});
