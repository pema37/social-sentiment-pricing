/**
 * "Generate Recommendations" for a long catalogue (BUG-1041, 2026-12-29): the backend works on it in
 * the background and answers at once. The page says so, and loads the list again a few times, because
 * nothing tells it when a new recommendation is there.
 */
import { act, fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

const sonner = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), info: vi.fn() }));
vi.mock('sonner', () => ({ toast: sonner, Toaster: () => null }));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

import PricingPage from '@/app/(dashboard)/pricing/page';
import { api, ApiError } from '@/lib/api/client';

const counts = { message: '', products_checked: 0, recommendations_created: 0, recommendations_applied: 0, results: [] };
const queued = { ...counts, queued: true, products_queued: 140 };

const MINUTE = 60_000;

/** The product names of the pending recommendations the backend has. */
let pending: string[];

beforeEach(() => {
  vi.clearAllMocks();
  pending = [];
  vi.spyOn(api, 'get').mockImplementation(async <T,>(url: string) => {
    if (url.includes('stats')) return { total_pending: pending.length } as T;
    if (url.includes('recommendations')) {
      const items = pending.map((name) => ({
        id: `rec-${name}`,
        user_id: 'user-1',
        product_id: `product-${name}`,
        triggered_rule_id: null,
        current_price: '40.00',
        recommended_price: '42.00',
        change_percent: '5.00',
        confidence_score: '0.80',
        reasoning: 'A rule matched.',
        factors: {},
        status: 'pending',
        valid_until: '2099-12-20T10:00:00Z',
        created_at: '2026-12-29T10:00:00Z',
      }));
      return { items, total: items.length, page: 1, page_size: 20, total_pages: 1 } as T;
    }
    const items = pending.map((name) => ({ id: `product-${name}`, name, sku: null }));
    return { items, total: items.length, page: 1, page_size: 100, total_pages: 1 } as T;
  });
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const answerWith = (answer: object) =>
  vi.spyOn(api, 'post').mockImplementation(async <T,>() => answer as T);

/** Opens the page and presses Generate. The time then stands still until the test lets it pass. */
async function generate() {
  const view = render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PricingPage />
    </QueryClientProvider>
  );
  const [button] = await screen.findAllByRole('button', { name: 'Generate Recommendations' });
  vi.useFakeTimers();
  fireEvent.click(button);
  await passes(0);
  return view;
}

const passes = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

const listRequests = () =>
  vi.mocked(api.get).mock.calls.filter(([url]) => String(url).endsWith('/pricing/recommendations')).length;

it('says how many products are worked on, and that the new ones appear here', async () => {
  const post = answerWith(queued);

  await generate();

  expect(sonner.info.mock.calls).toEqual([
    [
      '140 products are being worked on in the background',
      { description: 'New recommendations appear on this page as they are ready. You can leave it meanwhile.' },
    ],
  ]);
  expect(sonner.success).not.toHaveBeenCalled();
  expect(post.mock.calls).toEqual([['/api/v1/pricing/recommendations/generate-all', {}]]);
  expect(screen.getAllByRole('button', { name: 'Generate Recommendations' })[0]).toHaveProperty('disabled', false);
});

it('shows each new recommendation, and the new count, without another click', async () => {
  answerWith(queued);
  await generate();

  pending = ['Blue Mug'];
  await passes(15_000);
  expect(screen.getByRole('heading', { name: 'Blue Mug' })).toBeTruthy();
  // The number at the top; the card's own mark has the same text.
  expect(screen.getAllByText('Pending Review')[0].nextSibling?.textContent).toBe('1');

  pending = ['Walnut Desk', 'Blue Mug'];
  await passes(30_000);
  expect(screen.getByRole('heading', { name: 'Walnut Desk' })).toBeTruthy();
});

it('loads the list a few times within the hour, and then no more', async () => {
  answerWith(queued);
  await generate();
  const before = listRequests();

  await passes(70 * MINUTE);
  const reloads = (listRequests() - before) / 2; // the page asks whether there are any, and the list for its own
  await passes(600 * MINUTE);

  expect(reloads).toBe(8);
  expect((listRequests() - before) / 2).toBe(8);
});

it('stops when the page is left', async () => {
  answerWith(queued);
  const { unmount } = await generate();
  const before = listRequests();

  unmount();
  await passes(70 * MINUTE);

  expect(listRequests()).toBe(before);
});

it('stops when the next click is answered with the result itself', async () => {
  answerWith(queued);
  await generate();
  answerWith({ ...counts, products_checked: 20 });
  fireEvent.click(screen.getAllByRole('button', { name: 'Generate Recommendations' })[0]);
  await passes(0);
  const before = listRequests();

  await passes(70 * MINUTE);

  expect(sonner.info).toHaveBeenLastCalledWith('Checked 20 products. No new recommendations needed.', {
    description: 'Products may already be optimally priced or no rules matched.',
  });
  expect(listRequests()).toBe(before);
});

it('says that the run could not be started', async () => {
  vi.spyOn(console, 'error').mockImplementation(() => {});
  const message = 'The recommendations could not be started. Try again in a few minutes.';
  vi.spyOn(api, 'post').mockRejectedValue(new ApiError(503, message, 'SERVER_ERROR', {}));

  await generate();

  expect(sonner.error.mock.calls).toEqual([['Failed to generate recommendations', { description: message }]]);
  expect(sonner.info).not.toHaveBeenCalled();
});
