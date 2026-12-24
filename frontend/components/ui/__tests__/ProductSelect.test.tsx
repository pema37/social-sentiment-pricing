// frontend/components/ui/__tests__/ProductSelect.test.tsx
//
// BUG-658 and BUG-992 (2026-12-23): five forms had a select of their own that listed 100 products,
// and that said "No products found — sync your store first" when the list could not be loaded.

import { describe, it, expect, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { fakeProduct } from '@/lib/testing';

const useProducts = vi.hoisted(() => vi.fn());
vi.mock('@/lib/hooks/use-products', () => ({ useProducts }));

import { ProductSelect } from '../ProductSelect';

const MUG = fakeProduct({ id: 'p-1', name: 'Mug', sku: 'MUG-1' });
const TEE = fakeProduct({ id: 'p-2', name: 'Tee', sku: null });

function show(answer: object) {
  const refetch = vi.fn();
  const onSelect = vi.fn();
  useProducts.mockReturnValue({ data: undefined, isFetching: false, isError: false, refetch, ...answer });
  render(
    <>
      <label htmlFor="product">Product</label>
      <ProductSelect id="product" onSelect={onSelect} />
    </>
  );
  return { refetch, onSelect };
}

describe('ProductSelect', () => {
  it('lists all products and hands on the chosen one', () => {
    const { onSelect } = show({ data: { items: [MUG, TEE] } });

    expect(useProducts).toHaveBeenCalledWith('all');
    const select = screen.getByRole<HTMLSelectElement>('combobox', { name: 'Product' });
    expect([...select.options].map((option) => option.text)).toEqual(['— Select a product —', 'Mug (MUG-1)', 'Tee']);

    fireEvent.change(select, { target: { value: 'p-2' } });
    fireEvent.change(select, { target: { value: '' } });
    expect(onSelect.mock.calls).toEqual([[TEE], [null]]);
  });

  it.each([
    ['while they load', { isFetching: true }, 'Loading products...'],
    ['when there are none', { data: { items: [] } }, 'No products found — sync your store first'],
  ])('says so %s', (_when, answer, text) => {
    show(answer);

    screen.getByText(text);
    expect(screen.queryByRole('combobox')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('does not take a list that could not be loaded for an empty store', () => {
    const { refetch } = show({ isError: true });

    expect(screen.getByRole('alert').textContent).toBe('Your products could not be loaded. Try again');
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(refetch).toHaveBeenCalledOnce();
  });

  it('keeps the products it has when asking again fails', () => {
    show({ data: { items: [MUG] }, isError: true });

    screen.getByRole('combobox', { name: 'Product' });
    expect(screen.queryByRole('alert')).toBeNull();
  });
});
