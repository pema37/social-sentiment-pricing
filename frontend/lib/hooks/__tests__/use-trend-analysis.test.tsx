// frontend/lib/hooks/__tests__/use-trend-analysis.test.tsx

/**
 * 2026-12-21: the four trend analyses count against the account's AI call budget (backend
 * core/rate_limit.py), which answers 429 once it is spent. Their mutations' error toasts read
 * only "Failed to ...", so a spent budget looked like a broken analysis, and nothing said to
 * wait. The toast now keeps its title and carries the API's reason as its message.
 *
 * Through the real API client, with the backend served by msw.
 */

import { describe, it, expect, beforeEach } from 'vitest';
import { renderHook, act, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { http, HttpResponse } from 'msw';
import type { ReactNode } from 'react';
import { server } from '@/lib/testing';
import { useToastStore } from '@/lib/stores/toast-store';
import {
  useAnalyzeProductOpportunity,
  useDetectRisks,
  useGenerateInsight,
  useRunTrendAnalysis,
} from '@/lib/hooks/use-trend-analysis';

const API = 'http://localhost:8000';
const BUDGET_SPENT = 'Too many requests. Please try again later.';

function wrapper() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  };
}

function serve(path: string, status: number, detail: string) {
  server.use(
    http.post(`${API}/api/v1/trend-analysis${path}`, () =>
      HttpResponse.json({ detail }, { status, headers: status === 429 ? { 'Retry-After': '42' } : {} })
    )
  );
}

interface Case {
  name: string;
  path: string;
  title: string;
  start: () => void;
}

const CASES: Case[] = [
  {
    name: 'run trend analysis',
    path: '/analyze',
    title: 'Failed to run trend analysis',
    start: () => {
      const { result } = renderHook(() => useRunTrendAnalysis(), { wrapper: wrapper() });
      act(() => result.current.mutate({ days: 30 }));
    },
  },
  {
    name: 'product opportunity',
    path: '/opportunity/p-1',
    title: 'Failed to analyze product',
    start: () => {
      const { result } = renderHook(() => useAnalyzeProductOpportunity(), { wrapper: wrapper() });
      act(() => result.current.mutate({ productId: 'p-1' }));
    },
  },
  {
    name: 'risk detection',
    path: '/risks',
    title: 'Failed to detect risks',
    start: () => {
      const { result } = renderHook(() => useDetectRisks(), { wrapper: wrapper() });
      act(() => result.current.mutate(undefined));
    },
  },
  {
    name: 'insight',
    path: '/insight',
    title: 'Failed to generate insight',
    start: () => {
      const { result } = renderHook(() => useGenerateInsight(), { wrapper: wrapper() });
      act(() => result.current.mutate({ days: 30 }));
    },
  },
];

function errorToasts() {
  return useToastStore.getState().toasts.filter((toast) => toast.type === 'error');
}

describe('trend analysis error toasts', () => {
  beforeEach(() => {
    useToastStore.setState({ toasts: [] });
  });

  it.each(CASES)('$name: a spent AI budget (429) says to try again later', async ({ path, title, start }) => {
    serve(path, 429, BUDGET_SPENT);
    start();

    await waitFor(() => expect(errorToasts()).toHaveLength(1));
    const [toast] = errorToasts();
    expect(toast.title).toBe(title);
    expect(toast.message).toMatch(/try again/i);
  });

  it.each(CASES)("$name: another failure shows the API's own fixed text", async ({ path, title, start }) => {
    serve(path, 500, 'The analysis failed on the server.');
    start();

    await waitFor(() => expect(errorToasts()).toHaveLength(1));
    const [toast] = errorToasts();
    expect(toast.title).toBe(title);
    expect(toast.message).toBe('The analysis failed on the server.');
  });
});
