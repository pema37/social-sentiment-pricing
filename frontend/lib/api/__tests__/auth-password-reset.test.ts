// frontend/lib/api/__tests__/auth-password-reset.test.ts

/**
 * The password-reset calls of the API (BUG-352): what POST /auth/forgot-password and POST
 * /auth/reset-password receive, and that a refusal reaches the caller as an ApiError with its
 * status, which the pages turn into their own messages (lib/domain/password-reset.ts).
 */

import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { authApi } from '@/lib/api/auth';
import { ApiError } from '@/lib/api/client';

const API = 'http://localhost:8000/api/v1';
const TOKEN = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJlLW5vdC1yZWFs';

describe('authApi password reset', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('asks for a reset link with the address only', async () => {
    const bodies: unknown[] = [];
    server.use(
      http.post(`${API}/auth/forgot-password`, async ({ request }) => {
        bodies.push(await request.json());
        return HttpResponse.json({ message: 'If that email exists, a reset link has been sent' });
      })
    );

    await expect(authApi.forgotPassword('owner@example.com')).resolves.toEqual({
      message: 'If that email exists, a reset link has been sent',
    });
    expect(bodies).toEqual([{ email: 'owner@example.com' }]);
  });

  it('sends the token and the new password, never in the URL', async () => {
    const seen: { url: string; body: unknown }[] = [];
    server.use(
      http.post(`${API}/auth/reset-password`, async ({ request }) => {
        seen.push({ url: request.url, body: await request.json() });
        return HttpResponse.json({ message: 'Password reset successfully' });
      })
    );

    await expect(authApi.resetPassword(TOKEN, 'new-password-2')).resolves.toEqual({
      message: 'Password reset successfully',
    });
    expect(seen).toEqual([
      { url: `${API}/auth/reset-password`, body: { token: TOKEN, new_password: 'new-password-2' } },
    ]);
  });

  it('rejects with the status of a refusal', async () => {
    server.use(
      http.post(`${API}/auth/reset-password`, () =>
        HttpResponse.json({ detail: 'Invalid or expired reset token' }, { status: 400 })
      ),
      http.post(`${API}/auth/forgot-password`, () =>
        HttpResponse.json(
          { detail: 'Password reset by e-mail is not available right now. Please contact support.' },
          { status: 503 }
        )
      )
    );

    const reset = authApi.resetPassword(TOKEN, 'new-password-2');
    await expect(reset).rejects.toBeInstanceOf(ApiError);
    await expect(reset).rejects.toMatchObject({ status: 400 });
    await expect(authApi.forgotPassword('owner@example.com')).rejects.toMatchObject({ status: 503 });
  });
});
