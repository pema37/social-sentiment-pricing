/**
 * One toast for one pricing action (BUG-613).
 *
 * The use-pricing hooks toast every outcome through the store toast, with the server's message. The
 * screens toasted it again with sonner, which was never mounted (BUG-498); once it was, a merchant
 * saw two toasts, and "Failed to approve recommendation" beside the server's reason.
 */
import { act, configure, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const sonner = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), info: vi.fn() }));
vi.mock('sonner', () => ({ toast: sonner, Toaster: () => null }));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
  useParams: () => ({ id: 'rec-1' }),
  useSearchParams: () => new URLSearchParams(),
}));

import PricingPage from '@/app/(dashboard)/pricing/page';
import RecommendationPage from '@/app/(dashboard)/pricing/recommendations/[id]/page';
import RulesPage from '@/app/(dashboard)/pricing/rules/page';
import PricingSettingsPage from '@/app/(dashboard)/pricing/settings/page';
import { RuleForm } from '@/components/features/pricing/RuleForm';
import { api, ApiError } from '@/lib/api/client';
import { useToastStore } from '@/lib/stores/toast-store';
import type { PricingRule } from '@/types/pricing';

// The first test draws the whole page: more than the default second on a busy machine.
configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

const SERVER_TEXT = 'What the server says about it.';
const CREATED = '2026-12-10T10:00:00Z';

const recommendation = {
  id: 'rec-1',
  user_id: 'user-1',
  product_id: 'product-1',
  rule_id: null,
  current_price: '24.99',
  recommended_price: '27.99',
  change_percent: 12,
  confidence_score: 0.8,
  reasoning: 'Competitors raised their prices.',
  factors: {},
  status: 'pending',
  requires_approval: true,
  expires_at: '2099-12-20T10:00:00Z',
  created_at: CREATED,
};

const rule = {
  id: 'rule-1',
  user_id: 'user-1',
  name: 'Raise on good sentiment',
  description: '',
  rule_type: 'sentiment_threshold',
  is_active: true,
  priority: 1,
  applies_to_all_products: true,
  applies_to_products: [],
  applies_to_categories: [],
  sentiment_threshold: '0.7',
  sentiment_direction: 'above',
  action: 'increase_percent',
  action_value: '5',
  cooldown_hours: 24,
  times_triggered: 0,
  created_at: CREATED,
  updated_at: CREATED,
};

const settings = {
  auto_approve_enabled: false,
  auto_approve_max_increase: 5,
  auto_approve_max_decrease: 10,
  auto_approve_min_confidence: 0.7,
  global_cooldown_hours: 24,
};

/** The approval routes answer a structured detail, the others a text. */
const structuredError = () =>
  new ApiError(409, 'Conflict', undefined, { detail: { message: SERVER_TEXT, error_code: 'APPLY_IN_PROGRESS' } });
const plainError = () => new ApiError(422, SERVER_TEXT, undefined, { detail: SERVER_TEXT });

/** What every write answers: this error, or success when null. */
let refusal: (() => ApiError) | null = null;

function read(url: string): unknown {
  if (url.includes('recommendations/stats')) return {};
  if (url.endsWith('/recommendations/rec-1')) return recommendation;
  if (url.includes('recommendations')) return { items: [recommendation], total: 1 };
  if (url.includes('settings')) return settings;
  if (url.includes('rules')) return { items: [rule], total: 1 };
  return { items: [], total: 0 };
}

beforeEach(() => {
  refusal = null;
  vi.clearAllMocks();
  useToastStore.getState().clearToasts();
  vi.spyOn(console, 'error').mockImplementation(() => {});
  vi.stubGlobal('confirm', () => true);
  vi.spyOn(api, 'get').mockImplementation(async <T,>(url: string) => read(url) as T);
  const write = async <T,>() => {
    if (refusal) throw refusal();
    return { ...recommendation, ...rule, ...settings } as T;
  };
  vi.spyOn(api, 'post').mockImplementation(write);
  vi.spyOn(api, 'patch').mockImplementation(write);
  vi.spyOn(api, 'delete').mockImplementation(write);
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

function show(view: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}>{view}</QueryClientProvider>);
}

async function clickLast(name: string | RegExp) {
  const buttons = await screen.findAllByRole('button', { name });
  fireEvent.click(buttons[buttons.length - 1]);
}

function submitForm() {
  const form = document.querySelector('form');
  if (!form) throw new Error('no form on the screen');
  fireEvent.submit(form);
}

async function reject() {
  await clickLast(/^reject$/i);
  fireEvent.change(await screen.findByLabelText(/reason/i), { target: { value: 'The price is too high for us.' } });
  submitForm();
}

/** One store toast with the outcome, the server's message when it failed, and none from sonner. */
async function expectOneToast(failed: boolean) {
  const shown = () => useToastStore.getState().toasts;
  await waitFor(() =>
    expect(shown().length + sonner.success.mock.calls.length + sonner.error.mock.calls.length).toBeGreaterThan(0)
  );
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 50)); // a second toast would come right after
  });

  expect(sonner.success).not.toHaveBeenCalled();
  expect(sonner.error).not.toHaveBeenCalled();
  expect(shown()).toHaveLength(1);
  expect(shown()[0].type).toBe(failed ? 'error' : 'success');
  if (failed) expect(shown()[0].message).toBe(SERVER_TEXT);
}

describe.each([
  { outcome: 'succeeds', failed: false },
  { outcome: 'is refused', failed: true },
])('one toast when the action $outcome', ({ failed }) => {
  const refuseWith = (error: () => ApiError) => {
    refusal = failed ? error : null;
  };

  it('approving in the list', async () => {
    refuseWith(structuredError);
    show(<PricingPage />);
    await clickLast(/^approve/i);
    await expectOneToast(failed);
  });

  it('rejecting in the list, whose dialog stays open when it is refused', async () => {
    refuseWith(structuredError);
    show(<PricingPage />);
    await reject();
    await expectOneToast(failed);
    expect(screen.queryByRole('dialog') !== null).toBe(failed);
  });

  it('approving on the recommendation page', async () => {
    refuseWith(structuredError);
    show(<RecommendationPage />);
    await clickLast(/approve/i);
    await expectOneToast(failed);
  });

  it('rejecting on the recommendation page', async () => {
    refuseWith(structuredError);
    show(<RecommendationPage />);
    await reject();
    await expectOneToast(failed);
  });

  it('saving the pricing settings', async () => {
    refuseWith(plainError);
    show(<PricingSettingsPage />);
    const numbers = await screen.findAllByRole('spinbutton');
    fireEvent.change(numbers[numbers.length - 1], { target: { value: '12' } });
    await clickLast(/save/i);
    await expectOneToast(failed);
  });

  it('switching a rule off', async () => {
    refuseWith(plainError);
    show(<RulesPage />);
    await clickLast('Active');
    await expectOneToast(failed);
  });

  it('deleting a rule', async () => {
    refuseWith(plainError);
    show(<RulesPage />);
    fireEvent.click(await screen.findByTitle('Delete rule'));
    await expectOneToast(failed);
  });

  it.each([
    { form: 'creating a rule', ruleId: undefined },
    { form: 'updating a rule', ruleId: 'rule-1' },
  ])('$form', async ({ ruleId }) => {
    refuseWith(plainError);
    const onSuccess = vi.fn();
    show(<RuleForm ruleId={ruleId} onSuccess={onSuccess} initialData={rule as Partial<PricingRule>} />);
    await screen.findByRole('button', { name: /(update|create) rule/i });
    submitForm();
    await expectOneToast(failed);
    expect(onSuccess).toHaveBeenCalledTimes(failed ? 0 : 1);
  });
});
