// The rule an edit starts from, 2026-12-24. The form takes its values once, and a save sends the whole
// rule. It started from the copy of an earlier visit: a rule switched off in the list was still switched
// on in the form, and saving a new description switched it on again.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { configure, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider, focusManager } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import type { ReactNode } from 'react';
import { usePricingRule, useTogglePricingRule, useUpdatePricingRule } from '@/lib/hooks/use-pricing';
import { server } from '@/lib/testing';

const RULE_URL = 'http://localhost:8000/api/v1/pricing/rules/rule-1';

configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

let client: QueryClient;
/** The rule on the server. */
let stored: { id: string; name: string; is_active: boolean };
let asked: number;
/** Holds back the server's answers with the rule. */
let slow: Promise<void> | null;

const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);

/** A page, and how to leave it: the next one opens in another task of the browser. */
function open<T>(hook: () => T) {
  const { result, unmount } = renderHook(hook, { wrapper });
  const leave = async () => {
    unmount();
    await new Promise((resolve) => setTimeout(resolve, 10));
  };
  return { result, leave };
}

/** The edit page, as far as it loads and saves the rule: the first rule it gets fills the form. */
function openEditPage() {
  let first: { name: string; is_active: boolean } | undefined;
  const page = open(() => {
    const rule = usePricingRule('rule-1');
    first ??= rule.data;
    return { rule, save: useUpdatePricingRule() };
  });
  const form = async () => {
    await waitFor(() => expect(first).toBeDefined());
    return first;
  };
  return { ...page, form };
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
  // As the app's (app/providers.tsx), without the retries.
  client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 60_000 } } });
  stored = { id: 'rule-1', name: 'Cheer up', is_active: true };
  asked = 0;
  slow = null;
  server.use(
    http.get(RULE_URL, async () => {
      asked += 1;
      const rule = stored;
      await slow;
      return HttpResponse.json(rule);
    }),
    http.patch(RULE_URL, async ({ request }) => {
      stored = { ...stored, ...((await request.json()) as object) };
      return HttpResponse.json(stored);
    })
  );
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllEnvs();
  focusManager.setFocused(undefined);
});

describe('the rule an edit starts from', () => {
  it('is the one switched off in the list since the last visit', async () => {
    const visit = openEditPage();
    expect(await visit.form()).toMatchObject({ is_active: true });
    await visit.leave();

    const list = open(() => useTogglePricingRule());
    await list.result.current.mutateAsync({ id: 'rule-1', isActive: false });
    await list.leave();

    expect(await openEditPage().form()).toMatchObject({ is_active: false });
  });

  it('is the one changed elsewhere since the last visit, on another device', async () => {
    const visit = openEditPage();
    await visit.form();
    await visit.leave();
    stored = { ...stored, is_active: false };

    expect(await openEditPage().form()).toMatchObject({ is_active: false });
  });

  it('is the one changed elsewhere after it was switched off in the list: that leaves no copy either', async () => {
    const list = open(() => useTogglePricingRule());
    await list.result.current.mutateAsync({ id: 'rule-1', isActive: false });
    await list.leave();
    stored = { ...stored, name: 'Lift the mood' };

    expect(await openEditPage().form()).toMatchObject({ name: 'Lift the mood', is_active: false });
  });

  // A save loads the rule again, and React Query keeps what it has until the answer is there.
  it('is the one saved, and then switched off in the list, before the server gave the rule again', async () => {
    const visit = openEditPage();
    await visit.form();
    let answer = () => {};
    slow = new Promise((resolve) => (answer = resolve));
    await visit.result.current.save.mutateAsync({ id: 'rule-1', data: { name: 'Lift the mood' } });
    await visit.leave();
    const second = openEditPage();
    expect(await second.form()).toMatchObject({ name: 'Lift the mood', is_active: true });
    await second.leave();

    const list = open(() => useTogglePricingRule());
    await list.result.current.mutateAsync({ id: 'rule-1', isActive: false });
    await list.leave();
    expect(await openEditPage().form()).toMatchObject({ name: 'Lift the mood', is_active: false });
    answer();
  });

  // The page shows its error in place of the form when such a load fails, and what was typed is lost.
  it('is not loaded again when the merchant comes back to the window with the form open', async () => {
    const visit = openEditPage();
    await visit.form();
    vi.useFakeTimers({ toFake: ['Date'], now: Date.now() + 60 * 60 * 1000 });
    focusManager.setFocused(false);
    focusManager.setFocused(true);
    await new Promise((resolve) => setTimeout(resolve, 100));

    expect(client.isFetching()).toBe(0);
    expect(asked).toBe(1);
    expect(visit.result.current.rule.isError).toBe(false);
  });
});
