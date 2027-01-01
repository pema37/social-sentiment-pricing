// frontend/lib/hooks/__tests__/whole-lists.test.tsx
//
// BUG-658 (2026-12-23): selects, the competitors, a competitor's products and the pricing rules
// showed the first page of a list, 20 or 100 rows, and offered no other.

import { describe, it, expect } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import type { ReactNode } from 'react';
import { server } from '@/lib/testing';

import { useCompetitorProducts, useCompetitors } from '../use-competitors';
import { usePricingRules } from '../use-pricing';
import { useProducts } from '../use-products';

const API = 'http://localhost:8000';
const TOTAL = 230;

/** The API's list at `path`; it refuses a page size over 100, as every list route does. */
function serve(path: string, asked: Record<string, string>[]) {
  server.use(
    http.get(`${API}${path}`, ({ request }) => {
      const params = Object.fromEntries(new URL(request.url).searchParams);
      asked.push(params);
      const size = Number(params.page_size ?? 20);
      if (size > 100) return HttpResponse.json({ detail: 'Input should be less than or equal to 100' }, { status: 422 });
      const page = Number(params.page ?? 1);
      const first = (page - 1) * size;
      const items = Array.from({ length: Math.max(0, Math.min(size, TOTAL - first)) }, (_, i) => ({ id: `${first + i + 1}` }));
      return HttpResponse.json({ items, total: TOTAL, page, page_size: size, total_pages: Math.ceil(TOTAL / size) });
    })
  );
}

function wrapper({ children }: { children: ReactNode }) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
}

describe('the lists that have no pages on the screen (BUG-658)', () => {
  it('are not the page of 20 another screen asked for', async () => {
    serve('/api/v1/products', []);

    const { result } = renderHook(() => ({ page: useProducts(), all: useProducts('all') }), { wrapper });

    await waitFor(() => expect(result.current.page.data && result.current.all.data).toBeDefined(), { timeout: 15_000 });
    expect(result.current.page.data?.items).toHaveLength(20);
    expect(result.current.all.data?.items).toHaveLength(TOTAL);
  });

  it.each([
    ['the products of a select, by name', '/api/v1/products', () => useProducts('all'), { sort_by: 'name', sort_order: 'asc' }],
    ['the competitors', '/api/v1/competitors/', () => useCompetitors('all'), {}],
    [
      'the products linked to a competitor',
      '/api/v1/competitors/products/',
      () => useCompetitorProducts({ competitor_id: 'c-1' }),
      { competitor_id: 'c-1' },
    ],
    ['the pricing rules', '/api/v1/pricing/rules', () => usePricingRules(), {}],
  ])('have every row: %s', async (_name, path, useList, params) => {
    const asked: Record<string, string>[] = [];
    serve(path, asked);

    const { result } = renderHook(() => useList() as { data?: { items: { id: string }[]; total: number } }, { wrapper });

    await waitFor(() => expect(result.current.data).toBeDefined(), { timeout: 15_000 });
    expect(result.current.data?.items.map((row) => row.id)).toEqual(Array.from({ length: TOTAL }, (_, i) => `${i + 1}`));
    expect(asked).toEqual(['1', '2', '3'].map((page) => ({ ...params, page, page_size: '100' })));
  });
});

describe('the products linked to a competitor (BUG-1157)', () => {
  it('are asked for each time their page is opened: your own price may have changed on another', async () => {
    let price = '10.00';
    server.use(
      http.get(`${API}/api/v1/competitors/products/`, () =>
        HttpResponse.json({ items: [{ id: '1', your_current_price: price }], total: 1, page: 1, page_size: 100, total_pages: 1 })
      )
    );
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const open = () =>
      renderHook(() => useCompetitorProducts({ competitor_id: 'c-1' }), {
        wrapper: ({ children }: { children: ReactNode }) => (
          <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
        ),
      });
    const first = open();
    await waitFor(() => expect(first.result.current.data?.items[0].your_current_price).toBe('10.00'));
    first.unmount();

    price = '12.00';
    const second = open();

    await waitFor(() => expect(second.result.current.data?.items[0].your_current_price).toBe('12.00'));
  });
});
