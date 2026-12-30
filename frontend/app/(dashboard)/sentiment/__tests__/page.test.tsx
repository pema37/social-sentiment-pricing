// frontend/app/(dashboard)/sentiment/__tests__/page.test.tsx
//
// BUG-100: the sentiment page found the selected product with `productsData?.items.find(...)`.
// The optional chain only covers a missing answer: an answer whose `items` is null threw
// "Cannot read properties of null (reading 'find')" while rendering, and the whole page went
// down (on load, or later when a refetch brought such an answer back).
//
// The page's data hooks are mocked; the components are the real ones.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';

interface ProductsAnswer {
  items: { id: string; name: string }[] | null;
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

const mocks = vi.hoisted(() => {
  const state: { products: ProductsAnswer | undefined; productsLoading: boolean } = {
    products: undefined,
    productsLoading: false,
  };
  return state;
});

vi.mock('@/lib/hooks', () => ({
  useProducts: () => ({ data: mocks.products, isLoading: mocks.productsLoading }),
  useSentimentTrend: () => ({ data: undefined, isLoading: false, error: null }),
  useMentions: () => ({ data: undefined, isLoading: false }),
  useSentimentSummary: () => ({ data: null, isPending: false }),
  useDashboardOverview: () => ({ data: undefined }),
  useAnalyzeSentiment: () => ({
    mutateAsync: vi.fn(),
    reset: vi.fn(),
    isError: false,
    isSuccess: false,
    isPending: false,
    data: undefined,
    error: null,
  }),
}));

import SentimentPage from '@/app/(dashboard)/sentiment/page';

const DEFAULT_DESCRIPTION = 'Track social media sentiment for your products';

function answer(items: ProductsAnswer['items']): ProductsAnswer {
  const count = items?.length ?? 0;
  return { items, total: count, page: 1, page_size: 100, total_pages: count ? 1 : 0 };
}

const MUGS = answer([
  { id: 'p1', name: 'Blue Mug' },
  { id: 'p2', name: 'Red Mug' },
]);

function page(products: ProductsAnswer | undefined) {
  mocks.products = products;
  return <SentimentPage />;
}

function productSelect() {
  return screen.getByLabelText('Select a product') as HTMLSelectElement;
}

function productOptions() {
  return [...productSelect().options].map((option) => option.textContent);
}

beforeEach(() => {
  mocks.products = undefined;
  mocks.productsLoading = false;
});

describe('SentimentPage products answer', () => {
  it('renders when the products answer has items: null', () => {
    render(page(answer(null)));

    expect(screen.getByText(DEFAULT_DESCRIPTION)).toBeTruthy();
    expect(productOptions()).toEqual(['All Products']);
    expect(screen.getByText('Select a product to view detailed analysis')).toBeTruthy();
  });

  it('stays up when a later products answer has items: null after a product was selected', () => {
    const view = render(page(MUGS));
    fireEvent.change(productSelect(), { target: { value: 'p1' } });
    expect(screen.getByText('Showing data for Blue Mug')).toBeTruthy();

    view.rerender(page(answer(null)));

    expect(screen.queryByText('Showing data for Blue Mug')).toBeNull();
    expect(screen.getByText(DEFAULT_DESCRIPTION)).toBeTruthy();
    expect(productOptions()).toEqual(['All Products']);
    // The product stays selected: its sections are still shown.
    expect(screen.getByText('Recent Mentions')).toBeTruthy();
  });

  it('renders while the products are still loading (no answer yet)', () => {
    mocks.productsLoading = true;
    render(page(undefined));

    expect(screen.getByText(DEFAULT_DESCRIPTION)).toBeTruthy();
    expect(productSelect().disabled).toBe(true);
    expect(productOptions()).toEqual(['All Products']);
  });

  it('lists the products and names the one selected', () => {
    render(page(MUGS));
    expect(productOptions()).toEqual(['All Products', 'Blue Mug', 'Red Mug']);

    fireEvent.change(productSelect(), { target: { value: 'p2' } });

    expect(screen.getByText('Showing data for Red Mug')).toBeTruthy();
    expect(screen.queryByText(DEFAULT_DESCRIPTION)).toBeNull();
  });

  it('shows the default description when no product is selected', () => {
    render(page(answer([])));

    expect(productOptions()).toEqual(['All Products']);
    expect(screen.getByText(DEFAULT_DESCRIPTION)).toBeTruthy();
  });
});
