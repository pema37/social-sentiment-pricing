// frontend/components/features/alerts/__tests__/alerts-in-view.test.tsx
//
// What the alerts page and the bell show of an alert (2026-12-30). Nothing led from there to the alert's
// own page, the only one with the whole message. A failed reload read as lost alerts, or as none.

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import type { Alert } from '@/types/alert';

const { bell, change } = vi.hoisted(() => ({
  bell: vi.fn(),
  change: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock('@/lib/hooks/use-alerts', () => ({
  useAlerts: bell,
  useUnreadAlertCount: () => ({ data: { unread_count: 7 } }),
  useAcknowledgeAlert: change,
  useResolveAlert: change,
}));
vi.mock('../AlertsRealtimeProvider', () => ({ useAlertsRealtime: () => ({ isConnected: true, latestAlert: null }) }));

import { AlertsList } from '../AlertsList';
import { NotificationBell } from '../NotificationBell';

const ALERT = {
  id: 'alert-1',
  alert_type: 'price_applied',
  severity: 'low',
  status: 'pending',
  title: '12 prices changed by recommendations',
  message: 'Lamp: $20.00 to $21.00 (+5.0%), approved',
  created_at: '2026-12-10T09:30:00Z',
} as Alert;
const refetch = vi.fn();
const openBell = () => {
  render(<NotificationBell />);
  fireEvent.click(screen.getByRole('button', { name: 'Notifications (7 unread)' }));
};

beforeEach(() => {
  refetch.mockReset();
  bell.mockReset().mockReturnValue({ data: { items: [ALERT] }, isLoading: false, isError: false, refetch });
});

describe('the alerts page', () => {
  it('leads to the whole alert, and names its type', () => {
    render(<AlertsList alerts={[ALERT]} />);
    expect(screen.getByRole('link', { name: ALERT.title }).getAttribute('href')).toBe('/alerts/alert-1');
    expect(screen.getByText('Price Applied')).toBeTruthy();
  });

  it('keeps the alerts when a reload fails, and says so when there are none to keep', () => {
    const { rerender } = render(<AlertsList alerts={[ALERT]} error={new Error('Service unavailable')} />);
    expect(screen.getByText(ALERT.title)).toBeTruthy();
    expect(screen.queryByText('Failed to load alerts')).toBeNull();

    rerender(<AlertsList alerts={[]} error={new Error('Service unavailable')} />);
    expect(screen.getByText('Failed to load alerts')).toBeTruthy();
  });
});

describe('the bell', () => {
  it('closes when the merchant opens an alert', () => {
    openBell();
    const link = screen.getByRole('link', { name: ALERT.title });
    link.addEventListener('click', (event) => event.preventDefault()); // jsdom follows no link
    fireEvent.click(link);
    expect(screen.queryByRole('heading', { name: 'Notifications' })).toBeNull();
  });

  it('does not say that there are no alerts when they could not be loaded', () => {
    bell.mockReturnValue({ data: undefined, isLoading: false, isError: true, refetch });
    openBell();
    expect(screen.queryByText('No pending alerts')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it('keeps its alerts when a reload fails', () => {
    bell.mockReturnValue({ data: { items: [ALERT] }, isLoading: false, isError: true, refetch });
    openBell();
    expect(screen.getByText(ALERT.title)).toBeTruthy();
  });
});
