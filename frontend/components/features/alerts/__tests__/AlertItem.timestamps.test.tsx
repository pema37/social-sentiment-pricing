// frontend/components/features/alerts/__tests__/AlertItem.timestamps.test.tsx
//
// BUG-481: AlertItem showed formatDistanceToNow(new Date(alert.created_at), { addSuffix: true }).
// A missing, empty or unparseable created_at threw RangeError "Invalid time value" (date-fns 4)
// while rendering; a null one showed "almost 57 years ago" (the 1970 epoch). AlertItem renders
// each row of the /alerts list and of the NotificationBell dropdown. The bell sits in the
// dashboard shell, outside the page's ErrorBoundary, so one bad alert there replaced the whole
// dashboard with the error page. Such an alert now reads "Date unknown".

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, within } from '@testing-library/react';
import type { Alert } from '@/types/alert';

// The API can send created_at as anything whatever the Alert type says, so the fixture allows it.
type AlertFromApi = Omit<Alert, 'created_at'> & { created_at: unknown };

const mocks = vi.hoisted(() => ({
  pendingAlerts: [] as unknown[],
}));

vi.mock('@/lib/hooks/use-alerts', () => ({
  useAcknowledgeAlert: () => ({ mutate: vi.fn(), isPending: false }),
  useResolveAlert: () => ({ mutate: vi.fn(), isPending: false }),
  // NotificationBell's queries.
  useUnreadAlertCount: () => ({ data: { unread_count: mocks.pendingAlerts.length } }),
  useAlerts: () => ({
    data: { items: mocks.pendingAlerts, total: mocks.pendingAlerts.length, page: 1, page_size: 5, total_pages: 1 },
    isLoading: false,
  }),
}));

import { AlertItem } from '../AlertItem';
import { AlertsList } from '../AlertsList';
import { NotificationBell } from '../NotificationBell';

const NOW = new Date('2026-12-11T18:00:00Z');
const CREATED = '2026-12-10T09:30:00Z'; // a day and a half before NOW

function alertWith(createdAt: unknown, overrides: Partial<Omit<Alert, 'created_at'>> = {}): Alert {
  const fromApi: AlertFromApi = {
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
    created_at: createdAt,
    sent_at: null,
    acknowledged_at: null,
    acknowledged_by: null,
    resolved_at: null,
    ...overrides,
  };
  // AlertItem's prop type promises a string created_at; the API response does not.
  return fromApi as Alert;
}

const BAD_CREATED_AT: ReadonlyArray<readonly [string, unknown]> = [
  ['null', null],
  ['missing', undefined],
  ['an empty string', ''],
  ['not a date', 'garbage'],
  ['an ISO string with out-of-range fields', '2026-13-45T99:00:00Z'],
];

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(NOW);
  mocks.pendingAlerts = [];
});

afterEach(() => {
  vi.useRealTimers();
});

describe('AlertItem created_at (BUG-481)', () => {
  it.each(BAD_CREATED_AT)('shows "Date unknown" when created_at is %s', (_case, createdAt) => {
    render(<AlertItem alert={alertWith(createdAt)} />);

    screen.getByRole('heading', { level: 4, name: 'Sentiment dropped' });
    screen.getByText('Date unknown');
    expect(screen.queryByText(/ago$/)).toBeNull();
    // The actions still work for the alert.
    screen.getByRole('button', { name: 'Acknowledge' });
  });

  it('shows how long ago a valid created_at was', () => {
    render(<AlertItem alert={alertWith(CREATED)} />);

    screen.getByText('1 day ago');
    expect(screen.queryByText('Date unknown')).toBeNull();
  });
});

describe('AlertsList with an alert whose created_at is bad (BUG-481)', () => {
  it('still lists every alert', () => {
    render(
      <AlertsList
        alerts={[
          alertWith('garbage', { id: 'alert-bad', title: 'Bad date' }),
          alertWith(CREATED, { id: 'alert-good', title: 'Good date' }),
        ]}
      />
    );

    const bad = screen.getByRole('heading', { level: 4, name: 'Bad date' }).parentElement;
    const good = screen.getByRole('heading', { level: 4, name: 'Good date' }).parentElement;
    if (!bad || !good) throw new Error('an alert row is missing');
    within(bad).getByText('Date unknown');
    within(good).getByText('1 day ago');
  });
});

describe('NotificationBell with a pending alert whose created_at is bad (BUG-481)', () => {
  it.each(BAD_CREATED_AT)('opens and lists the alert when created_at is %s', (_case, createdAt) => {
    mocks.pendingAlerts = [
      alertWith(createdAt, { id: 'alert-bad', title: 'Bad date' }),
      alertWith(CREATED, { id: 'alert-good', title: 'Good date' }),
    ];
    render(<NotificationBell />);

    fireEvent.click(screen.getByRole('button', { name: 'Notifications (2 unread)' }));

    screen.getByRole('heading', { level: 3, name: 'Notifications' });
    screen.getByRole('heading', { level: 4, name: 'Bad date' });
    screen.getByRole('heading', { level: 4, name: 'Good date' });
    screen.getByText('Date unknown');
    screen.getByText('1 day ago');
  });
});
