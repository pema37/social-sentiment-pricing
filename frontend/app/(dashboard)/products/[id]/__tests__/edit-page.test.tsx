/**
 * The edit page of a product opens its form with the product as it is now (BUG-675). The form takes its
 * values once, and a save sends what differs from them. The page took the copy that the product's page had
 * left in the cache: with auto-pricing switched on in the list since, the form showed "off", and a save of
 * another field left it on.
 */
import { act, configure, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { onlineManager, QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() }, Toaster: () => null }));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
  useParams: () => ({ id: 'one-1' }),
}));

import EditProductPage from '@/app/(dashboard)/products/[id]/edit/page';
import { api } from '@/lib/api/client';
import { productKeys } from '@/lib/api/query-keys';

configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

const CREATED = '2026-12-10T10:00:00Z';
const COPY = {
  id: 'one-1',
  user_id: 'user-1',
  name: 'Blue Mug',
  sku: 'B-1',
  base_price: '20.00',
  current_price: '20.00',
  is_active: true,
  auto_pricing_enabled: false,
  keywords: [],
  platforms_linked: [],
  created_at: CREATED,
  updated_at: CREATED,
};

let stored: Record<string, unknown>;
let answers: boolean;
let sent: unknown[];
let client: QueryClient;

beforeEach(() => {
  stored = { ...COPY };
  answers = true;
  sent = [];
  // The cache as in app/providers.tsx, with what the product's page has left in it
  client = new QueryClient({ defaultOptions: { queries: { staleTime: 60_000, retry: false } } });
  client.setQueryData(productKeys.detail('one-1'), COPY);
  window.scrollTo = vi.fn() as never;
  vi.spyOn(console, 'error').mockImplementation(() => {});
  vi.spyOn(api, 'get').mockImplementation(async <T,>(url: string) => {
    if (!url.endsWith('/products/one-1')) return { items: [], total: 0, page: 1, page_size: 100, total_pages: 1 } as T;
    if (!answers) throw new Error('Failed to fetch');
    return { ...stored } as T;
  });
  vi.spyOn(api, 'patch').mockImplementation(async <T,>(_url: string, body?: unknown) => {
    sent.push(body);
    stored = { ...stored, ...(body as object) };
    return { ...stored } as T;
  });
});

afterEach(() => {
  vi.restoreAllMocks();
});

const show = () =>
  render(
    <QueryClientProvider client={client}>
      <EditProductPage />
    </QueryClientProvider>,
  );
const field = (name: string) => document.querySelector(`[name="${name}"]`) as HTMLInputElement;
const type = (name: string, value: string) => fireEvent.change(field(name), { target: { value } });
const form = () => document.querySelector('form') as HTMLFormElement;
const autoPricing = () =>
  screen.getByText('Automatically adjust prices based on sentiment').closest('.flex')?.querySelector('button') as HTMLButtonElement;

it('shows what was changed since, and a save sends what the merchant changes', async () => {
  stored = { ...stored, auto_pricing_enabled: true, max_price: '30.00' };
  show();

  expect(form()).toBeNull(); // not with the copy, not even for a moment
  await screen.findByDisplayValue('Blue Mug');
  expect(autoPricing().className).toContain('bg-green');
  expect(field('max_price').value).toBe('30.00');

  fireEvent.click(autoPricing());
  type('base_price', '21');
  fireEvent.submit(form());

  await waitFor(() => expect(sent).toEqual([{ auto_pricing_enabled: false, base_price: '21' }]));
});

it('opened again right after a save, shows what was saved', async () => {
  const page = show();
  await screen.findByDisplayValue('Blue Mug');
  type('base_price', '21');
  fireEvent.submit(form());
  await waitFor(() => expect(sent).toHaveLength(1));
  page.unmount();

  show();

  await screen.findByDisplayValue('Blue Mug');
  expect(field('base_price').value).toBe('21');
});

it('opens when nothing was changed since', async () => {
  show();

  expect(await screen.findByDisplayValue('Blue Mug')).toBeTruthy();
});

it('says that it waits for the connection, and opens once that is back', async () => {
  act(() => onlineManager.setOnline(false));
  try {
    show();

    expect((await screen.findByRole('status')).textContent).toContain('You are offline.');
    expect(form()).toBeNull();
  } finally {
    act(() => onlineManager.setOnline(true));
  }

  expect(await screen.findByDisplayValue('Blue Mug')).toBeTruthy();
  expect(screen.queryByRole('status')).toBeNull();
});

it('says so when the product cannot be loaded, instead of showing the copy', async () => {
  answers = false;
  show();

  expect(await screen.findByText('Failed to fetch')).toBeTruthy();
  expect(form()).toBeNull();

  answers = true;
  stored = { ...stored, name: 'Red Mug' };
  fireEvent.click(screen.getByRole('button', { name: 'Try Again' }));

  expect(await screen.findByDisplayValue('Red Mug')).toBeTruthy();
});

it('stays open, with what is being typed, when a later reload fails', async () => {
  show();
  await screen.findByDisplayValue('Blue Mug');
  type('name', 'A new name');

  answers = false;
  await act(() => client.invalidateQueries({ queryKey: productKeys.detail('one-1') }));

  expect(client.getQueryState(productKeys.detail('one-1'))?.status).toBe('error');
  expect(screen.getByDisplayValue('A new name')).toBeTruthy();
});
