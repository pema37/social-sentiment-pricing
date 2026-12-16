// frontend/lib/hooks/__tests__/use-auth.test.tsx

/**
 * The query cache belongs to the signed-in account.
 *
 * useSignOut forgets it and leaves at once, while the store tells the server in the
 * background. useClearQueryCacheOnUserChange (mounted by Providers) is the backstop: when a
 * different account signs in on the tab, whatever ended the previous session, it starts from
 * an empty cache. Until 2026-12-10 the next account could be served the previous one's data.
 */

import type { ReactNode } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { removeAllTokens } from '@/lib/auth/token';
import { useAuthStore } from '@/lib/stores/auth-store';
import type { User } from '@/types';

const mocks = vi.hoisted(() => ({ push: vi.fn() }));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push }),
}));

import { useClearQueryCacheOnUserChange, useLogin, useSignOut } from '@/lib/hooks/use-auth';

const API = 'http://localhost:8000/api/v1';
const CACHED = ['products', 'list', { page: 1 }];

const MERCHANT: User = {
  id: 'u-1',
  email: 'merchant@example.com',
  full_name: 'Merchant',
  role: 'USER',
  is_active: true,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: null,
};
const OTHER: User = { ...MERCHANT, id: 'u-2', email: 'other@example.com', full_name: 'Other' };

function cacheWithData() {
  const queryClient = new QueryClient();
  queryClient.setQueryData(CACHED, { items: [{ id: 'p-1', name: 'Desk Lamp' }] });
  return queryClient;
}

/** The API signs in `user`. */
function serveSignIn(user: User) {
  server.use(
    http.post(`${API}/auth/login`, () => HttpResponse.json({ access_token: 'access', token_type: 'bearer' })),
    http.get(`${API}/auth/me`, () => HttpResponse.json(user))
  );
}

describe('useClearQueryCacheOnUserChange', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    useAuthStore.setState({ user: MERCHANT, isAuthenticated: true, isLoading: false });
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    removeAllTokens();
  });

  it('forgets the cached data when a different account signs in', async () => {
    const queryClient = cacheWithData();
    renderHook(() => useClearQueryCacheOnUserChange(queryClient));
    serveSignIn(OTHER);

    // A session that ended without Sign Out (it expired, or another tab signed out).
    act(() => useAuthStore.setState({ user: null, isAuthenticated: false }));
    expect(queryClient.getQueryData(CACHED)).toBeDefined();

    await act(() => useAuthStore.getState().login('other@example.com', 'pw'));

    expect(useAuthStore.getState().user?.id).toBe(OTHER.id);
    expect(queryClient.getQueryData(CACHED)).toBeUndefined();
  });

  it('keeps the cached data when the same account signs in again', async () => {
    const queryClient = cacheWithData();
    renderHook(() => useClearQueryCacheOnUserChange(queryClient));
    serveSignIn(MERCHANT);

    act(() => useAuthStore.setState({ user: null, isAuthenticated: false }));
    await act(() => useAuthStore.getState().login('merchant@example.com', 'pw'));

    expect(queryClient.getQueryData(CACHED)).toBeDefined();
  });

  it('stops watching when unmounted', () => {
    const queryClient = cacheWithData();
    const { unmount } = renderHook(() => useClearQueryCacheOnUserChange(queryClient));

    unmount();
    act(() => useAuthStore.setState({ user: OTHER }));

    expect(queryClient.getQueryData(CACHED)).toBeDefined();
  });
});

describe('useSignOut', () => {
  let logoutRequests: number;

  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    mocks.push.mockReset();
    logoutRequests = 0;
    useAuthStore.setState({ user: MERCHANT, isAuthenticated: true, isLoading: false });
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('signs out here, forgets the cache and leaves at once; the server is told once', async () => {
    let answer: () => void = () => {};
    server.use(
      http.post(`${API}/auth/logout`, async () => {
        logoutRequests += 1;
        await new Promise<void>((resolve) => (answer = resolve));
        return HttpResponse.json({ message: 'Logged out' });
      })
    );
    const queryClient = cacheWithData();
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(() => useSignOut(), { wrapper });

    act(() => result.current());

    expect(useAuthStore.getState()).toMatchObject({ user: null, isAuthenticated: false });
    expect(queryClient.getQueryData(CACHED)).toBeUndefined();
    expect(mocks.push).toHaveBeenCalledTimes(1);
    expect(mocks.push).toHaveBeenCalledWith('/login');

    await vi.waitFor(() => expect(logoutRequests).toBe(1));
    answer();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(mocks.push).toHaveBeenCalledTimes(1);
  });
});

/**
 * useLogin goes where the `redirect` query parameter asks, when it is a path on this site
 * (BUG-102). Until 2026-12-11 it first read a path kept in sessionStorage under
 * 'redirectAfterLogin', which any script on the page can write, and nothing in the app wrote.
 */
describe('useLogin', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    mocks.push.mockReset();
    serveSignIn(MERCHANT);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllEnvs();
    removeAllTokens();
    window.sessionStorage.clear();
    window.history.replaceState({}, '', '/');
  });

  /** Signs in with useLogin on `loginUrl`, and returns where it went. */
  async function signInOn(loginUrl: string): Promise<string> {
    window.history.replaceState({}, '', loginUrl);
    const queryClient = new QueryClient();
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(() => useLogin(), { wrapper });

    await act(() => result.current.mutateAsync({ email: 'merchant@example.com', password: 'pw' }));

    expect(mocks.push).toHaveBeenCalledTimes(1);
    return String(mocks.push.mock.calls[0][0]);
  }

  it('goes to the page ?redirect= names, query string included', async () => {
    const claim = '/integrations/claim?integration_id=7f3c&platform=shopify';

    expect(await signInOn(`/login?redirect=${encodeURIComponent(claim)}`)).toBe(claim);
  });

  it('goes to the dashboard when ?redirect= names another site', async () => {
    expect(await signInOn(`/login?redirect=${encodeURIComponent('//evil.example')}`)).toBe('/dashboard');
  });

  it('ignores a path left in sessionStorage, and does not use sessionStorage at all', async () => {
    window.sessionStorage.setItem('redirectAfterLogin', '/pricing');
    const getItem = vi.spyOn(Storage.prototype, 'getItem');
    const removeItem = vi.spyOn(Storage.prototype, 'removeItem');

    expect(await signInOn('/login')).toBe('/dashboard');

    expect(getItem).not.toHaveBeenCalled();
    expect(removeItem).not.toHaveBeenCalled();
  });
});
