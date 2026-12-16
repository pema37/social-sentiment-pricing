// frontend/app/(auth)/login/__tests__/login-page.test.tsx

/**
 * Where the login page goes after a successful sign-in (BUG-102).
 *
 * Only the `redirect` query parameter says where: our middleware and the dashboard gate set it
 * (lib/domain/redirects.ts loginPathFor), and so does the backend's Shopify OAuth callback.
 * Nothing is kept in sessionStorage, which any script on the page can read and write. Anyone
 * can put ?redirect= into a link, so it is followed only when it is a path on this site: one
 * leading "/", not "//", no backslash, no scheme. Anything else goes to the dashboard.
 */

import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { useAuthStore } from '@/lib/stores/auth-store';

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  search: '',
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push }),
  useSearchParams: () => new URLSearchParams(mocks.search),
}));

import LoginPage from '@/app/(auth)/login/page';

const CLAIM = '/integrations/claim?integration_id=7f3c&platform=shopify';
const PAGE_SOURCE = resolve(dirname(fileURLToPath(import.meta.url)), '../page.tsx');

/** Opens /login with `redirect` (none when null), signs in, and returns where the page went. */
async function signInWithRedirect(redirect: string | null): Promise<string> {
  mocks.search = redirect === null ? '' : `redirect=${encodeURIComponent(redirect)}`;
  render(<LoginPage />);

  fireEvent.change(screen.getByLabelText('Email Address'), { target: { value: 'merchant@example.com' } });
  fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'right-password' } });
  fireEvent.click(screen.getByRole('button', { name: 'Sign in' }));

  await waitFor(() => expect(mocks.push).toHaveBeenCalledTimes(1));
  return String(mocks.push.mock.calls[0][0]);
}

describe('LoginPage: where a sign-in goes', () => {
  beforeEach(() => {
    mocks.push.mockReset();
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    window.history.replaceState({}, '', '/login');
    useAuthStore.setState({ user: null, isAuthenticated: false, isLoading: false, signedOut: false });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllEnvs();
    window.sessionStorage.clear();
    window.history.replaceState({}, '', '/');
  });

  it.each([
    ['the Shopify claim page, query string included', CLAIM],
    ['a page with a query string', '/pricing?tab=rules&page=2'],
    ['a plain page', '/products'],
  ])('goes to %s when ?redirect= asks for it', async (_label, redirect) => {
    expect(await signInWithRedirect(redirect)).toBe(redirect);
  });

  it('goes to the dashboard without ?redirect=', async () => {
    expect(await signInWithRedirect(null)).toBe('/dashboard');
  });

  it.each([
    ['another site', 'https://evil.example/login'],
    ['another site over http', 'http://evil.example'],
    ['a protocol-relative URL', '//evil.example/path'],
    ['a backslash host', '/\\evil.example'],
    ['a backslash further on', '/pricing\\rules'],
    ['a javascript: URL', 'javascript:alert(1)'],
    ['a data: URL', 'data:text/html,<script>alert(1)</script>'],
    ['a path without its leading slash', 'pricing/rules'],
    ['dot segments that lead to another host', '/..//evil.example'],
    ['an empty value', ''],
  ])('goes to the dashboard for %s', async (_label, redirect) => {
    expect(await signInWithRedirect(redirect)).toBe('/dashboard');
  });

  it('ignores a path left in sessionStorage, and does not use sessionStorage at all', async () => {
    window.sessionStorage.setItem('redirectAfterLogin', '/pricing');
    const getItem = vi.spyOn(Storage.prototype, 'getItem');
    const setItem = vi.spyOn(Storage.prototype, 'setItem');
    const removeItem = vi.spyOn(Storage.prototype, 'removeItem');

    expect(await signInWithRedirect(null)).toBe('/dashboard');

    expect(getItem).not.toHaveBeenCalled();
    expect(setItem).not.toHaveBeenCalled();
    expect(removeItem).not.toHaveBeenCalled();
  });

  it('has no sessionStorage or localStorage in its source', () => {
    const source = readFileSync(PAGE_SOURCE, 'utf8');

    expect(source).not.toMatch(/sessionStorage|localStorage/);
  });
});
