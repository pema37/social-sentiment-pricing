/**
 * What a merchant reads after "Generate Recommendations": also how many prices an automatic rule
 * changed at once, which no longer wait in the list below (BUG-971, 2026-12-24).
 */
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

const sonner = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), info: vi.fn() }));
vi.mock('sonner', () => ({ toast: sonner, Toaster: () => null }));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
}));

import PricingPage from '@/app/(dashboard)/pricing/page';
import { api } from '@/lib/api/client';

beforeEach(() => {
  vi.clearAllMocks();
  vi.spyOn(api, 'get').mockImplementation(
    async <T,>(url: string) => (url.includes('stats') ? {} : { items: [], total: 0 }) as T
  );
});

afterEach(() => {
  vi.restoreAllMocks();
});

it.each([
  { applied: undefined, more: undefined },
  { applied: 0, more: undefined },
  { applied: 1, more: { description: '1 price was changed automatically.' } },
  { applied: 3, more: { description: '3 prices were changed automatically.' } },
])('after a run that applied $applied of 4', async ({ applied, more }) => {
  const answer = { message: '', products_checked: 8, recommendations_created: 4, results: [] };
  vi.spyOn(api, 'post').mockImplementation(async <T,>() => ({ ...answer, recommendations_applied: applied }) as T);
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PricingPage />
    </QueryClientProvider>
  );

  fireEvent.click((await screen.findAllByRole('button', { name: 'Generate Recommendations' }))[0]);

  await waitFor(() => expect(sonner.success).toHaveBeenCalledTimes(1));
  expect(sonner.success).toHaveBeenCalledWith('Generated 4 recommendations from 8 products', more);
});
