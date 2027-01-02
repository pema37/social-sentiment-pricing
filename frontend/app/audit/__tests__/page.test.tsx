// frontend/app/audit/__tests__/page.test.tsx
//
// The free audit for a store that nobody knows: its amount rests on a number of sales a day that is assumed,
// and the page said nothing of it (BUG-738). Only the API is faked (msw).

import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import FreeAuditPage from '@/app/audit/page';

const API = 'http://localhost:8000';
const AUDIT = {
  store_name: 'Mug Store',
  total_products_found: 4,
  products_with_market_data: 4,
  currency: null as string | null,
  estimated_monthly_impact: '675.00',
  assumed_daily_units: 3,
  products_overpriced: 2,
  products_underpriced: 1,
  avg_gap_percent: '10.0',
  top_products: [
    { name: 'Mug', sku: 'MUG', your_price: '1250.00', market_avg_price: '1100.00', gap_percent: '13.6', gap_type: 'overpriced', competitor_count: 3 },
  ],
  remaining_products_count: 0,
  cta_message: 'Get the full report',
};
const answer = vi.fn(() => AUDIT);

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  server.use(
    http.post(`${API}/api/v1/prospect/analytics/event`, () => HttpResponse.json({ success: true })),
    http.post(`${API}/api/v1/prospect/audit`, () => HttpResponse.json(answer()))
  );
});

afterEach(() => {
  vi.unstubAllEnvs();
});

/** Asks for the audit of a store and waits for its `amount`. */
async function auditSays(amount: string) {
  render(<FreeAuditPage />);
  const url = screen.getByPlaceholderText('https://your-store.myshopify.com');
  fireEvent.change(url, { target: { value: 'https://mug-store.myshopify.com' } });
  fireEvent.submit(url.closest('form') as HTMLFormElement);

  expect(await screen.findByText(amount, undefined, { timeout: 10_000 })).toBeTruthy();
}

// BUG-687: pounds and euros were shown with a "$" too.
it("shows the amounts in the store's currency", async () => {
  answer.mockReturnValueOnce({ ...AUDIT, currency: 'GBP' });
  await auditSays('£675');
  expect(['£1,250', '£1,100'].map((text) => screen.queryAllByText(text).length)).toEqual([1, 1]);
  expect(document.body.textContent).not.toContain('$');
});

it('names the sales that its amount assumes', async () => {
  await auditSays('$675');
  expect(screen.getByText('Assumes 3 sales a day of each product')).toBeTruthy();
});
