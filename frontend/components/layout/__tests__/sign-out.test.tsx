// frontend/components/layout/__tests__/sign-out.test.tsx

/**
 * Sign Out leaves at once: it forgets the account's cached data and goes to the login page
 * without waiting for the server. The store's logout tells the server in the background
 * (POST /api/v1/auth/logout clears the httpOnly session cookies; the request times out), and
 * its answer, however late, does not navigate again.
 *
 * Until 2026-12-10 the Topbar waited for that request, which had no timeout, before clearing
 * the cache and leaving: while it hung the merchant stayed on the dashboard, and the next
 * account signed in on the tab was served the previous one's cached data. The mobile header
 * and the Sidebar did not clear the cache at all.
 */

import type { ReactNode } from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  logout: vi.fn(),
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push }),
  usePathname: () => '/dashboard',
}));

vi.mock('@/lib/stores/auth-store', () => {
  const state = { user: { email: 'merchant@example.com', full_name: 'Merchant' }, logout: mocks.logout };
  return {
    useAuthStore: (selector?: (s: typeof state) => unknown) => (selector ? selector(state) : state),
    onSignedInUserChange: () => () => {},
  };
});

vi.mock('@/lib/context/shopify-embedded', () => ({
  useShopifyEmbedded: () => ({ isEmbedded: false, shopDomain: null }),
}));

vi.mock('@/components/features/alerts', () => ({
  AlertsRealtimeProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
  NotificationBell: () => null,
}));

import { Topbar } from '@/components/layout/Topbar';
import { DashboardShell } from '@/components/layout/DashboardShell';

const CACHED = ['products', 'list', { page: 1 }];

function renderWithCache(ui: ReactNode) {
  const queryClient = new QueryClient();
  queryClient.setQueryData(CACHED, { items: [{ id: 'p-1', name: 'Desk Lamp' }] });
  render(<QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>);
  return queryClient;
}

/** What the cache held when the app navigated. */
function recordCacheAtNavigation(queryClient: QueryClient) {
  const seen: unknown[] = [];
  mocks.push.mockImplementation(() => seen.push(queryClient.getQueryData(CACHED)));
  return seen;
}

/** The server never answers until `answer()` is called. */
function serverHangs() {
  let answer: () => void = () => {};
  mocks.logout.mockReturnValue(new Promise<void>((resolve) => (answer = resolve)));
  return () => answer();
}

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

describe('Sign Out', () => {
  beforeEach(() => {
    mocks.push.mockReset();
    mocks.logout.mockReset();
  });

  it('in the Topbar: forgets the cached data and goes to the login page without waiting for the server', () => {
    serverHangs();
    const queryClient = renderWithCache(<Topbar />);
    const cacheAtNavigation = recordCacheAtNavigation(queryClient);

    fireEvent.click(screen.getByTitle('Logout'));

    expect(mocks.logout).toHaveBeenCalledTimes(1);
    expect(queryClient.getQueryData(CACHED)).toBeUndefined();
    expect(mocks.push).toHaveBeenCalledTimes(1);
    expect(mocks.push).toHaveBeenCalledWith('/login');
    expect(cacheAtNavigation).toEqual([undefined]);
  });

  it("does not navigate again when the server's answer comes in late", async () => {
    const answer = serverHangs();
    renderWithCache(<Topbar />);

    fireEvent.click(screen.getByTitle('Logout'));
    answer();
    await settle();

    expect(mocks.push).toHaveBeenCalledTimes(1);
  });

  it('forgets again what was fetched with the old session before the server answered', async () => {
    const answer = serverHangs();
    const queryClient = renderWithCache(<Topbar />);

    fireEvent.click(screen.getByTitle('Logout'));
    // A query still mounted refetches while the session cookies still work.
    queryClient.setQueryData(CACHED, { items: [{ id: 'p-2', name: 'Floor Lamp' }] });
    answer();
    await settle();

    expect(queryClient.getQueryData(CACHED)).toBeUndefined();
  });

  it('in the Sidebar: leaves the same way', () => {
    serverHangs();
    const queryClient = renderWithCache(<DashboardShell>page</DashboardShell>);
    const cacheAtNavigation = recordCacheAtNavigation(queryClient);

    fireEvent.click(screen.getByRole('button', { name: /Sign Out/ }));

    expect(mocks.logout).toHaveBeenCalledTimes(1);
    expect(mocks.push).toHaveBeenCalledTimes(1);
    expect(mocks.push).toHaveBeenCalledWith('/login');
    expect(cacheAtNavigation).toEqual([undefined]);
  });

  it('in the mobile header: leaves the same way', () => {
    serverHangs();
    const queryClient = renderWithCache(<DashboardShell>page</DashboardShell>);
    const cacheAtNavigation = recordCacheAtNavigation(queryClient);
    const topbar = screen.getByRole('banner');
    const mobileLogout = screen.getAllByTitle('Logout').find((button) => !topbar.contains(button));
    expect(mobileLogout).toBeDefined();

    fireEvent.click(mobileLogout as HTMLElement);

    expect(mocks.logout).toHaveBeenCalledTimes(1);
    expect(mocks.push).toHaveBeenCalledTimes(1);
    expect(mocks.push).toHaveBeenCalledWith('/login');
    expect(cacheAtNavigation).toEqual([undefined]);
  });
});
