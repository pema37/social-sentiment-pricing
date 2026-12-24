// frontend/app/(dashboard)/competitors/match/__tests__/page.test.tsx
//
// BUG-101: the competitor match page loads the product named by ?productId= to pre-fill the
// search. Without a product id it must not ask for one: an empty id would request
// GET /api/v1/products/, which the backend answers 404 (the list is GET /api/v1/products and
// redirect_slashes is off), and a null one GET /api/v1/products/null. The page passes the id
// (null when absent, '' for "?productId=") straight to useProduct, which does not fetch
// without one (enabled: !!id).
//
// Every request is answered by msw and recorded. The search panel is a stub (it has requests of
// its own), so the only request left is the page's own: the product.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, act, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server, fakeProduct } from '@/lib/testing';

const mocks = vi.hoisted(() => ({ search: '' }));

vi.mock('next/navigation', () => ({
  useSearchParams: () => new URLSearchParams(mocks.search),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() }),
  usePathname: () => '/competitors/match',
}));

// Like the real panel, the stub takes its first name only: rendered before the product had
// arrived, the search stayed empty although the page says it was filled in.
vi.mock('@/components/features/competitors', async () => {
  const { useState } = await import('react');
  return {
    CompetitorMatchSearch: ({ initialProductName, productId }: { initialProductName?: string; productId?: string }) => {
      const [name] = useState(initialProductName);
      return (
        <div data-testid="match-search" data-product={productId}>
          {name}
        </div>
      );
    },
  };
});

import CompetitorMatchPage from '@/app/(dashboard)/competitors/match/page';

const API = process.env.NEXT_PUBLIC_API_URL ?? 'http://localhost:8000';
const PRODUCT_ID = '6b0c2f4e-1a2b-4c3d-8e9f-0a1b2c3d4e5f';
const PRODUCT_URL = `${API}/api/v1/products/${PRODUCT_ID}`;

type Seen = { method: string; url: string };
let requests: Seen[];

function answerProduct(response: (id: string) => Response) {
  server.use(
    http.get(`${API}/api/v1/products/:id`, ({ request, params }) => {
      requests.push({ method: request.method, url: request.url });
      return response(String(params.id));
    })
  );
}

function renderPage(search: string) {
  mocks.search = search;
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <CompetitorMatchPage />
    </QueryClientProvider>
  );
}

/** Gives a request the page would start time to reach msw. */
async function settle() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 50));
  });
}

beforeEach(() => {
  requests = [];
  // Registered first, so the handlers a test adds take precedence over it.
  server.use(
    http.all('*', ({ request }) => {
      requests.push({ method: request.method, url: request.url });
      return HttpResponse.error();
    })
  );
  answerProduct((id) => HttpResponse.json(fakeProduct({ id, name: 'Blue Mug' })));
});

describe('CompetitorMatchPage without a product', () => {
  it('sends no request when ?productId= is missing', async () => {
    renderPage('');

    expect(screen.getByText('No Product Selected')).toBeTruthy();
    await settle();
    expect(requests).toEqual([]);
  });

  it('sends no request when ?productId= is empty', async () => {
    renderPage('productId=');

    expect(screen.getByText('No Product Selected')).toBeTruthy();
    await settle();
    expect(requests).toEqual([]);
  });
});

describe('CompetitorMatchPage with a product', () => {
  it('loads that product once and pre-fills the search with its name', async () => {
    renderPage(`productId=${PRODUCT_ID}`);

    await waitFor(() => expect(screen.getByTestId('match-search').textContent).toBe('Blue Mug'));
    expect(screen.getByTestId('match-search').dataset.product).toBe(PRODUCT_ID);
    expect(screen.queryByText('No Product Selected')).toBeNull();
    await settle();
    expect(requests).toEqual([{ method: 'GET', url: PRODUCT_URL }]);
  });

  it('still shows the search, without a name, when the product cannot be loaded', async () => {
    answerProduct(() => HttpResponse.json({ detail: 'Product not found' }, { status: 404 }));
    renderPage(`productId=${PRODUCT_ID}`);

    await waitFor(() => expect(requests).toEqual([{ method: 'GET', url: PRODUCT_URL }]));
    await settle();
    expect(screen.getByTestId('match-search').textContent).toBe('');
    expect(screen.queryByText(/Finding competitors for/)).toBeNull();
    expect(requests).toEqual([{ method: 'GET', url: PRODUCT_URL }]);
  });
});
