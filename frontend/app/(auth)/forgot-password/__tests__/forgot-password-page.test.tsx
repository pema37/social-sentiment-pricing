// frontend/app/(auth)/forgot-password/__tests__/forgot-password-page.test.tsx

/**
 * /forgot-password (BUG-352).
 *
 * The page said "We sent a password reset link to <address>" for any address, while nothing was
 * ever sent. The backend answers the same for every address (whether it has an account must not
 * show), so the page now says what is true for every address: if an account exists for it, a
 * link is on its way. When the backend cannot send e-mail at all (503), or the caller asked too
 * often (429), the page says so instead.
 */

import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import type { ReactNode } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { FORGOT_MESSAGES } from '@/lib/domain/password-reset';

const mocks = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn() }));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push, replace: mocks.replace }),
  useSearchParams: () => new URLSearchParams(''),
}));

import ForgotPasswordPage from '@/app/(auth)/forgot-password/page';

const API = 'http://localhost:8000/api/v1';
const ADDRESS = 'owner@example.com';
const PAGE_SOURCE = resolve(dirname(fileURLToPath(import.meta.url)), '../page.tsx');

function wrapper({ children }: { children: ReactNode }) {
  const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
}

function serveForgot(answer: () => Response) {
  const bodies: unknown[] = [];
  server.use(
    http.post(`${API}/auth/forgot-password`, async ({ request }) => {
      bodies.push(await request.json());
      return answer();
    })
  );
  return bodies;
}

function askForALink() {
  render(<ForgotPasswordPage />, { wrapper });
  fireEvent.change(screen.getByLabelText('Email Address'), { target: { value: ADDRESS } });
  fireEvent.click(screen.getByRole('button', { name: 'Send reset link' }));
}

describe('ForgotPasswordPage', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('asks for a link and says what is true for every address', async () => {
    const bodies = serveForgot(() =>
      HttpResponse.json({ message: 'If that email exists, a reset link has been sent' })
    );

    askForALink();

    expect(await screen.findByText(/if an account exists for/i)).toBeTruthy();
    expect(bodies).toEqual([{ email: ADDRESS }]);
    const text = document.body.textContent ?? '';
    expect(text).toContain(ADDRESS); // to spot a typo
    expect(text).toContain('30 minutes');
    expect(text).toMatch(/spam/i);
    expect(text).not.toMatch(/we sent a password reset link/i);
    expect(screen.getByRole('link', { name: /back to sign in/i }).getAttribute('href')).toBe('/login');
  });

  it.each([
    ['e-mail reset is not available', 503, FORGOT_MESSAGES.unavailable],
    ['too many requests', 429, FORGOT_MESSAGES.tooManyRequests],
  ])('says when %s, and keeps the form', async (_what, status, message) => {
    serveForgot(() => HttpResponse.json({ detail: 'backend text' }, { status }));

    askForALink();

    expect(await screen.findByText(message)).toBeTruthy();
    expect(screen.getByLabelText('Email Address')).toBeTruthy();
    expect(screen.queryByText(/if an account exists for/i)).toBeNull();
  });

  it('is a page that only arranges components', () => {
    const source = readFileSync(PAGE_SOURCE, 'utf8');
    expect(source).not.toMatch(/@\/lib\/api|fetch\(|useState|useMutation/);
    expect(source.split('\n').length).toBeLessThan(30);
  });
});
