// frontend/lib/hooks/__tests__/use-visual-pricing.test.tsx

/**
 * R9-H: useVisualPricing runs the analysis of the dashboard Visual Pricing page, which until
 * 2026-12-16 opened the stream itself with fetch() (the session cookie only) and showed nothing
 * when the stream ended early.
 *
 * visualPricingApi.streamAnalysis is replaced by a stream the test drives (the request it sends
 * is tested in lib/api/__tests__/visual-pricing.test.ts).
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import type { VisualPricingEvent, VisualPricingRequest } from '@/lib/api/visual-pricing';

const mockStreamAnalysis = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api/visual-pricing', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/visual-pricing')>()),
  visualPricingApi: { streamAnalysis: mockStreamAnalysis },
}));

import { ApiError } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';
import {
  VISUAL_PRICING_ENDED_EARLY,
  VISUAL_PRICING_NAME_TOO_LONG,
  VISUAL_PRICING_NOT_RUN,
  type VisualPricingForm,
} from '@/lib/domain/visual-pricing';
import { useVisualPricing } from '@/lib/hooks/use-visual-pricing';

const SHOT = new File([new Uint8Array([1])], 'shot.png', { type: 'image/png' });
const FORM: VisualPricingForm = {
  screenshot: SHOT,
  productName: ' Trail Shoe ',
  productPrice: '99.5',
  productCurrency: 'USD',
  productFeatures: '',
};

const SCOUTING: VisualPricingEvent = { type: 'message', agent: 'scout', content: 'Reading', isFinal: false };
const REC = {
  recommended_price: 89,
  confidence: 0.5,
  reasoning: 'r',
  price_change_percent: -10,
  strategy: 'decrease',
  risk_level: 'low',
  key_factors: [],
  currency: 'USD',
};
const RECOMMENDATION: VisualPricingEvent = { type: 'recommendation', recommendation: REC };

/** The next streamAnalysis call, driven by the test. Like the real one, an abort rejects it. */
function nextStream() {
  const stream: {
    request?: VisualPricingRequest;
    signal?: AbortSignal;
    onEvent: (event: VisualPricingEvent) => void;
    resolve: () => void;
    reject: (error: unknown) => void;
  } = { onEvent: () => {}, resolve: () => {}, reject: () => {} };
  mockStreamAnalysis.mockImplementationOnce(
    (
      request: VisualPricingRequest,
      options: { signal?: AbortSignal; onEvent: (event: VisualPricingEvent) => void }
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
    emit: (event: VisualPricingEvent) => act(() => stream.onEvent(event)),
    end: () => act(async () => stream.resolve()),
    fail: (error: unknown) => act(async () => stream.reject(error)),
  };
}

describe('useVisualPricing', () => {
  beforeEach(() => {
    mockStreamAnalysis.mockReset();
  });

  it('starts idle and empty', () => {
    const { result } = renderHook(() => useVisualPricing());

    expect(result.current).toMatchObject({
      status: 'idle',
      messages: [],
      activeAgent: null,
      recommendation: null,
      error: null,
    });
  });

  it('run() streams the request built from the form and collects the messages and the recommendation', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useVisualPricing());

    act(() => result.current.run(FORM));

    expect(stream.request).toEqual({
      screenshot: SHOT,
      productName: 'Trail Shoe',
      productPrice: 99.5,
      productCurrency: 'USD',
      productFeatures: '',
    });
    expect(result.current.status).toBe('analyzing');

    await stream.emit(SCOUTING);
    expect(result.current.activeAgent).toBe('scout');
    await stream.emit(RECOMMENDATION);
    await stream.emit({ type: 'done' });

    expect(result.current.messages).toEqual([{ agent: 'scout', content: 'Reading', thoughtType: undefined, isFinal: false }]);
    expect(result.current.recommendation).toEqual(REC);
    expect(result.current.status).toBe('complete');
    expect(result.current.activeAgent).toBeNull();
    expect(result.current.error).toBeNull();
    expect(stream.signal?.aborted).toBe(true); // the stream is closed once it is done
  });

  it('shows the error the stream reports', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useVisualPricing());

    act(() => result.current.run(FORM));
    await stream.emit(SCOUTING);
    await stream.emit({ type: 'error', message: 'Analysis failed. Please try again.' });

    expect(result.current.status).toBe('error');
    expect(result.current.error).toBe('Analysis failed. Please try again.');
    expect(result.current.messages).toHaveLength(1);
  });

  it('shows the text of a refused request', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useVisualPricing());

    act(() => result.current.run(FORM));
    await stream.fail(new ApiError(429, 'Too many requests. Please try again later.', ErrorCodes.RATE_LIMIT));

    expect(result.current.status).toBe('error');
    expect(result.current.error).toBe('Too many requests. Please try again later.');
  });

  it('shows a generic text for a failure that is not an API error', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useVisualPricing());

    act(() => result.current.run(FORM));
    await stream.fail(new TypeError('boom'));

    expect(result.current.error).toBe(VISUAL_PRICING_NOT_RUN);
  });

  it('shows a stream that ends before the analysis is done', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useVisualPricing());

    act(() => result.current.run(FORM));
    await stream.emit(SCOUTING);
    await stream.end();

    expect(result.current.status).toBe('error');
    expect(result.current.error).toBe(VISUAL_PRICING_ENDED_EARLY);
  });

  it('sends nothing for a form the route would refuse, and says why', () => {
    const { result } = renderHook(() => useVisualPricing());

    act(() => result.current.run({ ...FORM, productName: 'x'.repeat(256) }));

    expect(mockStreamAnalysis).not.toHaveBeenCalled();
    expect(result.current.error).toBe(VISUAL_PRICING_NAME_TOO_LONG);
    expect(result.current.status).toBe('idle');
  });

  it('reset() stops the run and clears everything; a late event is ignored', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useVisualPricing());

    act(() => result.current.run(FORM));
    await stream.emit(SCOUTING);
    act(() => result.current.reset());

    expect(stream.signal?.aborted).toBe(true);
    expect(result.current).toMatchObject({ status: 'idle', messages: [], error: null, activeAgent: null });
    await stream.emit(SCOUTING);
    expect(result.current.messages).toEqual([]);
  });

  it('a new run stops the one before; its failure does not touch the new run', async () => {
    const first = nextStream();
    const second = nextStream();
    const { result } = renderHook(() => useVisualPricing());

    act(() => result.current.run(FORM));
    act(() => result.current.run(FORM));

    expect(first.signal?.aborted).toBe(true);
    await first.fail(new ApiError(0, 'lost', ErrorCodes.NETWORK_ERROR));
    expect(result.current.error).toBeNull();
    expect(result.current.status).toBe('analyzing');
    await second.emit({ type: 'done' });
    expect(result.current.status).toBe('complete');
  });

  it('stops the run when the page is left', () => {
    const stream = nextStream();
    const { result, unmount } = renderHook(() => useVisualPricing());

    act(() => result.current.run(FORM));
    unmount();

    expect(stream.signal?.aborted).toBe(true);
  });
});
