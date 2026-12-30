/**
 * The names on the cards of the rules page, 2026-12-24. A rule keeps the ids of deleted products and of
 * a deleted competitor. With none left at all, the page took the empty list for one not loaded yet, and
 * showed the first letters of the id.
 */
import { fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn(), back: vi.fn() }) }));

import RulesPage from '@/app/(dashboard)/pricing/rules/page';
import { api } from '@/lib/api/client';

/** A machine that runs many tests at once draws this page slowly. */
const PATIENTLY = { timeout: 15_000 };

const rule = {
  id: 'rule-1',
  name: 'Follow Rival',
  is_active: true,
  priority: 10,
  rule_type: 'competitor_relative',
  competitor_id: 'competitor-1',
  price_position: null,
  applies_to_all_products: false,
  applies_to_products: ['product-1'],
  action: 'match_competitor',
  action_value: '0.00',
  cooldown_hours: 24,
};

const page = (items: object[]) => ({ items, total: items.length, page: 1, page_size: 100, total_pages: 1 });

/** The answers for the rules, and for the products and the competitors. */
let rules: Promise<unknown>;
let names: Promise<unknown>;

beforeEach(() => {
  rules = Promise.resolve(page([rule]));
  vi.spyOn(api, 'get').mockImplementation(async <T,>(url: string) => (await (url.includes('rules') ? rules : names)) as T);
});

afterEach(() => {
  vi.restoreAllMocks();
});

const show = () =>
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <RulesPage />
    </QueryClientProvider>
  );

it('says that they were deleted, also when no product and no competitor is left', async () => {
  names = Promise.resolve(page([]));
  show();
  expect(await screen.findByText('Its competitor was deleted: never acts', {}, PATIENTLY)).toBeTruthy();
  expect(await screen.findByText('1 deleted product', {}, PATIENTLY)).toBeTruthy();
}, 30_000);

it('does not say so before the names are there', async () => {
  names = new Promise(() => {});
  show();
  expect(await screen.findByText('Competitor: competit…', {}, PATIENTLY)).toBeTruthy();
  expect(screen.getByText('product-…')).toBeTruthy();
}, 30_000);

/** A product and a competitor are added elsewhere, and the button is pressed. */
async function findsTheNewNames(button: string) {
  names = Promise.resolve(page([{ id: 'product-1', name: 'New Mug' }, { id: 'competitor-1', name: 'New Rival' }]));
  fireEvent.click(screen.getByRole('button', { name: button }));
  expect(await screen.findByText('New Mug', {}, PATIENTLY)).toBeTruthy();
  expect(await screen.findByText('Competitor: New Rival', {}, PATIENTLY)).toBeTruthy();
}

// Both buttons loaded only the rules: a rule made elsewhere for a new product was shown with "1 deleted product".
it('loads the names again with Refresh', async () => {
  names = Promise.resolve(page([]));
  show();
  await screen.findByText('1 deleted product', {}, PATIENTLY);
  await findsTheNewNames('Refresh');
}, 60_000);

it('loads the names again with Try Again, when the rules could not be loaded', async () => {
  names = Promise.resolve(page([]));
  rules = Promise.reject(new Error('unreachable'));
  show();
  await screen.findByText('Error Loading Rules', {}, PATIENTLY);
  rules = Promise.resolve(page([rule]));
  await findsTheNewNames('Try Again');
}, 60_000);
