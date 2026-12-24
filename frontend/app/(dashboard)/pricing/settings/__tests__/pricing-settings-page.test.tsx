// The pricing settings page, 2026-12-24. An emptied number was sent as NaN, which is null in JSON:
// the server failed to store it, and the page said only that saving had failed.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { configure, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn(), back: vi.fn() }) }));

import PricingSettingsPage from '@/app/(dashboard)/pricing/settings/page';

const URL = 'http://localhost:8000/api/v1/pricing/settings';
const STORED = {
  id: 'settings-1',
  user_id: 'user-1',
  auto_approve_enabled: true,
  auto_approve_max_increase: '5.00',
  auto_approve_max_decrease: '10.00',
  auto_approve_min_confidence: '0.70',
  global_cooldown_hours: 24,
};
const PERCENTAGE_WANTED = 'Enter a percentage from 0 to 100';

configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

let sent: unknown[];

beforeEach(async () => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
  sent = [];
  let settings = STORED;
  const keep = async ({ request }: { request: Request }) => {
    const change = await request.json();
    sent.push(change);
    settings = { ...settings, ...change };
    return HttpResponse.json(settings);
  };
  server.use(http.get(URL, () => HttpResponse.json(settings)), http.patch(URL, keep), http.put(URL, keep));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PricingSettingsPage />
    </QueryClientProvider>
  );
  await screen.findByDisplayValue('24');
});

afterEach(() => vi.unstubAllEnvs());

const type = (shown: string, value: string) =>
  fireEvent.change(screen.getByDisplayValue(shown), { target: { value } });
const save = () => fireEvent.click(screen.getByRole('button', { name: /save/i }));

describe('the pricing settings page', () => {
  it('sends only what was changed, and lets the cooldown be turned off', async () => {
    type('24', '0');
    save();
    await waitFor(() => expect(sent).toEqual([{ global_cooldown_hours: 0 }]));
  });

  it('says what is wrong with an emptied or impossible number instead of sending it', async () => {
    type('24', '');
    type('0.70', '70');
    save();
    expect(await screen.findByText('Enter whole hours from 0 to 8760')).toBeTruthy();
    expect(screen.getByText('Enter a number from 0 to 1')).toBeTruthy();
    expect(sent).toEqual([]);

    type('70', '0.8');
    expect(screen.queryByText('Enter a number from 0 to 1')).toBeNull();
  });

  it('says it next to each of the two percentages', () => {
    const [increase, decrease] = [screen.getByDisplayValue('5.00'), screen.getByDisplayValue('10.00')];
    type('5.00', '');
    save();
    expect(within(increase.parentElement!).getByText(PERCENTAGE_WANTED)).toBeTruthy();
    expect(within(decrease.parentElement!).queryByText(PERCENTAGE_WANTED)).toBeNull();

    fireEvent.change(increase, { target: { value: '7' } });
    type('10.00', '101');
    save();
    expect(within(increase.parentElement!).queryByText(PERCENTAGE_WANTED)).toBeNull();
    expect(within(decrease.parentElement!).getByText(PERCENTAGE_WANTED)).toBeTruthy();
    expect(sent).toEqual([]);
  });

  it('lets automatic approval be switched off while its percentages are emptied', async () => {
    const percentage = screen.getByDisplayValue<HTMLInputElement>('5.00');
    type('5.00', '');
    type('10.00', '');
    save();
    expect(screen.getAllByText(PERCENTAGE_WANTED)).toHaveLength(2);

    const row = screen.getByText('Enable Auto-Approve').parentElement!.parentElement!;
    fireEvent.click(within(row).getByRole('button'));
    expect(percentage.disabled).toBe(true);
    expect(screen.queryByText(PERCENTAGE_WANTED)).toBeNull();

    save();
    await waitFor(() => expect(sent).toEqual([{ auto_approve_enabled: false }]));
    // The stored percentages are back.
    await waitFor(() => expect(percentage.value).toBe('5.00'));
  });
});
