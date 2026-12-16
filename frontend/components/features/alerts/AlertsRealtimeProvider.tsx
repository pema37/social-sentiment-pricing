'use client';

// frontend/components/features/alerts/AlertsRealtimeProvider.tsx

/**
 * One real-time alerts connection for the dashboard, shared by every NotificationBell.
 *
 * FIXED (2026-12-10): each NotificationBell opened its own /ws/alerts socket and showed its
 * own toast. DashboardShell mounts two bells (the mobile header's and the Topbar's; CSS hides
 * one, React still mounts both), so every new_alert showed two identical toasts and ran two
 * sets of refetches. DashboardShell now mounts this provider once: it holds the only alerts
 * socket of the tab, shows one toast per new alert, and the bells read its state.
 */

import { createContext, useContext, useMemo, type ReactNode } from 'react';
import { useRealtimeAlerts } from '@/lib/ws';
import { toast } from '@/lib/hooks/use-toast';

export type AlertsRealtimeState = ReturnType<typeof useRealtimeAlerts>;

type NewAlert = NonNullable<AlertsRealtimeState['latestAlert']>;

const noop = () => {};

/** What a bell shows with no provider above it: no connection, nothing new. */
const OFFLINE: AlertsRealtimeState = {
  isConnected: false,
  connect: noop,
  disconnect: noop,
  latestAlert: null,
  alertCount: 0,
  clearAlertCount: noop,
};

const AlertsRealtimeContext = createContext<AlertsRealtimeState>(OFFLINE);

function showNewAlertToast(alert: NewAlert) {
  toast.info({
    title: alert.title || 'New Alert',
    message: alert.message || 'You have a new notification',
  });
}

export function AlertsRealtimeProvider({ children }: { children: ReactNode }) {
  // useRealtimeAlerts also refreshes the alert queries (unread count, lists) on each new alert.
  const { isConnected, connect, disconnect, latestAlert, alertCount, clearAlertCount } =
    useRealtimeAlerts({ onNewAlert: showNewAlertToast });

  const value = useMemo<AlertsRealtimeState>(
    () => ({ isConnected, connect, disconnect, latestAlert, alertCount, clearAlertCount }),
    [isConnected, connect, disconnect, latestAlert, alertCount, clearAlertCount]
  );

  return <AlertsRealtimeContext.Provider value={value}>{children}</AlertsRealtimeContext.Provider>;
}

/**
 * The shared real-time alerts state. Outside an AlertsRealtimeProvider it reports no
 * connection rather than opening a socket of its own.
 */
export function useAlertsRealtime(): AlertsRealtimeState {
  return useContext(AlertsRealtimeContext);
}
