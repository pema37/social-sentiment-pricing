/**
 * The two edit pages: a reload in the background that fails leaves the form as it is, with what the
 * merchant is typing. React Query then says "error" and still has the data; the pages put their error
 * screen in place of the form. The page that copies a rule had none: it showed an empty form.
 */
import { act, configure, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactElement } from 'react';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() }, Toaster: () => null }));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
  useParams: () => ({ id: 'one-1' }),
  useSearchParams: () => new URLSearchParams('duplicate=one-1'),
}));

import EditRulePage from '@/app/(dashboard)/pricing/rules/[id]/page';
import NewRulePage from '@/app/(dashboard)/pricing/rules/new/page';
import EditProductPage from '@/app/(dashboard)/products/[id]/edit/page';
import { api } from '@/lib/api/client';

configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

const CREATED = '2026-12-10T10:00:00Z';
const rule = {
  id: 'one-1',
  name: 'Weekend rise',
  is_active: true,
  priority: 10,
  rule_type: 'sentiment_threshold',
  applies_to_all_products: true,
  sentiment_threshold: '0.7',
  sentiment_direction: 'above',
  action: 'increase_percent',
  action_value: '5',
  cooldown_hours: 24,
  times_triggered: 0,
  created_at: CREATED,
  updated_at: CREATED,
};
const product = {
  id: 'one-1',
  name: 'Blue Mug',
  sku: 'B-1',
  base_price: '20.00',
  current_price: '20.00',
  is_active: true,
  keywords: [],
  platforms_linked: [],
  created_at: CREATED,
  updated_at: CREATED,
};

let answers: boolean;

beforeEach(() => {
  answers = true;
  window.scrollTo = vi.fn() as never;
  vi.spyOn(console, 'error').mockImplementation(() => {});
  vi.spyOn(api, 'get').mockImplementation(async <T,>(url: string) => {
    if (!answers) throw new Error('Failed to fetch');
    if (url.endsWith('/rules/one-1')) return rule as T;
    if (url.endsWith('/products/one-1')) return product as T;
    return { items: [], total: 0, page: 1, page_size: 100, total_pages: 1 } as T;
  });
});

afterEach(() => {
  vi.restoreAllMocks();
});

/** Draws the page, and gives back what reloads all of its data once the API no longer answers. */
function show(view: ReactElement) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}>{view}</QueryClientProvider>);
  return async () => {
    answers = false;
    await act(() => client.invalidateQueries());
    await waitFor(() => expect(client.getQueryCache().getAll().some(({ state }) => state.status === 'error')).toBe(true));
  };
}

it.each([
  ['a rule', <EditRulePage key="1" />, 'Weekend rise'],
  ['a product', <EditProductPage key="2" />, 'Blue Mug'],
  ['a copy of a rule', <NewRulePage key="3" />, 'Weekend rise (Copy)'],
])('the form of %s keeps what is being typed when a reload fails', async (_name, view, name) => {
  const reload = show(view);
  fireEvent.change(await screen.findByDisplayValue(name), { target: { value: 'A new name' } });

  await reload();

  expect(screen.getByDisplayValue('A new name')).toBeTruthy();
});

it.each([
  ['a rule', <EditRulePage key="1" />, 'Error Loading Rule'],
  ['a product', <EditProductPage key="2" />, /Failed to fetch|Product not found/],
  ['a copy of a rule', <NewRulePage key="3" />, 'Error Loading Rule'],
])('the page of %s that never got its data says so', async (_name, view, text) => {
  answers = false;
  show(view);

  expect(await screen.findByText(text)).toBeTruthy();
  expect(document.querySelector('form')).toBeNull();
});
