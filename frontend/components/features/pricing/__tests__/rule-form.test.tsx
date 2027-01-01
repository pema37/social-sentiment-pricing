// The pricing rule form and card on the screen, 2026-12-24.
// What the form sends and refuses, case by case: lib/domain/__tests__/pricing-rule-form.test.ts

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, configure, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { delay, http, HttpResponse } from 'msw';
import { RuleCard } from '@/components/features/pricing/RuleCard';
import { RuleForm } from '@/components/features/pricing/RuleForm';
import { RulesList } from '@/components/features/pricing/RulesList';
import { server } from '@/lib/testing';
import type { PricingRule } from '@/types';
import { API } from './recommendation-api';

configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

/** As the API answers for a rule with nothing but its defaults: Decimals as text. */
const RULE: PricingRule = {
  id: 'rule-1',
  user_id: 'user-1',
  product_id: null,
  name: 'Cheer up',
  description: 'Old words',
  rule_type: 'sentiment_threshold',
  is_active: true,
  priority: 10,
  applies_to_all_products: true,
  applies_to_products: null,
  applies_to_categories: null,
  sentiment_threshold: '0.55',
  sentiment_direction: 'above',
  competitor_id: null,
  competitor_margin_percent: null,
  price_position: null,
  time_days: null,
  time_start: null,
  time_end: null,
  volume_threshold: null,
  volume_window_hours: 24,
  viral_threshold_reach: null,
  viral_threshold_engagement: null,
  viral_sentiment_min: null,
  action: 'increase_percent',
  action_value: '5.00',
  max_change_percent: '40.00',
  min_price: '10.00',
  max_price: '90.00',
  cooldown_hours: 12,
  created_at: '2026-12-24T10:00:00Z',
  updated_at: '2026-12-24T10:00:00Z',
};

let sent: Record<string, unknown>[];
const saved = vi.fn();

function edit(rule: Partial<PricingRule> = {}) {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <RuleForm initialData={{ ...RULE, ...rule }} ruleId="rule-1" onSuccess={saved} />
    </QueryClientProvider>
  );
}

const type = (placeholder: string, value: string) =>
  fireEvent.change(screen.getByPlaceholderText(placeholder), { target: { value } });
const click = (name: string | RegExp) => fireEvent.click(screen.getByRole('button', { name }));
// Not a click: jsdom, unlike the browsers, finds that 10.00 is no multiple of an input's step of 0.01.
const save = () => fireEvent.submit(screen.getByRole('button', { name: 'Update Rule' }).closest('form')!);

const page = (items: object[]) => () =>
  HttpResponse.json({ items, total: items.length, page: 1, page_size: 100, total_pages: 1 });

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  sent = [];
  saved.mockClear();
  server.use(
    http.get(`${API}/api/v1/products`, page([{ id: 'p-1', name: 'Blue Mug', category: 'Kitchen' }])),
    http.get(`${API}/api/v1/competitors`, page([{ id: 'c-1', name: 'Rival' }])),
    http.patch(`${API}/api/v1/pricing/rules/rule-1`, async ({ request }) => {
      sent.push((await request.json()) as Record<string, unknown>);
      return HttpResponse.json(RULE);
    })
  );
});

afterEach(() => vi.unstubAllEnvs());

/** The lists of the products and the competitors do not arrive. */
function holdListsBack() {
  const never = async () => {
    await delay('infinite');
  };
  server.use(http.get(`${API}/api/v1/products`, never), http.get(`${API}/api/v1/competitors`, never));
}

describe('an edit of a rule', () => {
  it('takes back what was cleared, and its old scope', async () => {
    edit();
    type('Describe what this rule does...', '');
    type('No minimum', '');
    type('No maximum', '');
    type('15', '');
    type('24', '');
    click(/^Single Product/);
    await screen.findByRole('option', { name: 'Blue Mug' });
    fireEvent.change(screen.getByRole('option', { name: 'Blue Mug' }).closest('select')!, { target: { value: 'p-1' } });
    save();

    await waitFor(() => expect(saved).toHaveBeenCalled());
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({
      description: null,
      min_price: null,
      max_price: null,
      max_change_percent: '15',
      cooldown_hours: 24,
      applies_to_all_products: false,
      product_id: 'p-1',
    });
  });

  // Until 2026-12-24 a save sent the whole rule, and switched one on again that was switched off elsewhere.
  it('sends only what was changed', async () => {
    edit();
    type('Describe what this rule does...', 'New words');
    save();
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({ description: 'New words' });
  });

  // A save that failed can be stored all the same. The 5 typed again was as loaded, so the next save sent nothing: 50 stayed.
  it('sends what a failed save had sent once more, also when it was put back', async () => {
    server.use(
      http.patch(`${API}/api/v1/pricing/rules/rule-1`, async ({ request }) => {
        sent.push((await request.json()) as Record<string, unknown>);
        return new HttpResponse(null, { status: 504 });
      }, { once: true })
    );
    edit();
    type('e.g., 10 (for 10%)', '50');
    save();
    await waitFor(() => expect(sent).toHaveLength(1));
    await waitFor(() => expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Update Rule' }).disabled).toBe(false));
    expect(saved).not.toHaveBeenCalled();

    type('e.g., 10 (for 10%)', '5.00');
    save();
    await waitFor(() => expect(saved).toHaveBeenCalled());
    expect(sent[1]).toEqual({ action: 'increase_percent', action_value: '5.00', competitor_margin_percent: null });
  });

  it('says next to each field what is wrong with it, and sends nothing', () => {
    edit({ rule_type: 'volume_surge', volume_threshold: 200 });
    type('Describe what this rule does...', 'x'.repeat(501));
    type('200', '');
    type('e.g., 10 (for 10%)', '29abc');
    type('15', '0');
    type('24', '8761');
    type('No minimum', '0');
    type('No maximum', '0');
    save();

    for (const text of [
      'Use at most 500 characters',
      'Enter a whole percentage above 100, at most 100000',
      'Enter whole hours from 0 to 8760',
    ]) {
      expect(screen.getByText(text)).toBeTruthy();
    }
    expect(screen.getAllByText('Enter a percentage above 0, at most 100')).toHaveLength(2); // the action's and the largest change
    expect(screen.getAllByText(/^Enter a price above 0, .* or leave it empty$/)).toHaveLength(2);
    expect(sent).toEqual([]);

    // Typing takes the text away again
    type('24', '48');
    expect(screen.queryByText('Enter whole hours from 0 to 8760')).toBeNull();
  });

  it.each<[string, Partial<PricingRule>, () => HTMLElement, string, string]>([
    ['name', {}, () => screen.getByDisplayValue('Cheer up'), '', 'Name is required'],
    ['priority', { priority: 77 }, () => screen.getByDisplayValue('77'), '101', 'Enter a whole number from 0 to 100'],
    ['threshold', {}, () => screen.getByDisplayValue('0.55'), '1.5', 'Enter a number from -1 to 1'],
    [
      'votes and comments',
      { rule_type: 'viral_detection', viral_threshold_engagement: 900 },
      () => screen.getByLabelText(/^Votes and Comments/),
      '',
      'Enter a whole number above 0',
    ],
  ])('says next to the %s what is wrong with it', (_field, rule, input, value, text) => {
    edit(rule);
    const field = input();
    fireEvent.change(field, { target: { value } });
    save();
    expect(within(field.parentElement!).getByText(text)).toBeTruthy();
    expect(sent).toEqual([]);
  });

  // BUG-735
  it('says why a rule that waits for a reach never acted, and sends votes and comments in its place', async () => {
    edit({ rule_type: 'viral_detection', sentiment_threshold: null, viral_threshold_reach: 5000 });
    expect(screen.getByText(new RegExp(`waits for a reach of ${(5000).toLocaleString()}\\. Reddit does not\\s+tell`))).toBeTruthy();

    fireEvent.change(screen.getByLabelText(/^Votes and Comments/), { target: { value: '300' } });
    save();

    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({ viral_threshold_reach: null, viral_threshold_engagement: 300 });
  });

  // An edit left out what belonged to the old type until 2026-12-24, so a rule can hold a reach that never held it back.
  it('does not say it of a rule of another type that still has a reach', () => {
    edit({ viral_threshold_reach: 5000 });
    click(/^Viral Detection/);
    expect(screen.getByLabelText(/^Votes and Comments/)).toBeTruthy();
    expect(screen.queryByText(/waits for a reach/)).toBeNull();
  });

  it('asks for a day when the last one was taken out', () => {
    edit({ rule_type: 'time_based', time_days: 'monday' });
    const days = screen.getByRole('group', { name: 'Days' });
    fireEvent.click(within(days).getByRole('button', { name: 'monday' }));
    save();
    expect(within(days.parentElement!).getByText('Select at least one day')).toBeTruthy();
    expect(sent).toEqual([]);
  });

  it('takes a text away when the other field it is about was put right', async () => {
    edit({ min_price: '50.00', max_price: '20.00', action_value: '150.00' });
    save();
    expect(screen.getByText('The maximum price is below the minimum price')).toBeTruthy();
    expect(screen.getByText('Enter a percentage above 0, at most 100')).toBeTruthy();

    type('No minimum', '10');
    expect(screen.queryByText('The maximum price is below the minimum price')).toBeNull();
    const action = screen.getByRole('option', { name: 'Set to absolute price' }).closest('select')!;
    fireEvent.change(action, { target: { value: 'set_absolute' } });
    expect(screen.queryByText('Enter a percentage above 0, at most 100')).toBeNull();

    // What was typed stays, and is good now.
    save();
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({ min_price: '10', action: 'set_absolute', action_value: '150.00' });
  });

  it('has a button for each day of a time-based rule', async () => {
    edit({ rule_type: 'time_based', time_days: 'monday,friday' });
    const days = within(screen.getByRole('group', { name: 'Days' }));
    const pressed = () => days.getAllByRole('button', { pressed: true }).map((day) => day.getAttribute('aria-label'));
    expect(days.getAllByRole('button')).toHaveLength(7);
    expect(pressed()).toEqual(['monday', 'friday']);

    fireEvent.click(days.getByRole('button', { name: 'sunday' }));
    fireEvent.click(days.getByRole('button', { name: 'monday' }));
    expect(pressed()).toEqual(['friday', 'sunday']);
    save();
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({ time_days: 'friday,sunday', sentiment_threshold: null });
  });

  it('asks where our price has to be only when the action does not set it by the competitor', async () => {
    edit({ rule_type: 'competitor_relative', price_position: 'above' });
    const position = () => screen.queryByLabelText<HTMLSelectElement>('Only When Your Price Is');
    expect(position()?.value).toBe('above');

    const action = screen.getByRole('option', { name: 'Undercut competitor' }).closest('select')!;
    fireEvent.change(action, { target: { value: 'undercut_competitor' } });
    expect(position()).toBeNull();
    type('e.g., 5 (for 5% below the competitor)', '7');
    save();
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({ price_position: null, action_value: '7', competitor_margin_percent: null });
  });

  it('keeps the products of a rule that also has categories, unless its scope is changed', async () => {
    edit({ applies_to_all_products: false, applies_to_products: ['p-1'], applies_to_categories: ['Kitchen'] });
    type('Describe what this rule does...', 'New words');
    save();
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({ description: 'New words' });

    click(/^All Products/);
    save();
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1]).toMatchObject({ applies_to_all_products: true, applies_to_products: null, applies_to_categories: null });
  });

  it('names what else the rule applies to, until its scope is changed', async () => {
    edit({ applies_to_all_products: false, product_id: 'p-1', applies_to_products: ['p-gone'], applies_to_categories: ['Kitchen'] });
    const note = () => screen.queryByText(/^This rule also applies to/);
    await screen.findByText(/^This rule also applies to Blue Mug, a deleted product\./);
    click(/^By Category/); // chosen already
    expect(note()).toBeTruthy();

    // Off and on again: the note had said that from then on the rule applies only to what is selected.
    click(/^Kitchen/);
    click(/^Kitchen/);
    expect(note()).toBeNull();
    save();
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toEqual({
      product_id: null, applies_to_all_products: false, applies_to_products: null, applies_to_categories: ['Kitchen'],
    });
  });

  it('does not say of a product that is selected that the rule also applies to it', async () => {
    edit({ applies_to_all_products: false, product_id: 'p-1', applies_to_products: ['p-1', 'p-gone'] });
    expect(await screen.findByRole('button', { name: 'Blue Mug' })).toBeTruthy();
    expect(screen.getByText('2 selected')).toBeTruthy();
    expect(screen.queryByText(/^This rule also applies to/)).toBeNull();
  });

  // Stored before there was a limit (BUG-675). An emoji counts four: with 130 of these categories it is 50,330 of 50,000.
  it('leaves categories alone that are too long together, and says so under them when they are changed', async () => {
    const categories = Array.from({ length: 131 }, (_, n) => `${n} ${'\u{1F600}'.repeat(96)}`);
    const takeOut = (n: number) => fireEvent.click(screen.getByText(categories[n])); // by its role it takes seconds
    edit({ applies_to_all_products: false, applies_to_categories: categories });
    type('Describe what this rule does...', 'New words');
    save();
    await waitFor(() => expect(sent).toEqual([{ description: 'New words' }]));

    takeOut(130);
    save();
    expect(screen.getByText(/^All categories together can have at most 50,000 characters\./)).toBeTruthy();
    expect(sent).toHaveLength(1);

    takeOut(129);
    save();
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1]).toMatchObject({ applies_to_categories: categories.slice(0, 129) });
  });

  it.each(['', '  '])('names a product without a name in what else the rule applies to: "%s"', async (name) => {
    server.use(http.get(`${API}/api/v1/products`, page([{ id: 'p-1', name, category: 'Kitchen' }])));
    edit({ applies_to_all_products: false, product_id: 'p-1', applies_to_categories: ['Kitchen'] });
    expect(await screen.findByText(/^This rule also applies to a product without a name\./)).toBeTruthy();
  });

  // It named every one: with 200 products a wall of text, or 200 times "a chosen product" while they load.
  it('names at most three products of what else the rule applies to, and counts the others', async () => {
    const mugs = [1, 2, 3, 4, 5].map((n) => ({ id: `p-${n}`, name: `Mug ${n}`, category: 'Kitchen' }));
    server.use(http.get(`${API}/api/v1/products`, page(mugs)));
    const chosen = [...mugs.map((mug) => mug.id), 'gone-1', 'gone-2', 'gone-2'];
    const rule = { applies_to_all_products: false, product_id: 'p-1', applies_to_products: chosen, applies_to_categories: ['Kitchen'] };
    edit(rule);
    expect(screen.getByText(/^This rule also applies to 7 chosen products\./)).toBeTruthy();
    expect(await screen.findByText(/^This rule also applies to Mug 1, Mug 2, Mug 3, 2 more, 2 deleted products\./)).toBeTruthy();

    cleanup();
    holdListsBack();
    edit({ ...rule, applies_to_products: ['p-1'] });
    expect(screen.getByText(/^This rule also applies to a chosen product\./)).toBeTruthy();
  });

  it('says that its competitor was deleted, and takes any other instead', async () => {
    edit({ rule_type: 'competitor_relative', competitor_id: 'c-gone' });
    const deleted = await screen.findByRole<HTMLOptionElement>('option', { name: 'A deleted competitor' });
    expect(deleted.selected).toBe(true);

    const any = screen.getByRole<HTMLOptionElement>('option', { name: 'Any competitor' });
    fireEvent.change(any.closest('select')!, { target: { value: any.value } });
    expect(screen.queryByRole('option', { name: 'A deleted competitor' })).toBeNull();
    save();
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({ rule_type: 'competitor_relative', competitor_id: null });
  });

  it('shows a product that was deleted and a category that no product has, to take them out', async () => {
    edit({ applies_to_all_products: false, applies_to_products: ['p-1', 'p-gone'] });
    fireEvent.click(await screen.findByRole('button', { name: 'A deleted product' }));
    expect(screen.queryByRole('button', { name: 'A deleted product' })).toBeNull();
    save();
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0]).toMatchObject({ applies_to_products: ['p-1'] });

    cleanup();
    edit({ applies_to_all_products: false, applies_to_categories: ['Kitchen', 'Garden'] });
    fireEvent.click(await screen.findByRole('button', { name: /^Garden/ }));
    save();
    await waitFor(() => expect(sent).toHaveLength(2));
    expect(sent[1]).toMatchObject({ applies_to_categories: ['Kitchen'] });

    cleanup();
    edit({ applies_to_all_products: false, product_id: 'p-gone' });
    expect((await screen.findByRole<HTMLOptionElement>('option', { name: 'A deleted product' })).selected).toBe(true);
  });

  it('does not say that a product or a competitor was deleted before their lists are there', () => {
    holdListsBack();
    edit({ rule_type: 'competitor_relative', competitor_id: 'c-1', applies_to_all_products: false, product_id: 'p-1' });
    for (const name of ['A chosen product', 'The chosen competitor']) {
      expect(screen.getByRole<HTMLOptionElement>('option', { name }).selected, name).toBe(true);
    }
  });
});

describe('a copy of a rule', () => {
  function copy(rule: Partial<PricingRule>) {
    server.use(
      http.post(`${API}/api/v1/pricing/rules`, async ({ request }) => {
        sent.push((await request.json()) as Record<string, unknown>);
        return HttpResponse.json(RULE, { status: 201 });
      })
    );
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <RuleForm initialData={{ ...RULE, ...rule, name: 'Cheer up (Copy)' }} onSuccess={saved} />
      </QueryClientProvider>
    );
  }
  const create = () => fireEvent.submit(screen.getByRole('button', { name: 'Create Rule' }).closest('form')!);

  it('acts in the same hours, for which the form has no field', async () => {
    copy({ rule_type: 'time_based', time_days: 'friday', time_start: '22:00', time_end: '23:30' });
    create();
    await waitFor(() => expect(saved).toHaveBeenCalled());
    expect(sent).toHaveLength(1);
    expect(sent[0]).toMatchObject({ name: 'Cheer up (Copy)', time_days: 'friday', time_start: '22:00', time_end: '23:30' });
  });

  it('leaves out a product that was deleted since', async () => {
    copy({ applies_to_all_products: false, applies_to_products: ['p-1', 'p-gone'], applies_to_categories: ['Kitchen'] });
    await screen.findByText(/^This rule also applies to Blue Mug\./);
    create();
    await waitFor(() => expect(saved).toHaveBeenCalled());
    expect(sent[0]).toMatchObject({ applies_to_products: ['p-1'], applies_to_categories: ['Kitchen'] });
  });

  // It said "1 selected", sent an empty list, and only the API said that something was missing.
  it('asks for a product when all of its own were deleted since', async () => {
    copy({ applies_to_all_products: false, applies_to_products: ['p-gone'] });
    await screen.findByRole('button', { name: 'Blue Mug' });
    create();
    expect(await screen.findByText('Select at least one product')).toBeTruthy();
    expect(screen.queryByText('1 selected')).toBeNull();
    expect(sent).toEqual([]);
  });

  // The API answered 404, and nothing beside the field said why (2026-12-31).
  it('asks for another competitor when its own was deleted since', async () => {
    copy({ rule_type: 'competitor_relative', competitor_id: 'c-gone' });
    const deleted = await screen.findByRole<HTMLOptionElement>('option', { name: 'A deleted competitor' });
    create();
    expect(await screen.findByText('This competitor was deleted. Choose another one.')).toBeTruthy();
    expect(sent).toEqual([]);

    fireEvent.change(deleted.closest('select')!, { target: { value: 'c-1' } });
    expect(screen.queryByText('This competitor was deleted. Choose another one.')).toBeNull();
    create();
    await waitFor(() => expect(saved).toHaveBeenCalled());
    expect(sent[0]).toMatchObject({ rule_type: 'competitor_relative', competitor_id: 'c-1' });
  });

  it('keeps all of its products while nobody knows which were deleted', async () => {
    holdListsBack();
    copy({ applies_to_all_products: false, applies_to_products: ['p-1', 'p-gone'] });
    create();
    await waitFor(() => expect(saved).toHaveBeenCalled());
    expect(sent[0]).toMatchObject({ applies_to_products: ['p-1', 'p-gone'] });
  });
});

it('the form says which of several rules counts', () => {
  edit();
  expect(within(screen.getByLabelText('Priority').parentElement!).getByText(/the highest number counts$/)).toBeTruthy();
});

it('the list shows the rules in the order in which the engine tries them, as the API sends them', () => {
  const rules = [10, 5, 5, 1].map((priority, i) => ({ ...RULE, id: `rule-${i}`, name: `Rule ${i}`, priority }));
  render(<RulesList rules={rules} />);
  expect(screen.getAllByText(/^Rule \d$/).map((name) => name.textContent)).toEqual(['Rule 0', 'Rule 1', 'Rule 2', 'Rule 3']);
});

describe('the card of a rule', () => {
  const NAMES = { productNames: { 'p-1': 'Blue Mug' }, competitorNames: { 'c-1': 'Rival' } };
  const card = (rule: Partial<PricingRule>, names: { productNames?: Record<string, string>; competitorNames?: Record<string, string> } = NAMES) => {
    render(<RuleCard rule={{ ...RULE, ...rule }} {...names} />);
    const texts = screen.getAllByText(/./, { selector: 'p, span' }).map((element) => element.textContent);
    cleanup();
    return texts;
  };

  it('names the one product the rule is for', () => {
    const texts = card({ applies_to_all_products: false, product_id: 'p-1' });
    expect(texts).toContain('Blue Mug');
    expect(texts).not.toContain('All products');
    expect(card({})).toContain('All products');
    expect(card({ applies_to_all_products: false })).toContain('No products');
  });

  it('names every scope the rule has: it acts on the products of each', () => {
    const scope = (values: Partial<PricingRule>) => card({ applies_to_all_products: false, ...values });
    expect(scope({ applies_to_products: ['p-1'], applies_to_categories: ['Shoes', 'Hats'] })).toContain('Blue Mug; categories: Shoes, Hats');
    expect(scope({ product_id: 'p-1', applies_to_categories: ['Shoes'] })).toContain('Blue Mug; categories: Shoes');
    expect(scope({ product_id: 'p-1', applies_to_products: ['red-mug-', 'p-1'] })).toContain('Blue Mug, 1 deleted product');
    expect(scope({ product_id: 'p-1', applies_to_products: ['red-mug-'] })).toContain('Blue Mug, 1 deleted product');

    expect(scope({ applies_to_categories: ['Shoes', 'Hats'] })).toContain('Shoes, Hats');
    const five = ['product-1', 'product-2', 'product-3', 'product-4', 'product-5'];
    expect(scope({ applies_to_products: five })).toContain('5 deleted products');
    const productNames = Object.fromEntries(five.map((id, i) => [id, `Mug ${i + 1}`]));
    expect(card({ applies_to_all_products: false, applies_to_products: [...five, 'gone'] }, { productNames })).toContain('Mug 1, Mug 2, Mug 3 +2 more, 1 deleted product');
  });

  it('shows the first letters of an id only while the names are not loaded, or for a product without a name', () => {
    const rule: Partial<PricingRule> = {
      applies_to_all_products: false, applies_to_products: ['product-1', 'product-2'], rule_type: 'competitor_relative', competitor_id: 'rival-gone',
    };
    expect(card(rule, {})).toEqual(expect.arrayContaining(['product-…, product-…', 'Competitor: rival-go…']));
    // Loaded, and nothing is left.
    expect(card(rule, { productNames: {}, competitorNames: {} })).toEqual(expect.arrayContaining(['2 deleted products', 'Its competitor was deleted: never acts']));
    expect(card(rule, { productNames: { 'product-1': '' } })).toContain('product-…, 1 deleted product');
  });

  it('says what the rule does and when', () => {
    expect(card({})).toEqual(expect.arrayContaining(['Increase by 5%', 'Sentiment above 0.55', 'Max change: 40%']));
    expect(card({ rule_type: 'time_based', time_days: 'monday,friday' })).toContain('Monday, Friday');
    expect(card({ rule_type: 'volume_surge', volume_threshold: 200 })).toContain('200% of the usual mentions');

    const undercut = card({ rule_type: 'competitor_relative', action: 'undercut_competitor', competitor_id: 'c-1', max_change_percent: '15.00' });
    expect(undercut).toEqual(expect.arrayContaining(['5% below the competitor', 'Competitor: Rival']));
    expect(undercut).not.toContain('Max change: 15%');
    expect(card({ rule_type: 'competitor_relative' })).toContain('Competitor: Any');
    expect(card({ rule_type: 'competitor_relative', competitor_id: 'c-gone' })).toContain('Its competitor was deleted: never acts');
  });
});
