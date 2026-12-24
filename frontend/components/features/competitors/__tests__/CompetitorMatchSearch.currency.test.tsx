// frontend/components/features/competitors/__tests__/CompetitorMatchSearch.currency.test.tsx
//
// The search for competitors compared every price it found with the merchant's: 30 euros beside 50
// Canadian dollars were "40.0% lower". The search names the merchant's product now, and the answer
// says that product's currency (BUG-625).

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import type { CompetitorSearchResponse, MatchedProduct } from '@/types';

import { CompetitorMatchSearch } from '../CompetitorMatchSearch';

const MATCH = `${process.env.NEXT_PUBLIC_API_URL ?? 'http://localhost:8000'}/api/v1/competitors/match`;
const NOT_COMPARED = /^Not compared with your price/;

let sent: unknown;

function found(currency: string, price: string | null = '30.00'): MatchedProduct {
  return {
    title: `Mug in ${currency || 'no currency'}`,
    url: `https://shop.example/${currency}`,
    price,
    currency,
    merchant: 'Shop',
    merchant_domain: 'shop.example',
    image_url: null,
    rating: null,
    reviews_count: null,
    confidence_score: 0.9,
    confidence_percent: 90,
    source: 'duckduckgo',
    in_stock: true,
  };
}

async function search(ourCurrency: string | null | undefined, products: MatchedProduct[], productId?: string) {
  const answer: CompetitorSearchResponse = {
    success: true,
    status: 'success',
    query_used: 'Mug',
    total_found: products.length,
    products,
    providers_used: ['duckduckgo'],
    providers_failed: [],
    search_time_ms: 5,
    cached: false,
    our_currency: ourCurrency,
  };
  server.use(
    http.post(`${MATCH}/search`, async ({ request }) => {
      sent = await request.json();
      return HttpResponse.json(answer);
    })
  );
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <CompetitorMatchSearch productId={productId} initialProductName="Mug" initialPrice={50} />
    </QueryClientProvider>
  );
  fireEvent.click(screen.getByRole('button', { name: /Find Competitors/ }));
  await screen.findByText(products[0].title);
}

beforeEach(() => {
  sent = undefined;
  server.use(
    http.get(`${MATCH}/providers`, () => HttpResponse.json({ providers: [], available_count: 0, total_count: 0 }))
  );
});

describe('CompetitorMatchSearch and currencies (BUG-625)', () => {
  it('compares only what can be compared', async () => {
    await search('CAD', [found('EUR'), found('CAD'), found(''), found('GBP', null)], 'prod-1');

    expect(sent).toEqual({ product_id: 'prod-1', product_name: 'Mug', our_price: '50', max_results: 10 });
    screen.getByText('€30.00');
    screen.getByText('CA$30.00');
    screen.getByText('30.00');
    expect(screen.getAllByText('40.0% lower')).toHaveLength(2);
    // Said once: the one in pounds has no price
    expect(screen.getAllByText(NOT_COMPARED).map((note) => note.textContent)).toEqual([
      'Not compared with your price: your store sells in CAD.',
    ]);
  });

  it.each([null, undefined])('compares as before while the store has not said its currency (%s)', async (unknown) => {
    await search(unknown, [found('EUR')]);

    expect(sent).toEqual({ product_name: 'Mug', our_price: '50', max_results: 10 });
    screen.getByText('40.0% lower');
    expect(screen.queryByText(NOT_COMPARED)).toBeNull();
  });
});
