// frontend/app/(dashboard)/products/[id]/__tests__/page.test.tsx
//
// BUG-527 at the product page (fe-b, 2026-12-23). The page hands the product's store links to
// PriceSuggestionCard, which then offers no Apply for a product whose price comes from its store:
// the backend refuses such a price (409). The card's own tests pass the links themselves, so they
// say nothing about the page. These render the real page against a product answer with links in it.
//
// The page shows the product's stores since 2026-12-29 (ProductStoreSync): no page did, so nothing in the
// app could unlink a product.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server, fakeProduct } from '@/lib/testing';
import { STORE_PRICE_NOTICE } from '@/lib/domain/product-store-link';

vi.mock('next/navigation', () => ({
  useParams: () => ({ id: 'p-1' }),
  useRouter: () => ({ push: vi.fn() }),
}));

import ProductDetailPage from '../page';

// The whole page renders here, which takes seconds on a loaded machine.
vi.setConfig({ testTimeout: 30_000 });

const API = 'http://localhost:8000';
const ENGINE_REASONING = 'Suggested decrease of 2.1%.';

function serveProduct(syncEnabled: boolean) {
  let linked = true;
  const link = {
    platform: 'shopify',
    store_url: 'demo.myshopify.com',
    external_price: 20,
    sync_enabled: syncEnabled,
  };
  server.use(
    http.get(`${API}/api/v1/products/p-1`, () =>
      HttpResponse.json(
        fakeProduct({
          id: 'p-1',
          current_price: '20.00',
          base_price: '20.00',
          keywords: [],
          platforms_linked: linked ? [link] : [],
        })
      )
    ),
    http.get(`${API}/api/v1/products/p-1/sync-status`, () =>
      HttpResponse.json({
        product_id: 'p-1',
        product_name: 'Widget',
        has_links: linked,
        links: linked
          ? [{ ...link, link_id: 'l-1', integration_id: 'int-1', external_product_id: '111', external_variant_id: null }]
          : [],
        available_integrations: [],
      })
    ),
    http.delete(`${API}/api/v1/products/p-1/link/int-1`, () => {
      linked = false;
      return HttpResponse.json({ success: true, product_id: 'p-1', integration_id: 'int-1', link_id: 'l-1' });
    }),
    http.get(`${API}/api/v1/products/p-1/price-history`, () => HttpResponse.json([])),
    http.get(`${API}/api/v1/products/p-1/price-suggestion`, () =>
      HttpResponse.json({
        product_id: 'p-1',
        current_price: '20.00',
        suggested_price: '19.59',
        change_percent: '-2.05',
        reasoning: ENGINE_REASONING,
        confidence: '0.65',
        factors: { sentiment_score: '0', mention_volume: 0 },
      })
    )
  );
}

async function openProductPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <ProductDetailPage />
    </QueryClientProvider>
  );
  await screen.findByText(ENGINE_REASONING, undefined, { timeout: 20_000 });
}

const applyButton = () => screen.queryByRole('button', { name: /apply suggested price/i });

describe('ProductDetailPage: the price suggestion of a store-linked product (BUG-527)', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    vi.spyOn(window, 'scrollTo').mockImplementation(() => undefined);
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  it('offers no Apply when a store link has sync on, and says where to change the price', async () => {
    serveProduct(true);
    await openProductPage();

    expect(screen.getByText(STORE_PRICE_NOTICE)).toBeTruthy();
    expect(applyButton()).toBeNull();
  });

  it('keeps Apply when the link has sync off', async () => {
    serveProduct(false);
    await openProductPage();

    expect(applyButton()).toBeTruthy();
    expect(screen.queryByText(STORE_PRICE_NOTICE)).toBeNull();
  });

  it('offers Apply once the product is unlinked on the page', async () => {
    serveProduct(true);
    await openProductPage();
    expect(applyButton()).toBeNull();

    fireEvent.click(await screen.findByRole('button', { name: 'Unlink product 111 from demo.myshopify.com' }));

    expect(await screen.findByRole('button', { name: /apply suggested price/i }, { timeout: 20_000 })).toBeTruthy();
    expect(await screen.findByText('Not linked to any stores', undefined, { timeout: 20_000 })).toBeTruthy();
  });
});
