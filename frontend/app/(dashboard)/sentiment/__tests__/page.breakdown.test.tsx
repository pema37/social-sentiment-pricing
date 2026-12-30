// frontend/app/(dashboard)/sentiment/__tests__/page.breakdown.test.tsx
//
// BUG-1121: "Sentiment Breakdown" sorted a product's mentions by a sentiment_score that the API
// never sends with a mention, so every product was 100% neutral. And "Current Sentiment" was named
// by other limits than the API's, so an average of 30 read "Neutral" beside positive analyses only.
//
// The page, its hooks and its API functions are the real ones; only the API is faked (msw).

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { fakeProduct, server } from '@/lib/testing';
import SentimentPage from '@/app/(dashboard)/sentiment/page';

const API = 'http://localhost:8000/api/v1';

/** A mention as the API sends it: it says nothing about its sentiment. */
function mention(id: string) {
  return {
    id,
    product_id: 'p-1',
    source: 'reddit',
    source_id: null,
    content: `Mention ${id}`,
    author: null,
    author_followers: null,
    engagement_count: null,
    url: null,
    published_at: null,
    collected_at: '2026-12-28T12:00:00Z',
    processed: true,
  };
}

function page<T>(items: T[]) {
  return { items, total: items.length, page: 1, page_size: 100, total_pages: 1 };
}

function serveSentiment({ current, previous }: { current: number | null; previous: number | null }) {
  server.use(
    http.get(`${API}/products`, () => HttpResponse.json(page([fakeProduct({ id: 'p-1', name: 'Blue Mug' })]))),
    http.get(`${API}/analytics/dashboard`, () => HttpResponse.json({ total_mentions_24h: 0 })),
    http.get(`${API}/analytics/sentiment-trend`, () =>
      HttpResponse.json({
        product_id: null,
        period_days: 30,
        current_score: current,
        previous_score: previous,
        change: null,
        trend: 'stable',
        timeline: [],
      })
    ),
    http.get(`${API}/sentiment/mentions/p-1`, () => HttpResponse.json(page([mention('m-1'), mention('m-2')]))),
    http.get(`${API}/sentiment/product/p-1/summary`, () =>
      HttpResponse.json({ product_id: 'p-1', positive_count: 3, neutral_count: 0, negative_count: 1 })
    )
  );
}

function showPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <SentimentPage />
    </QueryClientProvider>
  );
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('SentimentPage (BUG-1121)', () => {
  it('divides the analyses of the selected product as the API counts them', async () => {
    serveSentiment({ current: 0.3, previous: null });
    showPage();
    await screen.findByRole('option', { name: 'Blue Mug' });
    fireEvent.change(screen.getByLabelText('Select a product'), { target: { value: 'p-1' } });

    await screen.findByText('Mention m-1');
    const card = within(screen.getByRole('heading', { name: 'Sentiment Breakdown' }).parentElement as HTMLElement);
    expect(await card.findByText('3 (75%)')).toBeTruthy();
    expect(card.getByText('1 (25%)')).toBeTruthy();
    expect(card.queryByText('Neutral')).toBeNull();
  });

  it('names an average by the limits of the API', async () => {
    serveSentiment({ current: 0.3, previous: -0.02 });
    showPage();

    await screen.findByLabelText('Current Sentiment: 30');
    expect(within(screen.getByRole('region', { name: 'Current Sentiment' })).getByText('Positive')).toBeTruthy();
    expect(within(screen.getByRole('region', { name: 'Previous Period' })).getByText('Neutral')).toBeTruthy();
  });
});
