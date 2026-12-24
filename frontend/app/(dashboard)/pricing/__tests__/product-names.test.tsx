/**
 * The products behind the recommendations (BUG-658, 2026-12-24).
 *
 * The page needs them for their names only. For a time it read every product of the merchant for that,
 * a hundred to a page, and showed nothing until the last page was there.
 */
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() }, Toaster: () => null }));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

import PricingPage from '@/app/(dashboard)/pricing/page';
import { api } from '@/lib/api/client';

const recommendation = (id: string, productId: string) => ({
  id,
  user_id: 'user-1',
  product_id: productId,
  rule_id: null,
  current_price: '24.99',
  recommended_price: '27.99',
  change_percent: 12,
  confidence_score: 0.8,
  reasoning: 'Competitors raised their prices.',
  factors: {},
  status: 'pending',
  requires_approval: true,
  expires_at: '2099-12-20T10:00:00Z',
  created_at: '2026-12-10T10:00:00Z',
});

/** A machine that runs many tests at once draws this page slowly. */
const PATIENTLY = { timeout: 15_000 };

/** The requests for products, as they were sent. */
let asked: string[];

function read(url: string, options: unknown): unknown {
  if (url.includes('recommendations/stats')) return {};
  if (url.includes('recommendations')) {
    const items = [recommendation('rec-1', 'new-product'), recommendation('rec-2', 'old-product')];
    return { items, total: 2, page: 1, page_size: 20, total_pages: 1 };
  }
  if (url.includes('pricing/settings')) return { auto_approve_enabled: false };
  asked.push(`${url} ${JSON.stringify(options ?? {})}`);
  if (url.includes('old-product')) return { id: 'old-product', name: 'An old lamp', sku: 'OLD-1' };
  // 4,900 products: the newest hundred are the first page.
  return { items: [{ id: 'new-product', name: 'A new mug', sku: null }], total: 4900, page: 1, page_size: 100, total_pages: 49 };
}

beforeEach(() => {
  asked = [];
  vi.spyOn(api, 'get').mockImplementation(async <T,>(url: string, options?: unknown) => read(url, options) as T);
  const nothingNew = { message: '', products_checked: 8, recommendations_created: 0, results: [] };
  vi.spyOn(api, 'post').mockImplementation(async <T,>() => nothingNew as T);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PricingPage />
    </QueryClientProvider>
  );
});

afterEach(() => {
  vi.restoreAllMocks();
});

it('asks for one page of products, and for those of the list that are not on it', async () => {
  await screen.findByText('A new mug', {}, PATIENTLY);
  await screen.findByText('An old lamp', {}, PATIENTLY);

  expect(asked).toHaveLength(2);
  expect(asked[1]).toContain('old-product');
}, 30_000);

it('reads the products again after a run: their price suggestions come from it', async () => {
  await screen.findByText('An old lamp', {}, PATIENTLY);
  const before = asked.length;

  fireEvent.click((await screen.findAllByRole('button', { name: 'Generate Recommendations' }, PATIENTLY))[0]);

  await waitFor(() => expect(asked.length).toBeGreaterThan(before), PATIENTLY);
}, 30_000);
