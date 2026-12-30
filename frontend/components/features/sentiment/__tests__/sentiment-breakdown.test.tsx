// frontend/components/features/sentiment/__tests__/sentiment-breakdown.test.tsx
//
// The breakdown of a product's analyses (BUG-1121): the API's counts, and what the card says while
// it has none. The hook and the chart are the real ones; only the API is faked (msw). happy-dom has
// no layout, so the chart gets the size that ResponsiveContainer would give it.

import { cloneElement, type ReactElement } from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { configure, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { delay, http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';

vi.mock('recharts', async (importOriginal) => ({
  ...(await importOriginal<typeof import('recharts')>()),
  ResponsiveContainer: ({ children }: { children: ReactElement<{ width: number; height: number }> }) =>
    cloneElement(children, { width: 176, height: 176 }),
}));

import { SentimentBreakdown } from '../sentiment-breakdown';

// The slices grow in after 400 ms: on a busy machine, the default second is short for that.
configure({ asyncUtilTimeout: 10_000 });

const SUMMARY = 'http://localhost:8000/api/v1/sentiment/product/p-1/summary';
const NO_DATA = 'No data available';

function counts(positive: number, neutral: number, negative: number) {
  return { product_id: 'p-1', positive_count: positive, neutral_count: neutral, negative_count: negative };
}

function showBreakdown() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <SentimentBreakdown productId="p-1" />
    </QueryClientProvider>
  );
}

/** The rows beside the chart, as they read. */
function rows(): string[] {
  return [...document.querySelectorAll('.gap-3 > div')].map((row) => row.textContent ?? '');
}

/** The slices of the chart, once all `count` of them have grown in. */
async function slices(count: number): Promise<NodeListOf<Element>> {
  const drawn = () => document.querySelectorAll('.recharts-pie-sector');
  await waitFor(() => expect(drawn()).toHaveLength(count));
  return drawn();
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('SentimentBreakdown', () => {
  it('shows how the analyses divide, without a kind that has none', async () => {
    server.use(http.get(SUMMARY, () => HttpResponse.json(counts(3, 0, 1))));
    showBreakdown();

    expect(await screen.findByText('3 (75%)')).toBeTruthy();
    expect(rows()).toEqual(['Positive3 (75%)', 'Negative1 (25%)']);
    await slices(2);
  });

  it('names the count and the share of the slice under the pointer', async () => {
    server.use(http.get(SUMMARY, () => HttpResponse.json(counts(3, 0, 1))));
    const { container } = showBreakdown();
    await screen.findByText('3 (75%)');

    fireEvent.mouseEnter((await slices(2))[1]);

    expect(container.querySelector('.recharts-tooltip-wrapper')?.textContent).toBe('Mentions : 1 (25%)');
  });

  it('says that there is no data for a product without an analysis (404)', async () => {
    server.use(http.get(SUMMARY, () => HttpResponse.json({ detail: 'No sentiment data found' }, { status: 404 })));
    showBreakdown();

    expect(await screen.findByText(NO_DATA)).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
  });

  it('says that the request failed, not that there is no data', async () => {
    server.use(http.get(SUMMARY, () => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 })));
    showBreakdown();

    expect((await screen.findByRole('alert')).textContent).toBe(
      'The sentiment breakdown could not be loaded. Reload the page to try again.'
    );
    expect(screen.queryByText(NO_DATA)).toBeNull();
  });

  it('says neither while it waits for the answer', () => {
    server.use(http.get(SUMMARY, () => delay('infinite')));
    const { container } = showBreakdown();

    expect(container.querySelector('.animate-spin')).not.toBeNull();
    expect(screen.queryByText(NO_DATA)).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
  });
});
