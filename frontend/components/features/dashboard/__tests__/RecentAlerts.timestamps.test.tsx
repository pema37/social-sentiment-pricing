// frontend/components/features/dashboard/__tests__/RecentAlerts.timestamps.test.tsx
//
// BUG-481: the dashboard's Recent Alerts widget showed
// formatDistanceToNow(new Date(alert.created_at), { addSuffix: true }) for each alert. A missing,
// empty or unparseable created_at threw RangeError "Invalid time value" (date-fns 4) and took the
// /dashboard page down; a null one showed "almost 57 years ago" (the 1970 epoch). Such an alert
// now reads "Date unknown" and the other alerts still show.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import type { Alert } from '@/types/alert';
import { RecentAlerts } from '../RecentAlerts';

// The API can send created_at as anything whatever the Alert type says, so the fixture allows it.
type AlertFromApi = Omit<Alert, 'created_at'> & { created_at: unknown };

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
  // RecentAlerts' prop type promises a string created_at; the API response does not.
  return fromApi as Alert;
}

/** The row (a link to the alert's page) whose title is `title`. */
function rowFor(title: string): HTMLElement {
  return screen.getByRole('link', { name: new RegExp(`^${title}`) });
}

describe('RecentAlerts created_at (BUG-481)', () => {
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
    ['not a date', 'garbage'],
    ['an ISO string with out-of-range fields', '2026-13-45T99:00:00Z'],
  ])('shows "Date unknown" when created_at is %s, and the other alerts still show', (_case, createdAt) => {
    render(
      <RecentAlerts
        alerts={[
          alertWith(createdAt, { id: 'alert-bad', title: 'Bad date' }),
          alertWith(CREATED, { id: 'alert-good', title: 'Good date' }),
        ]}
      />
    );

    const bad = rowFor('Bad date');
    expect(bad.getAttribute('href')).toBe('/alerts/alert-bad');
    within(bad).getByText('pending');
    within(bad).getByText('Date unknown');
    expect(within(bad).queryByText(/ago$/)).toBeNull();
    within(rowFor('Good date')).getByText('1 day ago');
  });

  it('shows how long ago a valid created_at was', () => {
    render(<RecentAlerts alerts={[alertWith('2026-12-11T15:00:00Z')]} />);

    within(rowFor('Sentiment dropped')).getByText('about 3 hours ago');
    expect(screen.queryByText('Date unknown')).toBeNull();
  });
});
