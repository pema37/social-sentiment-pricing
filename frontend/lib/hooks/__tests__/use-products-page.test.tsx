// frontend/lib/hooks/__tests__/use-products-page.test.tsx
//
// BUG-966 (2026-12-23): the products page asked the API for a page of 20 products, and filtered by
// store and ordered those 20 in the browser. What the API is asked for, and which page is shown.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import type { ReactNode } from 'react';
import { server, fakeProduct } from '@/lib/testing';
import { productKeys } from '@/lib/api/query-keys';

import { useProductsPage } from '../use-products-page';

const API = 'http://localhost:8000';
const PAGE_SIZE = 20;
const WAIT = { timeout: 15_000 };

vi.setConfig({ testTimeout: 40_000 });

/** The API with `total.count` products, a page at a time, whatever the filter; `asked` keeps the parameters. */
function serve(total: { count: number }, asked: Record<string, string>[]) {
  server.use(
    http.get(`${API}/api/v1/products`, ({ request }) => {
      const params = Object.fromEntries(new URL(request.url).searchParams);
      asked.push(params);
      const page = Number(params.page);
      const first = (page - 1) * PAGE_SIZE;
      const items = Array.from({ length: Math.max(0, Math.min(PAGE_SIZE, total.count - first)) }, (_, i) =>
        fakeProduct({ id: `p-${first + i + 1}`, name: `Product ${first + i + 1}` })
      );
      return HttpResponse.json({
        items,
        total: total.count,
        page,
        page_size: PAGE_SIZE,
        total_pages: Math.max(1, Math.ceil(total.count / PAGE_SIZE)),
      });
    })
  );
}

function start(queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  return { queryClient, ...renderHook(() => useProductsPage(), { wrapper }) };
}

type Hook = ReturnType<typeof start>['result'];
const names = (result: Hook) => result.current.data?.items.map((product) => product.name) ?? [];
/** Waits until the answer for page `page` is shown. */
const shows = (result: Hook, page: number) =>
  waitFor(() => {
    expect(result.current.page).toBe(page);
    expect(result.current.isUpdating).toBe(false);
    expect(names(result)[0]).toBe(`Product ${(page - 1) * PAGE_SIZE + 1}`);
  }, WAIT);

describe('useProductsPage', () => {
  let asked: Record<string, string>[];
  let total: { count: number };

  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    asked = [];
    total = { count: 45 };
    serve(total, asked);
    return () => vi.unstubAllEnvs();
  });

  it('starts with the first page of all products, by name', async () => {
    const { result } = start();
    expect(result.current.isLoading).toBe(true);

    await shows(result, 1);

    expect(asked[0]).toEqual({ page: '1', page_size: '20', sort_by: 'name', sort_order: 'asc' });
    expect([result.current.data?.total, result.current.data?.total_pages]).toEqual([45, 3]);
    expect(result.current.isLoading).toBe(false);
  });

  it('asks the API for the store filter and goes back to the first page', async () => {
    const { result } = start();
    await shows(result, 1);
    act(() => result.current.setPage(3));
    await shows(result, 3);

    act(() => result.current.setPlatform('unlinked'));
    await shows(result, 1);

    expect(asked.at(-1)).toEqual({
      page: '1', page_size: '20', platform: 'unlinked', sort_by: 'name', sort_order: 'asc',
    });

    act(() => result.current.setPlatform('all'));
    await waitFor(() => expect(result.current.platform).toBe('all'), WAIT);
    expect(asked.some((params) => params.platform === 'all')).toBe(false);
  });

  it('asks the API for the order and goes back to the first page; the same column turns round', async () => {
    const { result } = start();
    await shows(result, 1);
    act(() => result.current.setPage(2));
    await shows(result, 2);

    act(() => result.current.toggleSort('current_price'));
    await shows(result, 1);
    expect(asked.at(-1)).toMatchObject({ page: '1', sort_by: 'current_price', sort_order: 'asc' });

    act(() => result.current.toggleSort('current_price'));
    await waitFor(() => expect(asked.at(-1)).toMatchObject({ sort_by: 'current_price', sort_order: 'desc' }), WAIT);

    act(() => result.current.toggleSort('status'));
    await waitFor(() => expect(asked.at(-1)).toMatchObject({ sort_by: 'status', sort_order: 'asc' }), WAIT);
    expect(result.current.sort).toEqual({ field: 'status', order: 'asc' });
  });

  it('asks for a search once it rests, on the first page', async () => {
    const { result } = start();
    await shows(result, 1);
    act(() => result.current.setPage(2));
    await shows(result, 2);

    act(() => result.current.setSearch('se'));
    act(() => result.current.setSearch('serum'));
    expect(result.current.search).toBe('serum');
    await waitFor(() => expect(asked.at(-1)).toMatchObject({ search: 'serum', page: '1' }), WAIT);

    expect(asked.some((params) => params.search === 'se')).toBe(false);
  });

  it('stays on the page chosen right after the start, when nothing was searched for', async () => {
    const { result } = start();
    act(() => result.current.setPage(2));

    // Longer than the search field rests.
    await act(() => new Promise((resolve) => setTimeout(resolve, 600)));
    await shows(result, 2);

    act(() => result.current.setSearch('s'));
    act(() => result.current.setSearch(''));
    await act(() => new Promise((resolve) => setTimeout(resolve, 600)));
    await shows(result, 2);
  });

  it('keeps the products shown until the next answer is there', async () => {
    const { result } = start();
    await shows(result, 1);

    act(() => result.current.setPage(2));

    expect(result.current.isUpdating).toBe(true);
    expect(result.current.isLoading).toBe(false);
    expect(names(result)[0]).toBe('Product 1');
    await shows(result, 2);
  });

  it('goes to the new last page when the last products of the page shown are deleted', async () => {
    const { result, queryClient } = start();
    await shows(result, 1);
    act(() => result.current.setPage(3));
    await shows(result, 3);

    total.count = 40;
    await act(() => queryClient.invalidateQueries({ queryKey: productKeys.lists() }));

    await shows(result, 2);
    expect(names(result)).toHaveLength(20);
  });

  it('asks again when only a cached answer says that the page is gone', async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    // From when the list had 15 products.
    queryClient.setQueryData(
      productKeys.list({
        page: 2, page_size: 20, search: undefined, platform: undefined, sort_by: 'name', sort_order: 'asc',
      }),
      { items: [], total: 15, page: 2, page_size: 20, total_pages: 1 }
    );
    const { result } = start(queryClient);
    await shows(result, 1);

    act(() => result.current.setPage(2));
    expect(result.current.data).toBeUndefined();
    expect(result.current.isLoading).toBe(true);

    await shows(result, 2);
  });

  it('says that the list could not be loaded', async () => {
    server.use(http.get(`${API}/api/v1/products`, () => HttpResponse.json({ detail: 'No.' }, { status: 422 })));
    const { result } = start();

    await waitFor(() => expect(result.current.error).not.toBeNull(), { timeout: 30_000 });

    expect(result.current.data).toBeUndefined();
    expect(result.current.isLoading).toBe(false);
  });
});
