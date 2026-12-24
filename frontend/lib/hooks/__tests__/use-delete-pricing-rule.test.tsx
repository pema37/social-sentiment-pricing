// Deleting a pricing rule, 2026-12-24: its recommendations stay and no longer name it.

import { afterEach, expect, it, vi } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import type { ReactNode } from 'react';
import { pricingKeys } from '@/lib/api/query-keys';
import { useDeletePricingRule } from '@/lib/hooks/use-pricing';
import { server } from '@/lib/testing';

afterEach(() => vi.unstubAllEnvs());

it('asks for the rules and the recommendations again and forgets the rule', async () => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
  server.use(http.delete('http://localhost:8000/api/v1/pricing/rules/rule-1', () => new HttpResponse(null, { status: 204 })));
  const client = new QueryClient();
  const list = [...pricingKeys.recommendations(), 'a list'];
  client.setQueryData(list, { items: [] });
  client.setQueryData(pricingKeys.rulesList({}), [{ id: 'rule-1' }]);
  client.setQueryData(pricingKeys.ruleDetail('rule-1'), { id: 'rule-1' });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );

  const { result } = renderHook(() => useDeletePricingRule(), { wrapper });
  result.current.mutate('rule-1');

  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(client.getQueryState(list)?.isInvalidated).toBe(true);
  expect(client.getQueryState(pricingKeys.rulesList({}))?.isInvalidated).toBe(true);
  expect(client.getQueryData(pricingKeys.ruleDetail('rule-1'))).toBeUndefined();
});
