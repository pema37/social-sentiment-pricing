// frontend/components/features/products/__tests__/ProductForm.test.tsx

/**
 * What the product form refuses before it sends anything (BUG-1122): an emptied sentiment
 * multiplier and a name of blanks went out as null, which the API refuses. And what an edit sends:
 * only what was changed (BUG-675). And the product's cost (BUG-520): the API stored one, but no
 * screen asked for it, so the minimum margin had nothing to count on. The hooks are the real ones;
 * only the API is faked (msw).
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
  fireEvent.change(document.querySelector(`[name="${field}"]`) as HTMLInputElement, { target: { value } });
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
    expect(sent[0]).toEqual({ sentiment_multiplier: '0.3' });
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

  // The API refused them with a text that did not say which field it meant (BUG-675).
  it.each([
    ['description', 'x'.repeat(100_001), /^The description can have at most 100,000 characters\./, 'Blue', { description: 'Blue' }],
    [
      'image_url',
      `data:image/png;base64,${'A'.repeat(8_000)}`,
      /^The image URL can have at most 8,000 characters\. Use a link/,
      'https://shop.example/a.jpg',
      { image_url: 'https://shop.example/a.jpg' },
    ],
    [
      'keywords_string',
      'blue mug; '.repeat(30), // one keyword, without commas
      /^A keyword can have at most 255 characters\. Separate keywords with commas\.$/,
      'blue mug, red mug',
      { keywords: ['blue mug', 'red mug'] },
    ],
  ])('says under the %s that it is too long, until something else is typed', async (field, long, message, short, change) => {
    showForm(MUG);
    type(field, long);
    save();

    const input = document.querySelector(`[name="${field}"]`) as HTMLElement;
    expect((await screen.findByText(message)).compareDocumentPosition(input)).toBe(Node.DOCUMENT_POSITION_PRECEDING);
    expect(sent).toEqual([]);

    type(field, short);
    expect(screen.queryByText(message)).toBeNull();
    save();
    await waitFor(() => expect(sent).toEqual([change]));
  });

  // Every save sent them, so such a product could not even get a new price (BUG-675).
  it('leaves the texts alone that are stored and longer than the API takes today', async () => {
    showForm({
      ...MUG,
      description: 'x'.repeat(100_001),
      image_url: 'x'.repeat(8_001),
      keywords: ['mug, blue', 'x'.repeat(256)], // shown as three
    });
    type('base_price', '25');
    save();

    await waitFor(() => expect(sent).toEqual([{ base_price: '25' }]));
  });

  // A save that failed can be stored all the same: the old name, typed again, would not be sent.
  it('sends what a failed save had sent once more, also when it was put back', async () => {
    server.use(
      http.patch(`${API}/api/v1/products/p-1`, async ({ request }) => {
        sent.push((await request.json()) as Record<string, unknown>);
        return new HttpResponse(null, { status: 504 });
      }, { once: true })
    );
    showForm(MUG);
    type('name', 'Red Mug');
    save();
    await waitFor(() => expect(sent).toEqual([{ name: 'Red Mug' }]));
    await waitFor(() => expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Save Changes' }).disabled).toBe(false));

    type('name', 'Blue Mug');
    save();
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1]).toEqual({ name: 'Blue Mug' });
  });

  it('takes a cost, says what it is for, and does without one', async () => {
    showForm();
    expect(screen.getByLabelText<HTMLInputElement>('Cost').name).toBe('cost');
    expect(screen.getByText(/noted in your store.*never sent to your store or to an AI.*your minimum margin/)).toBeTruthy();

    type('name', 'Red Mug');
    type('base_price', '40');
    save();
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).not.toHaveProperty('cost');

    type('cost', '12.50');
    save();
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1]).toMatchObject({ base_price: '40', cost: '12.50' });
  });

  it('shows the stored cost, and clears it when the field is emptied', async () => {
    showForm({ ...MUG, cost: 12.5 });
    expect(screen.getByLabelText<HTMLInputElement>('Cost').value).toBe('12.5');

    type('cost', '');
    save();

    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({ cost: null });
  });

  // It put the generated search phrases in the place of the keywords, which are what Reddit is searched for (BUG-737).
  it('takes over a generated description, and leaves the keywords alone', async () => {
    server.use(
      http.post(`${API}/api/v1/products/p-1/generate-description`, () =>
        HttpResponse.json({
          description: 'A mug for every morning.',
          seo_title: 'Blue Mug',
          meta_description: 'Buy the Blue Mug.',
          suggested_keywords: ['buy blue mug online'],
        })
      )
    );
    showForm({ ...MUG, keywords: ['blue mug'] });
    fireEvent.click(screen.getByRole('button', { name: 'AI Generate' }));
    fireEvent.click(screen.getByRole('button', { name: 'Generate' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Apply Description' }));
    expect(await screen.findByText('In the form, not saved yet')).toBeTruthy(); // the dialog, until "Save Changes"
    expect(screen.queryByText(/Applied/)).toBeNull();
    save();

    await waitFor(() => expect(sent).toEqual([{ description: 'A mug for every morning.' }]));
  });

  it('refuses a cost below 0', async () => {
    showForm(MUG);
    type('cost', '-1');
    save();

    expect(await screen.findByText('Must be a positive number')).toBeTruthy();
    expect(sent).toEqual([]);
  });
});
