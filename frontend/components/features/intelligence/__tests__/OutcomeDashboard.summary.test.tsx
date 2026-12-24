// frontend/components/features/intelligence/__tests__/OutcomeDashboard.summary.test.tsx
//
// R7-C (BUG-491 follow-up): the summary strip of the Outcome Tracking card (success rate, total,
// revenue impact, score; GET /api/v1/outcomes/accuracy) rendered nothing when its request failed,
// so the strip disappeared without a word. It now says it could not load, as an alert, with a
// "Try again" that asks again, like the outcome list. After "Try again" the focus stays in the
// strip instead of dropping to the page.
//
// The real hooks, API functions and client run; msw answers like the backend.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { http, HttpResponse } from 'msw';
import { server } from '@/lib/testing';
import { OutcomeDashboard } from '@/components/features/intelligence/OutcomeDashboard';
import type { AccuracyStats } from '@/types/outcome';

const API = 'http://localhost:8000';
const SUMMARY_FAILED = /Couldn.t load the outcome summary/;

const ACCURACY: AccuracyStats = {
  period_days: 30,
  total_outcomes: 0,
  positive_count: 0,
  negative_count: 0,
  neutral_count: 0,
  inconclusive_count: 0,
  overall_success_rate: '0.00',
  avg_outcome_score: '0.00',
  total_revenue_impact: '0.00',
  avg_revenue_change_percent: null,
  by_rule_type: {},
  top_performing_rules: [],
  worst_performing_rules: [],
};

const EMPTY_PAGE = { items: [], total: 0, page: 1, page_size: 20, total_pages: 0 };

const failures: Array<[string, () => Response]> = [
  ['a 404', () => HttpResponse.json({ detail: 'Not Found' }, { status: 404 })],
  ['a 500', () => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 })],
  ['a network failure', () => HttpResponse.error()],
];

let summaryRequests = 0;

/** From now on the accuracy route answers `answerSummary()` and the list route `answerList()`. */
function backendAnswers(
  answerSummary: () => Response | Promise<Response>,
  answerList: () => Response = () => HttpResponse.json(EMPTY_PAGE),
) {
  server.use(
    http.all(`${API}/api/v1/*`, ({ request }) => {
      const { pathname } = new URL(request.url);
      if (request.method === 'GET' && pathname === '/api/v1/outcomes/accuracy') {
        summaryRequests += 1;
        return answerSummary();
      }
      if (request.method === 'GET' && pathname === '/api/v1/outcomes/') return answerList();
      return HttpResponse.json({ detail: 'Not Found' }, { status: 404 });
    }),
  );
}

function renderDashboard() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  }
  return render(<OutcomeDashboard days={30} />, { wrapper: Wrapper });
}

beforeEach(() => {
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  summaryRequests = 0;
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('OutcomeDashboard summary strip: a failed request (R7-C)', () => {
  it.each(failures)('says it could not load the summary, with a retry, after %s', async (_, failure) => {
    backendAnswers(failure);

    renderDashboard();

    const alert = await screen.findByRole('alert');
    expect(alert.textContent).toMatch(SUMMARY_FAILED);
    expect(screen.getByRole('button', { name: 'Try again', description: SUMMARY_FAILED })).toBeTruthy();
    // The list is not affected.
    expect(await screen.findByText(/No outcomes recorded or measured/)).toBeTruthy();
    expect(screen.queryByText('Success Rate')).toBeNull();
  });

  it('asks for the summary again on Try again and shows it, with the focus kept in the strip', async () => {
    backendAnswers(() => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 }));
    renderDashboard();
    const tryAgain = await screen.findByRole('button', { name: 'Try again' });
    tryAgain.focus();

    backendAnswers(() => HttpResponse.json({ ...ACCURACY, total_outcomes: 7 }));
    fireEvent.click(tryAgain);

    const strip = screen.getByRole('region', { name: 'Outcome summary' });
    expect(document.activeElement).toBe(strip);
    expect(await screen.findByText('Success Rate')).toBeTruthy();
    expect(screen.getByText('7')).toBeTruthy();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(summaryRequests).toBe(2);
    expect(document.activeElement).toBe(strip);
    expect(document.activeElement).not.toBe(document.body);
  });

  it('shows the error again when the retry fails too', async () => {
    backendAnswers(() => HttpResponse.json({ detail: 'Not Found' }, { status: 404 }));
    renderDashboard();

    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }));

    await waitFor(() => expect(summaryRequests).toBe(2));
    expect((await screen.findByRole('alert')).textContent).toMatch(SUMMARY_FAILED);
  });

  it('shows no error while the summary request is pending', async () => {
    let answer: () => void = () => {};
    const answered = new Promise<void>((resolve) => {
      answer = resolve;
    });
    backendAnswers(async () => {
      await answered;
      return HttpResponse.json(ACCURACY);
    });

    const { container } = renderDashboard();

    await waitFor(() => expect(summaryRequests).toBe(1));
    expect(container.querySelectorAll('[class*="animate-pulse"]').length).toBeGreaterThan(0);
    expect(screen.queryByText(SUMMARY_FAILED)).toBeNull();

    answer();
    expect(await screen.findByText('Success Rate')).toBeTruthy();
  });

  it('tells the two retries apart when the summary and the list both fail', async () => {
    backendAnswers(
      () => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 }),
      () => HttpResponse.json({ detail: 'Internal server error' }, { status: 500 }),
    );

    renderDashboard();

    await waitFor(() => expect(screen.getAllByRole('alert')).toHaveLength(2));
    expect(screen.getAllByRole('button', { name: 'Try again' })).toHaveLength(2);
    expect(screen.getByRole('button', { name: 'Try again', description: SUMMARY_FAILED })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Try again', description: /Couldn.t load your outcomes/ })).toBeTruthy();
  });
});
