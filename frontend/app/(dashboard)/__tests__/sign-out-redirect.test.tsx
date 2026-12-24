// frontend/app/(dashboard)/__tests__/sign-out-redirect.test.tsx

/**
 * After Sign Out the tab ends on plain /login, without ?redirect=<the last page>.
 *
 * The standalone gate sends a visitor who is not signed in to /login?redirect=<this page>, so that
 * signing in brings them back (the Shopify claim page needs its integration_id). Sign Out also
 * leaves the store signed out, and the gate took that for the same case: useSignOut pushed
 * /login, then the gate pushed /login?redirect=<the page>, and Next's router keeps the newer of
 * two pending navigations. The next account signed in on the tab then landed on the previous
 * account's last page, which also stayed visible in the URL. The store now records an explicit
 * Sign Out (signedOut), and the gate sends it to plain /login.
 *
 * Real gate (app/(dashboard)/layout.tsx), real auth store, real DashboardShell with its three
 * Sign Out buttons, real API client against the MSW handlers.
 */

import type { ReactNode } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { useAuthStore } from '@/lib/stores/auth-store';
import type { User } from '@/types';

const mocks = vi.hoisted(() => ({ push: vi.fn() }));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push }),
  usePathname: () => window.location.pathname,
}));

vi.mock('@/lib/context/shopify-embedded', () => ({
  ShopifyEmbeddedProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
  useShopifyEmbedded: () => ({ mode: 'standalone', isEmbedded: false, shopDomain: null, session: null }),
}));

vi.mock('@/components/features/alerts', () => ({
  AlertsRealtimeProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
  NotificationBell: () => null,
}));

import DashboardLayout from '@/app/(dashboard)/layout';

const API = 'http://localhost:8000/api/v1';
const LAST_PAGE = '/products/prod-of-A?tab=history';

const MERCHANT: User = {
  id: 'u-1',
  email: 'merchant@example.com',
  full_name: 'Merchant',
  role: 'USER',
  is_active: true,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: null,
};

/** The URLs pushed so far. */
const pushes = (): string[] => mocks.push.mock.calls.map(([url]) => String(url));

/** Lets pending effects and promise callbacks run. */
const settle = () => new Promise((resolve) => setTimeout(resolve, 20));

function renderDashboard() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <DashboardLayout>
        <p>Product history of A</p>
      </DashboardLayout>
    </QueryClientProvider>
  );
}

type Finder = () => HTMLElement;

const SIGN_OUT_BUTTONS: Array<[string, Finder]> = [
  ['the Topbar', () => within(screen.getByRole('banner')).getByTitle('Logout')],
  ['the Sidebar', () => screen.getByRole('button', { name: /Sign Out/ })],
  [
    'the mobile header',
    () => {
      const topbar = screen.getByRole('banner');
      const button = screen.getAllByTitle('Logout').find((candidate) => !topbar.contains(candidate));
      if (!button) throw new Error('no Logout button outside the Topbar');
      return button;
    },
  ],
];

describe('the standalone gate after Sign Out (real gate and store)', () => {
  beforeEach(() => {
    mocks.push.mockReset();
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    // A fresh tab: nothing known yet, no Sign Out on it.
    useAuthStore.setState({
      user: null,
      isAuthenticated: false,
      isLoading: true,
      signedOut: false,
      sessionCheckFailed: false,
    });
    window.history.replaceState({}, '', LAST_PAGE);
    server.use(http.get(`${API}/auth/me`, () => HttpResponse.json(MERCHANT)));
  });

  afterEach(() => {
    document.cookie = 'ssp_auth=; path=/; max-age=0';
    window.history.replaceState({}, '', '/');
    vi.unstubAllEnvs();
  });

  it.each(SIGN_OUT_BUTTONS)('Sign Out in %s ends on plain /login', async (_label, findButton) => {
    document.cookie = 'ssp_auth=1; path=/'; // the hint cookie a sign-in sets
    renderDashboard();
    await screen.findByText('Product history of A');
    expect(pushes()).toEqual([]);

    fireEvent.click(findButton());
    await settle();

    expect(pushes().length).toBeGreaterThan(0);
    // Next's router keeps the newest pending navigation: the last push is where the tab ends.
    expect(pushes().at(-1)).toBe('/login');
    expect(pushes().filter((url) => url.includes('redirect'))).toEqual([]);
  });

  it('still sends a visitor who did not sign out to login with the page to come back to', async () => {
    // No session on this tab (no hint cookie): not a Sign Out.
    renderDashboard();

    await waitFor(() => expect(pushes()).toHaveLength(1));
    const url = new URL(pushes()[0], 'https://app.example');
    expect(url.pathname).toBe('/login');
    expect(url.searchParams.get('redirect')).toBe(LAST_PAGE);
  });
});
