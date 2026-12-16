// frontend/components/features/sentiment/__tests__/analyze-modal.test.tsx

import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';

const mocks = vi.hoisted(() => ({
  products: {
    items: [
      { id: 'p1', name: 'Product 1' },
      { id: 'p2', name: 'Product 2' },
      { id: 'p3', name: 'Product 3' },
    ],
  },
  mutation: {
    mutateAsync: vi.fn(),
    reset: vi.fn(),
    isError: false,
    isSuccess: false,
    isPending: false,
    data: undefined,
    error: null,
  },
}));

vi.mock('@/lib/hooks', () => ({
  useProducts: () => ({ data: mocks.products, isLoading: false }),
  useAnalyzeSentiment: () => mocks.mutation,
}));

import { AnalyzeModal } from '@/components/features/sentiment/analyze-modal';

const onClose = () => {};

function modal(isOpen: boolean, defaultProductId?: string | null) {
  return <AnalyzeModal isOpen={isOpen} onClose={onClose} defaultProductId={defaultProductId} />;
}

function productSelect() {
  return screen.getByLabelText(/^Product/) as HTMLSelectElement;
}

function chooseProduct(id: string) {
  fireEvent.change(productSelect(), { target: { value: id } });
}

describe('AnalyzeModal product selection', () => {
  it('renders nothing while closed', () => {
    render(modal(false, 'p1'));
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('selects defaultProductId when mounted open', () => {
    render(modal(true, 'p2'));
    expect(productSelect().value).toBe('p2');
  });

  it('selects a defaultProductId that was picked while the modal was closed', () => {
    const view = render(modal(false, null));
    view.rerender(modal(false, 'p1'));
    view.rerender(modal(true, 'p1'));
    expect(productSelect().value).toBe('p1');
  });

  it('starts unselected when opened without a default', () => {
    const view = render(modal(false, null));
    view.rerender(modal(true, null));
    expect(productSelect().value).toBe('');
  });

  it('keeps a manual selection made while the modal is open', () => {
    const view = render(modal(false, 'p1'));
    view.rerender(modal(true, 'p1'));

    chooseProduct('p2');
    expect(productSelect().value).toBe('p2');

    // Unrelated parent re-renders must not snap back to the default.
    view.rerender(modal(true, 'p1'));
    view.rerender(modal(true, 'p1'));
    expect(productSelect().value).toBe('p2');
  });

  it('selects the new default when reopened with a different defaultProductId', () => {
    const view = render(modal(false, 'p1'));
    view.rerender(modal(true, 'p1'));
    expect(productSelect().value).toBe('p1');

    view.rerender(modal(false, 'p1'));
    view.rerender(modal(false, 'p3'));
    view.rerender(modal(true, 'p3'));
    expect(productSelect().value).toBe('p3');
  });

  it('re-selects the default on reopen after a manual selection in the previous session', () => {
    const view = render(modal(false, 'p1'));
    view.rerender(modal(true, 'p1'));
    chooseProduct('p2');

    view.rerender(modal(false, 'p1'));
    view.rerender(modal(true, 'p1'));
    expect(productSelect().value).toBe('p1');
  });

  // Without a default there is nothing to sync to, so the selection is left as it
  // is. The two tests below pin that, as it also was before the state was merged.
  it('keeps the previous selection when reopened without a default', () => {
    const view = render(modal(false, 'p1'));
    view.rerender(modal(true, 'p1'));
    chooseProduct('p2');

    view.rerender(modal(false, 'p1'));
    view.rerender(modal(false, null));
    view.rerender(modal(true, null));
    expect(productSelect().value).toBe('p2');
  });

  it('keeps the selection when the default is cleared while the modal is open', () => {
    const view = render(modal(true, 'p1'));
    expect(productSelect().value).toBe('p1');

    view.rerender(modal(true, null));
    expect(productSelect().value).toBe('p1');
  });

  it('follows a new default after a change event that re-selected the current value', () => {
    // A no-op selection must not leave a queued update behind that undoes the
    // next sync: with the selection and the previous props in separate state
    // hooks, the select showed p3 for one commit and then went back to p1.
    const view = render(modal(false, 'p1'));
    view.rerender(modal(true, 'p1'));
    chooseProduct('p1');

    view.rerender(modal(true, 'p3'));
    expect(productSelect().value).toBe('p3');
  });
});
