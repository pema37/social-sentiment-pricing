// frontend/app/(dashboard)/__tests__/two-accounts.test.tsx
//
// Two accounts in two tabs of one browser (2026-12-31). The tabs share the session cookies: after a
// sign-in as somebody else in one of them, the other went on under the first account's name with the
// second one's data, and saved into it. It starts again now.
//
// The real gate, auth store, token module and API client. Stand-ins: fetch, which goes by the bearer
// or else by the cookie, as the API does; the router, the shell and the embedded provider.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';

const mocks = vi.hoisted(() => ({ push: vi.fn() }));

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: mocks.push, replace: mocks.push }) }));
vi.mock('@/lib/context/shopify-embedded', () => ({
  ShopifyEmbeddedProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
  useShopifyEmbedded: () => ({ mode: 'standalone', isEmbedded: false, session: null }),
}));
vi.mock('@/components/layout', () => ({
  DashboardShell: ({ children }: { children: ReactNode }) => <div data-testid="shell">{children}</div>,
  SessionCheckFailed: () => <p>ActualPrice is not answering</p>,
}));

import DashboardLayout from '@/app/(dashboard)/layout';
import { apiClient } from '@/lib/api/client';
import { setSessionMode } from '@/lib/auth/embedded-session';
import { getBearerToken, removeAllTokens, setToken } from '@/lib/auth/token';
import { useAuthStore } from '@/lib/stores/auth-store';

const API = 'https://api.example.test';
const PRODUCTS = '/api/v1/products/';
const ANNA = 'user-anna';
const BEN = 'user-ben';

/** An access token; the odd claim puts both characters into it that base64url writes in another way. */
function tokenOf(userId: string): string {
  const claims = btoa(JSON.stringify({ odd: '>>>???', sub: userId }));
  return `head.${claims.replace(/\+/g, '-').replace(/\//g, '_').replace(/=/g, '')}.signature`;
}

const accountOf = (userId: string) => ({
  id: userId,
  email: `${userId}@example.test`,
  full_name: userId,
  role: 'USER',
  is_active: true,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: null,
});

/** Whose session the browser's cookies hold. */
let cookiesOf: string | null;
/** The access tokens that have run out. */
let expired: string[];
/** "path as account" of every request, in order. */
let sent: string[];
let assigned: string[];
const realLocation = window.location;

const json = (status: number, body: unknown) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

async function answer(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const path = String(input).replace(API, '');
  const bearer = new Headers(init?.headers).get('Authorization')?.replace('Bearer ', '');
  const account = [ANNA, BEN].find((userId) => bearer === tokenOf(userId)) ?? cookiesOf;
  sent.push(`${path} as ${path.includes('/auth/refresh') ? cookiesOf : account}`);
  if (path === '/api/v1/auth/logout') return json(200, { message: 'Logged out' });
  if (path === '/api/v1/auth/login') {
    cookiesOf = BEN;
    return json(200, { access_token: tokenOf(BEN), refresh_token: 'unused' });
  }
  if (path === '/api/v1/auth/refresh') {
    return cookiesOf ? json(200, { access_token: tokenOf(cookiesOf), refresh_token: 'unused' }) : json(401, {});
  }
  if (!account || (bearer && expired.includes(bearer))) return json(401, { detail: 'Could not validate credentials' });
  return json(200, path === '/api/v1/auth/me' ? accountOf(account) : { items: [], as: account });
}

/** What this tab is told when another one writes to localStorage. */
const otherTabWrites = (key: string, newValue: string | null) =>
  act(async () => {
    window.dispatchEvent(new StorageEvent('storage', { key, newValue }));
  });

beforeEach(() => {
  mocks.push.mockReset();
  cookiesOf = ANNA;
  expired = [];
  sent = [];
  assigned = [];
  localStorage.clear();
  removeAllTokens();
  vi.stubGlobal('fetch', vi.fn(answer));
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  useAuthStore.setState({
    user: null,
    isAuthenticated: false,
    isLoading: true,
    signedOut: false,
    sessionCheckFailed: false,
  });
  Object.defineProperty(window, 'location', {
    configurable: true,
    value: {
      pathname: '/products',
      search: '',
      get href() {
        return 'https://app.example.test/products';
      },
      set href(url: string) {
        assigned.push(url);
      },
    },
  });
  document.cookie = 'ssp_auth=1; path=/; Secure';
});

afterEach(() => {
  setSessionMode('standalone');
  document.cookie = 'ssp_auth=; path=/; max-age=0; Secure';
  Object.defineProperty(window, 'location', { configurable: true, value: realLocation });
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

/** A tab that shows a page of Anna's. */
async function openAnnasPage() {
  render(<DashboardLayout>a page of Anna</DashboardLayout>);
  await screen.findByText('a page of Anna');
}

describe('a tab of the dashboard', () => {
  it.each([
    ['signs in as somebody else', BEN],
    ['signs out', null],
  ])('leaves the page when another tab %s', async (_what, userId) => {
    await openAnnasPage();

    await otherTabWrites('ssp_account', userId);

    expect(screen.queryByText('a page of Anna')).toBeNull();
    expect(useAuthStore.getState().user).toBeNull();
    expect(assigned).toEqual(['/dashboard']); // loaded again; the middleware sends a visitor to /login
    expect(mocks.push).not.toHaveBeenCalled();
    expect(document.cookie).toContain('ssp_auth=1'); // the other tab's account needs it
  });

  it('stays when another tab signs in as the same account, or writes something else', async () => {
    await openAnnasPage();

    await otherTabWrites('ssp_account', ANNA);
    await otherTabWrites('something else', BEN);

    expect(screen.getByText('a page of Anna')).toBeTruthy();
    expect(assigned).toEqual([]);
  });

  it('sends nothing as the account of another tab when its own token has run out', async () => {
    await openAnnasPage();
    setToken(tokenOf(ANNA));
    expired = [tokenOf(ANNA)];
    cookiesOf = BEN;
    sent = [];

    await act(async () => {
      await expect(apiClient(PRODUCTS, { method: 'POST', body: { name: 'Desk Lamp' } })).rejects.toMatchObject({ status: 503 });
    });

    expect(sent).toEqual([`${PRODUCTS} as ${ANNA}`, `/api/v1/auth/refresh as ${BEN}`]);
    expect(getBearerToken()).toBe(tokenOf(ANNA));
    expect(screen.queryByText('a page of Anna')).toBeNull();
    expect(assigned).toEqual(['/dashboard']);
  });

  it('goes on with the new token of its own account', async () => {
    await openAnnasPage();
    setToken('run-out');
    expired = ['run-out'];

    await expect(apiClient(PRODUCTS)).resolves.toMatchObject({ as: ANNA });

    expect(getBearerToken()).toBe(tokenOf(ANNA));
    expect(assigned).toEqual([]);
  });
});

describe('what a tab tells the others', () => {
  it('whose session it found, who signed in, and that nobody is signed in', async () => {
    await openAnnasPage();
    expect(localStorage.getItem('ssp_account')).toBe(ANNA);

    await act(async () => {
      await useAuthStore.getState().login('ben@example.test', 'a password');
    });
    expect(localStorage.getItem('ssp_account')).toBe(BEN);

    await act(async () => {
      await useAuthStore.getState().logout();
    });
    expect(localStorage.getItem('ssp_account')).toBeNull();
  });

  it('nothing from a page in the Shopify admin', async () => {
    vi.resetModules(); // a document keeps the session mode it was given
    (await import('@/lib/auth/embedded-session')).setSessionMode('embedded');
    const { useAuthStore: inTheAdmin } = await import('@/lib/stores/auth-store');
    localStorage.setItem('ssp_account', ANNA);

    await inTheAdmin.getState().logout();

    expect(localStorage.getItem('ssp_account')).toBe(ANNA);
  });

  it('nothing where the browser stores nothing', async () => {
    vi.stubGlobal('localStorage', undefined);
    await openAnnasPage();
    await waitFor(() => expect(useAuthStore.getState().user?.id).toBe(ANNA));
  });
});
