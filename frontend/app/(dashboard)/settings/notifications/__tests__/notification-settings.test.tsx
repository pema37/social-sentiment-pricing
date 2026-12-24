// The notification settings page, 2026-12-24: its two switches are email and in-app. A Save sent
// these two only, so an alert that also goes to Slack or a webhook lost both, even unchanged.

import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { configure, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import NotificationSettingsPage from '@/app/(dashboard)/settings/notifications/page';
import { server } from '@/lib/testing';

configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

const URL = 'http://localhost:8000/api/v1/alerts/configurations';
const alert = (id: string, alert_type: string, channels: string[]) => ({ id, alert_type, name: id, channels, is_active: true });
const row = (label: string) => screen.getByText(label).closest('.py-4')!;
let sent: { method: string; path: string; body: Record<string, unknown> }[];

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
      HttpResponse.json([
        alert('recommendation', 'price_recommendation', ['email', 'slack', 'webhook']),
        alert('sentiment', 'sentiment_drop', ['in_app', 'slack']),
        alert('competitor', 'competitor_price_change', ['in_app']),
      ])
    ),
    http.patch(`${URL}/:id`, keep),
    http.post(URL, keep)
  );
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <NotificationSettingsPage />
    </QueryClientProvider>
  );
});

afterEach(() => vi.unstubAllEnvs());

it('says which alerts cannot come yet, as the alert form does (BUG-917)', () => {
  const labels = ['Price Recommendations', 'Sentiment Alerts', 'Competitor Price Changes', 'Viral Mentions'];
  const waiting = labels.filter((label) => row(label).textContent!.includes('needs social data'));
  expect(waiting).toEqual(['Sentiment Alerts', 'Viral Mentions']);
});

it('changes the alert whose switch was changed, and leaves its Slack and webhook alone', async () => {
  const [email, inApp] = Array.from(row('Price Recommendations').querySelectorAll('button'));
  await waitFor(() => expect(inApp.className).toContain('bg-gray-200')); // as stored: email only
  fireEvent.click(email);
  fireEvent.click(inApp);
  fireEvent.click(screen.getByRole('button', { name: /save/i }));

  await waitFor(() => expect(sent).toHaveLength(2));
  expect(sent.filter(({ method }) => method === 'PATCH')).toEqual([
    { method: 'PATCH', path: '/recommendation', body: { channels: ['in_app', 'slack', 'webhook'] } },
  ]);
  // The one type without an alert gets one, as the page shows it
  expect(sent.filter(({ method }) => method === 'POST').map(({ body }) => [body.alert_type, body.channels])).toEqual([
    ['viral_mention', ['email', 'in_app']],
  ]);
});
