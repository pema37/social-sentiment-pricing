// frontend/lib/hooks/__tests__/use-password-reset.test.tsx

/**
 * useForgotPassword and useResetPassword (BUG-352).
 *
 * A reset that worked replaces the reset page with /login?reset=true: the page, whose URL held
 * the token until the form took it out, does not stay in the history, and the login page says
 * the password was changed. A refused reset stays on the page, which shows why.
 */

import type { ReactNode } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { renderHook, act, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';

const mocks = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn() }));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push, replace: mocks.replace }),
}));

import { useForgotPassword, useResetPassword } from '@/lib/hooks/use-auth';

const API = 'http://localhost:8000/api/v1';
const TOKEN = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJlLW5vdC1yZWFs';

function wrapper({ children }: { children: ReactNode }) {
  const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
}

describe('useResetPassword', () => {
  beforeEach(() => {
    mocks.push.mockReset();
    mocks.replace.mockReset();
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('goes on to the login page, in place of the reset page, once the password is reset', async () => {
    const bodies: unknown[] = [];
    server.use(
      http.post(`${API}/auth/reset-password`, async ({ request }) => {
        bodies.push(await request.json());
        return HttpResponse.json({ message: 'Password reset successfully' });
      })
    );
    const { result } = renderHook(() => useResetPassword(), { wrapper });

    act(() => result.current.mutate({ token: TOKEN, newPassword: 'new-password-2' }));

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(bodies).toEqual([{ token: TOKEN, new_password: 'new-password-2' }]);
    expect(mocks.replace).toHaveBeenCalledExactlyOnceWith('/login?reset=true');
    expect(mocks.push).not.toHaveBeenCalled();
  });

  it('stays on the page when the token is refused', async () => {
    server.use(
      http.post(`${API}/auth/reset-password`, () =>
        HttpResponse.json({ detail: 'Invalid or expired reset token' }, { status: 400 })
      )
    );
    const { result } = renderHook(() => useResetPassword(), { wrapper });

    act(() => result.current.mutate({ token: TOKEN, newPassword: 'new-password-2' }));

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toMatchObject({ status: 400 });
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(mocks.push).not.toHaveBeenCalled();
  });
});

describe('useForgotPassword', () => {
  beforeEach(() => {
    mocks.push.mockReset();
    mocks.replace.mockReset();
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('asks for the link and stays on the page', async () => {
    const bodies: unknown[] = [];
    server.use(
      http.post(`${API}/auth/forgot-password`, async ({ request }) => {
        bodies.push(await request.json());
        return HttpResponse.json({ message: 'If that email exists, a reset link has been sent' });
      })
    );
    const { result } = renderHook(() => useForgotPassword(), { wrapper });

    act(() => result.current.mutate('owner@example.com'));

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(bodies).toEqual([{ email: 'owner@example.com' }]);
    expect(result.current.variables).toBe('owner@example.com');
    expect(mocks.replace).not.toHaveBeenCalled();
    expect(mocks.push).not.toHaveBeenCalled();
  });
});
