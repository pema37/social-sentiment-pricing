// frontend/components/features/pricing/__tests__/RecommendationsList.test.tsx

/**
 * The review queue's list (fe-c, 2026-12-23, review F3).
 *
 * The list filtered the recommendations it was given (the newest 50, any status) in the browser,
 * so a pending one behind 50 newer ones never showed, and its tab counts were those of the 50. It
 * now asks the API for the status shown (GET /pricing/recommendations?status=&page=&page_size=),
 * page by page. A product the page gave no name for was "Unknown Product", on a card whose Approve
 * changes a live price: its name is now fetched (GET /products/{id}).
 */

import { useState } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { configure, render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { RecommendationsList } from '@/components/features/pricing/RecommendationsList';
import { pricingKeys } from '@/lib/api/query-keys';
import type { PriceRecommendation, RecommendationStatus } from '@/types';
import { API, apiRecommendation, serveProductsById, serveRecommendations } from './recommendation-api';

// Up to 20 cards a page and several requests in a row: more than the default second on a busy machine.
configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

/** `count` recommendations of one status, each for its own product, newest first. */
function many(count: number, status: RecommendationStatus, prefix: string = status): PriceRecommendation[] {
  return Array.from({ length: count }, (_, index) =>
    apiRecommendation({ id: `${prefix}-${index + 1}`, product_id: `product-of-${prefix}-${index + 1}`, status })
  );
}

/** A name for the product of each of `recommendations`: "Mug <recommendation id>". */
function namesOf(recommendations: PriceRecommendation[]): Record<string, string> {
  return Object.fromEntries(recommendations.map((item) => [item.product_id, `Mug ${item.id}`]));
}

let stored: PriceRecommendation[];
let asked: URLSearchParams[];

/** The list as the pricing page shows it: the page holds the tab. */
function Queue({ names }: { names: Record<string, string> }) {
  const [status, setStatus] = useState<RecommendationStatus | 'all'>('pending');
  return (
    <RecommendationsList
      productNames={names}
      filterStatus={status}
      onFilterChange={setStatus}
      onApprove={vi.fn()}
    />
  );
}

function showQueue(names: Record<string, string> = {}): QueryClient {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <Queue names={names} />
    </QueryClientProvider>
  );
  return client;
}

const tab = (name: RegExp) => screen.getByRole('button', { name });
const productNames = () => screen.getAllByRole('heading', { level: 3 }).map((heading) => heading.textContent);
/** The pager's buttons are arrows without a name: previous, then next. */
const pager = () => {
  const [previous, next] = Array.from(screen.getByText(/^Page \d+ of \d+$/).parentElement!.querySelectorAll('button'));
  return { previous, next };
};

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  stored = [];
  asked = serveRecommendations(() => stored);
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('the status tabs ask the API', () => {
  it('shows a pending recommendation behind more than 50 newer ones', async () => {
    const oldest = apiRecommendation({ id: 'rec-old', product_id: 'product-old', status: 'pending' });
    stored = [...many(60, 'applied'), oldest];

    showQueue({ 'product-old': 'Walnut Desk' });

    expect(await screen.findByRole('heading', { name: 'Walnut Desk' })).toBeTruthy();
    expect(asked.at(-1)?.get('status')).toBe('pending');
  });

  it('reaches every pending recommendation, page by page, and counts them all', async () => {
    stored = many(45, 'pending');
    showQueue(namesOf(stored));

    expect(await screen.findByText('Page 1 of 3')).toBeTruthy();
    expect(tab(/^Pending/).textContent).toBe('Pending45');
    const seen = [...productNames()];

    fireEvent.click(pager().next);
    expect(await screen.findByText('Page 2 of 3')).toBeTruthy();
    seen.push(...productNames());

    fireEvent.click(pager().next);
    expect(await screen.findByText('Page 3 of 3')).toBeTruthy();
    seen.push(...productNames());

    expect(seen).toEqual(stored.map((item) => `Mug ${item.id}`));
  });

  it("starts another tab at that tab's first page", async () => {
    stored = [...many(25, 'pending'), ...many(25, 'applied')];
    showQueue(namesOf(stored));
    await screen.findByText('Page 1 of 2');
    fireEvent.click(pager().next);
    await screen.findByText('Page 2 of 2');

    fireEvent.click(tab(/^Applied/));

    expect(await screen.findByText('Mug applied-1')).toBeTruthy();
    expect(screen.getByText('Page 1 of 2')).toBeTruthy();
    expect(asked.at(-1)?.get('status')).toBe('applied');
    expect(asked.at(-1)?.get('page')).toBe('1');
  });

  it('starts a tab at its first page again when the merchant comes back to it', async () => {
    stored = [...many(25, 'pending'), ...many(1, 'applied')];
    showQueue(namesOf(stored));
    await screen.findByText('Page 1 of 2');
    fireEvent.click(pager().next);
    await screen.findByText('Page 2 of 2');
    fireEvent.click(tab(/^Applied/));
    await screen.findByText('Mug applied-1');

    fireEvent.click(tab(/^Pending/));

    expect(await screen.findByText('Page 1 of 2')).toBeTruthy();
    expect(screen.getByText('Mug pending-1')).toBeTruthy();
  });

  it('asks for every status on the All tab', async () => {
    stored = [...many(1, 'pending'), ...many(1, 'rejected')];
    showQueue(namesOf(stored));
    await screen.findByText('Mug pending-1');

    fireEvent.click(tab(/^All/));

    expect(await screen.findByText('Mug rejected-1')).toBeTruthy();
    expect(screen.getByText('Mug pending-1')).toBeTruthy();
    expect(asked.at(-1)?.has('status')).toBe(false);
  });

  it('goes back to the last page when the page shown is gone', async () => {
    stored = many(21, 'pending');
    const client = showQueue(namesOf(stored));
    await screen.findByText('Page 1 of 2');
    fireEvent.click(pager().next);
    await screen.findByText('Mug pending-21');

    // The only recommendation of page 2 is decided, and the list is asked again (use-pricing).
    stored = stored.slice(0, 20);
    void client.invalidateQueries({ queryKey: pricingKeys.recommendations() });

    expect(await screen.findByText('Mug pending-1')).toBeTruthy();
    expect(screen.queryByText(/No pending recommendations/)).toBeNull();
  });

  it('asks again before it leaves a page that only an earlier answer calls gone', async () => {
    stored = many(21, 'pending');
    const client = showQueue(namesOf(stored));
    // Page 2 as it was answered a moment ago, when the queue had one page.
    client.setQueryData(pricingKeys.recommendationsList({ status: 'pending', page: 2, page_size: 20 }), {
      items: [],
      total: 20,
      page: 2,
      page_size: 20,
      total_pages: 1,
    });
    await screen.findByText('Page 1 of 2');

    fireEvent.click(pager().next);

    expect(await screen.findByText('Mug pending-21')).toBeTruthy();
    expect(screen.getByText('Page 2 of 2')).toBeTruthy();
  });

  it('says so when a tab is empty', async () => {
    stored = many(3, 'applied');
    showQueue();

    expect(await screen.findByText('No pending recommendations. Your prices are up to date!')).toBeTruthy();
  });

  it('does not call a queue it could not load empty, and asks again on request', async () => {
    stored = many(1, 'pending');
    server.use(
      http.get(
        `${API}/api/v1/pricing/recommendations`,
        () => HttpResponse.json({ detail: 'Something went wrong' }, { status: 500 }),
        { once: true }
      )
    );
    showQueue(namesOf(stored));

    const retry = await screen.findByRole('button', { name: /try again/i });
    expect(screen.queryByText(/up to date/)).toBeNull();
    fireEvent.click(retry);

    expect(await screen.findByText('Mug pending-1')).toBeTruthy();
  });
});

describe("the merchant's own limits", () => {
  beforeEach(() => {
    server.use(
      http.get(`${API}/api/v1/pricing/settings`, () =>
        HttpResponse.json({
          auto_approve_enabled: true,
          auto_approve_min_confidence: '0.70',
          auto_approve_max_increase: '5.00',
          auto_approve_max_decrease: '10.00',
          require_approval_above_price: null,
        })
      )
    );
  });

  it("say that a product's Auto-Pricing is off, and lead to its switch", async () => {
    serveProductsById({ 'product-off': 'Walnut Desk (off)', 'product-on': 'Blue Mug' });
    stored = [
      apiRecommendation({ id: 'rec-1', product_id: 'product-off' }),
      apiRecommendation({ id: 'rec-2', product_id: 'product-on' }),
      apiRecommendation({ id: 'rec-3', product_id: 'product-named' }),
    ];
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <RecommendationsList
          productNames={{ 'product-named': 'Lamp' }}
          productAutoPricing={{ 'product-named': false }}
          filterStatus="pending"
        />
      </QueryClientProvider>
    );

    const links = await screen.findAllByRole('link', { name: 'Auto-Pricing is off for this product' });
    await waitFor(() =>
      expect(screen.getAllByRole('link').map((link) => link.getAttribute('href'))).toEqual([
        '/products/product-off',
        '/products/product-named',
      ])
    );
    expect(links.length).toBeGreaterThan(0);
  });

  it('say why a recommendation was not applied automatically (BUG-906)', async () => {
    stored = [
      apiRecommendation({ id: 'rec-1', product_id: 'product-a', confidence_score: '0.65' }),
      apiRecommendation({ id: 'rec-2', product_id: 'product-b', confidence_score: '0.72' }),
    ];
    showQueue({ 'product-a': 'Walnut Desk', 'product-b': 'Blue Mug' });

    expect(await screen.findAllByText('Confidence below your minimum for automatic changes (70%)')).toHaveLength(1);
  });
});

describe('the name of each product', () => {
  it('is fetched when the page has none for it, and is never "Unknown Product" meanwhile', async () => {
    stored = [apiRecommendation({ product_id: 'product-old' })];
    let answer = () => {};
    const held = new Promise<void>((resolve) => {
      answer = resolve;
    });
    server.use(
      http.get(`${API}/api/v1/products/product-old`, async () => {
        await held;
        return HttpResponse.json({ id: 'product-old', name: 'Walnut Desk', sku: 'DESK-9' });
      })
    );
    showQueue({ 'product-new': 'Blue Mug' });

    expect(await screen.findByRole('heading', { name: 'Loading product name...' })).toBeTruthy();
    expect(screen.queryByText('Unknown Product')).toBeNull();
    answer();

    expect(await screen.findByRole('heading', { name: 'Walnut Desk' })).toBeTruthy();
    expect(screen.getByText('SKU: DESK-9')).toBeTruthy();
  });

  it('is asked once for a product with several recommendations, and not for one the page named', async () => {
    const productsAsked = serveProductsById({ 'product-a': 'Walnut Desk', 'product-b': 'Blue Mug' });
    stored = [
      apiRecommendation({ id: 'rec-1', product_id: 'product-a' }),
      apiRecommendation({ id: 'rec-2', product_id: 'product-a' }),
      apiRecommendation({ id: 'rec-3', product_id: 'product-b' }),
    ];
    showQueue({ 'product-b': 'Blue Mug' });

    await waitFor(() => expect(productNames()).toEqual(['Walnut Desk', 'Walnut Desk', 'Blue Mug']));
    expect(productsAsked).toEqual(['product-a']);
  });

  it('says that it is not to be had when the product cannot be loaded', async () => {
    serveProductsById({});
    stored = [apiRecommendation({ product_id: 'product-gone' })];
    showQueue();

    expect(await screen.findByRole('heading', { name: 'Product name unavailable' })).toBeTruthy();
  });
});
