// frontend/app/(auth)/login/__tests__/login-reset-banner.test.tsx

/**
 * After a password reset the reset page goes on to /login?reset=true (BUG-352): the login page
 * says the password was changed, and to sign in with the new one.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { useAuthStore } from '@/lib/stores/auth-store';

const mocks = vi.hoisted(() => ({ push: vi.fn(), search: '' }));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push }),
  useSearchParams: () => new URLSearchParams(mocks.search),
}));

import LoginPage from '@/app/(auth)/login/page';

const RESET_DONE = /your password has been reset/i;

describe('LoginPage after a password reset', () => {
  beforeEach(() => {
    useAuthStore.setState({ user: null, isAuthenticated: false, isLoading: false, signedOut: false });
  });

  it('says the password was reset', () => {
    mocks.search = 'reset=true';
    render(<LoginPage />);

    expect(screen.getByText(RESET_DONE).textContent).toMatch(/sign in with your new password/i);
  });

  it('says nothing of the kind otherwise', () => {
    mocks.search = '';
    render(<LoginPage />);

    expect(screen.queryByText(RESET_DONE)).toBeNull();
  });
});
