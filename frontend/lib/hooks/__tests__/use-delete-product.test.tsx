// Deleting a product, 2026-12-31: the rules and the alerts that name it change with it.

import { afterEach, expect, it, vi } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import type { ReactNode } from 'react';
import { alertKeys, competitorKeys, integrationKeys, pricingKeys } from '@/lib/api/query-keys';
import { useDeleteProduct } from '@/lib/hooks/use-products';
import { server } from '@/lib/testing';

afterEach(() => vi.unstubAllEnvs());

it('asks again for all that lost the product: rules, recommendations, alerts and links', async () => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
  server.use(http.delete('http://localhost:8000/api/v1/products/p-1', () => new HttpResponse(null, { status: 204 })));
  const client = new QueryClient();
  const changed = [
    pricingKeys.rulesList({}),
    pricingKeys.recommendations(),
    alertKeys.configurationsList(),
    alertKeys.configurationDetail('alert-1'),
    integrationKeys.allLinkedProducts(),
  ];
  const kept = competitorKeys.list('all');
  for (const key of [...changed, kept]) client.setQueryData(key, []);
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );

  const { result } = renderHook(() => useDeleteProduct(), { wrapper });
  result.current.mutate('p-1');

  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  for (const key of changed) expect(client.getQueryState(key)?.isInvalidated, key.join('/')).toBe(true);
  expect(client.getQueryState(kept)?.isInvalidated).toBe(false);
});
