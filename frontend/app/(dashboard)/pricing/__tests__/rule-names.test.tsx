/**
 * The names on the cards of the rules page, 2026-12-24. A rule keeps the ids of deleted products and of
 * a deleted competitor. With none left at all, the page took the empty list for one not loaded yet, and
 * showed the first letters of the id.
 */
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { afterEach, beforeEach, expect, it, vi } from 'vitest';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn(), back: vi.fn() }) }));

import RulesPage from '@/app/(dashboard)/pricing/rules/page';
import { api } from '@/lib/api/client';
import { competitorKeys, productKeys } from '@/lib/api/query-keys';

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
  vi.spyOn(api, 'patch').mockResolvedValue(rule);
  vi.spyOn(api, 'delete').mockResolvedValue(undefined);
  vi.stubGlobal('confirm', () => true);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <RulesPage />
    </QueryClientProvider>
  );
  return client;
}

/** The last one of this name: the filters above the cards have an "Active" too. */
const press = (button: string) => fireEvent.click(screen.getAllByRole('button', { name: button }).at(-1)!);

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
  press(button);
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

// A switch and a deletion loaded only the rules, too.
it.each([
  ['switched', 'Active'],
  ['deleted', 'Delete rule'],
])('loads old names again when a rule is %s', async (_done, button) => {
  names = Promise.resolve(page([]));
  const client = show();
  await screen.findByText('1 deleted product', {}, PATIENTLY);
  // A minute goes by. The library tells the page with a timer.
  await act(async () => {
    for (const key of [productKeys.list('all'), competitorKeys.list('all')]) {
      client.setQueryData(key, (loaded: unknown) => loaded, { updatedAt: Date.now() - 60_000 });
    }
    await new Promise((done) => setTimeout(done, 20));
  });
  await findsTheNewNames(button);
}, 60_000);

it('does not load all names again with every switch', async () => {
  names = Promise.resolve(page([]));
  show();
  await screen.findByText('1 deleted product', {}, PATIENTLY);
  const loads = (list: string) => vi.mocked(api.get).mock.calls.filter(([url]) => url.includes(list)).length;
  press('Active');
  await waitFor(() => expect(loads('/pricing/rules')).toBe(2), PATIENTLY);
  expect([loads('/products'), loads('/competitors')]).toEqual([1, 1]);
}, 60_000);

const MISSING_NAMES = /^Could not load .+ names\. Rules may show truncated IDs/;
const OUT_OF_DATE = 'Could not load everything again. This list may be out of date.';

it('says that the names are missing when they could not be loaded', async () => {
  names = Promise.reject(new Error('unreachable'));
  show();
  const text = 'Could not load competitor and product names. Rules may show truncated IDs instead of names.';
  expect(await screen.findByText(text, {}, PATIENTLY)).toBeTruthy();
  expect(screen.queryByText(OUT_OF_DATE)).toBeNull();
}, 60_000);

// It said that the names were missing, which were all there, and nothing of the rules.
it('says after a failed refresh that the list may be out of date', async () => {
  names = Promise.resolve(page([{ id: 'product-1', name: 'Blue Mug' }, { id: 'competitor-1', name: 'Rival' }]));
  const client = show();
  await screen.findByText('Blue Mug', {}, PATIENTLY);
  rules = Promise.reject(new Error('unreachable'));
  press('Refresh');
  expect(await screen.findByText(OUT_OF_DATE, {}, PATIENTLY)).toBeTruthy();

  rules = Promise.resolve(page([rule]));
  names = Promise.reject(new Error('unreachable'));
  press('Refresh');
  const failed = (key: readonly unknown[]) => client.getQueryState(key)?.status === 'error';
  await waitFor(() => expect([productKeys.list('all'), competitorKeys.list('all')].map(failed)).toEqual([true, true]), PATIENTLY);
  expect(screen.getByText(OUT_OF_DATE)).toBeTruthy();
  expect(screen.queryByText(MISSING_NAMES)).toBeNull();
  expect(screen.getByText('Blue Mug')).toBeTruthy();

  names = Promise.resolve(page([{ id: 'product-1', name: 'Blue Mug' }, { id: 'competitor-1', name: 'Rival' }]));
  press('Refresh');
  await waitFor(() => expect(screen.queryByText(OUT_OF_DATE)).toBeNull(), PATIENTLY);
}, 90_000);
