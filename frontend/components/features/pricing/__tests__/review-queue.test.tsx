// frontend/components/features/pricing/__tests__/review-queue.test.tsx

/**
 * The pricing page (app/(dashboard)/pricing/page.tsx) with the review queue in it, against
 * answers shaped like the API's (fe-c, 2026-12-23).
 *
 * Review F3: the queue asks the API for the pending recommendations itself, while the page keeps
 * its own query (is there any, of any status). The page's Refresh button and its Generate action
 * only refetch the page's query, so useRecommendations' refetch refreshes the queue's too.
 *
 * BUG-1132: the page's query brought 50 recommendations that nothing showed, and when it failed,
 * an error took the place of the queue.
 *
 * An approval that is refused shows the server's message, and the queue then shows where the
 * recommendation stands. One that gets no answer leaves the queue on the screen.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { configure, render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { useToastStore } from '@/lib/stores/toast-store';
import type { PriceRecommendation } from '@/types';
import { API, apiRecommendation, serveProductsById, serveRecommendations } from './recommendation-api';

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
}));

import PricingPage from '@/app/(dashboard)/pricing/page';

// The page's requests, the queue's and the product's follow one another: more than the default
// second on a busy machine.
configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

let stored: PriceRecommendation[];
let asked: URLSearchParams[];
let productsAsked: string[];

/** How often the review queue asked for the pending recommendations. */
const queueRequests = () => asked.filter((query) => query.get('status') === 'pending').length;

const NONE_YET = 'No Recommendations Yet';
const LOAD_ERROR = 'Error Loading Recommendations';

function showPage(): QueryClient {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <PricingPage />
    </QueryClientProvider>
  );
  return client;
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  vi.spyOn(console, 'error').mockImplementation(() => {}); // the page logs a refused approval
  useToastStore.getState().clearToasts();
  asked = serveRecommendations(() => stored);
  productsAsked = serveProductsById({ 'product-old': 'Walnut Desk', 'product-new': 'Blue Mug' });
  server.use(
    // The page's product names: the newest 100 products, without these two.
    http.get(`${API}/api/v1/products`, () =>
      HttpResponse.json({ items: [], total: 150, page: 1, page_size: 100, total_pages: 2 })
    ),
    http.get(`${API}/api/v1/pricing/recommendations/stats`, () => HttpResponse.json({ total_pending: 1 }))
  );
  stored = [
    ...Array.from({ length: 60 }, (_, index) =>
      apiRecommendation({ id: `applied-${index}`, product_id: `product-${index}`, status: 'applied' })
    ),
    apiRecommendation({ id: 'rec-old', product_id: 'product-old' }),
  ];
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
});

describe('the pricing page', () => {
  it('shows an old pending recommendation of an old product by its name, and approves that one', async () => {
    const approved: string[] = [];
    server.use(
      http.post(`${API}/api/v1/pricing/recommendations/:id/approve`, ({ params }) => {
        approved.push(String(params.id));
        stored = stored.map((item) => (item.id === params.id ? { ...item, status: 'applied' } : item));
        return HttpResponse.json(stored.find((item) => item.id === params.id));
      })
    );
    showPage();

    expect(await screen.findByRole('heading', { name: 'Walnut Desk' })).toBeTruthy();
    expect(screen.queryByText('Unknown Product')).toBeNull();
    expect(productsAsked).toEqual(['product-old']);
    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));

    expect(await screen.findByText(/No pending recommendations/)).toBeTruthy();
    expect(approved).toEqual(['rec-old']);
  });

  it("asks for the queue again on Refresh, also when the page's own answer has not changed", async () => {
    showPage();
    await screen.findByRole('heading', { name: 'Walnut Desk' });
    const before = queueRequests();

    // Expired on the server meanwhile: there are as many recommendations as before.
    stored = stored.map((item) => (item.id === 'rec-old' ? { ...item, status: 'expired' } : item));
    fireEvent.click(screen.getByRole('button', { name: /refresh/i }));

    expect(await screen.findByText(/No pending recommendations/)).toBeTruthy();
    expect(queueRequests()).toBe(before + 1);
  });

  it('shows what Generate made', async () => {
    server.use(
      http.post(`${API}/api/v1/pricing/recommendations/generate-all`, () => {
        stored = [apiRecommendation({ id: 'rec-new', product_id: 'product-new' }), ...stored];
        return HttpResponse.json({ message: '', products_checked: 150, recommendations_created: 1, results: [] });
      })
    );
    showPage();
    await screen.findByRole('heading', { name: 'Walnut Desk' });

    fireEvent.click(screen.getByRole('button', { name: 'Generate Recommendations' }));

    expect(await screen.findByRole('heading', { name: 'Blue Mug' })).toBeTruthy();
    expect(screen.getByRole('heading', { name: 'Walnut Desk' })).toBeTruthy();
  });
});

describe('a queue that cannot be loaded again', () => {
  const fails = () =>
    server.use(http.get(`${API}/api/v1/pricing/recommendations`, () => HttpResponse.json({}, { status: 500 })));

  it('stays, and says that it may be old, until it is', async () => {
    showPage();
    await screen.findByRole('heading', { name: 'Walnut Desk' });
    expect(screen.queryByRole('alert')).toBeNull();

    fails();
    fireEvent.click(screen.getByRole('button', { name: /refresh/i }));

    expect((await screen.findByRole('alert')).textContent).toMatch(/^Could not be updated, what you see may be old/);
    expect(screen.getByRole('heading', { name: 'Walnut Desk' })).toBeTruthy();

    serveRecommendations(() => stored);
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
  });

  it('shows what was just approved as applied, not as waiting', async () => {
    showPage();
    await screen.findByRole('heading', { name: 'Walnut Desk' });
    server.use(
      http.post(`${API}/api/v1/pricing/recommendations/:id/approve`, () => {
        fails();
        return HttpResponse.json(apiRecommendation({ id: 'rec-old', product_id: 'product-old', status: 'applied' }));
      })
    );

    fireEvent.click(screen.getByRole('button', { name: 'Approve' }));

    await screen.findByRole('alert');
    expect(screen.getByRole('heading', { name: 'Walnut Desk' })).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull();
  });
});

describe("the pricing page's own request (BUG-1132)", () => {
  /** Answers 500 to the requests that `fails` names; the others get what is stored. */
  function failRequests(fails: (query: URLSearchParams) => boolean) {
    server.use(
      http.get(`${API}/api/v1/pricing/recommendations`, ({ request }) =>
        fails(new URL(request.url).searchParams)
          ? HttpResponse.json({ detail: 'Something went wrong' }, { status: 500 })
          : undefined
      )
    );
  }

  it('asks whether there is any recommendation, and brings no list that nothing shows', async () => {
    showPage();
    await screen.findByRole('heading', { name: 'Walnut Desk' });

    const own = asked.filter((query) => !query.has('status'));
    expect(own.map((query) => query.get('page_size'))).toEqual(['1']);
    expect(screen.queryByText(NONE_YET)).toBeNull();
  });

  it('leaves the queue on the screen when it fails, and does not say that there are none yet', async () => {
    failRequests((query) => !query.has('status'));
    showPage();

    expect(await screen.findByRole('heading', { name: 'Walnut Desk' })).toBeTruthy();
    expect(screen.queryByText(LOAD_ERROR)).toBeNull();
    expect(screen.queryByText(NONE_YET)).toBeNull();
  });

  it('says what a recommendation needs when there are none yet', async () => {
    stored = [];
    showPage();

    expect(await screen.findByText(NONE_YET)).toBeTruthy();
    expect(await screen.findByText(/No pending recommendations/)).toBeTruthy();
  });

  it("is asked again with the queue's on Try Again, when both have failed", async () => {
    stored = [];
    let down = true;
    failRequests(() => down);
    showPage();
    const retry = await screen.findByRole('button', { name: 'Try Again' });
    expect(screen.getAllByText(LOAD_ERROR)).toHaveLength(1);
    expect(screen.queryByText(NONE_YET)).toBeNull();

    down = false;
    fireEvent.click(retry);

    expect(await screen.findByText(NONE_YET)).toBeTruthy();
    expect(screen.queryByText(LOAD_ERROR)).toBeNull();
  });
});

describe('an approval that is refused', () => {
  // One the old page showed too: the newest recommendation.
  beforeEach(() => {
    stored = [apiRecommendation({ id: 'rec-new', product_id: 'product-new' })];
  });

  async function approveAndReadToasts(status: number, errorCode: string, message: string) {
    server.use(
      http.post(`${API}/api/v1/pricing/recommendations/rec-new/approve`, () => {
        const detail = { message, error_code: errorCode };
        return HttpResponse.json({ detail, error: detail, status_code: status }, { status });
      })
    );
    showPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Approve' }));
    await waitFor(() => expect(useToastStore.getState().toasts).not.toHaveLength(0));
    return useToastStore.getState().toasts;
  }

  // The texts of backend/services/pricing/approval_messages.py and approval_service.py.
  it.each([
    [
      409,
      'VARIANT_PRICES_DIFFER',
      "This product's variants have different prices in your store, so ActualPrice can't apply one price to all of them. Change these prices in your store.",
    ],
    [
      409,
      'APPLY_CONFLICT',
      'Your store has the new price, but this recommendation was changed while it was being applied. Refresh to see where it stands.',
    ],
    [502, 'ALL_PLATFORMS_FAILED', 'Failed to update price in your store. Please try again.'],
    [502, 'EXCEPTION', 'Failed to update price in your store. Please try again.'],
    [
      502,
      'METADATA_FLUSH_FAILED',
      'The store took the new price, but ActualPrice could not record the push. Try again.',
    ],
    [
      429,
      'STORE_RATE_LIMITED',
      'Your store is limiting how fast ActualPrice can send it changes, so the new price could not be applied. Wait a few minutes, then try again.',
    ],
  ])("shows the server's message, once (%i %s)", async (status, code, message) => {
    const toasts = await approveAndReadToasts(status, code, message);

    expect(toasts).toHaveLength(1);
    expect(toasts[0]).toMatchObject({ type: 'error', message });
  });

  it('then shows where the recommendation stands: an expired one leaves the pending ones', async () => {
    server.use(
      http.post(`${API}/api/v1/pricing/recommendations/rec-new/approve`, () => {
        stored = [{ ...stored[0], status: 'expired' }];
        const detail = {
          message: 'This recommendation has expired. Please generate a new one.',
          error_code: 'RECOMMENDATION_EXPIRED',
        };
        return HttpResponse.json({ detail, error: detail, status_code: 410 }, { status: 410 });
      })
    );
    showPage();
    fireEvent.click(await screen.findByRole('button', { name: 'Approve' }));

    expect(await screen.findByText(/No pending recommendations/)).toBeTruthy();
    expect(useToastStore.getState().toasts.map((toast) => toast.message)).toEqual([
      'This recommendation has expired. Please generate a new one.',
    ]);
  });
});

describe('an approval that gets no answer', () => {
  it('leaves the queue on the screen, not an error in its place', async () => {
    const client = showPage();
    const approve = await screen.findByRole('button', { name: 'Approve' });
    server.use(
      http.get(`${API}/api/v1/pricing/recommendations`, () => HttpResponse.error()),
      http.get(`${API}/api/v1/pricing/recommendations/stats`, () => HttpResponse.error()),
      http.post(`${API}/api/v1/pricing/recommendations/rec-old/approve`, () => HttpResponse.error())
    );

    fireEvent.click(approve);

    await waitFor(() => expect(useToastStore.getState().toasts).toHaveLength(1));
    await waitFor(() => expect(client.isFetching()).toBe(0)); // and whatever was asked for since
    expect(screen.queryByText('Error Loading Recommendations')).toBeNull();
    expect(screen.getByRole('heading', { name: 'Walnut Desk' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Approve' })).toBeTruthy();
  });
});
