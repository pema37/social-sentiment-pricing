// frontend/app/(dashboard)/settings/profile/__tests__/page.timestamps.test.tsx
//
// BUG-492: "Member Since" printed the user's created_at with
// new Date(value).toLocaleDateString('en-US', ...): a missing value showed "N/A", but a value
// that does not parse showed "Invalid Date". It now shows "N/A" too, like the missing value
// and the card's "User ID" row. A valid timestamp reads exactly as before.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import type { User } from '@/types/user';

const mocks = vi.hoisted(() => ({ auth: { user: null as unknown } }));

vi.mock('@/lib/stores/auth-store', () => ({
  useAuthStore: () => ({ user: mocks.auth.user }),
}));

vi.mock('@/lib/hooks/use-user', () => ({
  useUpdateProfile: () => ({ mutate: vi.fn(), isPending: false }),
}));

import ProfileSettingsPage from '@/app/(dashboard)/settings/profile/page';

// The API may send anything in place of a timestamp, so the fixture types it loosely.
type UserFromApi = Omit<User, 'created_at'> & { created_at?: unknown };

function signedInUser(createdAt: unknown): User {
  const fromApi: UserFromApi = {
    id: 'a1b2c3d4-0000-0000-0000-000000000000',
    email: 'merchant@example.com',
    full_name: 'Mia Merchant',
    role: 'USER',
    is_active: true,
    created_at: createdAt,
    updated_at: null,
  };
  // The type promises a string timestamp; the API response does not.
  return fromApi as User;
}

/** The value shown in the "Member Since" row. */
function memberSince(): string | null {
  return screen.getByText('Member Since').parentElement?.parentElement?.nextElementSibling?.textContent ?? null;
}

describe('Profile settings "Member Since"', () => {
  beforeEach(() => {
    mocks.auth.user = null;
  });

  it('prints a valid timestamp exactly as before', () => {
    // Noon on Jan 5 in the runner's time zone, as the API sends it (UTC ISO 8601): its local day
    // is Jan 5 in every zone, so the literal holds wherever the test runs.
    const value = new Date(2026, 0, 5, 12).toISOString();
    mocks.auth.user = signedInUser(value);
    render(<ProfileSettingsPage />);

    expect(memberSince()).toBe(
      new Date(value).toLocaleDateString('en-US', { year: 'numeric', month: 'long', day: 'numeric' })
    );
    expect(memberSince()).toBe('January 5, 2026');
  });

  it.each([
    ['"garbage" (it showed "Invalid Date")', 'garbage'],
    ['a blank string (it showed "Invalid Date")', '  '],
    ['null', null],
    ['an empty string', ''],
    ['a missing created_at', undefined],
  ])('shows "N/A" for %s', (_case, value) => {
    mocks.auth.user = signedInUser(value);
    render(<ProfileSettingsPage />);
    expect(memberSince()).toBe('N/A');
  });

  it('shows "N/A" when no user is signed in, as before', () => {
    render(<ProfileSettingsPage />);
    expect(memberSince()).toBe('N/A');
  });
});
