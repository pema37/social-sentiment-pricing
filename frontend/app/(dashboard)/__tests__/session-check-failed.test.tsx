// frontend/app/(dashboard)/__tests__/session-check-failed.test.tsx
//
// Opening the dashboard while nothing answers whether the visitor is signed in (2026-12-23): the
// server restarting, no network. The auth store took that for the end of the session, cleared the
// hint cookie and the gate sent a signed-in merchant to /login. Now the session is kept and the
// gate shows a card: "Try again" checks once more, "Sign in again" is a Sign Out (the middleware
// sends a visitor of /login who still holds the hint cookie back into the app, so a session that
// can never be checked needs that way out).
//
// The real gate, auth store, sign-out hook, token module and API client; fetch is the stand-in,
// and the router, the shell and the embedded provider (a top-level page).

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';

const mocks = vi.hoisted(() => ({ push: vi.fn() }));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push, replace: mocks.push }),
}));
vi.mock('@/lib/context/shopify-embedded', () => ({
  ShopifyEmbeddedProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
  useShopifyEmbedded: () => ({ mode: 'standalone', isEmbedded: false, session: null }),
}));
vi.mock('@/components/layout', async () => ({
  DashboardShell: ({ children }: { children: ReactNode }) => <div data-testid="shell">{children}</div>,
  SessionCheckFailed: (await import('@/components/layout/SessionCheckFailed')).SessionCheckFailed,
}));

import DashboardLayout from '@/app/(dashboard)/layout';
import { useAuthStore } from '@/lib/stores/auth-store';

const API = 'https://api.example.test';
const ME = `${API}/api/v1/auth/me`;
const REFRESH = `${API}/api/v1/auth/refresh`;
const LOGOUT = `${API}/api/v1/auth/logout`;
const HINT = 'ssp_auth=1';
const CARD = 'ActualPrice is not answering';
const PAGE = '/products?page=2';

const USER = {
  id: 'user-1',
  email: 'merchant@example.test',
  full_name: 'Merchant',
  role: 'USER',
  is_active: true,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: null,
};

type Answer = { status: number; body: unknown } | 'network';

const SIGNED_IN: Answer = { status: 200, body: USER };
const REFUSED: Answer = { status: 401, body: { detail: 'Could not validate credentials' } };

const fetchMock = vi.fn<typeof fetch>();
let me: Answer;
let refresh: Answer;

function answerTo(answer: Answer): Promise<Response> {
  if (answer === 'network') return Promise.reject(new TypeError('Failed to fetch'));
  const { status, body } = answer;
  return Promise.resolve({ ok: status < 400, status, json: async () => body } as unknown as Response);
}

function callsTo(url: string): number {
  return fetchMock.mock.calls.filter(([input]) => String(input) === url).length;
}

const realLocation = window.location;
let assigned: string[];

beforeEach(() => {
  mocks.push.mockReset();
  me = SIGNED_IN;
  refresh = REFUSED;
  fetchMock.mockReset().mockImplementation((input) => {
    const url = String(input);
    if (url === ME) return answerTo(me);
    if (url === REFRESH) return answerTo(refresh);
    if (url === LOGOUT) return answerTo({ status: 200, body: { message: 'Logged out' } });
    return Promise.reject(new Error(`unexpected request ${url}`));
  });
  vi.stubGlobal('fetch', fetchMock);
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  useAuthStore.setState({
    user: null,
    isAuthenticated: false,
    isLoading: true,
    signedOut: false,
    sessionCheckFailed: false,
  });
  assigned = [];
  const [pathname, search] = [PAGE.split('?')[0], `?${PAGE.split('?')[1]}`];
  Object.defineProperty(window, 'location', {
    configurable: true,
    value: {
      pathname,
      search,
      get href() {
        return `https://app.example.test${PAGE}`;
      },
      set href(url: string) {
        assigned.push(url);
      },
    },
  });
  // The browser of a signed-in merchant who opens a page: the hint cookie, and nothing in memory.
  document.cookie = `${HINT}; path=/; Secure`;
});

afterEach(() => {
  document.cookie = 'ssp_auth=; path=/; max-age=0; Secure';
  Object.defineProperty(window, 'location', { configurable: true, value: realLocation });
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

function renderDashboard() {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <DashboardLayout>page</DashboardLayout>
    </QueryClientProvider>
  );
}

/** Nothing sent the visitor anywhere, by the router or by a page load. */
async function expectNoNavigation() {
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 20));
  });
  expect(mocks.push).not.toHaveBeenCalled();
  expect(assigned).toEqual([]);
}

describe('the dashboard when the session cannot be checked', () => {
  it.each<[string, () => void]>([
    ['no network', () => (me = 'network')],
    ['the server restarting (502)', () => (me = { status: 502, body: {} })],
    ['a session that cannot be renewed now (401, then 503 for the refresh)', () => {
      me = REFUSED;
      refresh = { status: 503, body: { detail: 'Session service unavailable' } };
    }],
  ])('%s: a card, no login page, and the visitor stays signed in', async (_name, breakIt) => {
    breakIt();

    renderDashboard();

    expect(await screen.findByRole('heading', { level: 2, name: CARD })).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toContain('You have not been signed out');
    expect(screen.queryByText('page')).toBeNull();
    await expectNoNavigation();
    expect(document.cookie).toContain(HINT);
  });

  it('"Try again" checks once more: the card stays while nothing answers, then the page opens', async () => {
    me = 'network';
    renderDashboard();
    const button = await screen.findByRole('button', { name: 'Try again' });
    expect(callsTo(ME)).toBe(1);

    fireEvent.click(button);
    await waitFor(() => expect(callsTo(ME)).toBe(2));
    await waitFor(() => expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Try again' }).disabled).toBe(false));
    expect(screen.getByRole('heading', { level: 2, name: CARD })).toBeTruthy();

    me = SIGNED_IN;
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));

    expect((await screen.findByTestId('shell')).textContent).toBe('page');
    expect(screen.queryByText(CARD)).toBeNull();
    await expectNoNavigation();
  });

  it('"Try again" answered that the session ended: the login page, with the way back', async () => {
    me = 'network';
    renderDashboard();
    const button = await screen.findByRole('button', { name: 'Try again' });

    me = REFUSED;
    fireEvent.click(button);

    await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
    expect(mocks.push.mock.calls[0][0]).toBe(`/login?redirect=${encodeURIComponent(PAGE)}`);
    expect(document.cookie).not.toContain(HINT);
  });

  it('"Sign in again" signs out: the hint cookie goes, and the login page opens', async () => {
    me = 'network';
    renderDashboard();

    fireEvent.click(await screen.findByRole('button', { name: 'Sign in again' }));

    await waitFor(() => expect(mocks.push).toHaveBeenCalledWith('/login'));
    expect(new Set(mocks.push.mock.calls.map(([url]) => url))).toEqual(new Set(['/login']));
    expect(document.cookie).not.toContain(HINT);
    expect(callsTo(LOGOUT)).toBe(1);
    expect(screen.queryByText(CARD)).toBeNull();
  });

  it('a session that ended still goes to the login page, without the card', async () => {
    me = REFUSED;

    renderDashboard();

    await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
    expect(mocks.push.mock.calls[0][0]).toBe(`/login?redirect=${encodeURIComponent(PAGE)}`);
    expect(screen.queryByText(CARD)).toBeNull();
    expect(document.cookie).not.toContain(HINT);
  });
});
