// frontend/app/(dashboard)/alerts/__tests__/alerts-stale-cache.test.tsx

/**
 * FE-V-1: the alerts inbox moved the page index back as soon as an answer said the page was
 * past the end, the cached answer of an earlier visit included. Such an answer may be minutes
 * old (the list was shorter then): clicking Next showed it, the page went back to the first
 * one while rendering, and page 2 was never asked for again, for as long as the cached answer
 * stayed in the cache (5 minutes).
 *
 * The index now moves only on an answer fetched for the page shown; a cached answer that says
 * the page is gone is asked again first, and the page waits for that answer (it does not show
 * the cached one meanwhile).
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server, fakeAlert } from '@/lib/testing';
import { alertKeys } from '@/lib/api/query-keys';

vi.mock('@/components/features/alerts/CrisisDetectionCard', () => ({
  CrisisDetectionCard: () => null,
}));

import AlertsPage from '@/app/(dashboard)/alerts/page';

const TOTAL = 45;
const PAGE_SIZE = 20;

/** An answer for page 2 from when the inbox held 15 alerts: one page, nothing on page 2. */
const OUTDATED_PAGE_TWO = { items: [], total: 15, page: 2, page_size: PAGE_SIZE, total_pages: 1 };

/** 45 alerts on the server, "Alert 1" to "Alert 45", served a page at a time. */
function serveAlerts(requests: URLSearchParams[]) {
  server.use(
    http.get('http://localhost:8000/api/v1/alerts/', ({ request }) => {
      const params = new URL(request.url).searchParams;
      requests.push(params);
      const page = Number(params.get('page') ?? 1);
      const first = (page - 1) * PAGE_SIZE + 1;
      const last = Math.min(page * PAGE_SIZE, TOTAL);
      const items = [];
      for (let n = first; n <= last; n += 1) {
        items.push(fakeAlert({ id: `alert-${n}`, title: `Alert ${n}` }));
      }
      return HttpResponse.json({ items, total: TOTAL, page, page_size: PAGE_SIZE, total_pages: Math.ceil(TOTAL / PAGE_SIZE) });
    })
  );
}

/** Renders the page with the outdated answer for page 2 in the cache, `ageMs` old. */
function renderWithCachedPageTwo(ageMs: number) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  queryClient.setQueryData(alertKeys.list({ page: 2, page_size: PAGE_SIZE }), OUTDATED_PAGE_TWO, {
    updatedAt: Date.now() - ageMs,
  });
  render(
    <QueryClientProvider client={queryClient}>
      <AlertsPage />
    </QueryClientProvider>
  );
}

describe('AlertsPage with an outdated answer for the next page in the cache', () => {
  let requests: URLSearchParams[];

  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    requests = [];
    serveAlerts(requests);
    return () => vi.unstubAllEnvs();
  });

  it.each([
    ['older than the 30 seconds the list stays fresh', 10 * 60 * 1000],
    ['younger than that', 0],
  ])('asks for the next page again and shows it, when the cached answer is %s', async (_label, ageMs) => {
    renderWithCachedPageTwo(ageMs);
    await screen.findByText('Alert 1');

    fireEvent.click(screen.getByRole('button', { name: 'Next' }));

    // The cached answer is not shown meanwhile: no "all caught up" for a page that has alerts.
    expect(screen.queryByText(/all caught up/)).toBeNull();
    expect(screen.queryByText('Alert 1')).toBeNull();

    await screen.findByText('Alert 21');
    expect(requests.at(-1)?.get('page')).toBe('2');
    screen.getByText(`Showing 21 to 40 of ${TOTAL}`);
    expect(screen.queryByText('Alert 1')).toBeNull();
  });
});
