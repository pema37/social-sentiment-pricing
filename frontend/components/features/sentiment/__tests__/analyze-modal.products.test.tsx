// frontend/components/features/sentiment/__tests__/analyze-modal.products.test.tsx
//
// BUG-480: the modal listed the products with `productsData?.items.map(...)`. The optional
// chain only covers a missing answer: an answer whose `items` is null threw "Cannot read
// properties of null (reading 'map')" while the open modal rendered, and an answer without an
// `items` field threw the same for undefined. The modal renders nothing while closed, so this
// hit when the merchant clicked "+ Analyze Text" on the sentiment page, which itself survives
// such an answer since BUG-100.
//
// The data hooks are mocked; the components are the real ones.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, act } from '@testing-library/react';

interface ProductsAnswer {
  items?: { id: string; name: string }[] | null;
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
}

const mocks = vi.hoisted(() => {
  const products: { answer: ProductsAnswer | undefined; isLoading: boolean } = {
    answer: undefined,
    isLoading: false,
  };
  const mutation = {
    mutateAsync: vi.fn(),
    reset: vi.fn(),
    isError: false,
    isSuccess: false,
    isPending: false,
    data: undefined,
    error: null,
  };
  return { products, mutation };
});

vi.mock('@/lib/hooks', () => ({
  useProducts: () => ({ data: mocks.products.answer, isLoading: mocks.products.isLoading }),
  useAnalyzeSentiment: () => mocks.mutation,
  // The sentiment page's other data hooks, for the "+ Analyze Text" tests at the bottom.
  useSentimentTrend: () => ({ data: undefined, isLoading: false, error: null }),
  useMentions: () => ({ data: undefined, isLoading: false }),
  useSentimentSummary: () => ({ data: null, isPending: false }),
  useDashboardOverview: () => ({ data: undefined }),
}));

import { AnalyzeModal } from '@/components/features/sentiment/analyze-modal';
import SentimentPage from '@/app/(dashboard)/sentiment/page';

function answer(items: ProductsAnswer['items']): ProductsAnswer {
  const count = items?.length ?? 0;
  return { items, total: count, page: 1, page_size: 100, total_pages: count ? 1 : 0 };
}

const MUGS = answer([
  { id: 'p1', name: 'Blue Mug' },
  { id: 'p2', name: 'Red Mug' },
]);

/** An answer with no `items` field at all. */
const NO_ITEMS: ProductsAnswer = { total: 0, page: 1, page_size: 100, total_pages: 0 };

const PLACEHOLDER = 'Select a product';

function modal(isOpen: boolean) {
  return <AnalyzeModal isOpen={isOpen} onClose={() => {}} defaultProductId={null} />;
}

/**
 * Mounts the modal closed, then opens it, as the sentiment page does on "+ Analyze Text".
 * A closed modal renders nothing, so the products answer is first read when it opens.
 */
function openModal(products: ProductsAnswer | undefined) {
  mocks.products.answer = products;
  const view = render(modal(false));
  view.rerender(modal(true));
  return view;
}

function productSelect(): HTMLSelectElement {
  const field = screen.getByLabelText(/^Product/);
  if (!(field instanceof HTMLSelectElement)) throw new Error('the Product field is not a <select>');
  return field;
}

function productOptions() {
  return [...productSelect().options].map((option) => option.textContent);
}

function analyzeButton(): HTMLButtonElement {
  const button = screen.getByRole('button', { name: 'Analyze with AI' });
  if (!(button instanceof HTMLButtonElement)) throw new Error('Analyze with AI is not a <button>');
  return button;
}

function typeContent(text: string) {
  fireEvent.change(screen.getByLabelText(/^Content/), { target: { value: text } });
}

beforeEach(() => {
  mocks.products.answer = undefined;
  mocks.products.isLoading = false;
  mocks.mutation.mutateAsync.mockReset();
  mocks.mutation.reset.mockReset();
});

describe('AnalyzeModal products answer', () => {
  it('opens when the products answer has items: null', () => {
    openModal(answer(null));

    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(productOptions()).toEqual([PLACEHOLDER]);
    expect(productSelect().value).toBe('');
    expect(productSelect().disabled).toBe(false);
  });

  it('opens when the products answer has no items field', () => {
    openModal(NO_ITEMS);

    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(productOptions()).toEqual([PLACEHOLDER]);
  });

  it('keeps Analyze disabled when items is null, as there is no product to pick', () => {
    openModal(answer(null));
    typeContent('Great mug');

    expect(analyzeButton().disabled).toBe(true);
    expect(mocks.mutation.mutateAsync).not.toHaveBeenCalled();
  });

  it('stays open when a refetch brings items: null after a product was picked', () => {
    const view = openModal(MUGS);
    fireEvent.change(productSelect(), { target: { value: 'p1' } });

    mocks.products.answer = answer(null);
    view.rerender(modal(true));

    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(productOptions()).toEqual([PLACEHOLDER]);
  });

  it('opens with only the placeholder when items is empty', () => {
    openModal(answer([]));

    expect(productOptions()).toEqual([PLACEHOLDER]);
    expect(productSelect().value).toBe('');
  });

  it('opens while the products are still loading (no answer yet)', () => {
    mocks.products.isLoading = true;
    openModal(undefined);

    expect(productOptions()).toEqual([PLACEHOLDER]);
    expect(productSelect().disabled).toBe(true);
  });

  it('lists the products of a normal answer and analyzes the one picked', async () => {
    openModal(MUGS);
    expect(productOptions()).toEqual([PLACEHOLDER, 'Blue Mug', 'Red Mug']);

    fireEvent.change(productSelect(), { target: { value: 'p2' } });
    typeContent('Great mug');
    expect(productSelect().value).toBe('p2');
    expect(analyzeButton().disabled).toBe(false);

    await act(async () => {
      fireEvent.click(analyzeButton());
    });

    expect(mocks.mutation.mutateAsync).toHaveBeenCalledTimes(1);
    expect(mocks.mutation.mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({ product_id: 'p2', content: 'Great mug' }),
    );
  });
});

describe('SentimentPage "+ Analyze Text"', () => {
  function analyzeText() {
    fireEvent.click(screen.getByRole('button', { name: '+ Analyze Text' }));
  }

  it('opens the modal when the products answer has items: null', () => {
    mocks.products.answer = answer(null);
    render(<SentimentPage />);
    expect(screen.queryByRole('dialog')).toBeNull();

    analyzeText();

    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(productOptions()).toEqual([PLACEHOLDER]);
  });

  it('opens the modal when a refetch brought items: null after a product was selected', () => {
    // The page keeps the selected product through such a refetch (BUG-100), so the modal
    // opens with it as defaultProductId and an answer that lists nothing.
    mocks.products.answer = MUGS;
    const view = render(<SentimentPage />);
    fireEvent.change(screen.getByLabelText('Select a product'), { target: { value: 'p1' } });

    mocks.products.answer = answer(null);
    view.rerender(<SentimentPage />);
    analyzeText();

    expect(screen.getByRole('dialog')).toBeTruthy();
    expect(productOptions()).toEqual([PLACEHOLDER]);
  });
});
