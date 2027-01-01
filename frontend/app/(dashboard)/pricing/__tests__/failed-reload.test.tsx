/**
 * A reload in the background that fails (the window comes back to the front, Refresh, a change made
 * elsewhere) leaves the page as it is, with what the merchant is typing. React Query then says
 * "error" and still has the data; the pages put their error screen in place of everything.
 */
import { act, configure, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactElement } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() }, Toaster: () => null }));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
  useParams: () => ({ id: 'one-1' }),
  useSearchParams: () => new URLSearchParams(),
}));

import AlertPage from '@/app/(dashboard)/alerts/[id]/page';
import AlertSettingsPage from '@/app/(dashboard)/alerts/settings/page';
import PricingPage from '@/app/(dashboard)/pricing/page';
import RecommendationPage from '@/app/(dashboard)/pricing/recommendations/[id]/page';
import RulesPage from '@/app/(dashboard)/pricing/rules/page';
import PricingSettingsPage from '@/app/(dashboard)/pricing/settings/page';
import { api } from '@/lib/api/client';

configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

const CREATED = '2026-12-10T10:00:00Z';
const TYPED = 'The price is too high for us.';

const recommendation = {
  id: 'one-1',
  user_id: 'user-1',
  product_id: 'product-1',
  triggered_rule_id: null,
  current_price: '24.99',
  recommended_price: '27.99',
  change_percent: '12.00',
  confidence_score: '0.80',
  reasoning: 'Competitors raised their prices.',
  factors: {},
  status: 'pending',
  valid_until: '2099-12-20T10:00:00Z',
  created_at: CREATED,
};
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
const alertConfiguration = {
  id: 'config-1',
  name: 'Price drops',
  alert_type: 'price_change',
  is_active: true,
  applies_to_all_products: true,
  channels: ['in_app'],
  cooldown_minutes: 60,
  max_alerts_per_day: 10,
  created_at: CREATED,
};
const alert = {
  id: 'one-1',
  title: 'Blue Mug got cheaper',
  message: 'A competitor lowered the price.',
  alert_type: 'price_change',
  severity: 'medium',
  status: 'pending',
  channels_sent: ['in_app'],
  channels_failed: [],
  triggered_at: CREATED,
  created_at: CREATED,
};
const settings = {
  auto_approve_enabled: true,
  auto_approve_max_increase: '5.00',
  auto_approve_max_decrease: '10.00',
  auto_approve_min_confidence: '0.70',
  max_auto_changes_per_day: 3,
  global_cooldown_hours: 24,
  recommendation_valid_hours: 48,
};

const page = (items: unknown[]) => ({ items, total: items.length, page: 1, page_size: 20, total_pages: 1 });

function read(url: string): unknown {
  if (url.includes('recommendations/stats')) return {};
  if (url.endsWith('/recommendations/one-1')) return recommendation;
  if (url.includes('recommendations')) return page([recommendation]);
  if (url.includes('pricing/settings')) return settings;
  if (url.includes('rules')) return page([rule]);
  if (url.includes('alerts/configurations')) return [alertConfiguration];
  if (url.includes('alerts/one-1')) return alert;
  if (url.includes('products/product-1')) return { id: 'product-1', name: 'Blue Mug', sku: null };
  return page([]);
}

let answers: boolean;

beforeEach(() => {
  answers = true;
  vi.spyOn(console, 'error').mockImplementation(() => {});
  vi.spyOn(api, 'get').mockImplementation(async <T,>(url: string) => {
    if (!answers) throw new Error('Failed to fetch');
    return read(url) as T;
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

describe('a page whose reload fails keeps what it shows', () => {
  it.each([
    ['the recommendation queue', <PricingPage key="1" />, 'Competitors raised their prices.'],
    ['the pricing rules', <RulesPage key="2" />, 'Weekend rise'],
    ['the alert settings', <AlertSettingsPage key="3" />, 'Price drops'],
    ['an alert', <AlertPage key="4" />, 'Blue Mug got cheaper'],
  ])('%s', async (_name, view, text) => {
    const reload = show(view);
    await screen.findAllByText(text);

    await reload();

    expect(screen.getAllByText(text).length).toBeGreaterThan(0);
  });

  it.each([
    ['the recommendation queue', <PricingPage key="1" />],
    ['a recommendation', <RecommendationPage key="2" />],
  ])('%s, with the reason being typed', async (_name, view) => {
    const reload = show(view);
    const buttons = await screen.findAllByRole('button', { name: /^reject/i });
    fireEvent.click(buttons[buttons.length - 1]);
    fireEvent.change(await screen.findByLabelText(/reason/i), { target: { value: TYPED } });

    await reload();

    expect((screen.getByLabelText(/reason/i) as HTMLTextAreaElement).value).toBe(TYPED);
  });

  it('the pricing settings, with the number being typed', async () => {
    const reload = show(<PricingSettingsPage />);
    const field = () => screen.getByLabelText('Global Cooldown (hours)') as HTMLInputElement;
    await waitFor(field);
    fireEvent.change(field(), { target: { value: '72' } });

    await reload();

    expect(field().value).toBe('72');
  });
});

it('a page that never got its data says so', async () => {
  answers = false;
  show(<RulesPage />);

  expect(await screen.findByText('Error Loading Rules')).toBeTruthy();
});
