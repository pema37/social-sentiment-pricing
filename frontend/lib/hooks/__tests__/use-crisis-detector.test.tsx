// frontend/lib/hooks/__tests__/use-crisis-detector.test.tsx

/**
 * useCrisisDetector runs the crisis analysis for the dashboard Crisis Detector page, which held
 * this logic itself until 2026-12-21 (BUG-544). The server analyses the selected product's
 * stored sentiment. When the product has too few mentions, it answers a notice instead of an
 * analysis.
 *
 * crisisApi.streamAnalysis is replaced by a stream the test drives. The request it sends is
 * tested in lib/api/__tests__/crisis.test.ts, the page in
 * app/(dashboard)/alerts/__tests__/crisis-page.test.tsx.
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import type { CrisisAnalysisRequest, CrisisStreamEvent } from '@/lib/api/crisis';

const mockStreamAnalysis = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api/crisis', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/crisis')>()),
  crisisApi: { streamAnalysis: mockStreamAnalysis },
}));

import { ApiError } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';
import { CRISIS_ANALYSIS_FAILED, CRISIS_ENDED_EARLY } from '@/lib/api/crisis';
import { useCrisisDetector } from '@/lib/hooks/use-crisis-detector';

const PRODUCT_ID = '6f1c2d3e-0000-4000-8000-000000000001';
const NOTICE = 'No mentions of this product were analysed in the last 24 hours, so there is nothing to assess yet.';

const MONITORING: CrisisStreamEvent = {
  type: 'message',
  agent: 'monitor',
  content: 'Scanning sentiment data',
  thoughtType: 'observation',
};
const INVESTIGATING: CrisisStreamEvent = { type: 'message', agent: 'investigator', content: 'Looking closer' };

/** The next streamAnalysis call, driven by the test. Like the real one, an abort rejects it. */
function nextStream() {
  const stream: {
    request?: CrisisAnalysisRequest;
    signal?: AbortSignal;
    onEvent: (event: CrisisStreamEvent) => void;
    resolve: () => void;
    reject: (error: unknown) => void;
  } = { onEvent: () => {}, resolve: () => {}, reject: () => {} };
  mockStreamAnalysis.mockImplementationOnce(
    (
      request: CrisisAnalysisRequest,
      options: { signal?: AbortSignal; onEvent: (event: CrisisStreamEvent) => void }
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
    emit: (event: CrisisStreamEvent) => act(() => stream.onEvent(event)),
    end: () => act(async () => stream.resolve()),
    fail: (error: unknown) => act(async () => stream.reject(error)),
  };
}

describe('useCrisisDetector', () => {
  beforeEach(() => {
    mockStreamAnalysis.mockReset();
  });

  it('starts idle and empty', () => {
    const { result } = renderHook(() => useCrisisDetector());

    expect(result.current).toMatchObject({ outputs: [], activeAgent: null, isRunning: false, error: null, notice: null });
  });

  it('asks for nothing without a product', () => {
    const { result } = renderHook(() => useCrisisDetector());

    act(() => result.current.run(''));

    expect(mockStreamAnalysis).not.toHaveBeenCalled();
    expect(result.current.isRunning).toBe(false);
  });

  it('streams the product by its id and collects the messages until done', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useCrisisDetector());

    act(() => result.current.run(PRODUCT_ID));
    expect(stream.request).toEqual({ productId: PRODUCT_ID });
    expect(result.current.isRunning).toBe(true);
    await stream.emit(MONITORING);
    await stream.emit(INVESTIGATING);
    expect(result.current.activeAgent).toBe('investigator');
    await stream.emit({ type: 'done' });

    expect(result.current.outputs).toEqual([
      { agent: 'monitor', content: 'Scanning sentiment data', thoughtType: 'observation' },
      { agent: 'investigator', content: 'Looking closer', thoughtType: undefined },
    ]);
    expect(result.current).toMatchObject({ isRunning: false, activeAgent: null, error: null, notice: null });
    expect(stream.signal?.aborted).toBe(true);
  });

  it('keeps a notice apart from failures', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useCrisisDetector());

    act(() => result.current.run(PRODUCT_ID));
    await stream.emit({ type: 'notice', message: NOTICE });
    await stream.emit({ type: 'done' });

    expect(result.current).toMatchObject({ notice: NOTICE, error: null, isRunning: false, outputs: [] });
  });

  it('ends on a failure the stream reports, and keeps the messages so far', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useCrisisDetector());

    act(() => result.current.run(PRODUCT_ID));
    await stream.emit(MONITORING);
    await stream.emit({ type: 'error', message: 'Crisis analysis failed.' });

    expect(result.current).toMatchObject({ error: 'Crisis analysis failed.', isRunning: false, activeAgent: null });
    expect(result.current.outputs).toHaveLength(1);
    expect(stream.signal?.aborted).toBe(true);
  });

  it('says so when the stream ends before the analysis is done', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useCrisisDetector());

    act(() => result.current.run(PRODUCT_ID));
    await stream.emit(MONITORING);
    await stream.end();

    expect(result.current).toMatchObject({ error: CRISIS_ENDED_EARLY, isRunning: false });
  });

  it.each([
    [429, 'Too many requests. Please try again later.', ErrorCodes.RATE_LIMIT],
    [404, 'Product not found', ErrorCodes.NOT_FOUND],
    [0, 'The connection to the server was lost. Please try again.', ErrorCodes.NETWORK_ERROR],
  ])('a refused request (%i) shows the API text', async (status, message, code) => {
    const stream = nextStream();
    const { result } = renderHook(() => useCrisisDetector());

    act(() => result.current.run(PRODUCT_ID));
    await stream.fail(new ApiError(status, message, code));

    expect(result.current).toMatchObject({ error: message, isRunning: false });
  });

  it('a failure that is not an API error shows a fixed text, not its own', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useCrisisDetector());

    act(() => result.current.run(PRODUCT_ID));
    await stream.fail(new TypeError('reader.read is not a function'));

    expect(result.current.error).toBe(CRISIS_ANALYSIS_FAILED);
  });

  it('stop() ends the run without an error', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useCrisisDetector());

    act(() => result.current.run(PRODUCT_ID));
    await stream.emit(MONITORING);
    await act(async () => result.current.stop());

    expect(stream.signal?.aborted).toBe(true);
    expect(result.current).toMatchObject({ isRunning: false, activeAgent: null, error: null });
    expect(result.current.outputs).toHaveLength(1);
  });

  it('a new run stops the one before; the old one changes nothing after', async () => {
    const first = nextStream();
    const second = nextStream();
    const { result } = renderHook(() => useCrisisDetector());

    act(() => result.current.run(PRODUCT_ID));
    await first.emit(MONITORING);
    act(() => result.current.run('another-product'));
    expect(first.signal?.aborted).toBe(true);
    expect(second.request).toEqual({ productId: 'another-product' });
    await first.emit(INVESTIGATING);
    await first.emit({ type: 'error', message: 'Crisis analysis failed.' });

    expect(result.current).toMatchObject({ outputs: [], isRunning: true, error: null });
  });

  it('a new run clears the last notice and error', async () => {
    const first = nextStream();
    const second = nextStream();
    const { result } = renderHook(() => useCrisisDetector());

    act(() => result.current.run(PRODUCT_ID));
    await first.emit({ type: 'notice', message: NOTICE });
    await first.emit({ type: 'error', message: 'Crisis analysis failed.' });
    act(() => result.current.run(PRODUCT_ID));

    expect(result.current).toMatchObject({ notice: null, error: null, isRunning: true });
    expect(second.signal?.aborted).toBe(false);
  });

  it('leaving the page closes the stream', () => {
    const stream = nextStream();
    const { result, unmount } = renderHook(() => useCrisisDetector());

    act(() => result.current.run(PRODUCT_ID));
    unmount();

    expect(stream.signal?.aborted).toBe(true);
  });
});
