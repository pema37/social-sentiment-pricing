// frontend/components/features/products/__tests__/DeleteProductModal.test.tsx

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

const mockApi = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() }));

vi.mock('@/lib/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/client')>()),
  api: mockApi,
}));

import { integrationKeys, pricingKeys, trendAnalysisKeys } from '@/lib/api/query-keys';
import { DeleteProductModal } from '../DeleteProductModal';

describe('DeleteProductModal', () => {
  const onClose = vi.fn();
  let queryClient: QueryClient;

  beforeEach(() => {
    vi.resetAllMocks();
    queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    render(
      <QueryClientProvider client={queryClient}>
        <DeleteProductModal productId="p-1" productName="Blue Mug" isOpen onClose={onClose} />
      </QueryClientProvider>
    );
  });

  // BUG-657: a sync leaves out the items the product was linked to. An item with its SKU that it was not
  // linked to was skipped only because the product was here.
  it('says what becomes of the product in a store', () => {
    expect(
      screen.getByText(
        'If it is linked to a store, it stays there, and syncs of that store will not import it again. ' +
          'A store it is not linked to can add its item with the same SKU as a new product.'
      )
    ).toBeTruthy();
  });

  it('says that a pricing rule can go with it', () => {
    expect(screen.getByText(/, and so will pricing rules that apply to no other product\.$/)).toBeTruthy();
  });

  it("deletes the product and has the stores' links, the rules and the recommendations read again", async () => {
    mockApi.delete.mockResolvedValue(undefined);
    const gone = [integrationKeys.linkedProducts('int-1'), pricingKeys.rulesList(), pricingKeys.recommendationsList()];
    for (const key of gone) queryClient.setQueryData(key, {});
    const kept = trendAnalysisKeys.lastAnalysis('u-1');
    queryClient.setQueryData(kept, { days: 90, opportunities: [{ product_id: 'p-1' }, { product_id: 'p-2' }] });

    fireEvent.click(screen.getByRole('button', { name: 'Delete Product' }));

    await vi.waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(mockApi.delete).toHaveBeenCalledTimes(1);
    expect(String(mockApi.delete.mock.calls[0][0])).toContain('/products/p-1');
    expect(gone.map((key) => queryClient.getQueryState(key)?.isInvalidated)).toEqual([true, true, true]);
    expect(queryClient.getQueryData(kept)).toEqual({ days: 90, opportunities: [{ product_id: 'p-2' }] });
  });
});
