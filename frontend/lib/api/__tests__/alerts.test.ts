// frontend/lib/api/__tests__/alerts.test.ts

/**
 * alertsApi.getAll sends the pagination parameters GET /api/v1/alerts/ reads: page (from 1)
 * and page_size. Until 2026-12-10 AlertFilterParams declared skip and limit, which the
 * endpoint ignores (every call answered the first 20 alerts).
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { alertsApi } from '@/lib/api';

describe('alertsApi.getAll', () => {
  let sent: URLSearchParams | null;

  beforeEach(() => {
    vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
    sent = null;
    server.use(
      http.get('http://localhost:8000/api/v1/alerts/', ({ request }) => {
        sent = new URL(request.url).searchParams;
        return HttpResponse.json({ items: [], total: 45, page: 2, page_size: 20, total_pages: 3 });
      })
    );
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('sends page and page_size, with the filters', async () => {
    const answer = await alertsApi.getAll({ page: 2, page_size: 20, status: 'pending', severity: 'high' });

    expect(Object.fromEntries(sent ?? [])).toEqual({
      page: '2',
      page_size: '20',
      status: 'pending',
      severity: 'high',
    });
    expect(answer.total_pages).toBe(3);
  });
});
