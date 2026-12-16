// frontend/app/(dashboard)/__tests__/dashboard-auth-gate.test.tsx

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  auth: { isAuthenticated: false, isLoading: false, signedOut: false, checkAuth: vi.fn() },
  embedded: { isEmbedded: false, isSessionReady: false, sessionError: null as string | null },
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push }),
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

vi.mock('@/components/ui', () => ({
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
