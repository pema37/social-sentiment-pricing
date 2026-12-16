// frontend/lib/api/__tests__/auth-logout.test.ts

/**
 * POST /api/v1/auth/logout gives up after LOGOUT_TIMEOUT_MS.
 *
 * Sign Out no longer waits for this request, and the next sign-in waits for it (see
 * lib/stores/auth-store.ts): it must end, even when the server never answers. Until
 * 2026-12-10 it had no timeout.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { authApi, LOGOUT_TIMEOUT_MS } from '@/lib/api/auth';
import { ApiError } from '@/lib/api/client';

type FetchCall = [input: string, init: RequestInit];

describe('authApi.logout', () => {
  let fetchMock: ReturnType<typeof vi.fn>;
  let timeout: AbortController;
  const calls = () => fetchMock.mock.calls as FetchCall[];

  beforeEach(() => {
    // The server never answers: the request ends only when its signal aborts.
    fetchMock = vi.fn((_url: string, init: RequestInit) =>
      new Promise((_resolve, reject) => {
        init.signal?.addEventListener('abort', () => reject(init.signal?.reason));
      })
    );
    vi.stubGlobal('fetch', fetchMock);
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    timeout = new AbortController();
    vi.spyOn(AbortSignal, 'timeout').mockReturnValue(timeout.signal);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
  });

  it('sends the session cookie, with a timeout of LOGOUT_TIMEOUT_MS', () => {
    void authApi.logout().catch(() => {});

    expect(AbortSignal.timeout).toHaveBeenCalledWith(LOGOUT_TIMEOUT_MS);
    const [url, init] = calls()[0];
    expect(url).toBe('http://localhost:8000/api/v1/auth/logout');
    expect(init).toMatchObject({ method: 'POST', credentials: 'include' });
    expect(init.signal).toBe(timeout.signal);
    timeout.abort();
  });

  it('gives up when the server has not answered in time', async () => {
    const logout = authApi.logout();

    timeout.abort(new DOMException('signal timed out', 'TimeoutError'));

    await expect(logout).rejects.toBeInstanceOf(ApiError);
    expect(LOGOUT_TIMEOUT_MS).toBeLessThanOrEqual(10_000);
  });
});
