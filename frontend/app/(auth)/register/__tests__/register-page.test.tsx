// frontend/app/(auth)/register/__tests__/register-page.test.tsx

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  register: vi.fn(),
  search: '',
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push }),
  useSearchParams: () => new URLSearchParams(mocks.search),
}));

vi.mock('@/lib/stores/auth-store', () => ({
  useAuthStore: () => ({ register: mocks.register }),
}));

import RegisterPage from '@/app/(auth)/register/page';

const CLAIM = '/integrations/claim?integration_id=7f3c&platform=shopify';

function fillAndSubmit() {
  fireEvent.change(screen.getByLabelText(/full name/i), { target: { value: 'Dana' } });
  fireEvent.change(screen.getByLabelText(/^email address/i), { target: { value: 'dana@example.com' } });
  fireEvent.change(screen.getByLabelText(/^password/i), { target: { value: 'long-enough-1' } });
  fireEvent.change(screen.getByLabelText(/confirm password/i), { target: { value: 'long-enough-1' } });
  fireEvent.click(screen.getByRole('button', { name: /create account/i }));
}

function pushedRedirect(): string | null {
  expect(mocks.push).toHaveBeenCalledTimes(1);
  const url = new URL(mocks.push.mock.calls[0][0], 'https://app.example');
  expect(url.pathname).toBe('/login');
  expect(url.searchParams.get('registered')).toBe('true');
  return url.searchParams.get('redirect');
}

describe('RegisterPage keeps where to go after signing in', () => {
  beforeEach(() => {
    mocks.push.mockReset();
    mocks.register.mockReset();
    mocks.register.mockResolvedValue({ success: true });
  });

  it('passes the claim page on to login after registering', async () => {
    mocks.search = `redirect=${encodeURIComponent(CLAIM)}`;
    render(<RegisterPage />);

    fillAndSubmit();

    await waitFor(() => expect(mocks.push).toHaveBeenCalled());
    expect(pushedRedirect()).toBe(CLAIM);
  });

  it('passes nothing on when there was no redirect', async () => {
    mocks.search = '';
    render(<RegisterPage />);

    fillAndSubmit();

    await waitFor(() => expect(mocks.push).toHaveBeenCalled());
    expect(pushedRedirect()).toBeNull();
  });

  it('drops a redirect to another site', async () => {
    mocks.search = `redirect=${encodeURIComponent('https://evil.example')}`;
    render(<RegisterPage />);

    fillAndSubmit();

    await waitFor(() => expect(mocks.push).toHaveBeenCalled());
    expect(pushedRedirect()).toBeNull();
  });

  it('keeps the redirect on the "Sign in" link', () => {
    mocks.search = `redirect=${encodeURIComponent(CLAIM)}`;
    render(<RegisterPage />);

    const href = screen.getByRole('link', { name: /sign in/i }).getAttribute('href') ?? '';
    expect(new URL(href, 'https://app.example').searchParams.get('redirect')).toBe(CLAIM);
  });
});
