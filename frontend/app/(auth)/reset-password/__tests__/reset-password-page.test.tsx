// frontend/app/(auth)/reset-password/__tests__/reset-password-page.test.tsx

/**
 * The page a reset link opens: /reset-password?token=<token> (BUG-352).
 *
 * There was no such page: the link the backend can now e-mail led nowhere. The page
 *   * takes the token from the URL once, then out of the address bar and the history entry, so
 *     that it is not left in the browser's history or in what the page reports afterwards;
 *   * asks for the new password twice, with the backend's rule (8 to 128 characters), and sends
 *     nothing until both agree;
 *   * on success goes on to /login?reset=true, in place of itself;
 *   * shows a refused link (expired, used, made up) as a dead link with a way to ask for a new
 *     one, and a link with no usable token the same way, before anything is typed.
 */

import type { ReactNode } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { RESET_MESSAGES } from '@/lib/domain/password-reset';

const mocks = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn(), search: '' }));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push, replace: mocks.replace }),
  useSearchParams: () => new URLSearchParams(mocks.search),
}));

import ResetPasswordPage, { metadata } from '@/app/(auth)/reset-password/page';

const API = 'http://localhost:8000/api/v1';
const TOKEN = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJlLW5vdC1yZWFs';

function wrapper({ children }: { children: ReactNode }) {
  const queryClient = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
}

/** Opens the page as a link with `search` would, like the browser does: the URL and the router agree. */
function openAt(search: string) {
  mocks.search = search;
  window.history.replaceState(null, '', `/reset-password${search}`);
  return render(<ResetPasswordPage />, { wrapper });
}

/** The API's answer to POST /auth/reset-password, and every body it received. */
function serveReset(answer: () => Response) {
  const bodies: unknown[] = [];
  server.use(
    http.post(`${API}/auth/reset-password`, async ({ request }) => {
      bodies.push(await request.json());
      return answer();
    })
  );
  return bodies;
}

function typePasswords(password: string, confirm: string = password) {
  fireEvent.change(screen.getByLabelText('New password'), { target: { value: password } });
  fireEvent.change(screen.getByLabelText('Confirm new password'), { target: { value: confirm } });
  fireEvent.click(screen.getByRole('button', { name: 'Reset password' }));
}

function expectALinkToAskForANewOne() {
  const link = screen.getByRole('link', { name: /request a new link/i });
  expect(link.getAttribute('href')).toBe('/forgot-password');
}

describe('ResetPasswordPage', () => {
  beforeEach(() => {
    mocks.push.mockReset();
    mocks.replace.mockReset();
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllEnvs();
    window.history.replaceState(null, '', '/');
  });

  it('takes the token out of the address bar as soon as it opens, and still uses it', async () => {
    const bodies = serveReset(() => HttpResponse.json({ message: 'Password reset successfully' }));

    openAt(`?token=${TOKEN}&utm_source=email`);

    await waitFor(() => expect(window.location.search).toBe('?utm_source=email'));
    expect(window.location.href).not.toContain(TOKEN);
    expect(window.location.pathname).toBe('/reset-password');

    typePasswords('new-password-2');

    await waitFor(() => expect(bodies).toHaveLength(1));
    expect(bodies[0]).toEqual({ token: TOKEN, new_password: 'new-password-2' });
  });

  it('goes on to the login page, in place of itself, once the password is reset', async () => {
    serveReset(() => HttpResponse.json({ message: 'Password reset successfully' }));
    openAt(`?token=${TOKEN}`);

    typePasswords('new-password-2');

    await waitFor(() => expect(mocks.replace).toHaveBeenCalledExactlyOnceWith('/login?reset=true'));
    expect(mocks.push).not.toHaveBeenCalled();
  });

  it('sends nothing while the two passwords differ', async () => {
    const bodies = serveReset(() => HttpResponse.json({ message: 'Password reset successfully' }));
    openAt(`?token=${TOKEN}`);

    typePasswords('new-password-2', 'new-password-3');

    expect(await screen.findByText(RESET_MESSAGES.passwordsDiffer)).toBeTruthy();
    expect(bodies).toEqual([]);
    expect(mocks.replace).not.toHaveBeenCalled();
  });

  it('sends nothing while the password is too short', async () => {
    const bodies = serveReset(() => HttpResponse.json({ message: 'Password reset successfully' }));
    openAt(`?token=${TOKEN}`);

    typePasswords('short');

    expect(await screen.findByText(RESET_MESSAGES.passwordTooShort)).toBeTruthy();
    expect(bodies).toEqual([]);
  });

  it('shows a refused link as a dead link, with a way to ask for a new one', async () => {
    serveReset(() => HttpResponse.json({ detail: 'Invalid or expired reset token' }, { status: 400 }));
    openAt(`?token=${TOKEN}`);

    typePasswords('new-password-2');

    expect(await screen.findByText(RESET_MESSAGES.unusableLink)).toBeTruthy();
    expectALinkToAskForANewOne();
    expect(screen.queryByLabelText('New password')).toBeNull();
    expect(screen.queryByText(/session has expired/i)).toBeNull();
    expect(mocks.replace).not.toHaveBeenCalled();
  });

  it('keeps the form after a refusal the user can wait out', async () => {
    serveReset(() => HttpResponse.json({ detail: 'Too many requests. Please try again later.' }, { status: 429 }));
    openAt(`?token=${TOKEN}`);

    typePasswords('new-password-2');

    expect(await screen.findByText(RESET_MESSAGES.tooManyAttempts)).toBeTruthy();
    expect(screen.getByLabelText('New password')).toBeTruthy();
  });

  it('says why a common password is refused, and sends the next one with the same link', async () => {
    const answers = [
      () =>
        HttpResponse.json(
          { detail: [{ type: 'common_password', loc: ['body', 'new_password'], msg: 'backend text' }] },
          { status: 422 }
        ),
      () => HttpResponse.json({ message: 'Password reset successfully' }),
    ];
    const bodies = serveReset(() => answers.shift()!());
    openAt(`?token=${TOKEN}`);

    typePasswords('password123');
    expect(await screen.findByText(RESET_MESSAGES.passwordTooCommon)).toBeTruthy();
    typePasswords('new-password-2');

    await waitFor(() => expect(mocks.replace).toHaveBeenCalledExactlyOnceWith('/login?reset=true'));
    expect(bodies).toEqual([
      { token: TOKEN, new_password: 'password123' },
      { token: TOKEN, new_password: 'new-password-2' },
    ]);
  });

  it.each([
    ['no token', ''],
    ['an empty token', '?token='],
    ['a token cut short by the mail client', '?token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0'],
  ])('shows a link with %s as incomplete, with a way to ask for a new one', async (_what, search) => {
    const bodies = serveReset(() => HttpResponse.json({ message: 'Password reset successfully' }));

    openAt(search);

    expect(await screen.findByText(RESET_MESSAGES.incompleteLink)).toBeTruthy();
    expectALinkToAskForANewOne();
    expect(screen.queryByLabelText('New password')).toBeNull();
    expect(bodies).toEqual([]);
  });

  it('sends no Referer from the page and keeps it out of search engines', () => {
    expect(metadata.referrer).toBe('no-referrer');
    expect(metadata.robots).toEqual({ index: false, follow: false });
  });
});
