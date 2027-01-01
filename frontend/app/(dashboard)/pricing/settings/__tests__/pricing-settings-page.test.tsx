// The pricing settings page, 2026-12-24. An emptied number was sent as NaN, which is null in JSON:
// the server failed to store it, and the page said only that saving had failed.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { configure, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';

const { saved } = vi.hoisted(() => ({ saved: vi.fn() }));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn(), back: vi.fn() }) }));
vi.mock('@/lib/hooks/use-toast', () => ({ toast: { success: saved, error: vi.fn() } }));

import PricingSettingsPage from '@/app/(dashboard)/pricing/settings/page';

const URL = 'http://localhost:8000/api/v1/pricing/settings';
const STORED = {
  id: 'settings-1',
  user_id: 'user-1',
  auto_approve_enabled: true,
  auto_approve_max_increase: '5.00',
  auto_approve_max_decrease: '10.00',
  auto_approve_min_confidence: '0.70',
  min_margin_percent: '12.50',
  global_cooldown_hours: 24,
};
const PERCENTAGE_WANTED = 'Enter a percentage from 0 to 100';

configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

let sent: unknown[];
let answers: { reads: () => Promise<unknown>; saves: () => Promise<unknown> };

beforeEach(async () => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
  sent = [];
  saved.mockClear();
  answers = { reads: async () => {}, saves: async () => {} };
  let settings = STORED;
  const keep = async ({ request }: { request: Request }) => {
    const change = await request.json();
    sent.push(change);
    settings = { ...settings, ...change };
    await answers.saves();
    return HttpResponse.json(settings);
  };
  const read = async () => {
    const now = settings;
    await answers.reads();
    return HttpResponse.json(now);
  };
  server.use(http.get(URL, read), http.patch(URL, keep), http.put(URL, keep));
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <PricingSettingsPage />
    </QueryClientProvider>
  );
  await screen.findByDisplayValue('12.50'); // a stored value, not one of the defaults shown before it
});

afterEach(() => vi.unstubAllEnvs());

const type = (shown: string, value: string) =>
  fireEvent.change(screen.getByDisplayValue(shown), { target: { value } });
const saveButton = () => screen.getByRole<HTMLButtonElement>('button', { name: /save/i });
const save = () => fireEvent.click(saveButton());
const autoApprove = () =>
  within(screen.getByText('Enable Auto-Approve').parentElement!.parentElement!).getByRole('button');

describe('the pricing settings page', () => {
  it('sends a setting that is changed back right after it was saved', async () => {
    answers.reads = () => new Promise(() => {}); // the settings are not read again in the meantime

    fireEvent.click(autoApprove());
    save();
    await waitFor(() => expect(sent).toEqual([{ auto_approve_enabled: false }]));
    await waitFor(() => expect(autoApprove().className).toContain('bg-gray-200'));
    await waitFor(() => expect(saveButton().disabled).toBe(true));
    await waitFor(() => expect(autoApprove().matches(':disabled')).toBe(false));

    fireEvent.click(autoApprove());
    save();
    await waitFor(() => expect(sent).toEqual([{ auto_approve_enabled: false }, { auto_approve_enabled: true }]));
  });

  it('sends nothing, and says nothing of a save, when everything is as it was', () => {
    fireEvent.click(autoApprove());
    fireEvent.click(autoApprove());
    expect(saveButton().disabled).toBe(false);

    save();

    expect(saveButton().disabled).toBe(true);
    expect(sent).toEqual([]);
    expect(saved).not.toHaveBeenCalled();
  });

  it('takes no change while a save is on its way, and shows what was saved', async () => {
    let answer = () => {};
    answers.saves = () => new Promise<void>((resolve) => { answer = resolve; });

    type('24', '48');
    save();
    await waitFor(() => expect(sent).toHaveLength(1));
    const fields = screen.getByDisplayValue('48').closest('fieldset'); // happy-dom does not pass it on to the fields
    expect(fields?.disabled).toBe(true);
    expect(fields?.contains(autoApprove())).toBe(true);

    answer();
    await waitFor(() => expect(screen.getByDisplayValue('48').closest('fieldset')?.disabled).toBe(false));
    expect(saved).toHaveBeenCalledTimes(1);
  });

  it('says how far automatic changes go in total', () => {
    expect(screen.getByText(/automatic changes move a price by at most 20% within 30 days/)).toBeTruthy();
  });

  it('says what the minimum margin is counted on, and lets it be changed or turned off', async () => {
    const margin = screen.getByLabelText<HTMLInputElement>('Minimum margin (%)');
    expect(margin.value).toBe('12.50');
    expect(screen.getByText(/at 10%, a product that costs 20.00 is not lowered below 22.00/)).toBeTruthy();

    fireEvent.change(margin, { target: { value: '101' } });
    save();
    expect(screen.getByText(PERCENTAGE_WANTED)).toBeTruthy();
    expect(sent).toEqual([]);

    fireEvent.change(margin, { target: { value: '0' } });
    save();
    await waitFor(() => expect(sent).toEqual([{ min_margin_percent: 0 }]));
  });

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

    fireEvent.click(autoApprove());
    expect(percentage.disabled).toBe(true);
    expect(screen.queryByText(PERCENTAGE_WANTED)).toBeNull();

    save();
    await waitFor(() => expect(sent).toEqual([{ auto_approve_enabled: false }]));
    // The stored percentages are back.
    await waitFor(() => expect(percentage.value).toBe('5.00'));
  });
});
