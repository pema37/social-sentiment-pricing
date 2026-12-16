// frontend/components/layout/__tests__/sidebar-admin-link.test.tsx

/**
 * The Sidebar shows its Admin link to admins only.
 *
 * Until 2026-12-11 every signed-in user saw "Admin" under System, and /admin answers "Access
 * Denied" to anyone but an admin. An admin is role "ADMIN", compared exactly: the check of
 * app/(dashboard)/admin/page.tsx and of the backend (core/deps.py require_admin). No role, another
 * role, or no user yet (still loading) is no admin. The other System links stay for everyone.
 *
 * Real Sidebar, real auth store (Zustand); next/navigation and the Shopify context mocked.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, render, screen } from '@testing-library/react';
import { useAuthStore } from '@/lib/stores/auth-store';
import type { User } from '@/types';

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn() }),
  usePathname: () => '/dashboard',
}));

vi.mock('@/lib/context/shopify-embedded', () => ({
  useShopifyEmbedded: () => ({ isEmbedded: false, shopDomain: null }),
}));

import { Sidebar } from '@/components/layout/Sidebar';

/** GET /api/v1/auth/me as the backend sends it (UserResponse): role "USER" or "ADMIN". */
const MERCHANT: User = {
  id: 'u-1',
  email: 'merchant@example.com',
  full_name: 'Merchant',
  role: 'USER',
  is_active: true,
  created_at: '2026-12-01T00:00:00Z',
  updated_at: null,
};
const ADMIN: User = { ...MERCHANT, id: 'u-2', email: 'admin@example.com', full_name: 'Admin', role: 'ADMIN' };

const adminLink = () => screen.queryByRole('link', { name: 'Admin' });

function signedIn(user: User | null, isLoading = false) {
  useAuthStore.setState({ user, isAuthenticated: user !== null, isLoading, signedOut: false });
}

describe('Sidebar: the Admin link', () => {
  beforeEach(() => {
    // A fresh tab: nothing known yet.
    useAuthStore.setState({ user: null, isAuthenticated: false, isLoading: true, signedOut: false });
  });

  it('shows for an admin (role ADMIN) and leads to /admin', () => {
    signedIn(ADMIN);

    render(<Sidebar />);

    expect(adminLink()?.getAttribute('href')).toBe('/admin');
  });

  it.each<[string, User | null]>([
    ['a merchant (role USER)', MERCHANT],
    ['a role that is not exactly ADMIN', { ...MERCHANT, role: 'admin' }],
    ['a user without a role', { ...MERCHANT, role: undefined }],
    // The backend has no is_superuser and checks the role only.
    ['a user with is_superuser but role USER', { ...MERCHANT, is_superuser: true }],
    ['no user', null],
  ])('is hidden for %s', (_who, user) => {
    signedIn(user);

    render(<Sidebar />);

    expect(adminLink()).toBeNull();
  });

  it('is hidden while the user is still loading, even when the store already holds an admin', () => {
    signedIn(ADMIN, true);

    render(<Sidebar />);

    expect(adminLink()).toBeNull();
  });

  it('appears once the admin has loaded, and goes when a merchant signs in', () => {
    render(<Sidebar />);
    expect(adminLink()).toBeNull();

    act(() => signedIn(ADMIN));
    expect(adminLink()).not.toBeNull();

    act(() => signedIn(MERCHANT));
    expect(adminLink()).toBeNull();
  });

  it('keeps the other System links for everyone', () => {
    signedIn(MERCHANT);

    render(<Sidebar />);

    expect(screen.getByRole('link', { name: 'Settings' }).getAttribute('href')).toBe('/settings');
    expect(screen.getByRole('link', { name: 'API Keys' }).getAttribute('href')).toBe('/api-keys');
  });
});
