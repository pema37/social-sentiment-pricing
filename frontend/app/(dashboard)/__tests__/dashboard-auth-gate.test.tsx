// frontend/app/(dashboard)/__tests__/dashboard-auth-gate.test.tsx
//
// R10-D2 (2026-12-21, BUG-902's frontend half, design R9 4.4): the layout's gate has three
// branches by the document's mode: 'unknown' (the server render and the first render of a
// hydration) shows a loading card; 'standalone' is the gate as before; 'embedded' (a framed
// document) is EmbeddedGate, which renders the shell and the page only once the sign-in is ready.
// Setup changed on purpose: the provider's stand-in now also gives `mode` ('standalone' in the
// standalone cases) and `session`, `useRouter` gives `replace` (to show it is never called), and
// '@/components/ui' keeps its real Button and Input (the embedded cards use them). No assertion
// of the standalone cases changed.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import type { EmbeddedSession, EmbeddedSessionStatus } from '@/lib/hooks/use-embedded-session';
import type { DocumentMode } from '@/lib/domain/embedded';
import {
  EMBEDDED_SESSION_STATUSES,
  embeddedSessionMessage,
  retryActionOf,
} from '@/lib/domain/embedded-session';

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  replace: vi.fn(),
  retry: vi.fn(),
  refresh: vi.fn(),
  connectStore: vi.fn(),
  auth: { isAuthenticated: false, isLoading: false, signedOut: false, checkAuth: vi.fn() },
  embedded: {
    mode: 'standalone' as DocumentMode,
    isEmbedded: false,
    isSessionReady: false,
    sessionError: null as string | null,
    session: null as unknown,
  },
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push, replace: mocks.replace }),
}));

vi.mock('@/lib/stores/auth-store', () => ({
  useAuthStore: () => mocks.auth,
}));

vi.mock('@/lib/context/shopify-embedded', () => ({
  ShopifyEmbeddedProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
  useShopifyEmbedded: () => mocks.embedded,
}));

vi.mock('@/components/layout', () => ({
  DashboardShell: ({ children }: { children: ReactNode }) => <div data-testid="shell">{children}</div>,
}));

vi.mock('@/components/ui', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/components/ui')>()),
  ErrorBoundary: ({ children }: { children: ReactNode }) => <>{children}</>,
}));

import DashboardLayout from '@/app/(dashboard)/layout';

const CLAIM = '/integrations/claim?integration_id=7f3c&platform=shopify';

describe('DashboardAuthGate (standalone)', () => {
  beforeEach(() => {
    mocks.push.mockReset();
    mocks.auth.isAuthenticated = false;
    mocks.auth.isLoading = false;
    mocks.auth.signedOut = false;
    mocks.embedded.isEmbedded = false;
    mocks.embedded.mode = 'standalone';
  });

  afterEach(() => {
    window.history.replaceState({}, '', '/');
  });

  it('sends a signed-out user to login with the page to come back to, query included', async () => {
    window.history.replaceState({}, '', CLAIM);

    render(<DashboardLayout>page</DashboardLayout>);

    await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
    const url = new URL(mocks.push.mock.calls[0][0], 'https://app.example');
    expect(url.pathname).toBe('/login');
    expect(url.searchParams.get('redirect')).toBe(CLAIM);
  });

  it('sends a user who signed out on this tab to plain /login', async () => {
    mocks.auth.signedOut = true;
    window.history.replaceState({}, '', CLAIM);

    render(<DashboardLayout>page</DashboardLayout>);

    await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
    expect(mocks.push).toHaveBeenCalledWith('/login');
  });

  it('does not redirect a signed-in user', async () => {
    mocks.auth.isAuthenticated = true;
    window.history.replaceState({}, '', CLAIM);

    const view = render(<DashboardLayout>page</DashboardLayout>);

    expect(await view.findByTestId('shell')).toBeTruthy();
    expect(mocks.push).not.toHaveBeenCalled();
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// R10-D2: before the mode is known, and inside the Shopify admin
// ─────────────────────────────────────────────────────────────────────────────

const SHOP = 'cool-store.myshopify.com';
const CLAIM_ID = '3f2b8c1e-5d4a-4b6f-9e21-7a8c9d0e1f23';

function sessionOf(status: EmbeddedSessionStatus, extra: Partial<EmbeddedSession> = {}): EmbeddedSession {
  return {
    status,
    shop: SHOP,
    session: null,
    claimIntegrationId: null,
    install: { phase: 'idle', failure: null },
    relinked: false,
    message: embeddedSessionMessage(status),
    retryAction: retryActionOf(status),
    banner: null,
    retry: mocks.retry,
    refresh: mocks.refresh,
    connectStore: mocks.connectStore,
    ...extra,
  };
}

function embeddedWith(session: EmbeddedSession) {
  mocks.embedded.mode = 'embedded';
  mocks.embedded.isEmbedded = true;
  mocks.embedded.session = session;
}

/** A stand-in location that records a reload or an assignment to href (neither may happen). */
function watchLocation() {
  const reload = vi.fn();
  const assigned: string[] = [];
  const fake = {
    pathname: '/dashboard',
    search: '',
    reload,
    assign: vi.fn((url: string) => assigned.push(url)),
    replace: vi.fn((url: string) => assigned.push(url)),
    get href() {
      return 'https://app.example.test/dashboard';
    },
    set href(url: string) {
      assigned.push(url);
    },
  };
  Object.defineProperty(window, 'location', { configurable: true, value: fake });
  return { reload, assigned, fake };
}

const realLocation = window.location;

describe('DashboardAuthGate before the mode is known', () => {
  beforeEach(() => {
    mocks.push.mockReset();
    mocks.auth.checkAuth.mockReset();
    mocks.auth.isAuthenticated = false;
    mocks.auth.isLoading = false;
    mocks.embedded.mode = 'unknown';
    mocks.embedded.isEmbedded = false;
    mocks.embedded.session = sessionOf('connecting');
  });

  it('shows a loading card: no page, no account check, no redirect to login', async () => {
    const view = render(<DashboardLayout>page</DashboardLayout>);

    expect(view.queryByText('page')).toBeNull();
    expect(view.queryByTestId('shell')).toBeNull();
    expect(view.getByText('Loading...')).toBeTruthy();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(mocks.auth.checkAuth).not.toHaveBeenCalled();
    expect(mocks.push).not.toHaveBeenCalled();
  });
});

describe('DashboardAuthGate inside the Shopify admin (embedded)', () => {
  let location: ReturnType<typeof watchLocation>;

  beforeEach(() => {
    mocks.push.mockReset();
    mocks.replace.mockReset();
    mocks.retry.mockReset();
    mocks.refresh.mockReset();
    mocks.connectStore.mockReset();
    mocks.auth.checkAuth.mockReset();
    // Whatever the auth store says, the embedded gate goes by the sign-in's state.
    mocks.auth.isAuthenticated = true;
    mocks.auth.isLoading = false;
    location = watchLocation();
  });

  afterEach(() => {
    Object.defineProperty(window, 'location', { configurable: true, value: realLocation });
  });

  /** Nothing navigated: no router call, no reload, no assignment to location. */
  function expectNoNavigation() {
    expect(mocks.push).not.toHaveBeenCalled();
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(location.reload).not.toHaveBeenCalled();
    expect(location.assigned).toEqual([]);
  }

  const notReady = EMBEDDED_SESSION_STATUSES.filter((status) => status !== 'ready' && status !== 'needs_account');

  it.each(notReady)('renders no child before the session is ready (%s), only its card with its fixed text', async (status) => {
    embeddedWith(sessionOf(status));

    const view = render(<DashboardLayout>page</DashboardLayout>);

    expect(view.queryByText('page')).toBeNull();
    expect(view.queryByTestId('shell')).toBeNull();
    expect(view.getByRole('heading', { level: 2 })).toBeTruthy();
    expect(view.getByText(embeddedSessionMessage(status) ?? '')).toBeTruthy();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(mocks.auth.checkAuth).not.toHaveBeenCalled();
    expectNoNavigation();
  });

  it('gives each state a card of its own', () => {
    const titles = notReady.map((status) => {
      embeddedWith(sessionOf(status));
      const view = render(<DashboardLayout>page</DashboardLayout>);
      const title = view.getByRole('heading', { level: 2 }).textContent;
      view.unmount();
      return title;
    });
    expect(new Set(titles).size).toBe(notReady.length);
  });

  it.each(['bridge_unavailable', 'session_refused', 'unavailable', 'rate_limited', 'error'] as const)(
    '"Try again" (%s) repeats the sign-in in place: no reload, no navigation',
    (status) => {
      embeddedWith(sessionOf(status));
      render(<DashboardLayout>page</DashboardLayout>);

      fireEvent.click(screen.getByRole('button', { name: 'Try again' }));

      expect(mocks.retry).toHaveBeenCalledTimes(1);
      expect(mocks.connectStore).not.toHaveBeenCalled();
      expectNoNavigation();
    }
  );

  it.each(['ambiguous', 'inactive'] as const)('%s: "Check again" repeats the sign-in in place', (status) => {
    embeddedWith(sessionOf(status));
    render(<DashboardLayout>page</DashboardLayout>);

    fireEvent.click(screen.getByRole('button', { name: 'Check again' }));

    expect(mocks.retry).toHaveBeenCalledTimes(1);
    expectNoNavigation();
  });

  it.each([
    ['needs_connect', 'Connect store'],
    ['connect_failed', 'Try again'],
  ] as const)('%s: "%s" connects the store again (the install start, retry=1)', (status, label) => {
    embeddedWith(sessionOf(status));
    render(<DashboardLayout>page</DashboardLayout>);

    fireEvent.click(screen.getByRole('button', { name: label }));

    expect(mocks.connectStore).toHaveBeenCalledTimes(1);
    expect(mocks.retry).not.toHaveBeenCalled();
    expectNoNavigation();
  });

  it('connecting and connecting the store show no button until Shopify was opened at the top', () => {
    embeddedWith(sessionOf('connecting'));
    const connecting = render(<DashboardLayout>page</DashboardLayout>);
    expect(connecting.queryByRole('button')).toBeNull();
    connecting.unmount();

    embeddedWith(sessionOf('needs_install'));
    const installing = render(<DashboardLayout>page</DashboardLayout>);
    expect(installing.queryByRole('button')).toBeNull();
    installing.unmount();

    embeddedWith(sessionOf('needs_install', { install: { phase: 'opened', failure: null } }));
    render(<DashboardLayout>page</DashboardLayout>);
    fireEvent.click(screen.getByRole('button', { name: 'Connect store' }));
    expect(mocks.connectStore).toHaveBeenCalledTimes(1);
    expectNoNavigation();
  });

  it('needs_account: the sign-in card in the frame, no page', () => {
    embeddedWith(sessionOf('needs_account', { claimIntegrationId: CLAIM_ID }));

    const view = render(<DashboardLayout>page</DashboardLayout>);

    expect(view.queryByText('page')).toBeNull();
    expect(view.queryByTestId('shell')).toBeNull();
    expect(view.getByRole('form', { name: 'Sign in to ActualPrice' })).toBeTruthy();
    expect(view.getByText(embeddedSessionMessage('needs_account') ?? '')).toBeTruthy();
    expectNoNavigation();
  });

  it('ready: the shell and the page, without checking the account again or redirecting', async () => {
    embeddedWith(sessionOf('ready'));
    mocks.auth.isAuthenticated = false;

    const view = render(<DashboardLayout>page</DashboardLayout>);

    expect(await view.findByTestId('shell')).toBeTruthy();
    expect(view.getByText('page')).toBeTruthy();
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(mocks.auth.checkAuth).not.toHaveBeenCalled();
    expectNoNavigation();
  });

  it('leaving ready (session lost) takes the page away and shows the card', () => {
    embeddedWith(sessionOf('ready'));
    const view = render(<DashboardLayout>page</DashboardLayout>);
    expect(view.getByText('page')).toBeTruthy();

    embeddedWith(sessionOf('session_refused'));
    view.rerender(<DashboardLayout>page</DashboardLayout>);

    expect(view.queryByText('page')).toBeNull();
    expect(view.getByText(embeddedSessionMessage('session_refused') ?? '')).toBeTruthy();
    expectNoNavigation();
  });

  it('ready with needs_reconnect: a Reconnect banner over the page, which connects the store on a click', () => {
    embeddedWith(sessionOf('ready', { banner: 'reconnect' }));
    render(<DashboardLayout>page</DashboardLayout>);

    expect(screen.getByText('page')).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: 'Reconnect' }));

    expect(mocks.connectStore).toHaveBeenCalledTimes(1);
    expectNoNavigation();
  });
});
