// frontend/app/(auth)/confirm-email/__tests__/confirm-email-page.test.tsx

/**
 * The page a confirmation email links to: /confirm-email?token=<token> (BUG-914). It
 *   * confirms when its button is pressed, never by being opened: mail scanners open links;
 *   * takes the token out of the address bar and the history entry as soon as it opens;
 *   * works for a visitor who is not signed in, and asks for no session;
 *   * shows a link that is not accepted as one to replace, and says where.
 *
 * The real component, hook and API client run here; MSW answers for the API.
 */

import type { ReactNode } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { configure, render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { fakeUser, server } from '@/lib/testing';
import { removeAllTokens, setToken } from '@/lib/auth/token';
import { CONFIRM_MESSAGES } from '@/lib/domain/email-confirmation';
import { useUser } from '@/lib/hooks/use-auth';

const mocks = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn(), search: '' }));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: mocks.push, replace: mocks.replace }),
  useSearchParams: () => new URLSearchParams(mocks.search),
}));

import ConfirmEmailPage, { metadata } from '@/app/(auth)/confirm-email/page';

configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

const API = 'http://localhost:8000/api/v1';
const TOKEN = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.c2lnbmF0dXJlLW5vdC1yZWFs';
const SETTINGS = '/settings/notifications';

/** Every request that was sent, and the bodies POST /auth/confirm-email received. */
let requests: string[];
let bodies: unknown[];

const note = ({ request }: { request: Request }) => {
  requests.push(`${request.method} ${request.url}`);
};

/** The API's answer to POST /auth/confirm-email. */
function serve(answer: () => Response | Promise<Response>) {
  server.use(
    http.post(`${API}/auth/confirm-email`, async ({ request }) => {
      bodies.push(await request.json());
      return answer();
    })
  );
}

const confirmed = () => HttpResponse.json({ message: 'E-mail address confirmed' });

/** Opens the page as a link with `search` would, like the browser does: the URL and the router agree. */
function openAt(search: string, beside: ReactNode = null) {
  mocks.search = search;
  window.history.replaceState(null, '', `/confirm-email${search}`);
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ConfirmEmailPage />
      {beside}
    </QueryClientProvider>
  );
}

const button = () => screen.getByRole<HTMLButtonElement>('button', { name: 'Confirm email address' });

function expectALinkToTheSettings() {
  expect(screen.getByRole('link', { name: 'Go to notification settings' }).getAttribute('href')).toBe(SETTINGS);
}

describe('ConfirmEmailPage', () => {
  beforeEach(() => {
    requests = [];
    bodies = [];
    mocks.push.mockReset();
    mocks.replace.mockReset();
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    server.events.on('request:start', note);
  });

  afterEach(() => {
    server.events.removeListener('request:start', note);
    removeAllTokens();
    vi.unstubAllEnvs();
    window.history.replaceState(null, '', '/');
  });

  it('takes the token out of the address bar as soon as it opens, and confirms nothing by itself', async () => {
    serve(confirmed);

    openAt(`?token=${TOKEN}&utm_source=email`);

    await waitFor(() => expect(window.location.search).toBe('?utm_source=email'));
    expect(window.location.pathname).toBe('/confirm-email');
    expect(screen.getAllByRole('button')).toEqual([button()]);
    expect(requests).toEqual([]);
  });

  it('confirms with the button, for a visitor who is not signed in, and leads to the settings', async () => {
    serve(confirmed);
    openAt(`?token=${TOKEN}`);

    fireEvent.click(button());

    expect(await screen.findByRole('heading', { name: 'Your email address is confirmed' })).toBeTruthy();
    // Both in the part that a screen reader reads out
    expect(screen.getByRole('status').textContent).toMatch(/^Your email address is confirmed ?Alert emails can be sent to it now/);
    expectALinkToTheSettings();
    expect(screen.queryByRole('button')).toBeNull();
    // The token goes in the body, and nothing else is asked: no session is needed.
    expect(requests).toEqual([`POST ${API}/auth/confirm-email`]);
    expect(bodies).toEqual([{ token: TOKEN }]);
    expect([mocks.push.mock.calls, mocks.replace.mock.calls]).toEqual([[], []]);
  });

  it('sends the token once, however often the button is pressed', async () => {
    let answer: (response: Response) => void = () => {};
    serve(() => new Promise<Response>((resolve) => (answer = resolve)));
    openAt(`?token=${TOKEN}`);

    fireEvent.click(button());
    const busy = await screen.findByRole<HTMLButtonElement>('button', { name: 'Confirming...' });
    expect(busy.disabled).toBe(true);
    fireEvent.click(busy);
    await waitFor(() => expect(bodies).toHaveLength(1));
    answer(confirmed());

    await screen.findByRole('status');
    expect(requests).toHaveLength(1);
  });

  it('reads the signed-in account again, so that the app shows it as confirmed', async () => {
    setToken('session-token');
    let email_verified = false;
    server.use(http.get(`${API}/auth/me`, () => HttpResponse.json(fakeUser({ email_verified }))));
    serve(() => {
      email_verified = true;
      return confirmed();
    });
    const Account = () => <p>confirmed: {String(useUser().data?.email_verified)}</p>;
    openAt(`?token=${TOKEN}`, <Account />);
    await screen.findByText('confirmed: false');

    fireEvent.click(button());

    expect(await screen.findByText('confirmed: true')).toBeTruthy();
  });

  it('shows a link that is not accepted as one to replace, and says where', async () => {
    serve(() => HttpResponse.json({ detail: 'This confirmation link is not valid any more' }, { status: 400 }));
    openAt(`?token=${TOKEN}`);

    fireEvent.click(button());

    expect(await screen.findByRole('heading', { name: 'This link cannot be used' })).toBeTruthy();
    expect(screen.getByRole('alert').textContent).toBe(CONFIRM_MESSAGES.unusableLink);
    expectALinkToTheSettings();
    expect(screen.queryByRole('button')).toBeNull();
    expect(screen.queryByText(/session/i)).toBeNull();
    expect([mocks.push.mock.calls, mocks.replace.mock.calls]).toEqual([[], []]);
  });

  it('keeps the button after a failure that passes, and confirms with the same token then', async () => {
    serve(() => HttpResponse.json({ detail: 'Too many requests. Please try again later.' }, { status: 429 }));
    openAt(`?token=${TOKEN}`);

    fireEvent.click(button());
    expect((await screen.findByRole('alert')).textContent).toBe('Too many attempts. Please wait a minute and try again.');

    serve(confirmed);
    fireEvent.click(button());

    await screen.findByRole('status');
    expect(screen.queryByRole('alert')).toBeNull();
    expect(bodies).toEqual([{ token: TOKEN }, { token: TOKEN }]);
  });

  it.each([
    ['no token', ''],
    ['an empty token', '?token='],
    ['a token cut short by the mail client', '?token=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0'],
  ])('says of a link with %s what is true after a reload too, and where to get a new one', async (_what, search) => {
    openAt(search);

    expect((await screen.findByRole('alert')).textContent).toBe(CONFIRM_MESSAGES.incompleteLink);
    expect(screen.getByRole('heading', { name: 'Nothing to confirm here' })).toBeTruthy();
    expect(CONFIRM_MESSAGES.incompleteLink).toContain('If you have just confirmed your address, you are done.');
    expect(CONFIRM_MESSAGES.incompleteLink).toContain('Settings → Notifications');
    expectALinkToTheSettings();
    expect(screen.queryByRole('button')).toBeNull();
    expect(requests).toEqual([]);
  });

  it('sends no Referer from the page and keeps it out of search engines', () => {
    expect(metadata.referrer).toBe('no-referrer');
    expect(metadata.robots).toEqual({ index: false, follow: false });
  });
});
