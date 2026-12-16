// frontend/lib/hooks/__tests__/use-outcomes.test.tsx
//
// BUG-104: useOutcomeDashboard(days) must ask for confidence calibration over the same
// window as the accuracy stats, not a fixed 90 days.
//
// The shared HTTP client is mocked, so the real outcomesApi builds the request URLs and
// the tests check the window that actually reaches the backend.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import type { AccuracyStats, ConfidenceCalibration } from '@/types/outcome';

const mockGet = vi.hoisted(() => vi.fn<(endpoint: string) => Promise<unknown>>());

vi.mock('@/lib/api/client', () => ({
  api: {
    get: (endpoint: string) => mockGet(endpoint),
    post: vi.fn(),
    put: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
}));

import { useOutcomeDashboard } from '@/lib/hooks/use-outcomes';

const ACCURACY_PATH = '/api/v1/outcomes/accuracy';
const CALIBRATION_PATH = '/api/v1/outcomes/calibration';

function accuracyFor(days: number): AccuracyStats {
  return {
    period_days: days,
    total_outcomes: 12,
    positive_count: 7,
    negative_count: 3,
    neutral_count: 1,
    inconclusive_count: 1,
    overall_success_rate: '58.33',
    avg_outcome_score: '0.42',
    total_revenue_impact: '1250.00',
    avg_revenue_change_percent: '4.20',
    by_rule_type: {},
    top_performing_rules: [],
    worst_performing_rules: [],
  };
}

function calibrationFor(days: number): ConfidenceCalibration {
  return {
    sample_size: 12,
    pearson_r: 0.61,
    calibration_status: 'moderately_calibrated',
    component_calibration: {},
    avg_confidence: 0.7,
    avg_lift: 0.03,
    message: `window ${days}d`,
  };
}

/** The `days` query parameter of a requested URL, or null when it has none. */
function daysOf(endpoint: string): number | null {
  const query = endpoint.split('?')[1] ?? '';
  const value = new URLSearchParams(query).get('days');
  return value === null ? null : Number(value);
}

/** Answers like the backend: each window gets its own payload, tagged with that window. */
function answerByWindow(endpoint: string): Promise<unknown> {
  const days = daysOf(endpoint) ?? 0;
  if (endpoint.startsWith(ACCURACY_PATH)) return Promise.resolve(accuracyFor(days));
  if (endpoint.startsWith(CALIBRATION_PATH)) return Promise.resolve(calibrationFor(days));
  return Promise.reject(new Error(`unexpected GET ${endpoint}`));
}

function requested(path: string): string[] {
  return mockGet.mock.calls.map(([endpoint]) => endpoint).filter((endpoint) => endpoint.startsWith(path));
}

function createWrapper() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
  };
}

describe('useOutcomeDashboard (BUG-104)', () => {
  beforeEach(() => {
    mockGet.mockReset();
    mockGet.mockImplementation(answerByWindow);
  });

  it('asks for calibration over the default 30-day window, the same as accuracy', async () => {
    const { result } = renderHook(() => useOutcomeDashboard(), { wrapper: createWrapper() });

    await waitFor(() => expect(result.current.isLoading).toBe(false));

    expect(requested(ACCURACY_PATH)).toEqual([`${ACCURACY_PATH}?days=30`]);
    expect(requested(CALIBRATION_PATH)).toEqual([`${CALIBRATION_PATH}?days=30`]);
    expect(result.current.accuracy?.period_days).toBe(30);
    expect(result.current.calibration?.message).toBe('window 30d');
    expect(result.current.isError).toBe(false);
  });

  it.each([7, 14, 60, 90, 180, 365])('passes days=%i to the calibration request', async (days) => {
    const { result } = renderHook(() => useOutcomeDashboard(days), { wrapper: createWrapper() });

    await waitFor(() => expect(result.current.isLoading).toBe(false));

    expect(requested(CALIBRATION_PATH)).toEqual([`${CALIBRATION_PATH}?days=${days}`]);
    expect(requested(ACCURACY_PATH)).toEqual([`${ACCURACY_PATH}?days=${days}`]);
    expect(result.current.calibration?.message).toBe(`window ${days}d`);
  });

  it('fetches calibration for the new window when the selected window changes', async () => {
    const { result, rerender } = renderHook(({ days }: { days: number }) => useOutcomeDashboard(days), {
      wrapper: createWrapper(),
      initialProps: { days: 30 },
    });
    await waitFor(() => expect(result.current.calibration?.message).toBe('window 30d'));

    rerender({ days: 60 });

    await waitFor(() => expect(result.current.calibration?.message).toBe('window 60d'));
    expect(result.current.accuracy?.period_days).toBe(60);
    expect(requested(CALIBRATION_PATH)).toEqual([`${CALIBRATION_PATH}?days=30`, `${CALIBRATION_PATH}?days=60`]);
  });

  it('reports an error but keeps the accuracy stats when the calibration request fails', async () => {
    mockGet.mockImplementation((endpoint) =>
      endpoint.startsWith(CALIBRATION_PATH)
        ? Promise.reject(new Error('calibration unavailable'))
        : answerByWindow(endpoint),
    );

    const { result } = renderHook(() => useOutcomeDashboard(14), { wrapper: createWrapper() });

    await waitFor(() => expect(result.current.isError).toBe(true));
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.calibration).toBeUndefined();
    expect(result.current.accuracy?.period_days).toBe(14);
    expect(requested(CALIBRATION_PATH)).toEqual([`${CALIBRATION_PATH}?days=14`]);
  });

  it('reports an error but keeps the calibration when the accuracy request fails', async () => {
    mockGet.mockImplementation((endpoint) =>
      endpoint.startsWith(ACCURACY_PATH) ? Promise.reject(new Error('accuracy unavailable')) : answerByWindow(endpoint),
    );

    const { result } = renderHook(() => useOutcomeDashboard(14), { wrapper: createWrapper() });

    await waitFor(() => expect(result.current.isError).toBe(true));
    await waitFor(() => expect(result.current.isLoading).toBe(false));
    expect(result.current.accuracy).toBeUndefined();
    expect(result.current.calibration?.message).toBe('window 14d');
  });

  it('stays loading while the calibration request is still pending', async () => {
    mockGet.mockImplementation((endpoint) =>
      endpoint.startsWith(CALIBRATION_PATH) ? new Promise<unknown>(() => {}) : answerByWindow(endpoint),
    );

    const { result } = renderHook(() => useOutcomeDashboard(30), { wrapper: createWrapper() });

    await waitFor(() => expect(result.current.accuracy?.period_days).toBe(30));
    expect(result.current.isLoading).toBe(true);
    expect(result.current.calibration).toBeUndefined();
    expect(result.current.isError).toBe(false);
  });
});
