// frontend/lib/hooks/__tests__/use-market-trends-visual.test.tsx

/**
 * BUG-294: useMarketTrendsVisual runs the market trends analysis for the dashboard Market
 * Trends page, which until 2026-12-10 opened the stream itself with fetch().
 *
 * marketTrendsVisualApi.streamAnalysis is replaced by a stream the test drives (the request it
 * sends is tested in lib/api/__tests__/market-trends-visual.test.ts, and the whole chain with
 * the real client in app/(dashboard)/trends/__tests__/market-trends-page.test.tsx).
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import type { MarketTrendsEvent, MarketTrendsRequest } from '@/lib/api/market-trends-visual';

const mockStreamAnalysis = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api/market-trends-visual', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/market-trends-visual')>()),
  marketTrendsVisualApi: { streamAnalysis: mockStreamAnalysis },
}));

import { ApiError } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';
import { SCENARIO_METRICS } from '@/lib/api/market-trends-visual';
import { useMarketTrendsVisual } from '@/lib/hooks/use-market-trends-visual';

const REQUEST: MarketTrendsRequest = { product: 'Wireless Earbuds', category: 'electronics', scenario: 'bullish' };

const OBSERVING: MarketTrendsEvent = {
  type: 'message',
  agent: 'observer',
  content: 'Scanning market data',
  thoughtType: 'observation',
};
const ANALYZING: MarketTrendsEvent = { type: 'message', agent: 'analyst', content: 'Demand is rising' };
const FORECAST = { direction: 'up', confidence: 72, recommended_action: 'Raise price 3%', timeframe: 'this_week' };
const FORECASTING: MarketTrendsEvent = {
  type: 'message',
  agent: 'forecaster',
  content: 'Forecast complete',
  thoughtType: 'recommendation',
  forecast: FORECAST,
};

/** The next streamAnalysis call, driven by the test. Like the real one, an abort rejects it. */
function nextStream() {
  const stream: {
    request?: MarketTrendsRequest;
    signal?: AbortSignal;
    onEvent: (event: MarketTrendsEvent) => void;
    resolve: () => void;
    reject: (error: unknown) => void;
  } = { onEvent: () => {}, resolve: () => {}, reject: () => {} };
  mockStreamAnalysis.mockImplementationOnce(
    (request: MarketTrendsRequest, options: { signal?: AbortSignal; onEvent: (event: MarketTrendsEvent) => void }) => {
      stream.request = request;
      stream.signal = options.signal;
      stream.onEvent = options.onEvent;
      return new Promise<void>((resolve, reject) => {
        stream.resolve = resolve;
        stream.reject = reject;
        options.signal?.addEventListener('abort', () => reject(options.signal?.reason));
      });
    }
  );
  return {
    get request() {
      return stream.request;
    },
    get signal() {
      return stream.signal;
    },
    emit: (event: MarketTrendsEvent) => act(() => stream.onEvent(event)),
    end: () => act(async () => stream.resolve()),
    fail: (error: unknown) => act(async () => stream.reject(error)),
  };
}

describe('useMarketTrendsVisual', () => {
  beforeEach(() => {
    mockStreamAnalysis.mockReset();
  });

  it('starts idle and empty', () => {
    const { result } = renderHook(() => useMarketTrendsVisual());

    expect(result.current).toMatchObject({
      outputs: [],
      activeAgent: null,
      forecast: null,
      marketData: null,
      isRunning: false,
      error: null,
    });
  });

  it('run() streams the request and collects the agents’ messages as they arrive', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useMarketTrendsVisual());

    act(() => result.current.run(REQUEST));

    expect(mockStreamAnalysis).toHaveBeenCalledTimes(1);
    expect(stream.request).toEqual(REQUEST);
    expect(stream.signal?.aborted).toBe(false);
    expect(result.current.isRunning).toBe(true);

    await stream.emit(OBSERVING);
    expect(result.current.activeAgent).toBe('observer');
    await stream.emit(ANALYZING);

    expect(result.current.activeAgent).toBe('analyst');
    expect(result.current.outputs).toEqual([
      { agent: 'observer', content: 'Scanning market data', thoughtType: 'observation' },
      { agent: 'analyst', content: 'Demand is rising', thoughtType: undefined },
    ]);
  });

  it('takes the forecast, and skips a message with no text', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useMarketTrendsVisual());
    act(() => result.current.run(REQUEST));

    await stream.emit({ ...FORECASTING, content: '' });

    expect(result.current.forecast).toEqual(FORECAST);
    expect(result.current.outputs).toEqual([]);
    expect(result.current.activeAgent).toBeNull();
  });

  it('done: shows the market data the analysis was given, stops running and closes the stream', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useMarketTrendsVisual());
    act(() => result.current.run(REQUEST));

    await stream.emit(FORECASTING);
    await stream.emit({ type: 'done' });

    expect(result.current).toMatchObject({
      isRunning: false,
      activeAgent: null,
      error: null,
      forecast: FORECAST,
      marketData: { product: 'Wireless Earbuds', category: 'electronics', ...SCENARIO_METRICS.bullish },
    });
    expect(result.current.outputs).toHaveLength(1);
    expect(stream.signal?.aborted).toBe(true);
  });

  it('ends the run with the error the server reports in the stream', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useMarketTrendsVisual());
    act(() => result.current.run(REQUEST));

    await stream.emit(OBSERVING);
    await stream.emit({ type: 'error', message: 'Gemini quota exceeded' });

    expect(result.current).toMatchObject({
      isRunning: false,
      activeAgent: null,
      error: 'Gemini quota exceeded',
      marketData: null,
    });
    expect(result.current.outputs).toHaveLength(1);
    expect(stream.signal?.aborted).toBe(true);
  });

  it('ends the run with the reason when the request fails', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useMarketTrendsVisual());
    act(() => result.current.run(REQUEST));

    await stream.fail(new ApiError(503, 'Server error. Please try again later.', ErrorCodes.SERVER_ERROR));

    expect(result.current).toMatchObject({
      isRunning: false,
      error: 'Server error. Please try again later.',
    });
  });

  it('says so when a failure carries no message', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useMarketTrendsVisual());
    act(() => result.current.run(REQUEST));

    await stream.fail('nothing useful');

    expect(result.current.error).toBe('The analysis could not be run. Please try again.');
  });

  it('treats a stream that ends before the analysis is done as a failure', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useMarketTrendsVisual());
    act(() => result.current.run(REQUEST));

    await stream.emit(OBSERVING);
    await stream.end();

    expect(result.current).toMatchObject({
      isRunning: false,
      activeAgent: null,
      marketData: null,
      error: 'The analysis stopped before it finished. Please try again.',
    });
  });

  it('stop() closes the stream and keeps what arrived, without an error', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useMarketTrendsVisual());
    act(() => result.current.run(REQUEST));
    await stream.emit(OBSERVING);

    await act(async () => result.current.stop());

    expect(stream.signal?.aborted).toBe(true);
    expect(result.current).toMatchObject({ isRunning: false, activeAgent: null, error: null });
    expect(result.current.outputs).toHaveLength(1);

    await stream.emit(ANALYZING); // a late event of the stopped run
    expect(result.current.outputs).toHaveLength(1);
  });

  it('run() again stops the run before and starts clean; the old run cannot touch the new one', async () => {
    const first = nextStream();
    const second = nextStream();
    const { result } = renderHook(() => useMarketTrendsVisual());
    act(() => result.current.run(REQUEST));
    await first.emit(FORECASTING);
    await first.emit({ type: 'done' });
    expect(result.current.marketData).not.toBeNull();

    act(() => result.current.run({ ...REQUEST, scenario: 'bearish' }));

    expect(first.signal?.aborted).toBe(true);
    expect(second.signal?.aborted).toBe(false);
    expect(result.current).toMatchObject({
      outputs: [],
      forecast: null,
      marketData: null,
      error: null,
      isRunning: true,
    });

    await first.emit(OBSERVING);
    await first.fail(new Error('late failure'));
    expect(result.current).toMatchObject({ outputs: [], error: null, isRunning: true });

    await second.emit(ANALYZING);
    await second.emit({ type: 'done' });
    expect(result.current.outputs).toEqual([{ agent: 'analyst', content: 'Demand is rising', thoughtType: undefined }]);
    expect(result.current.marketData).toMatchObject(SCENARIO_METRICS.bearish);
  });

  it('a run started while one is going stops it first', () => {
    const first = nextStream();
    nextStream();
    const { result } = renderHook(() => useMarketTrendsVisual());
    act(() => result.current.run(REQUEST));

    act(() => result.current.run(REQUEST));

    expect(first.signal?.aborted).toBe(true);
    expect(mockStreamAnalysis).toHaveBeenCalledTimes(2);
  });

  it('leaving the page stops the run', () => {
    const stream = nextStream();
    const { result, unmount } = renderHook(() => useMarketTrendsVisual());
    act(() => result.current.run(REQUEST));

    unmount();

    expect(stream.signal?.aborted).toBe(true);
  });
});
