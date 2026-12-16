// frontend/app/(dashboard)/alerts/__tests__/alerts-pagination.test.tsx

/**
 * The alerts inbox pages through the alerts with the parameters GET /api/v1/alerts/ reads.
 *
 * The endpoint takes page (from 1) and page_size, and answers total_pages. Until 2026-12-10
 * the page sent skip and limit, which it ignores: every page showed the first 20 alerts, and
 * the dashboard and the bell asked for 5 alerts and got 20.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server, fakeAlert } from '@/lib/testing';

vi.mock('@/components/features/alerts/CrisisDetectionCard', () => ({
  CrisisDetectionCard: () => null,
}));

import AlertsPage from '@/app/(dashboard)/alerts/page';

const TOTAL = 45;
const PAGE_SIZE = 20;

/** 45 alerts, "Alert 1" to "Alert 45", served a page at a time. */
function serveAlerts(requests: URLSearchParams[]) {
  server.use(
    http.get('http://localhost:8000/api/v1/alerts/', ({ request }) => {
      const params = new URL(request.url).searchParams;
      requests.push(params);
      const page = Number(params.get('page') ?? 1);
      const pageSize = Number(params.get('page_size') ?? PAGE_SIZE);
      const first = (page - 1) * pageSize + 1;
      const last = Math.min(page * pageSize, TOTAL);
      const items = [];
      for (let n = first; n <= last; n += 1) {
        items.push(fakeAlert({ id: `alert-${n}`, title: `Alert ${n}` }));
      }
      return HttpResponse.json({
        items,
        total: TOTAL,
        page,
        page_size: pageSize,
        total_pages: Math.ceil(TOTAL / pageSize),
      });
    })
  );
}

const button = (name: string) => screen.getByRole('button', { name }) as HTMLButtonElement;

function renderPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <AlertsPage />
    </QueryClientProvider>
  );
}

describe('AlertsPage pagination', () => {
  let requests: URLSearchParams[];

  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    requests = [];
    serveAlerts(requests);
    return () => vi.unstubAllEnvs();
  });

  it('asks for the first page with page and page_size, not skip and limit', async () => {
    renderPage();

    await screen.findByText('Alert 1');
    screen.getByText('Alert 20');
    expect(screen.queryByText('Alert 21')).toBeNull();
    const params = requests[0];
    expect(params.get('page')).toBe('1');
    expect(params.get('page_size')).toBe(String(PAGE_SIZE));
    expect(params.has('skip')).toBe(false);
    expect(params.has('limit')).toBe(false);
    screen.getByText(`Showing 1 to 20 of ${TOTAL}`);
  });

  it('shows the next page of alerts when Next is clicked, up to the last page', async () => {
    renderPage();
    await screen.findByText('Alert 1');

    fireEvent.click(screen.getByRole('button', { name: 'Next' }));

    await screen.findByText('Alert 21');
    expect(screen.queryByText('Alert 1')).toBeNull();
    expect(requests.at(-1)?.get('page')).toBe('2');
    screen.getByText(`Showing 21 to 40 of ${TOTAL}`);

    fireEvent.click(screen.getByRole('button', { name: 'Next' }));

    await screen.findByText('Alert 45');
    expect(requests.at(-1)?.get('page')).toBe('3');
    await waitFor(() => expect(button('Next').disabled).toBe(true));
    expect(button('Previous').disabled).toBe(false);
  });
});

/**
 * The page index follows the answer when the list shrinks under it.
 *
 * Acknowledging or resolving the only alert on the last page of a status filter empties that
 * page: the refetch answers items [] with a smaller total_pages. Until 2026-12-11 the page
 * kept its index, so the merchant was told "You're all caught up!" with no pager, while the
 * earlier pages still held alerts. It now goes back to the new last page (the first when
 * nothing is left), and the pager shows whenever the page is not the first.
 */
describe('AlertsPage when the list shrinks under the current page', () => {
  type InboxAlert = { id: string; title: string; status: 'pending' | 'acknowledged' };

  let requests: URLSearchParams[];
  let inbox: InboxAlert[];
  /** Holds the answers for this page number until released (none when null). */
  let held: { page: number; release: Promise<void> } | null;

  /** `count` pending alerts on the server, "Alert 1" first; acknowledging changes them. */
  function serveInbox(count: number) {
    inbox = Array.from({ length: count }, (_, index) => ({
      id: `alert-${index + 1}`,
      title: `Alert ${index + 1}`,
      status: 'pending' as const,
    }));
    server.use(
      http.get('http://localhost:8000/api/v1/alerts/', async ({ request }) => {
        const params = new URL(request.url).searchParams;
        requests.push(params);
        const page = Number(params.get('page') ?? 1);
        const pageSize = Number(params.get('page_size') ?? PAGE_SIZE);
        if (held && held.page === page) await held.release;
        const status = params.get('status');
        const matching = inbox.filter((alert) => !status || alert.status === status);
        return HttpResponse.json({
          items: matching.slice((page - 1) * pageSize, page * pageSize).map((alert) => fakeAlert(alert)),
          total: matching.length,
          page,
          page_size: pageSize,
          total_pages: Math.ceil(matching.length / pageSize),
        });
      }),
      http.post('http://localhost:8000/api/v1/alerts/:id/acknowledge', ({ params }) => {
        const alert = inbox.find((candidate) => candidate.id === params.id);
        if (alert) alert.status = 'acknowledged';
        return HttpResponse.json(fakeAlert(alert));
      }),
      http.post('http://localhost:8000/api/v1/alerts/acknowledge-all', () => {
        const pending = inbox.filter((alert) => alert.status === 'pending');
        pending.forEach((alert) => (alert.status = 'acknowledged'));
        return HttpResponse.json({ acknowledged_count: pending.length });
      }),
      // Acknowledge All is enabled while something is unread.
      http.get('http://localhost:8000/api/v1/alerts/stats', () =>
        HttpResponse.json({
          total_unread: inbox.filter((alert) => alert.status === 'pending').length,
          by_severity: {},
          by_type: {},
          recent_24h: 0,
        })
      )
    );
  }

  /** Renders the page filtered to pending alerts and goes to page 2 (Alert 21 alone). */
  async function onPageTwoOfPending() {
    renderPage();
    await screen.findByText('Alert 1');
    fireEvent.change(screen.getByDisplayValue('All statuses'), { target: { value: 'pending' } });
    await waitFor(() => expect(requests.at(-1)?.get('status')).toBe('pending'));
    await screen.findByText('Alert 1');
    fireEvent.click(button('Next'));
    await screen.findByText('Alert 21');
    expect(requests.at(-1)?.get('page')).toBe('2');
  }

  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    requests = [];
    held = null;
    return () => {
      vi.unstubAllEnvs();
      vi.unstubAllGlobals();
    };
  });

  it('goes back to the new last page when acknowledging empties the last one', async () => {
    serveInbox(21);
    await onPageTwoOfPending();

    fireEvent.click(screen.getByRole('button', { name: 'Acknowledge' }));

    // The refetch of page 2 answers no items and total_pages 1: page 1 is asked for and shown.
    await screen.findByText('Alert 1');
    await waitFor(() => expect(requests.at(-1)?.get('page')).toBe('1'));
    expect(requests.at(-1)?.get('status')).toBe('pending');
    screen.getByText('Alert 20');
    expect(screen.queryByText(/all caught up/)).toBeNull();
  });

  it('goes back to the first page when nothing is left', async () => {
    serveInbox(21);
    vi.stubGlobal('confirm', () => true); // "Acknowledge all pending alerts?"
    await onPageTwoOfPending();
    await waitFor(() => expect(button('Acknowledge All').disabled).toBe(false));

    fireEvent.click(button('Acknowledge All'));

    await waitFor(() => expect(requests.at(-1)?.get('page')).toBe('1'));
    await screen.findByText(/all caught up/);
    expect(screen.queryByRole('button', { name: 'Previous' })).toBeNull();
  });

  it('keeps the pager while the next page loads, so Previous stays reachable', async () => {
    serveInbox(45);
    let release: () => void = () => {};
    held = { page: 2, release: new Promise<void>((resolve) => (release = resolve)) };
    renderPage();
    await screen.findByText('Alert 1');

    fireEvent.click(button('Next'));
    await waitFor(() => expect(requests.at(-1)?.get('page')).toBe('2'));

    expect(button('Previous').disabled).toBe(false);
    release();
    await screen.findByText('Alert 21');
    screen.getByText(`Showing 21 to 40 of 45`);
  });
});

/**
 * The page index is kept when an answer has no usable total_pages. The endpoint always sends
 * it (schemas/common.py PaginatedResponse); without the guard in clampPageIndex a body
 * lacking it would set the page to NaN during every render ("Too many re-renders").
 */
describe('AlertsPage with an answer that has no total_pages', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    server.use(
      http.get('http://localhost:8000/api/v1/alerts/', () =>
        HttpResponse.json({
          items: [1, 2, 3].map((n) => fakeAlert({ id: `alert-${n}`, title: `Alert ${n}` })),
          total: 3,
          page: 1,
          page_size: PAGE_SIZE,
        })
      )
    );
    return () => vi.unstubAllEnvs();
  });

  it('shows the alerts it got, with no pager', async () => {
    renderPage();

    await screen.findByText('Alert 1');
    screen.getByText('Alert 3');
    expect(screen.queryByRole('button', { name: 'Previous' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Next' })).toBeNull();
  });
});
