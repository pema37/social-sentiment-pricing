// frontend/app/(dashboard)/alerts/__tests__/alerts-acknowledge-all.test.tsx

/**
 * BUG-1091: "Acknowledge All" acts on the severity the page is filtered by.
 *
 * POST /api/v1/alerts/acknowledge-all reads `severity` from the address. The page sent it in a
 * JSON body, which the route ignores: with the list filtered by "Low", one click acknowledged the
 * critical alerts too, and the page said "All alerts acknowledged".
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server, fakeAlert } from '@/lib/testing';
import { toast } from '@/lib/hooks/use-toast';

vi.mock('@/components/features/alerts/CrisisDetectionCard', () => ({
  CrisisDetectionCard: () => null,
}));

import AlertsPage from '@/app/(dashboard)/alerts/page';

const API = 'http://localhost:8000/api/v1/alerts';

describe('"Acknowledge All" on the alerts page', () => {
  /** What the route was asked: the query, and the body as text. */
  let asked: { query: Record<string, string>; body: string }[];
  let acknowledged: number;
  const confirmed = vi.fn(() => true);
  const success = vi.spyOn(toast, 'success');

  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    vi.stubGlobal('confirm', confirmed);
    asked = [];
    acknowledged = 3;
    confirmed.mockClear();
    success.mockClear();
    server.use(
      http.get(`${API}/`, () =>
        HttpResponse.json({ items: [fakeAlert({ title: 'An alert' })], total: 1, page: 1, page_size: 20, total_pages: 1 })
      ),
      http.get(`${API}/stats`, () =>
        HttpResponse.json({ total_unread: 7, recent_24h: 7, by_severity: { critical: 4, low: 3 }, by_type: {} })
      ),
      http.post(`${API}/acknowledge-all`, async ({ request }) => {
        asked.push({
          query: Object.fromEntries(new URL(request.url).searchParams),
          body: await request.text(),
        });
        return HttpResponse.json({ acknowledged_count: acknowledged });
      })
    );
    return () => {
      vi.unstubAllEnvs();
      vi.unstubAllGlobals();
    };
  });

  function renderPage() {
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <AlertsPage />
      </QueryClientProvider>
    );
  }

  // BUG-1153: the header read "Loading..." for good.
  it('is off, and the page says why, when the numbers cannot be loaded', async () => {
    server.use(http.get(`${API}/stats`, () => HttpResponse.json({ detail: 'No' }, { status: 500 })));
    renderPage();

    expect(await screen.findByText('The number of unread alerts could not be loaded.')).toBeTruthy();
    expect(screen.queryByText('Loading...')).toBeNull();
    expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Acknowledge All' }).disabled).toBe(true);
  });

  async function acknowledgeAll(severity: string) {
    renderPage();
    if (severity) {
      fireEvent.change(screen.getByDisplayValue('All severities'), { target: { value: severity } });
    }
    const button = await screen.findByRole<HTMLButtonElement>('button', { name: 'Acknowledge All' });
    await waitFor(() => expect(button.disabled).toBe(false));
    fireEvent.click(button);
    await waitFor(() => expect(asked).toHaveLength(1));
  }

  it('asks for the severity that is chosen, and says so first', async () => {
    await acknowledgeAll('low');

    expect(confirmed).toHaveBeenCalledWith('Acknowledge all pending low alerts?');
    expect(asked).toEqual([{ query: { severity: 'low' }, body: '' }]);
    await waitFor(() => expect(success).toHaveBeenCalledWith('3 alerts acknowledged'));
  });

  it('asks for all of them without a filter', async () => {
    acknowledged = 1;
    await acknowledgeAll('');

    expect(confirmed).toHaveBeenCalledWith('Acknowledge all pending alerts?');
    expect(asked).toEqual([{ query: {}, body: '' }]);
    await waitFor(() => expect(success).toHaveBeenCalledWith('1 alert acknowledged'));
  });
});
