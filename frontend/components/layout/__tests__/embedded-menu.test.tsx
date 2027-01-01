// frontend/components/layout/__tests__/embedded-menu.test.tsx
//
// The menu inside the Shopify admin (R10-D2, design R9 4.7): "Billing" (Shopify's billing) is
// shown, "Payments (MNEE)" and "Sign Out" (the Sidebar's button, the Topbar's and the mobile
// header's Logout) are not. The mode is "framed" (R10-D1's provider), so this holds after a client
// navigation to a URL without the embedded parameters, which used to drop the app back into the
// standalone menu. A top-level page whose URL carries those parameters stays standalone.
//
// The real ShopifyEmbeddedProvider and shell; the frame check (documentMode), the sign-in hook (a
// ready session), the router and the alerts are stand-ins. Each test is one document: fresh
// modules, so the session mode can be set for it.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { ReactNode } from 'react';
import type { DocumentMode } from '@/lib/domain/embedded';
import type { EmbeddedSession } from '@/lib/hooks/use-embedded-session';

const mocks = vi.hoisted(() => ({
  mode: 'embedded' as DocumentMode,
  pathname: '/dashboard',
  push: vi.fn(),
}));

vi.mock('@/lib/domain/embedded', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/domain/embedded')>();
  return { ...actual, documentMode: (win: unknown): DocumentMode => (win ? mocks.mode : 'unknown') };
});

vi.mock('@/lib/hooks/use-embedded-session', async () => {
  const { embeddedSessionMessage } = await import('@/lib/domain/embedded-session');
  const ready: EmbeddedSession = {
    status: 'ready',
    shop: 'cool-store.myshopify.com',
    session: null,
    claimIntegrationId: null,
    install: { phase: 'idle', failure: null },
    relinked: false,
    message: embeddedSessionMessage('ready'),
    retryAction: null,
    banner: null,
    retry: () => {},
    refresh: () => {},
    connectStore: () => {},
  };
  return { useEmbeddedSession: () => ready };
});

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push, replace: mocks.push }),
  usePathname: () => mocks.pathname,
  useSearchParams: () => new URLSearchParams(window.location.search),
}));

vi.mock('@/lib/hooks/use-auth', () => ({
  useSignOut: () => () => {},
}));

vi.mock('@/components/features/alerts', () => ({
  AlertsRealtimeProvider: ({ children }: { children: ReactNode }) => <>{children}</>,
  NotificationBell: () => null,
}));

const EMBEDDED_ENTRY = '/dashboard?embedded=1&shop=cool-store.myshopify.com&host=YWRtaW4uc2hvcGlmeS5jb20';

/** A new document in `mode` at `url`: fresh modules (the session mode is set once per document). */
async function openDocument(mode: DocumentMode, url: string) {
  vi.resetModules();
  mocks.mode = mode;
  window.history.replaceState({}, '', url);
  mocks.pathname = new URL(url, 'https://app.example.test').pathname;
  const provider = await import('@/lib/context/shopify-embedded');
  const shell = await import('@/components/layout/DashboardShell');
  const { QueryClient, QueryClientProvider } = await import('@tanstack/react-query');
  const queryClient = new QueryClient();
  const ui = () => (
    <QueryClientProvider client={queryClient}>
      <provider.ShopifyEmbeddedProvider>
        <shell.DashboardShell>
          <p>page</p>
        </shell.DashboardShell>
      </provider.ShopifyEmbeddedProvider>
    </QueryClientProvider>
  );
  const view = render(ui());
  /** A client navigation: the URL and the pathname change, the document stays. */
  const navigate = (to: string) => {
    window.history.pushState({}, '', to);
    mocks.pathname = new URL(to, 'https://app.example.test').pathname;
    view.rerender(ui());
  };
  return { view, navigate };
}

function menuLabels(): string[] {
  return screen.getAllByRole('link').map((link) => link.textContent ?? '');
}

function expectEmbeddedMenu() {
  expect(menuLabels()).toContain('Billing');
  expect(menuLabels()).not.toContain('Payments (MNEE)');
  expect(screen.queryByRole('button', { name: /sign out/i })).toBeNull();
  expect(screen.queryByTitle('Logout')).toBeNull();
}

// The first document imports the whole shell afresh: slow on a loaded machine.
vi.setConfig({ testTimeout: 30_000 });

beforeEach(() => {
  mocks.push.mockReset();
});

afterEach(() => {
  window.history.replaceState({}, '', '/');
});

describe('the menu inside the Shopify admin (a framed document)', () => {
  it('shows Billing and neither Payments (MNEE) nor Sign Out on the entry URL', async () => {
    await openDocument('embedded', EMBEDDED_ENTRY);

    expect(screen.getByText('page')).toBeTruthy();
    expectEmbeddedMenu();
  });

  it('still does after a navigation to a URL without parameters', async () => {
    const { navigate } = await openDocument('embedded', EMBEDDED_ENTRY);

    navigate('/products');
    expect(window.location.search).toBe('');
    expectEmbeddedMenu();

    navigate('/pricing/rules');
    expectEmbeddedMenu();
  });

  it('also when the frame was opened on a URL without parameters at all', async () => {
    await openDocument('embedded', '/settings');

    expectEmbeddedMenu();
  });
});

describe('a top-level document', () => {
  it('keeps the standalone menu, even with the embedded parameters in its URL', async () => {
    await openDocument('standalone', EMBEDDED_ENTRY);

    expect(menuLabels()).toContain('Payments (MNEE)');
    expect(menuLabels()).not.toContain('Billing');
    expect(screen.getByRole('button', { name: /sign out/i })).toBeTruthy();
    expect(screen.getAllByTitle('Logout').length).toBeGreaterThan(0);
  });
});
