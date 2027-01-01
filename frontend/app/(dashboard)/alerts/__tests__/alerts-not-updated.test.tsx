// frontend/app/(dashboard)/alerts/__tests__/alerts-not-updated.test.tsx

/**
 * BUG-1073: a reload that fails keeps the alerts on the screen, and a line above them says that they may be
 * old. The line was missing: nothing told the merchant that new alerts could not be loaded.
 */

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import { server, fakeAlert } from '@/lib/testing';
import { alertKeys } from '@/lib/api/query-keys';

vi.mock('@/components/features/alerts/CrisisDetectionCard', () => ({
  CrisisDetectionCard: () => null,
}));

import AlertsPage from '@/app/(dashboard)/alerts/page';

const NOT_UPDATED = /Could not be updated, what you see may be old/;

let answers: Array<{ title?: string } | 'failure'>;

function showPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <AlertsPage />
    </QueryClientProvider>
  );
  return () => act(() => queryClient.invalidateQueries({ queryKey: alertKeys.lists() }));
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', 'http://localhost:8000');
  server.use(
    http.get('http://localhost:8000/api/v1/alerts/', () => {
      const answer = answers.length > 1 ? answers.shift() : answers[0];
      if (answer === 'failure' || !answer) return HttpResponse.json({ detail: 'down' }, { status: 503 });
      const items = answer.title ? [fakeAlert({ id: 'alert-1', title: answer.title })] : [];
      return HttpResponse.json({ items, total: items.length, page: 1, page_size: 20, total_pages: 1 });
    })
  );
  return () => vi.unstubAllEnvs();
});

describe('the alerts after a reload that failed', () => {
  it('stay, with a line that they may be old, until a new answer comes', async () => {
    answers = [{ title: 'Price war' }, 'failure', { title: 'Price peace' }];
    const reload = showPage();
    await screen.findByText('Price war');
    expect(screen.queryByText(NOT_UPDATED)).toBeNull();

    await reload();
    await screen.findByText(NOT_UPDATED);
    expect(screen.getByText('Price war')).toBeTruthy();

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await screen.findByText('Price peace');
    await waitFor(() => expect(screen.queryByText(NOT_UPDATED)).toBeNull());
  });

  it('are not called unloaded when there were none', async () => {
    answers = [{}, 'failure'];
    const reload = showPage();
    await screen.findByText('No alerts');

    await reload();
    await screen.findByText(NOT_UPDATED);
    expect(screen.getByText('No alerts')).toBeTruthy();
    expect(screen.queryByText('Failed to load alerts')).toBeNull();
  });

  it('give way to the error when they were never loaded', async () => {
    answers = ['failure'];
    showPage();
    await screen.findByText('Failed to load alerts');
    expect(screen.queryByText(NOT_UPDATED)).toBeNull();
  });
});
