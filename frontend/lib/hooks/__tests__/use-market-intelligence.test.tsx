// frontend/lib/hooks/__tests__/use-market-intelligence.test.tsx

/**
 * R9-H: useMarketIntelligence runs the analysis of the dashboard Market Intelligence page,
 * which until 2026-12-16 opened the stream itself with fetch() (the session cookie only) and
 * showed nothing when the stream ended early.
 *
 * marketIntelligenceApi.streamAnalysis is replaced by a stream the test drives (the request it
 * sends is tested in lib/api/__tests__/market-intelligence.test.ts).
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import type { MarketIntelligenceEvent, MarketIntelligenceRequest } from '@/lib/api/market-intelligence';

const mockStreamAnalysis = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api/market-intelligence', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/market-intelligence')>()),
  marketIntelligenceApi: { streamAnalysis: mockStreamAnalysis },
}));

import { ApiError } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';
import {
  MARKET_ENDED_EARLY,
  MARKET_NAME_REQUIRED,
  MARKET_TOO_MANY_FEATURES,
  type MarketIntelligenceForm,
} from '@/lib/domain/market-intelligence';
import { useMarketIntelligence } from '@/lib/hooks/use-market-intelligence';

const FORM: MarketIntelligenceForm = {
  productName: 'Air Max 90',
  currentPrice: '',
  currency: 'EUR',
  brand: '',
  category: ' Shoes ',
  features: '',
};

const SCOUTED: MarketIntelligenceEvent = { type: 'message', agent: 'scout', content: 'Gathered', isFinal: true };
const SOURCES: MarketIntelligenceEvent = { type: 'sources', sources: [{ title: 'A', url: 'https://a.example/' }] };
const RECOMMENDATION = {
  recommended_price: 125,
  currency: 'EUR',
  confidence: 0.7,
  price_range_low: 110,
  price_range_high: 140,
  risk_level: 'low',
  strategy: 'Match',
  reasoning: 'Parity',
  key_factors: [],
  price_change_percent: 0,
  sources_used: 1,
};

function nextStream() {
  const stream: {
    request?: MarketIntelligenceRequest;
    signal?: AbortSignal;
    onEvent: (event: MarketIntelligenceEvent) => void;
    resolve: () => void;
    reject: (error: unknown) => void;
  } = { onEvent: () => {}, resolve: () => {}, reject: () => {} };
  mockStreamAnalysis.mockImplementationOnce(
    (
      request: MarketIntelligenceRequest,
      options: { signal?: AbortSignal; onEvent: (event: MarketIntelligenceEvent) => void }
    ) => {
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
    emit: (event: MarketIntelligenceEvent) => act(() => stream.onEvent(event)),
    end: () => act(async () => stream.resolve()),
    fail: (error: unknown) => act(async () => stream.reject(error)),
  };
}

describe('useMarketIntelligence', () => {
  beforeEach(() => {
    mockStreamAnalysis.mockReset();
  });

  it('starts idle and empty', () => {
    const { result } = renderHook(() => useMarketIntelligence());

    expect(result.current).toMatchObject({
      status: 'idle',
      messages: [],
      activeAgent: null,
      recommendation: null,
      sources: [],
      error: null,
    });
  });

  it('run() streams the request and collects the messages, the sources and the recommendation', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useMarketIntelligence());

    act(() => result.current.run(FORM));

    expect(stream.request).toEqual({ productName: 'Air Max 90', currency: 'EUR', category: 'Shoes' });
    expect(result.current.status).toBe('analyzing');

    await stream.emit(SCOUTED);
    await stream.emit(SOURCES);
    await stream.emit({ type: 'recommendation', recommendation: RECOMMENDATION });
    expect(result.current.activeAgent).toBe('scout');
    await stream.emit({ type: 'done' });

    expect(result.current.messages).toEqual([{ agent: 'scout', content: 'Gathered', thoughtType: undefined, isFinal: true }]);
    expect(result.current.sources).toEqual([{ title: 'A', url: 'https://a.example/' }]);
    expect(result.current.recommendation).toEqual(RECOMMENDATION);
    expect(result.current.status).toBe('complete');
    expect(result.current.activeAgent).toBeNull();
  });

  it('shows the error the stream reports', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useMarketIntelligence());

    act(() => result.current.run(FORM));
    await stream.emit({ type: 'error', message: 'Market analysis failed.' });

    expect(result.current.status).toBe('error');
    expect(result.current.error).toBe('Market analysis failed.');
  });

  it('shows the text of a refused request', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useMarketIntelligence());

    act(() => result.current.run(FORM));
    await stream.fail(new ApiError(503, 'Market Intelligence not available', ErrorCodes.UNKNOWN_ERROR));

    expect(result.current.error).toBe('Market Intelligence not available');
  });

  it('shows a stream that ends before the analysis is done', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useMarketIntelligence());

    act(() => result.current.run(FORM));
    await stream.end();

    expect(result.current.status).toBe('error');
    expect(result.current.error).toBe(MARKET_ENDED_EARLY);
  });

  it('sends nothing for a form without a name or over the route bounds, and says why', () => {
    const { result } = renderHook(() => useMarketIntelligence());

    act(() => result.current.run({ ...FORM, productName: '  ' }));
    expect(result.current.error).toBe(MARKET_NAME_REQUIRED);

    act(() => result.current.run({ ...FORM, features: Array.from({ length: 21 }, (_, i) => `f${i}`).join(',') }));
    expect(result.current.error).toBe(MARKET_TOO_MANY_FEATURES);

    expect(mockStreamAnalysis).not.toHaveBeenCalled();
  });

  it('stop() ends the run and keeps what came, without an error', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useMarketIntelligence());

    act(() => result.current.run(FORM));
    await stream.emit(SCOUTED);
    act(() => result.current.stop());
    await act(async () => {}); // the aborted stream rejects

    expect(stream.signal?.aborted).toBe(true);
    expect(result.current).toMatchObject({ status: 'idle', error: null, activeAgent: null });
    expect(result.current.messages).toHaveLength(1);
  });

  it('reset() ends the run and clears everything', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useMarketIntelligence());

    act(() => result.current.run(FORM));
    await stream.emit(SOURCES);
    act(() => result.current.reset());

    expect(stream.signal?.aborted).toBe(true);
    expect(result.current).toMatchObject({ status: 'idle', sources: [], messages: [], error: null });
  });

  it('stops the run when the page is left', () => {
    const stream = nextStream();
    const { result, unmount } = renderHook(() => useMarketIntelligence());

    act(() => result.current.run(FORM));
    unmount();

    expect(stream.signal?.aborted).toBe(true);
  });
});
