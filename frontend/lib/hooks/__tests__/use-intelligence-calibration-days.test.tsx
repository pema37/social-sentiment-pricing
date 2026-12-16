// frontend/lib/hooks/__tests__/use-intelligence-calibration-days.test.tsx
//
// BUG-479: useCalibration(categoryId, days) asks for the report of that time window, and
// each window has its own query key, so the 30-, 60- and 90-day reports are cached apart
// and switching windows never shows another window's report. Without days the hook and its
// key are the all-time ones they always were.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, waitFor, act } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import React, { type ReactNode } from 'react';
import type { CalibrationReport } from '@/types/intelligence';

const mockCalibration = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api/intelligence', () => ({ intelligenceApi: { calibration: mockCalibration } }));

import { intelligenceKeys, useCalibration } from '@/lib/hooks/use-intelligence';

function report(sampleCount: number): CalibrationReport {
  return {
    category_id: null,
    sample_count: sampleCount,
    calibration_method: 'insufficient_data',
    confidence_bands: [],
    is_reliable: false,
  };
}

/** The report the server would send for a window: sample_count = the window's days. */
function answerByWindow(_categoryId?: string, days?: number): Promise<CalibrationReport[]> {
  return Promise.resolve([report(days ?? 0)]);
}

function setup() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>;
  }
  return { queryClient, Wrapper };
}

describe('intelligenceKeys.calibration with a window', () => {
  it('puts the window in the key', () => {
    expect(intelligenceKeys.calibration(undefined, 30)).toEqual(['intelligence', 'calibration', 'global', { days: 30 }]);
    expect(intelligenceKeys.calibration('cat-1', 90)).toEqual(['intelligence', 'calibration', 'cat-1', { days: 90 }]);
  });

  it('gives each window its own key, apart from the all-time one', () => {
    const keys = [undefined, 30, 60, 90].map((days) => JSON.stringify(intelligenceKeys.calibration(undefined, days)));

    expect(new Set(keys).size).toBe(4);
  });

  it('keeps the all-time key unchanged', () => {
    expect(intelligenceKeys.calibration()).toEqual(['intelligence', 'calibration', 'global']);
    expect(intelligenceKeys.calibration('cat-1')).toEqual(['intelligence', 'calibration', 'cat-1']);
  });

  it('keeps every window under the prefixes the Refresh button and an all-time invalidation use', () => {
    const key = intelligenceKeys.calibration(undefined, 60);

    expect(key.slice(0, intelligenceKeys.all.length)).toEqual([...intelligenceKeys.all]);
    expect(key.slice(0, 3)).toEqual([...intelligenceKeys.calibration()]);
  });
});

describe('useCalibration with a window', () => {
  beforeEach(() => {
    mockCalibration.mockReset();
    mockCalibration.mockImplementation(answerByWindow);
  });

  it('asks for that window and caches the report under its key', async () => {
    const { queryClient, Wrapper } = setup();

    const { result } = renderHook(() => useCalibration(undefined, 30), { wrapper: Wrapper });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mockCalibration.mock.calls).toEqual([[undefined, 30]]);
    expect(result.current.data).toEqual([report(30)]);
    expect(queryClient.getQueryData(intelligenceKeys.calibration(undefined, 30))).toEqual([report(30)]);
    expect(queryClient.getQueryData(intelligenceKeys.calibration())).toBeUndefined();
  });

  it('passes the category with the window', async () => {
    const { Wrapper } = setup();

    const { result } = renderHook(() => useCalibration('cat-1', 90), { wrapper: Wrapper });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mockCalibration.mock.calls).toEqual([['cat-1', 90]]);
  });

  it('fetches the new window when the window changes, and caches each one apart', async () => {
    const { queryClient, Wrapper } = setup();
    const { result, rerender } = renderHook(({ days }: { days: number }) => useCalibration(undefined, days), {
      wrapper: Wrapper,
      initialProps: { days: 30 },
    });
    await waitFor(() => expect(result.current.data).toEqual([report(30)]));

    rerender({ days: 60 });

    await waitFor(() => expect(result.current.data).toEqual([report(60)]));
    expect(mockCalibration.mock.calls).toEqual([
      [undefined, 30],
      [undefined, 60],
    ]);
    expect(queryClient.getQueryData(intelligenceKeys.calibration(undefined, 30))).toEqual([report(30)]);
    expect(queryClient.getQueryData(intelligenceKeys.calibration(undefined, 60))).toEqual([report(60)]);

    // Back to 30 days: the cached report, no new request (staleTime 10 min).
    rerender({ days: 30 });
    expect(result.current.data).toEqual([report(30)]);
    expect(mockCalibration).toHaveBeenCalledTimes(2);
  });

  it('shows no report, rather than the previous window\'s, while the new window loads', async () => {
    const { Wrapper } = setup();
    let answer60: (reports: CalibrationReport[]) => void = () => {};
    mockCalibration.mockImplementation((categoryId?: string, days?: number) =>
      days === 60
        ? new Promise<CalibrationReport[]>((resolve) => {
            answer60 = resolve;
          })
        : answerByWindow(categoryId, days),
    );
    const { result, rerender } = renderHook(({ days }: { days: number }) => useCalibration(undefined, days), {
      wrapper: Wrapper,
      initialProps: { days: 30 },
    });
    await waitFor(() => expect(result.current.data).toEqual([report(30)]));

    rerender({ days: 60 });

    expect(result.current.isLoading).toBe(true);
    expect(result.current.data).toBeUndefined();
    await act(async () => answer60([report(60)]));
    await waitFor(() => expect(result.current.data).toEqual([report(60)]));
  });

  it('reports the failure of a window without falling back to another window\'s report', async () => {
    const { queryClient, Wrapper } = setup();
    const failure = new Error('days: Input should be less than or equal to 365');
    mockCalibration.mockImplementation((categoryId?: string, days?: number) =>
      days === 400 ? Promise.reject(failure) : answerByWindow(categoryId, days),
    );
    const { result, rerender } = renderHook(({ days }: { days: number }) => useCalibration(undefined, days), {
      wrapper: Wrapper,
      initialProps: { days: 30 },
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    rerender({ days: 400 });

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.error).toBe(failure);
    expect(result.current.data).toBeUndefined();
    expect(queryClient.getQueryData(intelligenceKeys.calibration(undefined, 30))).toEqual([report(30)]);
  });

  it('still asks for the all-time report without a window', async () => {
    const { queryClient, Wrapper } = setup();

    const { result } = renderHook(() => useCalibration(), { wrapper: Wrapper });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mockCalibration).toHaveBeenCalledTimes(1);
    const [categoryId, days] = mockCalibration.mock.calls[0];
    expect(categoryId).toBeUndefined();
    expect(days).toBeUndefined();
    expect(queryClient.getQueryData(intelligenceKeys.calibration())).toEqual([report(0)]);
  });
});
