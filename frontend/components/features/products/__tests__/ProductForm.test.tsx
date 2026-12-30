// frontend/components/features/products/__tests__/ProductForm.test.tsx

/**
 * What the product form refuses before it sends anything (BUG-1122): an emptied sentiment
 * multiplier and a name of blanks went out as null, which the API refuses. The hooks are the real
 * ones; only the API is faked (msw).
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { ProductForm } from '@/components/features/products/ProductForm';
import type { Product } from '@/types';

const API = 'http://localhost:8000';

const MUG: Product = {
  id: 'p-1',
  user_id: 'u-1',
  name: 'Blue Mug',
  sku: 'MUG-1',
  is_active: true,
  base_price: 20,
  current_price: 20,
  sentiment_multiplier: 0.5,
  auto_pricing_enabled: false,
  keywords: [],
  created_at: '2026-12-01T10:00:00Z',
  updated_at: '2026-12-01T10:00:00Z',
};

/** The bodies sent, new product and change alike. */
let sent: Record<string, unknown>[];

function showForm(product?: Product) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <ProductForm product={product} />
    </QueryClientProvider>
  );
}

function type(field: string, value: string) {
  fireEvent.change(document.querySelector(`input[name="${field}"]`) as HTMLInputElement, { target: { value } });
}

/** Not a click on the button: happy-dom takes a price of 20 for no multiple of 0.01, and submits nothing. */
function save() {
  fireEvent.submit(document.querySelector('form') as HTMLFormElement);
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  sent = [];
  const record = async ({ request }: { request: Request }) => {
    sent.push((await request.json()) as Record<string, unknown>);
    return HttpResponse.json(MUG);
  };
  server.use(
    http.get(`${API}/api/v1/products`, () =>
      HttpResponse.json({ items: [MUG], total: 1, page: 1, page_size: 100, total_pages: 1 })
    ),
    http.post(`${API}/api/v1/products`, record),
    http.patch(`${API}/api/v1/products/p-1`, record)
  );
});

afterEach(() => {
  vi.unstubAllEnvs();
});

const NO_MULTIPLIER = 'Enter a number from 0 to 1';

describe('ProductForm', () => {
  it('asks for the sentiment multiplier when it was emptied, and saves the one typed then', async () => {
    showForm(MUG);
    type('sentiment_multiplier', '');
    save();

    expect(await screen.findByText(NO_MULTIPLIER)).toBeTruthy();
    expect(sent).toEqual([]);

    type('sentiment_multiplier', '0.3');
    expect(screen.queryByText(NO_MULTIPLIER)).toBeNull();
    save();

    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({ name: 'Blue Mug', sentiment_multiplier: '0.3' });
  });

  it('asks for it for a new product too: the API would take 0.2, not the 0.1 that the form names', async () => {
    showForm();
    type('name', 'Red Mug');
    type('base_price', '10');
    type('sentiment_multiplier', '');
    save();

    expect(await screen.findByText(NO_MULTIPLIER)).toBeTruthy();
    expect(sent).toEqual([]);
  });

  it('refuses a name of blanks', async () => {
    showForm(MUG);
    type('name', '   ');
    save();

    expect(await screen.findByText('Product name is required')).toBeTruthy();
    expect(sent).toEqual([]);
  });
});
