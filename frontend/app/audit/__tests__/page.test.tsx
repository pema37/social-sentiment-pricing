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

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  server.use(
    http.post(`${API}/api/v1/prospect/analytics/event`, () => HttpResponse.json({ success: true })),
    http.post(`${API}/api/v1/prospect/audit`, () =>
      HttpResponse.json({
        store_name: 'Mug Store',
        total_products_found: 4,
        products_with_market_data: 4,
        estimated_monthly_impact: '675.00',
        assumed_daily_units: 3,
        products_overpriced: 2,
        products_underpriced: 1,
        avg_gap_percent: '10.0',
        top_products: [],
        remaining_products_count: 0,
        cta_message: 'Get the full report',
      })
    )
  );
});

afterEach(() => {
  vi.unstubAllEnvs();
});

it('names the sales that its amount assumes', async () => {
  render(<FreeAuditPage />);
  const url = screen.getByPlaceholderText('https://your-store.myshopify.com');
  fireEvent.change(url, { target: { value: 'https://mug-store.myshopify.com' } });
  fireEvent.submit(url.closest('form') as HTMLFormElement);

  expect(await screen.findByText('$675', undefined, { timeout: 10_000 })).toBeTruthy();
  expect(screen.getByText('Assumes 3 sales a day of each product')).toBeTruthy();
});
