// frontend/components/features/products/__tests__/PriceSuggestionModal.test.tsx

/**
 * The products list's price suggestion (fe-b, 2026-12-21).
 *
 * BUG-527: the modal offered "Apply Suggestion" for products whose price comes from their store,
 * which PATCH /products/{id} refuses (409). The list's products carry their links
 * (platforms_linked, sent by GET /api/v1/products): for a link with sync on to a store that is
 * not disconnected, the button is not offered, and one line says where to change the price. When
 * the 409 still arrives (stale
 * data), the toast shows the server's text and the modal stays open.
 *
 * Review B3 / C7: the modal asked for the AI explanation by default (one model call per open)
 * and was titled "AI Price Suggestion", although the price comes from the pricing engine. It
 * asks without AI now, and its title says what it shows.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import type { Product } from '@/types';

const mockToast = vi.hoisted(() => ({
  success: vi.fn(),
  error: vi.fn(),
  info: vi.fn(),
  warning: vi.fn(),
}));

vi.mock('@/lib/hooks/use-toast', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/hooks/use-toast')>()),
  toast: mockToast,
}));

import { PriceSuggestionModal } from '@/components/features/products/PriceSuggestionModal';

const API = 'http://localhost:8000';
const STORE_MANAGED_PRICE_MESSAGE = "This product's price comes from your store. Change the price in your store.";
const STORE_PRICE_LINE = "This product's price comes from your store. Change it in your store.";
const ENGINE_REASONING = 'Your price is 2.1% above the average of 3 competitors ($19.99). Suggest $19.59.';
const MODEL_TEXT = 'Strong positive sentiment supports a premium. (model text)';

type Links = NonNullable<Product['platforms_linked']>;

/** A product as GET /api/v1/products lists it, with its store links. */
function listedProduct(platforms_linked: Links): Product {
  return {
    id: 'p-1',
    user_id: 'u-1',
    name: 'Blue Mug',
    sku: 'MUG-1',
    is_active: true,
    base_price: 20,
    current_price: 20,
    sentiment_multiplier: 0.2,
    auto_pricing_enabled: false,
    keywords: [],
    created_at: '2026-12-01T10:00:00Z',
    updated_at: '2026-12-01T10:00:00Z',
    platforms_linked,
  };
}

let suggestionRequests: URL[];

function serveSuggestion(overrides: Record<string, unknown> = {}) {
  server.use(
    http.get(`${API}/api/v1/products/p-1/price-suggestion`, ({ request }) => {
      const url = new URL(request.url);
      suggestionRequests.push(url);
      const useAi = url.searchParams.get('use_ai') === 'true';
      return HttpResponse.json({
        product_id: 'p-1',
        current_price: '20.00',
        suggested_price: '19.59',
        change_percent: '-2.05',
        reasoning: useAi ? MODEL_TEXT : ENGINE_REASONING,
        confidence: '0.65',
        factors: { sentiment_score: '0', mention_volume: 0, trend: 'neutral', data_source: 'competitor_only' },
        ...overrides,
      });
    })
  );
}

function renderModal(product: Product, onClose = vi.fn()) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <PriceSuggestionModal product={product} onClose={onClose} />
    </QueryClientProvider>
  );
  return { onClose };
}

const applyButton = () => screen.queryByRole('button', { name: /apply suggestion/i });

describe('PriceSuggestionModal', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    suggestionRequests = [];
    Object.values(mockToast).forEach((show) => show.mockReset());
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('asks without the AI explanation and shows the engine reasoning (review B3, C7)', async () => {
    serveSuggestion();
    renderModal(listedProduct([]));

    expect(await screen.findByText(ENGINE_REASONING)).toBeTruthy();
    expect(suggestionRequests).toHaveLength(1);
    expect(suggestionRequests[0].searchParams.get('use_ai')).toBe('false');
    expect(screen.queryByText(MODEL_TEXT)).toBeNull();
  });

  it('is not titled as an AI suggestion: the price and the reasoning come from the pricing engine', async () => {
    serveSuggestion();
    renderModal(listedProduct([]));

    await screen.findByText(ENGINE_REASONING);
    expect(screen.getByRole('heading', { name: 'Price Suggestion' })).toBeTruthy();
    expect(screen.queryByText(/AI Price Suggestion/i)).toBeNull();
  });

  // The modal coloured its confidence with cut-offs of its own (0.5 and 0.3).
  it.each([
    ['0.85', 'Confidence: 85% (High)', false],
    ['0.65', 'Confidence: 65% (Medium)', false],
    ['0.50', 'Confidence: 50% (Low)', true],
  ])("shows a confidence of %s as the recommendation screens' %s (review F4)", async (confidence, label, limited) => {
    serveSuggestion({ confidence });
    renderModal(listedProduct([]));

    expect((await screen.findByRole('meter')).getAttribute('aria-label')).toBe(label);
    expect(screen.queryByText('Limited data available') !== null).toBe(limited);
  });

  it('offers no Apply button for a store-linked product, and says where to change the price (BUG-527)', async () => {
    serveSuggestion();
    renderModal(
      listedProduct([{ platform: 'shopify', store_url: 'demo.myshopify.com', external_price: 20, sync_enabled: true }])
    );

    expect(await screen.findByText(STORE_PRICE_LINE)).toBeTruthy();
    expect(applyButton()).toBeNull();
    expect(screen.getByRole('button', { name: /cancel/i })).toBeTruthy();
  });

  it('shows neither Apply nor the line for a store-linked product when no change is suggested', async () => {
    serveSuggestion({ suggested_price: '20.00', change_percent: '0.00' });
    renderModal(
      listedProduct([{ platform: 'shopify', store_url: 'demo.myshopify.com', external_price: 20, sync_enabled: true }])
    );

    await screen.findByText(ENGINE_REASONING);
    expect(screen.getByText('No change recommended')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /apply suggestion|no change needed/i })).toBeNull();
    expect(screen.queryByText(STORE_PRICE_LINE)).toBeNull();
  });

  it('keeps Apply for a product without a link that has sync on', async () => {
    serveSuggestion();
    renderModal(
      listedProduct([{ platform: 'woocommerce', store_url: 'shop.example.com', external_price: 20, sync_enabled: false }])
    );

    await screen.findByText(ENGINE_REASONING);
    const button = applyButton() as HTMLButtonElement | null;
    expect(button).toBeTruthy();
    expect(button!.disabled).toBe(false);
    expect(screen.queryByText(STORE_PRICE_LINE)).toBeNull();
  });

  it("shows the server's text and stays open when the 409 still arrives (stale data)", async () => {
    serveSuggestion();
    server.use(
      http.patch(`${API}/api/v1/products/p-1`, () =>
        HttpResponse.json(
          {
            detail: STORE_MANAGED_PRICE_MESSAGE,
            error: STORE_MANAGED_PRICE_MESSAGE,
            status_code: 409,
            correlation_id: 'c-1',
          },
          { status: 409 }
        )
      )
    );
    const { onClose } = renderModal(listedProduct([]));

    await screen.findByText(ENGINE_REASONING);
    fireEvent.click(applyButton()!);

    await waitFor(() => expect(mockToast.error).toHaveBeenCalled());
    expect(mockToast.error).toHaveBeenCalledWith({
      title: 'Failed to apply price',
      message: STORE_MANAGED_PRICE_MESSAGE,
    });
    expect(onClose).not.toHaveBeenCalled();
  });
});
