// frontend/lib/hooks/use-alerts-page.ts

'use client';

import { useEffect, useState } from 'react';
import { useAlerts } from '@/lib/hooks/use-alerts';
import { pageIndexDecision } from '@/lib/domain/pagination';
import type { AlertSeverity, AlertStatus, PaginatedAlerts } from '@/types';

/** The alerts inbox: its filters, the page shown, and the answer for that page. */
export interface AlertsPageState {
  /** The page shown, from 0 (the API counts pages from 1). */
  page: number;
  pageSize: number;
  statusFilter: AlertStatus | '';
  severityFilter: AlertSeverity | '';
  /** Changes the status filter, back to the first page. */
  setStatusFilter: (status: AlertStatus | '') => void;
  /** Changes the severity filter, back to the first page. */
  setSeverityFilter: (severity: AlertSeverity | '') => void;
  goToPreviousPage: () => void;
  goToNextPage: () => void;
  /** The answer for the page shown; undefined while it loads (see useAlertsPage). */
  data: PaginatedAlerts | undefined;
  /** The page count of `data`; 0 while there is none. */
  totalPages: number;
  isLoading: boolean;
  error: Error | null;
  /** Asks for the page shown again. */
  retry: () => void;
}

/**
 * The alerts inbox's paging (app/(dashboard)/alerts/page.tsx arranges what it shows).
 *
 * Acknowledging or resolving the last alerts of the last page empties it: the page then goes
 * to the new last page (the first when nothing is left), not to an empty "all caught up" list.
 * Done while rendering, so the empty page is never shown.
 *
 * FIXED (2026-12-11, FE-V-1, FE-R2-6): that move was made in the page, on any answer for the
 * page, a cached one included. A cached answer may be minutes old: one from when the list was
 * shorter said the next page did not exist, and sent the merchant back to the first page,
 * every time, for as long as it stayed in the cache (5 minutes). The page now moves only on an
 * answer fetched while it is shown (pageIndexDecision). A cached answer that says the page is
 * gone is asked again, and the page waits for that answer: `data` is undefined and
 * `isLoading` true meanwhile (unless that request fails: `error`).
 */
export function useAlertsPage(pageSize = 20): AlertsPageState {
  const [statusFilter, setStatusFilterValue] = useState<AlertStatus | ''>('');
  const [severityFilter, setSeverityFilterValue] = useState<AlertSeverity | ''>('');
  const [page, setPage] = useState(0);

  const query = useAlerts({
    page: page + 1, // the API counts pages from 1
    page_size: pageSize,
    status: statusFilter || undefined,
    severity: severityFilter || undefined,
  });
  const { data, isFetchedAfterMount, isFetching, isError, refetch } = query;

  // Fresh: fetched while this page is shown, and not followed by a failed request.
  const answerIsFresh = isFetchedAfterMount && !isError;
  const decision = data ? pageIndexDecision(page, data.total_pages, answerIsFresh) : null;

  if (decision?.action === 'move') {
    setPage(decision.page);
  }

  // Only a cached answer says the page is gone: ask again (a fresh cached answer is not
  // refetched on its own), unless that request is running or has failed.
  const mustConfirm = decision?.action === 'confirm';
  useEffect(() => {
    if (mustConfirm && !isFetching && !isError) {
      void refetch();
    }
  }, [mustConfirm, isFetching, isError, refetch]);

  const shown = mustConfirm ? undefined : data;

  return {
    page,
    pageSize,
    statusFilter,
    severityFilter,
    setStatusFilter: (status) => {
      setStatusFilterValue(status);
      setPage(0);
    },
    setSeverityFilter: (severity) => {
      setSeverityFilterValue(severity);
      setPage(0);
    },
    goToPreviousPage: () => setPage((current) => Math.max(0, current - 1)),
    goToNextPage: () => setPage((current) => current + 1),
    data: shown,
    totalPages: shown?.total_pages ?? 0,
    isLoading: query.isLoading || (mustConfirm && !isError),
    error: query.error,
    retry: () => void refetch(),
  };
}
