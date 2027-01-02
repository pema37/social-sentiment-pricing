// frontend/components/features/products/__tests__/PriceSuggestion.store-state.test.tsx

/**
 * BUG-527 (small-c, 2026-12-23): the product page's card and the products list's modal offer
 * Apply when PATCH /products/{id} would take the price. A link now tells its store's state
 * (integration_status): with sync on, the store owns the price while it is active, in error or
 * paused; one the merchant disconnected does not, though it keeps the link and its sync.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { PriceSuggestionCard } from '@/components/features/products/PriceSuggestionCard';
import { PriceSuggestionModal } from '@/components/features/products/PriceSuggestionModal';
import { STORE_PRICE_NOTICE } from '@/lib/domain/product-store-link';
import type { IntegrationStatus, Product } from '@/types';

// A first render takes seconds on a loaded machine.
vi.setConfig({ testTimeout: 30_000 });

const API = 'http://localhost:8000';
const ENGINE_REASONING = 'Suggested decrease of 2.1%.';

/** A product with one link, sync on, to a store in the state `integration_status`. */
function productOf(integration_status: IntegrationStatus): Product {
  return {
    id: 'p-1',
    user_id: 'u-1',
    name: 'Blue Mug',
    is_active: true,
    base_price: 20,
    current_price: 20,
    sentiment_multiplier: 0.2,
    auto_pricing_enabled: false,
    keywords: [],
    created_at: '2026-12-01T10:00:00Z',
    updated_at: '2026-12-01T10:00:00Z',
    platforms_linked: [
      {
        platform: 'shopify',
        store_url: 'demo.myshopify.com',
        external_price: 20,
        sync_enabled: true,
        integration_status,
      },
    ],
  };
}

const card = (product: Product) => (
  <PriceSuggestionCard
    productId={product.id}
    currentPrice={product.current_price}
    currency={product.currency}
    platformsLinked={product.platforms_linked}
  />
);
const modal = (product: Product) => <PriceSuggestionModal product={product} onClose={() => undefined} />;

describe.each([
  { name: "the product page's card", show: card },
  { name: "the products list's modal", show: modal },
])('$name', ({ show }) => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    server.use(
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
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it.each<{ status: IntegrationStatus; offered: boolean }>([
    { status: 'active', offered: false },
    { status: 'error', offered: false },
    { status: 'paused', offered: false },
    { status: 'disconnected', offered: true },
  ])('store $status: Apply offered: $offered', async ({ status, offered }) => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={queryClient}>{show(productOf(status))}</QueryClientProvider>);
    await screen.findByText(ENGINE_REASONING, undefined, { timeout: 20_000 });

    expect(screen.queryByRole('button', { name: /^apply/i }) !== null).toBe(offered);
    expect(screen.queryByText(STORE_PRICE_NOTICE) !== null).toBe(!offered);
  });
});
