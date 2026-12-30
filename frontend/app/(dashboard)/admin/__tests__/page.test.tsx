// frontend/app/(dashboard)/admin/__tests__/page.test.tsx
//
// BUG-482: /admin let in a user with is_superuser only, and the backend never sends one: GET
// /auth/me answers with UserResponse (backend/schemas/auth.py), which has a `role` and no
// is_superuser. Everyone, admins included, got "Access Denied". An admin is role "ADMIN",
// compared exactly, as the backend's admin check does (core/deps.py require_admin). Anyone
// else, and no user at all (still loading, signed out), gets "Access Denied".
//
// The page reads the signed-in user from the auth store, the real one here.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, render, screen, fireEvent } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { removeAllTokens } from '@/lib/auth/token';
import { useAuthStore } from '@/lib/stores/auth-store';
import type { components } from '@/types/api-generated';
import type { User } from '@/types/user';

const mocks = vi.hoisted(() => ({ push: vi.fn() }));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push }),
}));

import AdminPage from '@/app/(dashboard)/admin/page';

const API = 'http://localhost:8000/api/v1';

const MERCHANT: User = {
  id: 'user-1',
  email: 'merchant@example.com',
  full_name: 'Mia Merchant',
  role: 'USER',
  is_active: true,
  created_at: '2026-01-05T09:00:00Z',
  updated_at: null,
};

const ADMIN: User = {
  ...MERCHANT,
  id: 'admin-1',
  email: 'admin@example.com',
  full_name: 'Ada Admin',
  role: 'ADMIN',
};

/** A User object written before the type had a role. */
const NO_ROLE: User = {
  id: 'user-2',
  email: 'old@example.com',
  full_name: 'Otto Old',
  is_active: true,
  created_at: '2026-01-05T09:00:00Z',
  updated_at: null,
};

/** GET /api/v1/auth/me as the backend sends it (UserResponse): a role, no is_superuser. */
type MeResponse = components['schemas']['UserResponse'];

const ME_ADMIN: MeResponse = {
  id: 'admin-1',
  email: 'admin@example.com',
  username: null,
  full_name: 'Ada Admin',
  role: 'ADMIN',
  is_active: true,
  email_verified: true,
  created_at: '2026-01-05T09:00:00Z',
  updated_at: null,
};

const ME_MERCHANT: MeResponse = {
  ...ME_ADMIN,
  id: 'user-1',
  email: 'merchant@example.com',
  full_name: 'Mia Merchant',
  role: 'USER',
};

/** What the auth store holds: the signed-in user once loaded; no user while loading or signed out. */
function signedIn(user: User | null, { isLoading = false } = {}) {
  useAuthStore.setState({ user, isAuthenticated: user !== null, isLoading, signedOut: false });
}

const adminHeading = () => screen.queryByRole('heading', { name: 'Admin' });
const accessDenied = () => screen.queryByRole('heading', { name: 'Access Denied' });

function expectAdminPage() {
  expect(adminHeading()).not.toBeNull();
  expect(screen.getByRole('heading', { name: 'User Management' })).not.toBeNull();
  expect(screen.getByRole('heading', { name: 'System Logs' })).not.toBeNull();
  expect(accessDenied()).toBeNull();
}

function expectAccessDenied() {
  expect(accessDenied()).not.toBeNull();
  expect(adminHeading()).toBeNull();
  expect(screen.queryByRole('heading', { name: 'User Management' })).toBeNull();
  expect(screen.queryByRole('heading', { name: 'System Logs' })).toBeNull();
}

describe('Admin page: admins only (role ADMIN)', () => {
  beforeEach(() => {
    mocks.push.mockReset();
    signedIn(null);
  });

  it('shows an admin (role ADMIN) the admin page', () => {
    signedIn(ADMIN);
    render(<AdminPage />);

    expectAdminPage();
  });

  it.each([
    { who: 'a merchant (role USER)', user: MERCHANT },
    // require_admin compares the role exactly: "admin" is no admin to the backend either.
    { who: 'a role that is not exactly ADMIN', user: { ...MERCHANT, role: 'admin' } },
    // The backend has no is_superuser and checks the role only.
    { who: 'a user with is_superuser but role USER', user: { ...MERCHANT, is_superuser: true } },
    { who: 'a user object without a role', user: NO_ROLE },
  ])('denies $who', ({ user }) => {
    signedIn(user);
    render(<AdminPage />);

    expectAccessDenied();
  });

  it.each([
    { when: 'while the user is still loading', signIn: () => signedIn(null, { isLoading: true }) },
    { when: 'when nobody is signed in', signIn: () => signedIn(null) },
  ])('denies access $when', ({ signIn }) => {
    signIn();
    render(<AdminPage />);

    expectAccessDenied();
  });

  it('sends a denied user back to the dashboard', () => {
    signedIn(MERCHANT);
    render(<AdminPage />);

    fireEvent.click(screen.getByRole('button', { name: 'Return to Dashboard' }));

    expect(mocks.push).toHaveBeenCalledTimes(1);
    expect(mocks.push).toHaveBeenCalledWith('/dashboard');
  });

  it('shows the page once an admin has loaded, and denies it once someone else signs in', () => {
    signedIn(null, { isLoading: true });
    render(<AdminPage />);
    expectAccessDenied();

    act(() => signedIn(ADMIN));
    expectAdminPage();

    act(() => signedIn(MERCHANT));
    expectAccessDenied();
  });
});

describe('Admin page: with the user the store loads from GET /auth/me', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    signedIn(null);
  });

  afterEach(() => {
    vi.unstubAllEnvs();
    removeAllTokens();
  });

  /** Signs in through the store, which takes the user from GET /auth/me answering `me`. */
  async function signInAs(me: MeResponse) {
    server.use(http.get(`${API}/auth/me`, () => HttpResponse.json(me)));
    const result = await useAuthStore.getState().login(me.email, 'pw');
    expect(result).toEqual({ success: true });
  }

  it('lets in the admin it sends (role ADMIN, no is_superuser)', async () => {
    await signInAs(ME_ADMIN);
    render(<AdminPage />);

    expectAdminPage();
  });

  it('denies the merchant it sends (role USER)', async () => {
    await signInAs(ME_MERCHANT);
    render(<AdminPage />);

    expectAccessDenied();
  });
});
