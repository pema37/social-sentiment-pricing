// The notification settings page. Its switch is the email (2026-12-29): the one beside it, In-App, had no
// effect of its own (BUG-1020), nor had the choice of an email digest, which nothing sends (BUG-1098).
// A Save sent the page's switches only, so an alert that also goes to Slack or a webhook lost both, even
// unchanged (2026-12-24).

import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { configure, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import NotificationSettingsPage from '@/app/(dashboard)/settings/notifications/page';
import { fakeUser, server } from '@/lib/testing';
import { removeAllTokens, setToken } from '@/lib/auth/token';
import { useUser } from '@/lib/hooks/use-auth';
import { useToastStore } from '@/lib/stores/toast-store';

configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

const URL = 'http://localhost:8000/api/v1/alerts/configurations';
const alert = (id: string, alert_type: string, channels: string[]) => ({ id, alert_type, name: id, channels, is_active: true });
const row = (label: string) => screen.getByText(label).closest('.py-4')!;
const email = (label: string) => screen.getByRole('switch', { name: `${label} by email` });
const loaded = () => waitFor(() => expect(row('Viral Mentions').textContent).toContain('needs social data'));
let sent: { method: string; path: string; body: Record<string, unknown> }[];
let answers: boolean;

function open(loads = true, beside: ReactNode = null) {
  answers = loads;
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <NotificationSettingsPage />
      {beside}
    </QueryClientProvider>
  );
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
  sent = [];
  const keep = async ({ request }: { request: Request }) => {
    const body = (await request.json()) as Record<string, unknown>;
    sent.push({ method: request.method, path: request.url.slice(URL.length), body });
    return HttpResponse.json({ ...alert('a', 'sentiment_drop', []), ...body });
  };
  server.use(
    http.get(URL, () =>
      answers
        ? HttpResponse.json([
            alert('recommendation', 'price_recommendation', ['email', 'slack', 'webhook']),
            alert('sentiment', 'sentiment_drop', ['in_app', 'slack']),
            { ...alert('competitor', 'competitor_price_change', ['in_app']), is_active: false },
          ])
        : HttpResponse.json({ detail: 'A database error occurred' }, { status: 503 })
    ),
    http.patch(`${URL}/:id`, keep),
    http.post(URL, keep)
  );
});

afterEach(() => vi.unstubAllEnvs());

it('says which alerts cannot come yet, as the alert form does (BUG-917)', async () => {
  open();
  await loaded();
  const labels = ['Price Recommendations', 'Sentiment Alerts', 'Competitor Price Changes', 'Viral Mentions'];
  const waiting = labels.filter((label) => row(label).textContent!.includes('needs social data'));
  expect(waiting).toEqual(['Sentiment Alerts', 'Viral Mentions']);
});

it('changes the alert whose switch was changed, and leaves its Slack and webhook alone', async () => {
  open();
  await loaded();
  expect(email('Price Recommendations').getAttribute('aria-checked')).toBe('true');
  fireEvent.click(email('Price Recommendations'));
  fireEvent.click(screen.getByRole('button', { name: /save/i }));

  await waitFor(() => expect(sent).toHaveLength(2));
  expect(sent.filter(({ method }) => method === 'PATCH')).toEqual([
    { method: 'PATCH', path: '/recommendation', body: { channels: ['in_app', 'slack', 'webhook'] } },
  ]);
  // The one type without an alert gets one, as the page shows it
  expect(sent.filter(({ method }) => method === 'POST').map(({ body }) => [body.alert_type, body.channels])).toEqual([
    ['viral_mention', ['in_app', 'email']],
  ]);
});

it('has one switch for each alert, and says that all are listed in the app', async () => {
  open();
  await loaded();
  expect(screen.getAllByRole('switch')).toHaveLength(4);
  expect(screen.queryByText('In-App')).toBeNull();
  expect(screen.queryByText(/digest/i)).toBeNull();
  expect(screen.getByText(/Every alert is listed in the app/)).toBeTruthy();
  expect(screen.getByRole('link', { name: 'Alert Settings' }).getAttribute('href')).toBe('/alerts/settings');
});

it('says that a paused alert is off, not that it comes', async () => {
  open();
  await loaded();
  expect(row('Competitor Price Changes').textContent).toContain('Off: turn it on in Alert Settings');
  expect(row('Price Recommendations').textContent).not.toContain('Off');
});

it('says that the settings did not load, and saves nothing until they have', async () => {
  open(false);
  expect((await screen.findByRole('alert')).textContent).toBe('Your notification settings could not be loaded. Try again');
  expect(screen.getByRole<HTMLButtonElement>('button', { name: /save/i }).disabled).toBe(true);
  expect(row('Price Recommendations').textContent).not.toContain('Starts when you save');

  answers = true;
  fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
  await waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
  expect(screen.getByRole<HTMLButtonElement>('button', { name: /save/i }).disabled).toBe(false);
});

// No alert email goes out to an address that is not confirmed, and the merchant is told so here (BUG-914).
describe('an address that is not confirmed', () => {
  const API = 'http://localhost:8000/api/v1';
  const ADDRESS = 'merchant@example.com';
  const notice = () => screen.findByText(/No alert emails are sent to/);
  const send = (name = 'Send confirmation email') => fireEvent.click(screen.getByRole('button', { name }));
  /** Says so once the page has the account. */
  const AccountRead = () => (useUser().data ? <p>account read</p> : null);
  let account: Record<string, unknown>;

  /** The signed-in account; without `email_verified`, as an older backend sends it. */
  function signIn(fields: { email_verified?: boolean }) {
    account = fakeUser({ email: ADDRESS, ...fields });
    setToken('session-token');
  }

  /** The answers to the button, one for each press, and how the requests looked. */
  function answerWith(...replies: [status: number, body: object][]) {
    const requests: { url: string; body: string }[] = [];
    server.use(
      http.post(`${API}/users/me/email-confirmation`, async ({ request }) => {
        const [status, body] = replies[requests.length];
        requests.push({ url: request.url, body: await request.text() });
        return HttpResponse.json(body, { status });
      })
    );
    return requests;
  }

  const alertsAre = (...alerts: object[]) => server.use(http.get(URL, () => HttpResponse.json(alerts)));

  beforeEach(() => {
    useToastStore.getState().clearToasts();
    server.use(http.get(`${API}/auth/me`, () => HttpResponse.json(account)));
  });

  afterEach(() => removeAllTokens());

  it('names it, and sends the confirmation email with the button, again if asked', async () => {
    signIn({ email_verified: false });
    const requests = answerWith([200, { status: 'sent' }], [200, { status: 'sent' }]);
    open();

    expect((await notice()).textContent).toBe(
      `No alert emails are sent to ${ADDRESS} until you confirm that this address is yours.`
    );
    expect(requests).toEqual([]);
    send();

    const sent = await screen.findByText(/We have sent a link/);
    expect(sent.closest('[role="status"]')).not.toBeNull();
    expect(sent.textContent).toContain(ADDRESS);
    expect(requests).toEqual([{ url: `${API}/users/me/email-confirmation`, body: '' }]);

    send('Send again');
    await waitFor(() => expect(requests).toHaveLength(2));
  });

  it.each([
    ['sent too often', 429, /Too many confirmation emails were requested/],
    ['not possible', 503, /cannot send confirmation emails right now/],
    ['a failure', 500, /Something went wrong on our side/],
  ])('says why nothing was sent: %s', async (_what, status, text) => {
    signIn({ email_verified: false });
    answerWith([status, { detail: 'backend text' }], [200, { status: 'sent' }]);
    open();
    await notice();

    send();

    expect((await screen.findByRole('alert')).textContent).toMatch(text);
    expect(screen.queryByText(/We have sent a link/)).toBeNull();

    // The button stays, and what it said before goes with the next try.
    send();
    await screen.findByText(/We have sent a link/);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('goes when the address turns out to be confirmed by now', async () => {
    signIn({ email_verified: false });
    answerWith([200, { status: 'already_confirmed' }]);
    open();
    await notice();

    account = { ...account, email_verified: true };
    send();

    await waitFor(() =>
      expect(useToastStore.getState().toasts).toMatchObject([
        { type: 'success', title: 'Your email address is already confirmed' },
      ])
    );
    await waitFor(() => expect(screen.queryByText(/No alert emails are sent to/)).toBeNull());
  });

  it('goes when the merchant comes back from the tab the link opened', async () => {
    signIn({ email_verified: false });
    open();
    await notice();

    account = { ...account, email_verified: true };
    fireEvent(window, new Event('visibilitychange'));

    await waitFor(() => expect(screen.queryByText(/No alert emails are sent to/)).toBeNull());
  });

  it.each([
    ['is confirmed', { email_verified: true }],
    ['is not known to be unconfirmed (an older backend)', {}],
  ])('shows nothing when the address %s', async (_what, fields) => {
    signIn(fields);
    open(true, <AccountRead />);
    await loaded();
    await screen.findByText('account read');

    expect(screen.queryByText(/No alert emails are sent to/)).toBeNull();
    expect(screen.queryByRole('button', { name: /confirmation email/ })).toBeNull();
  });

  it('is there while no alert goes out by email too: the email and the page of a used link send the merchant here', async () => {
    signIn({ email_verified: false });
    alertsAre(alert('recommendation', 'price_recommendation', ['in_app', 'slack']));
    open();
    await notice();

    for (const label of ['Competitor Price Changes', 'Sentiment Alerts', 'Viral Mentions']) {
      if (email(label).getAttribute('aria-checked') === 'true') fireEvent.click(email(label));
    }

    await notice();
    expect(screen.getByRole('button', { name: 'Send confirmation email' })).toBeTruthy();
  });
});
