// frontend/components/features/competitors/__tests__/CompetitorMatchSearch.limits.test.tsx
//
// The search sent a name of one letter, or more than 50 results, which the API refuses (422). It
// keeps to the API's limits: a name of 2 characters or more, 1 to 50 results.

import { describe, it, expect, beforeEach } from 'vitest';
import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import type { CompetitorSearchResponse } from '@/types';
import { CompetitorMatchSearch } from '../CompetitorMatchSearch';

const MATCH = `${process.env.NEXT_PUBLIC_API_URL ?? 'http://localhost:8000'}/api/v1/competitors/match`;
const TOO_SHORT = 'Enter at least 2 characters';

const NOTHING_FOUND: CompetitorSearchResponse = {
  success: true,
  status: 'success',
  query_used: '',
  total_found: 0,
  products: [],
  providers_used: ['duckduckgo'],
  providers_failed: [],
  search_time_ms: 5,
  cached: false,
};

let sent: unknown[];

function showSearch(productName?: string) {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <CompetitorMatchSearch initialProductName={productName} />
    </QueryClientProvider>
  );
}

const nameField = () => screen.getByPlaceholderText<HTMLInputElement>(/iPhone 15 Pro/);
const findButton = () => screen.getByRole<HTMLButtonElement>('button', { name: /Find Competitors/ });

beforeEach(() => {
  sent = [];
  server.use(
    http.get(`${MATCH}/providers`, () => HttpResponse.json({ providers: [], available_count: 0, total_count: 0 })),
    http.post(`${MATCH}/search`, async ({ request }) => {
      sent.push(await request.json());
      return HttpResponse.json(NOTHING_FOUND);
    })
  );
});

describe("CompetitorMatchSearch keeps to the API's limits", () => {
  it('searches for a name of 2 characters or more, and says so', async () => {
    showSearch();
    expect(findButton().disabled).toBe(true);
    expect(screen.queryByText(TOO_SHORT)).toBeNull();

    fireEvent.change(nameField(), { target: { value: 'X ' } });
    fireEvent.keyDown(nameField(), { key: 'Enter' });
    expect(findButton().disabled).toBe(true);
    expect(screen.getByText(TOO_SHORT)).toBeTruthy();

    fireEvent.change(nameField(), { target: { value: 'X1' } });
    expect(screen.queryByText(TOO_SHORT)).toBeNull();
    fireEvent.keyDown(nameField(), { key: 'Enter' });

    await waitFor(() => expect(sent).toContainEqual({ product_name: 'X1', max_results: 10 }));
    expect(sent).toHaveLength(1);
  });

  it.each([
    ['500', 50],
    ['50', 50],
    ['1', 1],
    ['-5', 1],
  ])('asks for 1 to 50 results, and shows how many: %s typed', async (typed, asked) => {
    showSearch('Mug');
    fireEvent.click(screen.getByRole('button', { name: /Show advanced options/ }));
    const results = screen.getByText('Max Results').parentElement?.querySelector('input') as HTMLInputElement;

    fireEvent.change(results, { target: { value: typed } });
    expect(results.value).toBe(String(asked));
    fireEvent.click(findButton());

    await waitFor(() => expect(sent).toEqual([{ product_name: 'Mug', max_results: asked }]));
  });
});
