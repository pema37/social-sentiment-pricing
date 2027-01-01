// frontend/components/layout/__tests__/load-failed-notice.test.tsx

/**
 * BUG-1153: after a failed request many cards show what a shop without data sees (0, "No sync
 * history yet."). The dashboard says above the page that something could not be loaded.
 */

import type { ReactNode } from 'react';
import { afterEach, describe, it, expect, vi } from 'vitest';
import { act, render, screen, fireEvent, waitFor } from '@testing-library/react';
import { onlineManager, QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query';
import { ApiError } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';

const location = vi.hoisted(() => ({ pathname: '/dashboard' }));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => location.pathname,
}));
vi.mock('@/lib/hooks/use-auth', () => ({ useSignOut: () => vi.fn() }));
vi.mock('@/lib/context/shopify-embedded', () => ({
  useShopifyEmbedded: () => ({ isEmbedded: false, shopDomain: null }),
}));
vi.mock('@/components/features/alerts', () => ({
  AlertsRealtimeProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
  NotificationBell: () => null,
}));
vi.mock('../Sidebar', () => ({ Sidebar: () => null }));
vi.mock('../Topbar', () => ({ Topbar: () => null }));

import { DashboardShell } from '@/components/layout/DashboardShell';

const serverError = () => new ApiError(500, 'Server error', ErrorCodes.SERVER_ERROR);
const NOTICE = 'Some information could not be loaded. Figures and lists that look empty may not be.';
const KEY = ['products-card'];

/** A card that never says that its request failed, as many do. */
function ProductsCard({ load }: { load: () => Promise<number> }) {
  const { data, isLoading } = useQuery({ queryKey: KEY, queryFn: load });
  return <p>{isLoading ? 'Loading' : `${data ?? 0} products`}</p>;
}

/** Answers that the test gives when it wants to. */
function answers() {
  const waiting: { resolve: (count: number) => void; reject: (error: Error) => void }[] = [];
  const load = vi.fn(() => new Promise<number>((resolve, reject) => waiting.push({ resolve, reject })));
  return { load, last: () => waiting[waiting.length - 1] };
}

function renderPage(page: ReactNode) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const tree = (content: ReactNode) => (
    <QueryClientProvider client={queryClient}>
      <DashboardShell>{content}</DashboardShell>
    </QueryClientProvider>
  );
  const view = render(tree(page));
  const open = (pathname: string, next: ReactNode) => {
    location.pathname = pathname;
    view.rerender(tree(next));
  };
  return { queryClient, open };
}

afterEach(() => {
  location.pathname = '/dashboard';
  vi.restoreAllMocks();
  act(() => onlineManager.setOnline(true));
});

describe('LoadFailedNotice', () => {
  it('says that a card could not be loaded, and "Try again" loads it', async () => {
    const { load, last } = answers();
    renderPage(<ProductsCard load={load} />);
    last().reject(serverError());

    expect((await screen.findByRole('alert')).textContent).toBe(NOTICE);
    expect(screen.getByText('0 products')).toBeTruthy();

    const button = screen.getByRole('button', { name: 'Try again' });
    button.focus();
    fireEvent.click(button);

    // It stays until the answer is there, and a second press asks for nothing.
    expect(await screen.findByText('Loading')).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toBe(NOTICE);
    expect(button.textContent).toBe('Trying again...');
    expect(document.activeElement).toBe(button);
    fireEvent.click(button);
    const focus = vi.spyOn(HTMLElement.prototype, 'focus');
    last().resolve(12);

    expect(await screen.findByText('12 products')).toBeTruthy();
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
    expect(load).toHaveBeenCalledTimes(2);
    // The next Tab goes into the page, not to the menu at the top. A page that was scrolled down stays there.
    await waitFor(() => expect(document.activeElement).not.toBe(document.body));
    expect(document.querySelector('main')?.contains(document.activeElement)).toBe(true);
    expect(focus.mock.calls).toEqual([[{ preventScroll: true }]]);
  });

  it('stays when the second try fails too', async () => {
    const { load, last } = answers();
    renderPage(<ProductsCard load={load} />);
    last().reject(serverError());
    const notice = await screen.findByRole('alert');

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText('Loading')).toBeTruthy();
    expect(screen.getByRole('alert')).toBe(notice); // the same element: it is not read out again
    last().reject(serverError());

    expect(await screen.findByRole('button', { name: 'Try again' })).toBeTruthy();
    expect(await screen.findByText('0 products')).toBeTruthy();
    expect(screen.getByRole('alert')).toBe(notice);
    expect(load).toHaveBeenCalledTimes(2);
  });

  it('leaves the focus alone when it is not on its button any more', async () => {
    const { load, last } = answers();
    const { queryClient } = renderPage(<ProductsCard load={load} />);
    last().reject(serverError());
    const button = await screen.findByRole('button', { name: 'Try again' });
    button.focus();
    fireEvent.click(button);
    last().reject(serverError());
    await waitFor(() => expect(button.textContent).toBe('Try again'));

    act(() => button.blur()); // as by a click somewhere in the page
    const poll = queryClient.refetchQueries({ queryKey: KEY });
    last().resolve(12);
    await act(() => poll);

    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
    expect(screen.getByText('12 products')).toBeTruthy();
    expect(document.activeElement).toBe(document.body);
  });

  it('does not come and go with a query that is polled', async () => {
    const { load, last } = answers();
    const { queryClient } = renderPage(<ProductsCard load={load} />);
    last().reject(serverError());
    const notice = await screen.findByRole('alert');

    const poll = queryClient.refetchQueries({ queryKey: KEY });
    expect(await screen.findByText('Loading')).toBeTruthy();
    expect(screen.getByRole('alert')).toBe(notice);
    last().reject(serverError());
    await act(() => poll);

    expect(await screen.findByText('0 products')).toBeTruthy();
    expect(screen.getByRole('alert')).toBe(notice); // the same element: it is not read out again
  });

  it('is there without a connection, and goes when the connection is back', async () => {
    onlineManager.setOnline(false);
    const load = vi.fn(() => Promise.resolve(12));
    renderPage(<ProductsCard load={load} />);

    expect((await screen.findByRole('alert')).textContent).toBe(NOTICE);
    expect(screen.getByText('0 products')).toBeTruthy();
    expect(load).not.toHaveBeenCalled();

    act(() => onlineManager.setOnline(true));

    expect(await screen.findByText('12 products')).toBeTruthy();
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
  });

  it.each([
    ['no connection to the server', new ApiError(0, 'Network error', ErrorCodes.NETWORK_ERROR)],
    ['a 429', new ApiError(429, 'Too many requests', ErrorCodes.RATE_LIMIT)],
    ['a 502 of the host', new ApiError(502, 'Bad gateway', ErrorCodes.PRICE_PUSH_FAILED)],
    ['a 500 with a code', new ApiError(500, 'No', ErrorCodes.UNKNOWN_ERROR, { detail: { message: 'No', error_code: 'X' } })],
    ['an answer that cannot be read', new SyntaxError('Unexpected token')],
  ])('is there after %s', async (_name, error) => {
    renderPage(<ProductsCard load={() => Promise.reject(error)} />);

    expect((await screen.findByRole('alert')).textContent).toBe(NOTICE);
  });

  it.each([
    ['an answer', () => Promise.resolve(3), '3 products'],
    ['a 404', () => Promise.reject(new ApiError(404, 'Not found', ErrorCodes.NOT_FOUND)), '0 products'],
    ['a refusal', () => Promise.reject(new ApiError(403, 'No', ErrorCodes.AUTHORIZATION_ERROR)), '0 products'],
  ])('says nothing after %s', async (_name, load, text) => {
    renderPage(<ProductsCard load={load} />);

    expect(await screen.findByText(text)).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('says nothing while the page still shows an earlier answer', async () => {
    const load = vi.fn<() => Promise<number>>().mockResolvedValueOnce(12).mockRejectedValue(serverError());
    const { queryClient } = renderPage(<ProductsCard load={load} />);
    expect(await screen.findByText('12 products')).toBeTruthy();

    await act(() => queryClient.refetchQueries({ queryKey: KEY }));

    expect(load).toHaveBeenCalledTimes(2);
    expect(screen.getByText('12 products')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('goes with the page that failed', async () => {
    const { open } = renderPage(<ProductsCard load={() => Promise.reject(serverError())} />);
    expect(await screen.findByRole('alert')).toBeTruthy();

    open('/alerts', <p>another page</p>);

    expect(screen.getByText('another page')).toBeTruthy();
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
  });

  it('is not there while a page that failed before is loaded anew', async () => {
    const { load, last } = answers();
    const { open } = renderPage(<ProductsCard load={load} />);
    last().reject(serverError());
    await screen.findByRole('alert');
    open('/alerts', <p>another page</p>);

    open('/dashboard', <ProductsCard load={load} />);

    expect(await screen.findByText('Loading')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(load).toHaveBeenCalledTimes(2);
    last().reject(serverError());
    expect((await screen.findByRole('alert')).textContent).toBe(NOTICE);
  });

  it('is there at once when a page is opened again without a connection', async () => {
    onlineManager.setOnline(false);
    const { open } = renderPage(<ProductsCard load={() => Promise.resolve(12)} />);
    await screen.findByRole('alert');
    open('/alerts', <p>another page</p>);
    await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());

    open('/dashboard', <ProductsCard load={() => Promise.resolve(12)} />);

    expect((await screen.findByRole('alert')).textContent).toBe(NOTICE);
  });

  it('can be tried again on the next page while the try of the last one is not over', async () => {
    const { load, last } = answers();
    const { open } = renderPage(<ProductsCard load={load} />);
    last().reject(serverError());
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('button', { name: 'Trying again...' })).toBeTruthy();

    function AlertsCard() {
      useQuery({ queryKey: ['alerts-card'], queryFn: () => Promise.reject(serverError()) });
      return <p>alerts</p>;
    }
    open('/alerts', <AlertsCard />);

    expect(await screen.findByRole('button', { name: 'Try again' })).toBeTruthy();
  });
});
