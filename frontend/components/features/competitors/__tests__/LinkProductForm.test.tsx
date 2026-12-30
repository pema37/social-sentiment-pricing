// frontend/components/features/competitors/__tests__/LinkProductForm.test.tsx
//
// BUG-110: the Link Product form could create the same competitor-product link twice. It only
// stopped a second submit through its button's `disabled` attribute, driven by the caller's
// `isSubmitting` (the create mutation's isPending). That flag reaches the form a render later:
// TanStack Query tells useMutation subscribers on a setTimeout(0), and React then re-renders.
// A second click (or Enter, or requestSubmit) in between went through handleSubmit again and
// POSTed a second link; the backend does not deduplicate links. handleSubmit also ignored
// `isSubmitting`, and dropped the caller's promise, so a failed link was an unhandled rejection.
//
// The form now locks itself from the first submit until the caller's promise settles, and
// refuses any submit while it is locked or while the caller reports one in progress.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, act } from '@testing-library/react';
import type { CreateCompetitorProductRequest } from '@/types';

type SubmitLink = (link: CreateCompetitorProductRequest) => Promise<unknown>;

const mocks = vi.hoisted(() => ({
  refetchProducts: vi.fn(),
  refetchCompetitors: vi.fn(),
}));

vi.mock('@/lib/hooks/use-products', () => ({
  useProducts: () => ({
    data: { items: [{ id: 'prod-1', name: 'Widget', current_price: 19.99 }] },
    isLoading: false,
    isError: false,
    refetch: mocks.refetchProducts,
  }),
}));

vi.mock('@/lib/hooks/use-competitors', () => ({
  useCompetitors: () => ({
    data: { items: [{ id: 'comp-1', name: 'Acme' }] },
    isLoading: false,
    isError: false,
    refetch: mocks.refetchCompetitors,
  }),
}));

import { LinkProductForm } from '../LinkProductForm';

const NAME_PLACEHOLDER = 'e.g., Premium Widget XL';

const expectedLink: CreateCompetitorProductRequest = {
  competitor_id: 'comp-1',
  product_id: 'prod-1',
  competitor_product_name: 'Acme Widget XL',
  competitor_product_url: undefined,
  current_price: undefined,
  currency: undefined,
  notes: undefined,
};

/** A promise the test settles by hand, standing in for the caller's mutateAsync. */
function deferred() {
  let resolve!: () => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<void>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function fillRequiredFields() {
  const [productSelect, competitorSelect] = screen.getAllByRole('combobox');
  fireEvent.change(productSelect, { target: { value: 'prod-1' } });
  fireEvent.change(competitorSelect, { target: { value: 'comp-1' } });
  fireEvent.change(screen.getByPlaceholderText(NAME_PLACEHOLDER), {
    target: { value: '  Acme Widget XL  ' },
  });
}

/** The submit button: "Link Product", or "Linking..." while a link is being created. */
function submitButton() {
  return screen.getByRole<HTMLButtonElement>('button', { name: /^(Link Product|Linking\.\.\.)$/ });
}

function theForm() {
  const form = submitButton().closest('form');
  if (!form) throw new Error('the submit button is not inside a form');
  return form;
}

/** Lets Node report a rejection nobody handled (it does so after the microtask queue drains). */
function nextMacrotask() {
  return new Promise<void>((resolve) => setTimeout(resolve, 0));
}

let unhandledRejections: unknown[];
const recordUnhandledRejection = (reason: unknown) => {
  unhandledRejections.push(reason);
};

describe('LinkProductForm double submission (BUG-110)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    unhandledRejections = [];
    process.on('unhandledRejection', recordUnhandledRejection);
  });

  afterEach(() => {
    process.off('unhandledRejection', recordUnhandledRejection);
  });

  it('submits the trimmed link once', () => {
    const onSubmit = vi.fn<SubmitLink>().mockReturnValue(deferred().promise);
    render(<LinkProductForm onSubmit={onSubmit} onCancel={vi.fn()} />);
    fillRequiredFields();

    fireEvent.click(submitButton());

    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit).toHaveBeenCalledWith(expectedLink);
  });

  it("takes the store's currency unless another one is chosen", () => {
    // The form said "USD" for every store, and offered five currencies (BUG-625).
    const onSubmit = vi.fn<SubmitLink>().mockReturnValue(deferred().promise);
    render(<LinkProductForm onSubmit={onSubmit} onCancel={vi.fn()} />);
    fillRequiredFields();
    const currency = screen.getAllByRole<HTMLSelectElement>('combobox')[2];
    expect(currency.selectedOptions[0].textContent).toBe("My store's currency");

    fireEvent.change(currency, { target: { value: 'JPY' } });
    fireEvent.click(submitButton());

    expect(onSubmit).toHaveBeenCalledWith({ ...expectedLink, currency: 'JPY' });
  });

  it('refuses a second click that lands before React re-renders (fast double click)', () => {
    const onSubmit = vi.fn<SubmitLink>().mockReturnValue(deferred().promise);
    render(<LinkProductForm onSubmit={onSubmit} onCancel={vi.fn()} isSubmitting={false} />);
    fillRequiredFields();
    const button = submitButton();

    // Inside one act() React does not re-render between the two clicks, so the button is still
    // enabled for the second one, as it is in the browser until isPending arrives.
    act(() => {
      button.click();
      button.click();
    });

    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it('locks itself while its submission is pending, even when the caller passes no isSubmitting', () => {
    const onSubmit = vi.fn<SubmitLink>().mockReturnValue(deferred().promise);
    render(<LinkProductForm onSubmit={onSubmit} onCancel={vi.fn()} />);
    fillRequiredFields();

    fireEvent.click(submitButton());

    expect(submitButton().disabled).toBe(true);
    expect(submitButton().textContent).toBe('Linking...');
    // A submit that does not go through the button (Enter in a field, requestSubmit) is refused too.
    fireEvent.submit(theForm());
    fireEvent.click(submitButton());
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it('refuses to submit while the caller reports a submission in progress', () => {
    const onSubmit = vi.fn<SubmitLink>().mockReturnValue(deferred().promise);
    render(<LinkProductForm onSubmit={onSubmit} onCancel={vi.fn()} isSubmitting />);
    fillRequiredFields();

    expect(submitButton().disabled).toBe(true);
    expect(submitButton().textContent).toBe('Linking...');
    fireEvent.submit(theForm());
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it('unlocks once the submission succeeds, so a new link can be submitted', async () => {
    const first = deferred();
    const onSubmit = vi
      .fn<SubmitLink>()
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(deferred().promise);
    render(<LinkProductForm onSubmit={onSubmit} onCancel={vi.fn()} />);
    fillRequiredFields();

    fireEvent.click(submitButton());
    expect(submitButton().disabled).toBe(true);

    await act(async () => {
      first.resolve();
    });

    expect(submitButton().disabled).toBe(false);
    expect(submitButton().textContent).toBe('Link Product');
    fireEvent.click(submitButton());
    expect(onSubmit).toHaveBeenCalledTimes(2);
  });

  it('unlocks for a retry after the submission fails, without an unhandled rejection', async () => {
    const first = deferred();
    const calls: CreateCompetitorProductRequest[] = [];
    // A plain function, not vi.fn(): a vi.fn() attaches its own handlers to a promise it returns
    // (for mock.settledResults), which would hide a rejection the form leaves unhandled.
    const onSubmit: SubmitLink = (link) => {
      calls.push(link);
      return calls.length === 1 ? first.promise : deferred().promise;
    };
    render(<LinkProductForm onSubmit={onSubmit} onCancel={vi.fn()} />);
    fillRequiredFields();

    fireEvent.click(submitButton());
    await act(async () => {
      first.reject(new Error('Request failed with status code 500'));
    });
    await nextMacrotask();

    expect(unhandledRejections).toEqual([]);
    expect(submitButton().disabled).toBe(false);
    expect(submitButton().textContent).toBe('Link Product');

    fireEvent.click(submitButton());
    expect(calls).toEqual([expectedLink, expectedLink]);
  });

  it('neither submits nor locks when the competitor product name is blank', () => {
    const onSubmit = vi.fn<SubmitLink>().mockReturnValue(deferred().promise);
    render(<LinkProductForm onSubmit={onSubmit} onCancel={vi.fn()} />);
    fillRequiredFields();
    fireEvent.change(screen.getByPlaceholderText(NAME_PLACEHOLDER), { target: { value: '   ' } });

    fireEvent.submit(theForm());
    expect(onSubmit).not.toHaveBeenCalled();

    fireEvent.change(screen.getByPlaceholderText(NAME_PLACEHOLDER), {
      target: { value: 'Acme Widget XL' },
    });
    fireEvent.click(submitButton());
    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit).toHaveBeenCalledWith(expectedLink);
  });
});

describe('LinkProductForm price', () => {
  it('has a price that the API cannot store refused at the field, by the browser', () => {
    render(<LinkProductForm onSubmit={vi.fn<SubmitLink>()} onCancel={vi.fn()} />);
    const price = screen.getByPlaceholderText<HTMLInputElement>('0.00');

    fireEvent.change(price, { target: { value: '100000000' } });
    expect(price.validity.rangeOverflow).toBe(true);

    fireEvent.change(price, { target: { value: '99999999.99' } });
    expect(price.validity.rangeOverflow).toBe(false);
  });
});
