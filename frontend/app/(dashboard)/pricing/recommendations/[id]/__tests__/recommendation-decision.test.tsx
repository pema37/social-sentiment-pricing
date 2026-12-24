// frontend/app/(dashboard)/pricing/recommendations/[id]/__tests__/recommendation-decision.test.tsx

/**
 * The recommendation detail page with its real hooks, when a decision fails (fe-c, 2026-12-23).
 *
 * The page shows its error screen, and nothing else, when the recommendation cannot be loaded. A
 * decision that got no answer must not end there: the Reject dialog, and the reason typed into it,
 * would be gone. A decision that the server refused shows where the recommendation stands now.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { configure, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { toast } from '@/lib/hooks/use-toast';
import type { PriceRecommendation } from '@/types';
import { API, apiRecommendation, serveProductsById } from '@/components/features/pricing/__tests__/recommendation-api';

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
  useParams: () => ({ id: 'rec-1' }),
}));

import RecommendationDetailPage from '@/app/(dashboard)/pricing/recommendations/[id]/page';

// Several requests in a row: more than the default second on a busy machine.
configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

const RECOMMENDATION = `${API}/api/v1/pricing/recommendations/rec-1`;
const REASON = 'The price is too high for us.';
const REJECTED = { status: 'rejected', reviewed_by: 'user-1', reviewed_at: '2026-12-23T12:00:00Z' } as const;

let stored: PriceRecommendation;
let client: QueryClient;

/** The Reject dialog's field; null while the dialog is closed. */
const reasonField = () => screen.queryByLabelText<HTMLTextAreaElement>('Reason for Rejection');

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  vi.spyOn(console, 'error').mockImplementation(() => {}); // the page logs a failed decision
  vi.spyOn(toast, 'error').mockImplementation(() => {});
  stored = apiRecommendation({ id: 'rec-1', product_id: 'product-1' });
  serveProductsById({ 'product-1': 'Blue Mug' });
  server.use(http.get(RECOMMENDATION, () => HttpResponse.json(stored)));

  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <RecommendationDetailPage />
    </QueryClientProvider>
  );
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
});

describe('a rejection that gets no answer', () => {
  it('keeps the dialog and the reason typed into it, to be sent again', async () => {
    fireEvent.click(await screen.findByRole('button', { name: 'Reject' }));
    fireEvent.change(reasonField()!, { target: { value: REASON } });

    server.use(
      http.get(RECOMMENDATION, () => HttpResponse.error()),
      http.post(`${RECOMMENDATION}/reject`, () => HttpResponse.error())
    );
    fireEvent.submit(reasonField()!.form!);
    await waitFor(() => expect(toast.error).toHaveBeenCalledOnce());
    await waitFor(() => expect(client.isFetching()).toBe(0)); // and whatever was asked for since

    expect(screen.queryByText('Error Loading Recommendation')).toBeNull();
    expect(reasonField()?.value).toBe(REASON);

    // The backend is back: the same dialog sends it.
    let sent: unknown;
    server.use(
      http.get(RECOMMENDATION, () => HttpResponse.json(stored)),
      http.post(`${RECOMMENDATION}/reject`, async ({ request }) => {
        sent = await request.json();
        stored = { ...stored, ...REJECTED };
        return HttpResponse.json(stored);
      })
    );
    fireEvent.submit(reasonField()!.form!);

    expect(await screen.findAllByText('Rejected by you')).not.toHaveLength(0);
    expect(sent).toEqual({ reason: REASON });
    await waitFor(() => expect(reasonField()).toBeNull());
  });
});

describe('an approval that the server refused', () => {
  it('shows where the recommendation stands now, and no longer asks for a decision', async () => {
    const message = 'This recommendation cannot be modified in its current state';
    server.use(
      http.post(`${RECOMMENDATION}/approve`, () => {
        stored = { ...stored, ...REJECTED }; // in another tab, meanwhile
        const detail = { message, error_code: 'INVALID_STATUS' };
        return HttpResponse.json({ detail, error: detail, status_code: 409 }, { status: 409 });
      })
    );

    fireEvent.click(await screen.findByRole('button', { name: 'Approve' }));

    expect(await screen.findAllByText('Rejected by you')).not.toHaveLength(0);
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
    expect(toast.error).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ message }));
  });
});
