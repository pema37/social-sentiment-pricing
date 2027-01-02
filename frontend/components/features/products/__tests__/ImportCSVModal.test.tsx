// frontend/components/features/products/__tests__/ImportCSVModal.test.tsx
//
// BUG-624 and BUG-627: the import window over a mocked API client. It read "29,99" as 2999 and could
// not import any product of a Shopify export; the reading itself is tested in
// lib/domain/__tests__/product-csv.test.ts.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

const mockApi = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  put: vi.fn(),
  patch: vi.fn(),
  delete: vi.fn(),
}));

vi.mock('@/lib/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/client')>()),
  api: mockApi,
}));

vi.mock('@/lib/hooks/use-toast', () => ({
  toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() },
}));

import { ImportCSVModal } from '@/components/features/products/ImportCSVModal';

function renderModal() {
  const onSuccess = vi.fn();
  const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <ImportCSVModal isOpen onClose={vi.fn()} onSuccess={onSuccess} />
    </QueryClientProvider>
  );
  return { onSuccess };
}

function choose(name: string, content: BlobPart) {
  const input = document.querySelector('input[type="file"]') as HTMLInputElement;
  fireEvent.change(input, { target: { files: [new File([content], name)] } });
}

describe('ImportCSVModal', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockApi.get.mockResolvedValue({ integrations: [], total: 0 }); // the stores, for the currency
    mockApi.post.mockResolvedValue({ created: 2, updated: 0, skipped: 0, failed: 0, errors: [] });
  });

  it('imports the products of a Shopify export, once each, at their price', async () => {
    const { onSuccess } = renderModal();
    choose(
      'products_export.csv',
      [
        'Handle,Title,Body (HTML),Type,Variant SKU,Variant Price,Image Src',
        'tee,Classic Tee,"<p>Soft.</p>\n<p>Warm.</p>",T-Shirts,TEE-S,29.99,https://cdn.shopify.com/tee.jpg',
        'tee,,,,TEE-M,31.99,',
        'mug,Mug,,Kitchen,MUG-1,9.50,',
      ].join('\n')
    );

    expect(await screen.findByText('2 products ready to import')).toBeTruthy();
    expect(screen.getByText(/1 row holds further variants or images/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Import 2 Products' }));

    await waitFor(() => expect(onSuccess).toHaveBeenCalled());
    expect(mockApi.post).toHaveBeenCalledWith('/api/v1/products/import', {
      products: [
        {
          name: 'Classic Tee',
          sku: 'TEE-S',
          base_price: 29.99,
          description: '<p>Soft.</p>\n<p>Warm.</p>',
          category: 'T-Shirts',
          image_url: 'https://cdn.shopify.com/tee.jpg',
        },
        { name: 'Mug', sku: 'MUG-1', base_price: 9.5, description: undefined, category: 'Kitchen', image_url: undefined },
      ],
    });
  });

  it("sends a European spreadsheet's prices as they are, not 100 times as much", async () => {
    renderModal();
    // Excel's "CSV (semicolon delimited)": Windows-1252, ";" and a decimal comma
    choose('Produkte.CSV', Uint8Array.from('Name;Price\nGröße M;29,99 \u0080\nSofa;1.299,00', (c) => c.charCodeAt(0)));

    expect(await screen.findByText('2 products ready to import')).toBeTruthy();
    expect(screen.getByText('Größe M')).toBeTruthy();
    expect(screen.getByText('$29.99')).toBeTruthy();
    expect(screen.getByText('$1,299.00')).toBeTruthy();
  });

  it('shows and sends the cost of a product', async () => {
    renderModal();
    choose('list.csv', 'name,price,cost\nChair,49.99,20.5\nLamp,19.99,');

    expect(await screen.findByRole('columnheader', { name: 'Cost' })).toBeTruthy();
    expect(screen.getByText('$20.50')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Import 2 Products' }));

    await waitFor(() => expect(mockApi.post).toHaveBeenCalled());
    const [, { products }] = mockApi.post.mock.calls[0];
    expect(products.map((product: { cost?: number }) => product.cost)).toEqual([20.5, undefined]);
  });

  it('shows no column for a cost that the file does not have', async () => {
    renderModal();
    expect(screen.getByText(/^name, sku, price\/regular_price, cost,/)).toBeTruthy();
    choose('list.csv', 'name,price\nChair,49.99');

    expect(await screen.findByRole('columnheader', { name: 'Price' })).toBeTruthy();
    expect(screen.queryByRole('columnheader', { name: 'Cost' })).toBeNull();
  });

  it('says which column is missing instead of skipping every row', async () => {
    renderModal();
    choose('export.csv', 'Artikelnummer;Name;Regulärer Preis\nS-1;Sofa;29,99');

    expect(
      await screen.findByText(/The file has no "price" column\. Rename the one that holds your products' prices to "price"/)
    ).toBeTruthy();
    expect(screen.getByText('0 products ready to import')).toBeTruthy();
    expect(screen.queryByRole('button', { name: /^Import/ })).toBeNull();
  });

  it('says why a row is left out', async () => {
    renderModal();
    choose('list.csv', 'name,price\nChair,49.99\nLamp,1.299');

    expect(await screen.findByText('1 row skipped')).toBeTruthy();
    expect(screen.getByText(/Row 3: The price "1.299" of "Lamp" can be read in two ways/)).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Import 1 Product' })).toBeTruthy();
  });

  it('says so when the file is not a CSV file', async () => {
    renderModal();
    choose('products.xlsx', 'PK');

    expect((await screen.findByRole('alert')).textContent).toBe(
      '"products.xlsx" is not a CSV file. Save your list as CSV and choose that file.'
    );
    expect(mockApi.post).not.toHaveBeenCalled();
  });
});
