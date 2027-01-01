// frontend/lib/hooks/__tests__/use-pricing-saved-at-once.test.tsx

/**
 * What the server answers to a decision or to a rule's switch shows at once, also when nothing can
 * be loaded again (2026-12-31): the page said "The new price has been applied to your store" and went
 * on offering Approve and Reject, and the list called a rule active that had just been switched off.
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, configure, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import type { ReactNode } from 'react';
import { server } from '@/lib/testing';
import {
  useApplyRecommendation,
  useApproveRecommendation,
  usePricingRules,
  useRecommendation,
  useRecommendations,
  useRejectRecommendation,
  useTogglePricingRule,
} from '@/lib/hooks/use-pricing';

const API = 'http://localhost:8000/api/v1/pricing';
const page = (items: object[]) => ({ items, total: items.length, page: 1, page_size: 100, total_pages: 1 });
const waiting = (id: string) => ({ id, product_id: 'p-1', status: 'pending' });

configure({ asyncUtilTimeout: 10_000 });

function useScreen() {
  return {
    list: useRecommendations({ status: 'pending' }),
    one: useRecommendation('rec-1'),
    rules: usePricingRules(),
    approve: useApproveRecommendation(),
    reject: useRejectRecommendation(),
    apply: useApplyRecommendation(),
    toggle: useTogglePricingRule(),
  };
}

/** A screen that has everything, and can load nothing any more. */
async function setup() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { result } = renderHook(useScreen, {
    wrapper: ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    ),
  });
  await waitFor(() => {
    for (const query of [result.current.list, result.current.one, result.current.rules]) {
      expect(query.isSuccess).toBe(true);
    }
  });
  server.use(http.get(`${API}/*`, () => HttpResponse.json({}, { status: 500 })));
  return result;
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
  server.use(
    http.get(`${API}/recommendations`, () => HttpResponse.json(page([waiting('rec-0'), waiting('rec-1')]))),
    http.get(`${API}/recommendations/rec-1`, () => HttpResponse.json(waiting('rec-1'))),
    http.get(`${API}/rules`, () =>
      HttpResponse.json(page([{ id: 'rule-0', is_active: true }, { id: 'rule-1', is_active: true }]))
    )
  );
});

afterEach(() => vi.unstubAllEnvs());

describe('what was saved shows at once', () => {
  it.each([
    ['approve', 'applied', (screen) => screen.approve.mutateAsync({ id: 'rec-1' })],
    ['reject', 'rejected', (screen) => screen.reject.mutateAsync({ id: 'rec-1', data: { reason: 'Too high for us.' } })],
    ['apply', 'applied', (screen) => screen.apply.mutateAsync('rec-1')],
  ] as [string, string, (screen: ReturnType<typeof useScreen>) => Promise<unknown>][])(
    'a recommendation after %s',
    async (name, status, decide) => {
      const result = await setup();
      server.use(
        http.post(`${API}/recommendations/rec-1/${name}`, () => HttpResponse.json({ ...waiting('rec-1'), status }))
      );

      await act(() => decide(result.current));

      await waitFor(() => expect(result.current.one.isError).toBe(true));
      await waitFor(() => expect(result.current.list.isError).toBe(true));
      expect(result.current.one.data?.status).toBe(status);
      expect(result.current.list.data?.items.map((item) => item.status)).toEqual(['pending', status]);
      expect(result.current.list.data?.total).toBe(2);
    }
  );

  it("a rule's switch", async () => {
    const result = await setup();
    server.use(
      http.put(`${API}/rules/rule-1`, () => HttpResponse.json({ id: 'rule-1', is_active: false })),
      http.patch(`${API}/rules/rule-1`, () => HttpResponse.json({ id: 'rule-1', is_active: false }))
    );

    await act(() => result.current.toggle.mutateAsync({ id: 'rule-1', isActive: false }));

    await waitFor(() => expect(result.current.rules.isError).toBe(true));
    expect(result.current.rules.data?.items.map((rule) => rule.is_active)).toEqual([true, false]);
  });
});
