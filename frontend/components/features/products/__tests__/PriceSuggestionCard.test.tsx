// frontend/components/features/products/__tests__/PriceSuggestionCard.test.tsx

/**
 * The product page's price suggestion (fe-b, 2026-12-21).
 *
 * BUG-527: PATCH /products/{id} refuses a new price for a product whose price comes from its
 * store (409, "This product's price comes from your store. ..."), yet the card offered "Apply
 * Suggested Price" for such products, and the click ended in "Failed to apply price". Decided:
 * for a store-linked product (a link with sync on to a store that is not disconnected, in the
 * product's platforms_linked, which the page passes) the button is not offered, and one line says
 * where to change the price. When
 * the 409 still arrives (the data did not show the link), the toast shows the server's text.
 *
 * Review B3 / C7: the card asked for the suggestion with use_ai=true (the hook's default), so
 * every view made a model call, and the route replaced the engine's reasoning, which cites the
 * competitor prices, with a model text that was given none. Decided: the hook's default follows
 * the backend's (no AI), and the card shows the engine's own reasoning.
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

import { PriceSuggestionCard } from '@/components/features/products/PriceSuggestionCard';

const API = 'http://localhost:8000';
const STORE_MANAGED_PRICE_MESSAGE = "This product's price comes from your store. Change the price in your store.";
const STORE_PRICE_LINE = "This product's price comes from your store. Change it in your store.";
const ENGINE_REASONING = 'Your price is 2.1% above the average of 3 competitors ($19.99). Suggest $19.59.';
const MODEL_TEXT = 'Strong positive sentiment supports a premium. (model text)';

type Links = NonNullable<Product['platforms_linked']>;
const SHOPIFY_SYNCED: Links = [
  { platform: 'shopify', store_url: 'demo.myshopify.com', external_price: 20, sync_enabled: true },
];
const SYNC_OFF: Links = [
  { platform: 'shopify', store_url: 'demo.myshopify.com', external_price: 20, sync_enabled: false },
];

/** The suggestion as GET /products/{id}/price-suggestion sends it (Decimals as text). */
function suggestionBody(useAi: boolean, overrides: Record<string, unknown> = {}) {
  return {
    product_id: 'p-1',
    current_price: '20.00',
    suggested_price: '19.59',
    change_percent: '-2.05',
    // With use_ai=true the route replaces the engine's reasoning with the model's text.
    reasoning: useAi ? MODEL_TEXT : ENGINE_REASONING,
    confidence: '0.65',
    factors: {
      sentiment_score: '0',
      mention_volume: 0,
      trend: 'neutral',
      data_source: 'competitor_only',
      ...(useAi ? { ai_powered: true, ai_key_factors: ['Sentiment: neutral'] } : {}),
    },
    ...overrides,
  };
}

let suggestionRequests: URL[];

function serveSuggestion(overrides: Record<string, unknown> = {}) {
  server.use(
    http.get(`${API}/api/v1/products/p-1/price-suggestion`, ({ request }) => {
      const url = new URL(request.url);
      suggestionRequests.push(url);
      return HttpResponse.json(suggestionBody(url.searchParams.get('use_ai') === 'true', overrides));
    })
  );
}

function renderCard(platformsLinked?: Product['platforms_linked']) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <PriceSuggestionCard productId="p-1" currentPrice="20.00" currency={undefined} platformsLinked={platformsLinked} />
    </QueryClientProvider>
  );
  return queryClient;
}

const applyButton = () => screen.queryByRole('button', { name: /apply suggested price/i });

describe('PriceSuggestionCard', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    suggestionRequests = [];
    Object.values(mockToast).forEach((show) => show.mockReset());
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
  });

  describe('the suggestion it asks for (review B3, C7)', () => {
    it('asks without the AI explanation, as the backend does by default: a view makes no model call', async () => {
      serveSuggestion();
      renderCard();

      await screen.findByText(ENGINE_REASONING);
      expect(suggestionRequests).toHaveLength(1);
      expect(suggestionRequests[0].searchParams.get('use_ai')).toBe('false');
    });

    it("shows the pricing engine's own reasoning under the competitor-only note, and no model text", async () => {
      serveSuggestion();
      renderCard();

      expect(await screen.findByText(ENGINE_REASONING)).toBeTruthy();
      expect(screen.getByText(/based on competitor pricing only/i)).toBeTruthy();
      expect(screen.queryByText(MODEL_TEXT)).toBeNull();
      // Nothing on the card calls its text AI-written.
      expect(screen.queryByText(/\bAI\b/)).toBeNull();
    });
  });

  describe('a suggestion that cannot be loaded again', () => {
    /** The card with its suggestion, after a reload that was answered with `status`. */
    async function reloaded(status: number) {
      serveSuggestion();
      const client = renderCard();
      await screen.findByText(ENGINE_REASONING);
      server.use(
        http.get(`${API}/api/v1/products/p-1/price-suggestion`, () =>
          HttpResponse.json({ detail: 'Not now' }, { status })
        )
      );
      await client.refetchQueries();
    }

    it('stays, with a line that it may be old, when no answer comes', async () => {
      await reloaded(500);

      expect((await screen.findByRole('alert')).textContent).toMatch(/^Could not be updated, what you see may be old/);
      expect(screen.getByText(ENGINE_REASONING)).toBeTruthy();
      expect(applyButton()).toBeTruthy();
    });

    it('goes when the server says that there is none now', async () => {
      await reloaded(404);

      await waitFor(() => expect(applyButton()).toBeNull());
      expect(screen.queryByText(ENGINE_REASONING)).toBeNull();
    });
  });

  // The card read factors.match_details.competitor_price, which only a recommendation has (BUG-1010).
  describe("the competitors' price it was compared with", () => {
    const factors = (fields: object) => ({ sentiment_score: '0.4', mention_volume: 20, trend: 'neutral', ...fields });

    it.each(['competitor_only', 'sentiment_and_competitor'])('shows their average (%s)', async (data_source) => {
      serveSuggestion({ factors: factors({ data_source, competitor_avg_price: '19.99' }) });
      renderCard();

      expect(await screen.findByText('Average competitor price: $19.99')).toBeTruthy();
    });

    it('shows none for a product without a competitor', async () => {
      serveSuggestion({ factors: factors({ data_source: 'sentiment_only' }) });
      renderCard();

      await screen.findByText(ENGINE_REASONING);
      expect(screen.queryByText(/competitor price/i)).toBeNull();
    });
  });

  // The card coloured its confidence with cut-offs of its own (0.7, 0.5 and 0.3).
  describe('the confidence band (review F4)', () => {
    const FACTORS = { sentiment_score: '0.4', mention_volume: 20, trend: 'neutral', data_source: 'sentiment' };

    it.each([
      ['0.85', 'Confidence: 85% (High)', false],
      ['0.65', 'Confidence: 65% (Medium)', false],
      ['0.50', 'Confidence: 50% (Low)', true],
    ])("%s is the recommendation screens' %s", async (confidence, label, limited) => {
      serveSuggestion({ confidence, factors: FACTORS });
      renderCard();

      expect((await screen.findByRole('meter')).getAttribute('aria-label')).toBe(label);
      expect(screen.queryByText(/limited data/i) !== null).toBe(limited);
    });
  });

  describe('Apply for a product whose price comes from its store (BUG-527)', () => {
    it('offers no Apply button for a store-linked product, and says where to change the price', async () => {
      serveSuggestion();
      renderCard(SHOPIFY_SYNCED);

      expect(await screen.findByText(STORE_PRICE_LINE)).toBeTruthy();
      expect(applyButton()).toBeNull();
    });

    it('keeps Apply for a product whose links all have sync off', async () => {
      serveSuggestion();
      renderCard(SYNC_OFF);

      await screen.findByText(ENGINE_REASONING);
      expect(applyButton()).toBeTruthy();
      expect(screen.queryByText(STORE_PRICE_LINE)).toBeNull();
    });

    it('keeps Apply for a product without links', async () => {
      serveSuggestion();
      renderCard([]);

      await screen.findByText(ENGINE_REASONING);
      expect(applyButton()).toBeTruthy();
      expect(screen.queryByText(STORE_PRICE_LINE)).toBeNull();
    });

    it('shows neither the button nor the line when no change is suggested', async () => {
      serveSuggestion({ suggested_price: '20.00', change_percent: '0.00' });
      renderCard(SHOPIFY_SYNCED);

      await screen.findByText(ENGINE_REASONING);
      expect(applyButton()).toBeNull();
      expect(screen.queryByText(STORE_PRICE_LINE)).toBeNull();
    });

    it("shows the server's text when the 409 still arrives (the data did not show the link)", async () => {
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
      renderCard(undefined);

      await screen.findByText(ENGINE_REASONING);
      fireEvent.click(applyButton()!);

      await waitFor(() => expect(mockToast.error).toHaveBeenCalled());
      expect(mockToast.error).toHaveBeenCalledWith({
        title: 'Failed to apply price',
        message: STORE_MANAGED_PRICE_MESSAGE,
      });
      expect(mockToast.success).not.toHaveBeenCalled();
    });
  });
});
