// frontend/app/(dashboard)/__tests__/not-loaded.test.tsx

/**
 * The dashboard and the analytics page when a request fails (2026-12-31). Both read a failed request
 * as an empty account: "0" everywhere, "No products yet. Add your first product to get started.",
 * "No pending alerts" and, in green, "All recommendations reviewed".
 */

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { configure, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import type { ComponentType } from 'react';
import { server } from '@/lib/testing';

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), back: vi.fn() }),
  usePathname: () => '/dashboard',
  useSearchParams: () => new URLSearchParams(),
}));

import AnalyticsPage from '../analytics/page';
import DashboardPage from '../dashboard/page';

const API = 'http://localhost:8000/api/v1';
const OVERVIEW = {
  total_products: 0,
  products_with_auto_pricing: 0,
  total_competitors: 0,
  total_competitor_products: 0,
  pending_recommendations: 0,
  applied_recommendations_7d: 0,
  avg_sentiment_score: null,
  total_mentions_24h: 0,
  sentiment_trend: 'stable',
  unread_alerts: 0,
  alerts_today: 0,
};
const none = { items: [], total: 0, page: 1, page_size: 5, total_pages: 0 };

configure({ asyncUtilTimeout: 10_000 });
vi.setConfig({ testTimeout: 30_000 });

const everythingFails = () =>
  server.use(http.get(`${API}/*`, () => HttpResponse.json({ detail: 'Not now' }, { status: 500 })));

/** The API of an account that has nothing yet. */
const theAccountIsEmpty = () =>
  server.use(
    http.get(`${API}/analytics/dashboard`, () => HttpResponse.json(OVERVIEW)),
    http.get(`${API}/analytics/products`, () => HttpResponse.json([])),
    http.get(`${API}/analytics/recommendations/stats`, () =>
      HttpResponse.json({
        total_generated: 0,
        total_applied: 0,
        total_rejected: 0,
        total_expired: 0,
        total_pending: 0,
        approval_rate: 0,
        avg_confidence: null,
        avg_price_change_percent: null,
      })
    ),
    http.get(`${API}/alerts/`, () => HttpResponse.json(none)),
    http.get(`${API}/pricing/recommendations`, () => HttpResponse.json(none)),
    http.get(`${API}/*`, () => HttpResponse.json(null, { status: 404 }))
  );

function show(Page: ComponentType) {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <Page />
    </QueryClientProvider>
  );
}

const notices = () => screen.queryAllByRole('alert').map((notice) => notice.textContent?.replace(' Try again', ''));

beforeEach(() => vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000'));
afterEach(() => vi.unstubAllEnvs());

const PAGES: [string, ComponentType, string[], RegExp[]][] = [
  [
    'dashboard',
    DashboardPage,
    ['Your numbers', 'The sentiment trend', 'Your products', 'Your alerts', 'Your recommendations'],
    [/No products yet/, /No pending alerts/, /No pending recommendations/],
  ],
  [
    'analytics page',
    AnalyticsPage,
    ['Your numbers', 'The sentiment trend', 'The recommendation statistics', 'The alert statistics', 'Your insights'],
    [/All recommendations reviewed/, /Sentiment is stable/, /0 of 0 products/],
  ],
];

describe.each(PAGES)('the %s', (_name, Page, missing, empty) => {
  it('says what it could not load, and shows neither 0 nor an empty account', async () => {
    everythingFails();
    show(Page);

    await waitFor(() => expect(notices()).toEqual(missing.map((what) => `${what} could not be loaded.`)));
    expect(screen.queryByText('0')).toBeNull();
    expect(screen.getAllByText('—')).toHaveLength(4);
    for (const text of empty) expect(screen.queryByText(text)).toBeNull();
  });

  it('shows an account that is really empty as one, and says when that could not be updated', async () => {
    theAccountIsEmpty();
    show(Page);
    for (const text of empty) expect(await screen.findByText(text)).toBeTruthy();
    expect(screen.getAllByText('0').length).toBeGreaterThanOrEqual(4);

    everythingFails();
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));

    await waitFor(() => expect(notices()).toContain('Could not be updated, what you see may be old.'));
    for (const text of empty) expect(screen.getByText(text)).toBeTruthy();
  });
});
