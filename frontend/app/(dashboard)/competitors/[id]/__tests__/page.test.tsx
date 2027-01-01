// frontend/app/(dashboard)/competitors/[id]/__tests__/page.test.tsx
//
// BUG-110 at the page. The BUGS.md entry said the competitor page passed LinkProductForm a
// static `isSubmitting`; it never did (it has passed useCreateCompetitorProduct().isPending
// since the page was added), and the first test pins that. The duplicate links came from the
// form: isPending reaches it a render after the click, and a second click in between created
// a second link. A failed link also left an unhandled promise rejection behind.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, act, within } from '@testing-library/react';
import type { Competitor, CreateCompetitorProductRequest } from '@/types';

type CreateLink = (link: CreateCompetitorProductRequest) => Promise<unknown>;

const mocks = vi.hoisted(() => {
  const competitor: Competitor = {
    id: 'comp-1',
    user_id: 'user-1',
    name: 'Acme',
    website: null,
    description: null,
    scraping_config: null,
    is_active: true,
    scrape_frequency_minutes: 60,
    last_scraped_at: null,
    consecutive_failures: 0,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
  };
  return {
    competitor,
    product: { id: 'prod-1', name: 'Widget', current_price: 19.99 },
    createPending: false,
    createLink: vi.fn<CreateLink>(),
    refetch: vi.fn(),
    linked: { data: { items: [] }, isLoading: false, isError: false } as object,
  };
});

vi.mock('next/navigation', () => ({
  useParams: () => ({ id: 'comp-1' }),
}));

vi.mock('@/lib/hooks/use-competitors', () => ({
  useCompetitor: () => ({ data: mocks.competitor, isLoading: false, error: null }),
  useCompetitorProducts: () => mocks.linked,
  useUpdateCompetitor: () => ({ mutateAsync: vi.fn(), isPending: false }),
  // CompetitorProductCard's actions.
  useDeleteCompetitorProduct: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useScrapeCompetitorPrice: () => ({ mutate: vi.fn(), isPending: false }),
  useCreateCompetitorProduct: () => ({
    mutateAsync: mocks.createLink,
    isPending: mocks.createPending,
  }),
  // LinkProductForm's competitor list.
  useCompetitors: () => ({
    data: { items: [mocks.competitor] },
    isLoading: false,
    isError: false,
    refetch: mocks.refetch,
  }),
}));

vi.mock('@/lib/hooks/use-products', () => ({
  useProducts: () => ({
    data: { items: [mocks.product] },
    isLoading: false,
    isError: false,
    refetch: mocks.refetch,
  }),
}));

import CompetitorDetailPage from '../page';

const FORM_TITLE = 'Link Competitor Product';
const NAME_PLACEHOLDER = 'e.g., Premium Widget XL';

/** A promise the test settles by hand, standing in for mutateAsync's request. */
function deferred() {
  let resolve!: () => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<void>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

/** Opens the Link Product modal from the page header and fills it in; returns its form. */
function openAndFillLinkForm() {
  fireEvent.click(screen.getByRole('button', { name: 'Link Product' }));
  const nameInput = screen.getByPlaceholderText(NAME_PLACEHOLDER);
  const form = nameInput.closest('form');
  if (!form) throw new Error('the Link Product modal has no form');

  // The competitor is preselected by the page; pick the product and name the match.
  const [productSelect] = within(form).getAllByRole('combobox');
  fireEvent.change(productSelect, { target: { value: 'prod-1' } });
  fireEvent.change(nameInput, { target: { value: 'Acme Widget XL' } });
  return form;
}

function submitButtonIn(form: HTMLFormElement) {
  return within(form).getByRole<HTMLButtonElement>('button', {
    name: /^(Link Product|Linking\.\.\.)$/,
  });
}

function nextMacrotask() {
  return new Promise<void>((resolve) => setTimeout(resolve, 0));
}

let unhandledRejections: unknown[];
const recordUnhandledRejection = (reason: unknown) => {
  unhandledRejections.push(reason);
};

describe('CompetitorDetailPage: the linked products', () => {
  const nothingLinked = mocks.linked;

  afterEach(() => {
    mocks.linked = nothingLinked;
  });

  it('are not said to be none when they could not be loaded', () => {
    const refetch = vi.fn();
    mocks.linked = { data: undefined, isLoading: false, isError: true, refetch };
    render(<CompetitorDetailPage />);

    const message = screen.getByRole('alert');
    expect(message.textContent).toBe('The linked products could not be loaded. Try again');
    expect(screen.queryByText('No products linked yet')).toBeNull();
    fireEvent.click(within(message).getByRole('button', { name: 'Try again' }));
    expect(refetch).toHaveBeenCalledOnce();
  });

  it('say which of your products each one is linked to, and how far its price is from yours (BUG-1157)', () => {
    const link = {
      id: 'cp-1',
      competitor_product_name: 'Acme Widget XL',
      current_price: '8.00',
      currency: 'CAD',
      store_currency: 'CAD',
      is_active: true,
      your_product_name: 'Widget',
      your_current_price: '10.00',
    };
    // The form that links a product takes a price of 0. There is no percentage of it.
    const given = { ...link, id: 'cp-2', competitor_product_name: 'Acme Sample', current_price: '0.00' };
    mocks.linked = { data: { items: [link, given] }, isLoading: false, isError: false };
    render(<CompetitorDetailPage />);

    expect(screen.getByText('Acme Widget XL')).toBeTruthy();
    expect(screen.getAllByText('vs. Widget')).toHaveLength(2);
    const texts = (label: string) => screen.getAllByText(label).map((shown) => shown.parentElement?.textContent);
    expect(texts('Your Price')).toEqual(['Your PriceCAD 10.00', 'Your PriceCAD 10.00']);
    expect(texts('Difference')).toEqual(['Difference+2.00(+25.0%)', 'Difference+10.00']);
  });

  it('are said to be none when there are none', () => {
    render(<CompetitorDetailPage />);

    expect(screen.getByText('No products linked yet')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });
});

describe('CompetitorDetailPage Link Product (BUG-110)', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.createLink.mockReset();
    mocks.createPending = false;
    unhandledRejections = [];
    process.on('unhandledRejection', recordUnhandledRejection);
  });

  afterEach(() => {
    process.off('unhandledRejection', recordUnhandledRejection);
  });

  it("gives the form the create mutation's live pending state, not a fixed value", () => {
    const view = render(<CompetitorDetailPage />);
    const form = openAndFillLinkForm();
    expect(submitButtonIn(form).disabled).toBe(false);
    expect(submitButtonIn(form).textContent).toBe('Link Product');

    mocks.createPending = true;
    view.rerender(<CompetitorDetailPage />);
    expect(submitButtonIn(form).disabled).toBe(true);
    expect(submitButtonIn(form).textContent).toBe('Linking...');

    mocks.createPending = false;
    view.rerender(<CompetitorDetailPage />);
    expect(submitButtonIn(form).disabled).toBe(false);
    expect(submitButtonIn(form).textContent).toBe('Link Product');
  });

  it('creates one link when Link Product is clicked twice before isPending arrives', () => {
    mocks.createLink.mockReturnValue(deferred().promise);
    render(<CompetitorDetailPage />);
    const button = submitButtonIn(openAndFillLinkForm());

    act(() => {
      button.click();
      button.click();
    });

    expect(mocks.createLink).toHaveBeenCalledTimes(1);
    expect(mocks.createLink).toHaveBeenCalledWith({
      competitor_id: 'comp-1',
      product_id: 'prod-1',
      competitor_product_name: 'Acme Widget XL',
      competitor_product_url: undefined,
      current_price: undefined,
      currency: undefined, // the store's own (BUG-625)
      notes: undefined,
    });
  });

  it('closes the form once the link is created', async () => {
    const created = deferred();
    mocks.createLink.mockReturnValue(created.promise);
    render(<CompetitorDetailPage />);
    fireEvent.click(submitButtonIn(openAndFillLinkForm()));
    expect(screen.getByRole('heading', { name: FORM_TITLE })).toBeTruthy();

    await act(async () => {
      created.resolve();
    });

    expect(screen.queryByRole('heading', { name: FORM_TITLE })).toBeNull();
    expect(mocks.createLink).toHaveBeenCalledTimes(1);
  });

  it('keeps the form open for a retry when creating the link fails, without an unhandled rejection', async () => {
    const failed = deferred();
    mocks.createLink.mockReturnValueOnce(failed.promise).mockReturnValueOnce(deferred().promise);
    render(<CompetitorDetailPage />);
    const form = openAndFillLinkForm();
    fireEvent.click(submitButtonIn(form));

    // useCreateCompetitorProduct's onError shows the toast; mutateAsync still rejects.
    await act(async () => {
      failed.reject(new Error('Request failed with status code 500'));
    });
    await nextMacrotask();

    expect(unhandledRejections).toEqual([]);
    expect(screen.getByRole('heading', { name: FORM_TITLE })).toBeTruthy();
    expect(submitButtonIn(form).disabled).toBe(false);

    fireEvent.click(submitButtonIn(form));
    expect(mocks.createLink).toHaveBeenCalledTimes(2);
  });
});
