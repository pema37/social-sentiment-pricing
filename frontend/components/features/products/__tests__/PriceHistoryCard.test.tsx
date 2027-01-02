// frontend/components/features/products/__tests__/PriceHistoryCard.test.tsx

/**
 * audit-r2-3: the product page's Price History card showed "$NaN" for a price that was
 * missing or not a number, and the API sends no `price` at all (new_price and old_price), so
 * every row read "$NaN". Such a price is shown as a dash now; a valid one is formatted as
 * before ("$29.99", "+20.0%").
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { PriceHistoryCard } from '@/components/features/products/PriceHistoryCard';

const API = 'http://localhost:8000';

/** One entry as the API sends it (backend PriceHistoryEntry; Decimals are sent as text). */
function apiEntry(fields: Record<string, unknown>) {
  return {
    id: 'ph-1',
    product_id: 'p-1',
    old_price: '24.99',
    new_price: '29.99',
    change_percent: '20.01',
    change_reason: 'manual',
    recommendation_id: null,
    revenue_before: null,
    revenue_after: null,
    revenue_impact: null,
    created_at: '2026-12-10T09:30:00Z',
    ...fields,
  };
}

function serveHistory(entries: unknown[]) {
  server.use(http.get(`${API}/api/v1/products/p-1/price-history`, () => HttpResponse.json(entries)));
}

function renderCard() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <PriceHistoryCard productId="p-1" currency={undefined} />
    </QueryClientProvider>
  );
}

describe('PriceHistoryCard', () => {
  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it("shows the API's prices, and each change", async () => {
    serveHistory([
      apiEntry({ id: 'ph-2', old_price: '24.99', new_price: '29.99' }),
      apiEntry({ id: 'ph-1', old_price: '19.99', new_price: '24.99', created_at: '2026-12-01T08:00:00Z' }),
    ]);
    const view = renderCard();

    expect(await screen.findByText('$29.99')).toBeTruthy();
    expect(screen.getByText('$24.99')).toBeTruthy();
    expect(screen.getByText('+20.0%')).toBeTruthy();
    expect(screen.getByText('+25.0%')).toBeTruthy();
    expect(screen.getByText('Last 2 changes')).toBeTruthy();
    expect(view.container.textContent).not.toMatch(/NaN/);
  });

  it('shows a dash for a price that is missing or not a number, and no change for it', async () => {
    serveHistory([
      apiEntry({ id: 'ph-3', new_price: 'abc' }),
      apiEntry({ id: 'ph-2', new_price: undefined }),
      apiEntry({ id: 'ph-1', old_price: '19.99', new_price: '24.99' }),
    ]);
    const view = renderCard();

    expect(await screen.findByText('$24.99')).toBeTruthy();
    expect(screen.getAllByText('—')).toHaveLength(2);
    expect(screen.getAllByText(/%$/)).toHaveLength(1);
    expect(view.container.textContent).not.toMatch(/NaN|Invalid Date/);
  });

  it('formats a valid price as before, and a decrease with its sign', async () => {
    serveHistory([
      apiEntry({ id: 'ph-2', old_price: '20', new_price: '19.5' }),
      apiEntry({ id: 'ph-1', old_price: '16', new_price: '20' }),
    ]);
    const view = renderCard();

    expect(await screen.findByText('$19.50')).toBeTruthy();
    expect(screen.getByText('$20.00')).toBeTruthy();
    expect(screen.getByText('-2.5%')).toBeTruthy();
    expect(view.container.textContent).not.toMatch(/NaN/);
  });

  it('shows a date it cannot read as missing, never "Invalid Date" (BUG-505)', async () => {
    serveHistory([apiEntry({ id: 'ph-2', created_at: 'not a date' }), apiEntry({ id: 'ph-1', created_at: '2026-12-10T12:00:00Z' })]);
    const view = renderCard();

    expect(await screen.findAllByText('$29.99')).toHaveLength(2);
    expect(screen.getAllByText(/Dec 10/)).toHaveLength(1);
    expect(screen.getAllByText('—')).toHaveLength(1);
    expect(view.container.textContent).not.toMatch(/Invalid Date/);
  });
});
