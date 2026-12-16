// frontend/components/features/sentiment/__tests__/analyze-modal.selection.test.tsx
//
// BUG-494: the modal keeps its own product selection (the page's selected product when it
// opens, or the merchant's pick), and "Analyze with AI" checked only that selection. The
// selection can name a product the select has no option for:
// - while the products list loads: the select is disabled and shows "Select a product", yet
//   Analyze was enabled, and as a disabled select is not validated, the click analyzed the
//   page's product, which the modal did not show;
// - after a refetch brings `items: null` or `[]`, or when the product is not among the listed
//   ones: the select shows "Select a product" and Analyze was enabled (only the select's
//   `required` check stopped the submit, with the browser's own tooltip).
// Analyze is now enabled, and a submit goes ahead, only for a product the select lists. The
// selection itself is kept, so the page's product is picked as soon as the list shows it.
//
// The data hooks are mocked; the modal is the real one.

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
}));

import { AnalyzeModal } from '@/components/features/sentiment/analyze-modal';

function answer(items: ProductsAnswer['items']): ProductsAnswer {
  const count = items?.length ?? 0;
  return { items, total: count, page: 1, page_size: 100, total_pages: count ? 1 : 0 };
}

const MUGS = answer([
  { id: 'p1', name: 'Blue Mug' },
  { id: 'p2', name: 'Red Mug' },
]);

function modal(defaultProductId: string | null, isOpen = true) {
  return <AnalyzeModal isOpen={isOpen} onClose={() => {}} defaultProductId={defaultProductId} />;
}

/** Mounts the modal closed, then opens it, as the sentiment page does on "+ Analyze Text". */
function openModal(defaultProductId: string | null) {
  const view = render(modal(defaultProductId, false));
  view.rerender(modal(defaultProductId));
  return view;
}

function productSelect(): HTMLSelectElement {
  const field = screen.getByLabelText(/^Product/);
  if (!(field instanceof HTMLSelectElement)) throw new Error('the Product field is not a <select>');
  return field;
}

function analyzeButton(): HTMLButtonElement {
  const button = screen.getByRole('button', { name: 'Analyze with AI' });
  if (!(button instanceof HTMLButtonElement)) throw new Error('Analyze with AI is not a <button>');
  return button;
}

function typeContent(text: string) {
  fireEvent.change(screen.getByLabelText(/^Content/), { target: { value: text } });
}

/**
 * Submits the form the way pressing Enter in a field or a browser skipping validation would,
 * past the button: the modal's own check has to refuse an unlisted product.
 */
async function submitForm() {
  const form = screen.getByRole('dialog').querySelector('form');
  if (!form) throw new Error('the modal has no form');
  await act(async () => {
    fireEvent.submit(form);
  });
}

beforeEach(() => {
  mocks.products.answer = undefined;
  mocks.products.isLoading = false;
  mocks.mutation.mutateAsync.mockReset();
  mocks.mutation.reset.mockReset();
});

describe('AnalyzeModal product selection (BUG-494)', () => {
  it('keeps Analyze disabled while the products load, and sends nothing', async () => {
    mocks.products.isLoading = true;
    openModal('p1'); // the page's selected product
    typeContent('Great mug');

    expect(productSelect().disabled).toBe(true);
    expect(productSelect().value).toBe(''); // "Select a product"
    expect(analyzeButton().disabled).toBe(true);

    await submitForm();
    expect(mocks.mutation.mutateAsync).not.toHaveBeenCalled();
  });

  it("picks the page's product once the list shows it, and analyzes it", async () => {
    mocks.products.isLoading = true;
    const view = openModal('p1');
    typeContent('Great mug');

    mocks.products.isLoading = false;
    mocks.products.answer = MUGS;
    view.rerender(modal('p1'));

    expect(productSelect().value).toBe('p1');
    expect(analyzeButton().disabled).toBe(false);

    await act(async () => {
      fireEvent.click(analyzeButton());
    });
    expect(mocks.mutation.mutateAsync).toHaveBeenCalledTimes(1);
    expect(mocks.mutation.mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({ product_id: 'p1', content: 'Great mug' })
    );
  });

  it.each([
    ['items: null', answer(null)],
    ['items: []', answer([])],
    ['no items field', { total: 0, page: 1, page_size: 100, total_pages: 0 }],
  ])('disables Analyze when a refetch brings %s after a product was picked', async (_case, refetched) => {
    mocks.products.answer = MUGS;
    const view = openModal(null);
    fireEvent.change(productSelect(), { target: { value: 'p2' } });
    typeContent('Great mug');
    expect(analyzeButton().disabled).toBe(false);

    mocks.products.answer = refetched;
    view.rerender(modal(null));

    expect(productSelect().value).toBe('');
    expect(analyzeButton().disabled).toBe(true);
    await submitForm();
    expect(mocks.mutation.mutateAsync).not.toHaveBeenCalled();
  });

  it("disables Analyze for a page's product that the list does not include", async () => {
    mocks.products.answer = MUGS;
    openModal('p9'); // e.g. beyond the first 100 products the modal lists
    typeContent('Great mug');

    expect(productSelect().value).toBe('');
    expect(analyzeButton().disabled).toBe(true);
    await submitForm();
    expect(mocks.mutation.mutateAsync).not.toHaveBeenCalled();
  });

  it('enables Analyze again when the merchant picks a listed product', async () => {
    mocks.products.answer = MUGS;
    openModal('p9');
    typeContent('Great mug');
    expect(analyzeButton().disabled).toBe(true);

    fireEvent.change(productSelect(), { target: { value: 'p2' } });
    expect(analyzeButton().disabled).toBe(false);

    await submitForm();
    expect(mocks.mutation.mutateAsync).toHaveBeenCalledWith(
      expect.objectContaining({ product_id: 'p2', content: 'Great mug' })
    );
  });

  it('still needs some text to analyze, as before', () => {
    mocks.products.answer = MUGS;
    openModal('p1');

    expect(productSelect().value).toBe('p1');
    expect(analyzeButton().disabled).toBe(true);
    typeContent('   ');
    expect(analyzeButton().disabled).toBe(true);
  });
});
