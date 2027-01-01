// frontend/app/(dashboard)/products/__tests__/page.stores.test.tsx
//
// The products list's store filter and order (BUG-966, 2026-12-23). They were applied in the browser
// to the 20 products of the page the API had sent. The stand-in API here filters and orders as
// GET /api/v1/products does, and the page shows what it answers, as it answers it.
// (What counts as unlinked: backend/tests/integration_security/test_products_list_filter.py.)

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server, fakeProduct } from '@/lib/testing';

import ProductsPage from '../page';

// The whole page renders here, which takes seconds on a loaded machine.
vi.setConfig({ testTimeout: 60_000, hookTimeout: 30_000 });

const API = 'http://localhost:8000';
const WAIT = { timeout: 20_000 };

const inWoo = [{ platform: 'woocommerce', store_url: 'woo.example', sync_enabled: true, integration_status: 'active' }];

/** 25 products, "Item 01" to "Item 25": the last three are in a WooCommerce store, and cost the least. */
const PRODUCTS = Array.from({ length: 25 }, (_, i) => {
  const number = i + 1;
  return {
    ...fakeProduct({
      id: `p-${number}`,
      name: `Item ${String(number).padStart(2, '0')}`,
      current_price: 100 - number,
    }),
    platforms_linked: number > 22 ? inWoo : [],
  };
});

/** The products a request asks for, a page of 20 of them. */
function answer(params: URLSearchParams) {
  let found = [...PRODUCTS];
  if (params.get('platform') === 'shopify') found = [];
  if (params.get('platform') === 'woocommerce') found = found.filter((p) => p.platforms_linked.length > 0);
  if (params.get('platform') === 'unlinked') found = found.filter((p) => p.platforms_linked.length === 0);
  if (params.get('sort_by') === 'current_price') found.sort((a, b) => a.current_price - b.current_price);
  if (params.get('sort_order') === 'desc') found.reverse();
  const page = Number(params.get('page'));
  return {
    items: found.slice((page - 1) * 20, page * 20),
    total: found.length,
    page,
    page_size: 20,
    total_pages: Math.max(1, Math.ceil(found.length / 20)),
  };
}

describe('ProductsPage: the store filter and the order', () => {
  beforeEach(async () => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    server.use(
      http.get(`${API}/api/v1/products`, ({ request }) =>
        HttpResponse.json(answer(new URL(request.url).searchParams))
      )
    );
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <ProductsPage />
      </QueryClientProvider>
    );
    await waitFor(() => expect(shown()).toHaveLength(20), WAIT);
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  /** The names in the table, in its order (the list for small screens has them a second time). */
  const shown = () =>
    [...document.querySelectorAll('tbody tr')].map((row) => within(row as HTMLElement).getByText(/^Item \d\d$/).textContent);

  const choose = (platform: string) =>
    fireEvent.change(screen.getByRole('combobox', { name: 'Filter by platform' }), { target: { value: platform } });

  it('finds the products of a store on the pages it is not showing', async () => {
    expect(shown()).not.toContain('Item 23');
    expect(screen.getByText('Page 1 of 2')).toBeTruthy();

    choose('woocommerce');

    await waitFor(() => expect(shown()).toEqual(['Item 23', 'Item 24', 'Item 25']), WAIT);
    // Three products are one page.
    expect(screen.queryByText(/^Page \d of \d$/)).toBeNull();
  });

  it('counts the pages of what the filter leaves', async () => {
    choose('unlinked');

    await waitFor(() => expect(screen.getByText('Showing 1 to 20 of 22 results')).toBeTruthy(), WAIT);
    expect(screen.getByText('Page 1 of 2')).toBeTruthy();
  });

  it('says so when no product is left', async () => {
    choose('shopify');

    await waitFor(
      () => expect(screen.getByText('You have no products linked to a Shopify store')).toBeTruthy(),
      WAIT
    );
  });

  it('orders the whole list, and shows it in the order it is sent', async () => {
    const byPrice = () => fireEvent.click(screen.getByRole('columnheader', { name: /Current Price/ }));

    byPrice();
    await waitFor(() => expect(shown().slice(0, 2)).toEqual(['Item 25', 'Item 24']), WAIT);
    expect(shown()).toHaveLength(20);

    byPrice();
    await waitFor(() => expect(shown().slice(0, 2)).toEqual(['Item 01', 'Item 02']), WAIT);
  });
});
