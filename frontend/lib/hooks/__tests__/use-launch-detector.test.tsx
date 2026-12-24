// frontend/lib/hooks/__tests__/use-launch-detector.test.tsx

/**
 * R9-E: useLaunchDetector runs the launch analysis for the dashboard Launch Detector page,
 * which until 2026-12-16 opened the stream itself with fetch() (cookies only) and sent every
 * failure to the console.
 *
 * launchApi.streamAnalysis is replaced by a stream the test drives (the request it sends is
 * tested in lib/api/__tests__/launch.test.ts).
 */

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import type { LaunchAnalysisRequest, LaunchStreamEvent } from '@/lib/api/launch';

const mockStreamAnalysis = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api/launch', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/launch')>()),
  launchApi: { streamAnalysis: mockStreamAnalysis },
}));

import { ApiError } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';
import { LAUNCH_IMAGE_MAX_BYTES, LAUNCH_NAME_MAX_LENGTH } from '@/lib/api/launch';
import {
  LAUNCH_COMPETITOR_TOO_LONG,
  LAUNCH_ENDED_EARLY,
  LAUNCH_IMAGE_TOO_LARGE,
  LAUNCH_NOT_AN_IMAGE,
  LAUNCH_NOT_RUN,
} from '@/lib/domain/launch-detector';
import { useLaunchDetector } from '@/lib/hooks/use-launch-detector';

const REQUEST: LaunchAnalysisRequest = { competitor: 'Acme', yourProduct: 'Mug', simulateLaunch: true };

const SCANNING: LaunchStreamEvent = {
  type: 'message',
  agent: 'scanner',
  content: 'Scanning signals',
  thoughtType: 'observation',
};
const ASSESSING: LaunchStreamEvent = { type: 'message', agent: 'assessor', content: 'Threat is high' };

/** The next streamAnalysis call, driven by the test. Like the real one, an abort rejects it. */
function nextStream() {
  const stream: {
    request?: LaunchAnalysisRequest;
    signal?: AbortSignal;
    onEvent: (event: LaunchStreamEvent) => void;
    resolve: () => void;
    reject: (error: unknown) => void;
  } = { onEvent: () => {}, resolve: () => {}, reject: () => {} };
  mockStreamAnalysis.mockImplementationOnce(
    (
      request: LaunchAnalysisRequest,
      options: { signal?: AbortSignal; onEvent: (event: LaunchStreamEvent) => void }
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
    emit: (event: LaunchStreamEvent) => act(() => stream.onEvent(event)),
    end: () => act(async () => stream.resolve()),
    fail: (error: unknown) => act(async () => stream.reject(error)),
  };
}

describe('useLaunchDetector', () => {
  beforeEach(() => {
    mockStreamAnalysis.mockReset();
  });

  it('starts idle and empty', () => {
    const { result } = renderHook(() => useLaunchDetector());

    expect(result.current).toMatchObject({
      outputs: [],
      activeAgent: null,
      threatLevel: null,
      isUnconfirmed: false,
      isSimulated: false,
      isRunning: false,
      error: null,
    });
  });

  it('says whose results are shown: a simulated run’s, an unconfirmed launch’s (BUG-545)', async () => {
    const simulated = nextStream();
    const { result } = renderHook(() => useLaunchDetector());

    act(() => result.current.run(REQUEST));
    expect(result.current).toMatchObject({ isSimulated: true, isUnconfirmed: false });
    await simulated.emit({ type: 'threat', level: 'high', unconfirmed: true });
    await simulated.emit({ type: 'done' });
    expect(result.current).toMatchObject({ isSimulated: true, isUnconfirmed: true });

    const real = nextStream();
    act(() => result.current.run({ ...REQUEST, simulateLaunch: false }));
    expect(result.current).toMatchObject({ isSimulated: false, isUnconfirmed: false });
    await real.emit({ type: 'threat', level: 'high' });
    expect(result.current).toMatchObject({ isSimulated: false, isUnconfirmed: false });
    await real.emit({ type: 'done' });
  });

  it.each([
    ['no competitor', { ...REQUEST, competitor: '' }],
    ['a blank product name', { ...REQUEST, yourProduct: '   ' }],
  ])('an incomplete form (%s) sends nothing and leaves the current run alone', async (_case, incomplete) => {
    const stream = nextStream();
    const { result } = renderHook(() => useLaunchDetector());
    act(() => result.current.run(REQUEST));
    await stream.emit(SCANNING);

    act(() => result.current.run(incomplete));

    expect(mockStreamAnalysis).toHaveBeenCalledTimes(1);
    expect(stream.signal?.aborted).toBe(false);
    expect(result.current).toMatchObject({ isRunning: true, activeAgent: 'scanner', error: null });
    await stream.emit({ type: 'done' });
  });

  it('run() streams the request and collects the messages and the threat level', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useLaunchDetector());

    act(() => result.current.run(REQUEST));

    expect(mockStreamAnalysis).toHaveBeenCalledTimes(1);
    expect(stream.request).toEqual(REQUEST);
    expect(result.current.isRunning).toBe(true);

    await stream.emit(SCANNING);
    expect(result.current.activeAgent).toBe('scanner');
    await stream.emit(ASSESSING);
    await stream.emit({ type: 'threat', level: 'high' });

    expect(result.current.activeAgent).toBe('assessor');
    expect(result.current.threatLevel).toBe('high');
    expect(result.current.outputs).toEqual([
      { agent: 'scanner', content: 'Scanning signals', thoughtType: 'observation' },
      { agent: 'assessor', content: 'Threat is high', thoughtType: undefined },
    ]);
  });

  it('done: stops running, keeps the results, shows no error and closes the stream', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useLaunchDetector());
    act(() => result.current.run(REQUEST));

    await stream.emit(ASSESSING);
    await stream.emit({ type: 'threat', level: 'medium' });
    await stream.emit({ type: 'done' });

    expect(result.current).toMatchObject({ isRunning: false, activeAgent: null, threatLevel: 'medium', error: null });
    expect(result.current.outputs).toHaveLength(1);
    expect(stream.signal?.aborted).toBe(true);
    // The stream's promise settles after the abort: it changes nothing.
    await stream.end();
    expect(result.current.error).toBeNull();
  });

  it('an error in the stream is shown, with the server’s fixed text', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useLaunchDetector());
    act(() => result.current.run(REQUEST));

    await stream.emit(SCANNING);
    await stream.emit({ type: 'error', message: 'Launch analysis failed.' });

    expect(result.current).toMatchObject({ isRunning: false, activeAgent: null, error: 'Launch analysis failed.' });
    expect(result.current.outputs).toHaveLength(1);
  });

  it('a stream that ends before "done" is shown as interrupted', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useLaunchDetector());
    act(() => result.current.run(REQUEST));

    await stream.emit(SCANNING);
    await stream.end();

    expect(result.current).toMatchObject({ isRunning: false, error: LAUNCH_ENDED_EARLY });
  });

  it.each([
    [429, 'Too many requests. Please try again later.', ErrorCodes.RATE_LIMIT],
    [400, 'Image too large. Maximum size is 10MB.', ErrorCodes.VALIDATION_ERROR],
    [0, 'The connection to the server was lost. Please try again.', ErrorCodes.NETWORK_ERROR],
  ])('a refused or lost request (%s) shows its text', async (status, message, code) => {
    const stream = nextStream();
    const { result } = renderHook(() => useLaunchDetector());
    act(() => result.current.run(REQUEST));

    await stream.fail(new ApiError(status, message, code));

    expect(result.current).toMatchObject({ isRunning: false, error: message });
  });

  it('a failure that is not an API error shows a fixed text, not its own', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useLaunchDetector());
    act(() => result.current.run(REQUEST));

    await stream.fail(new TypeError('internal detail'));

    expect(result.current.error).toBe(LAUNCH_NOT_RUN);
  });

  it.each([
    ['a name over the limit', { ...REQUEST, competitor: 'a'.repeat(LAUNCH_NAME_MAX_LENGTH + 1) }, LAUNCH_COMPETITOR_TOO_LONG],
    [
      'an image over the limit',
      { ...REQUEST, image: { size: LAUNCH_IMAGE_MAX_BYTES + 1, type: 'image/png' } as Blob },
      LAUNCH_IMAGE_TOO_LARGE,
    ],
    ['a file that is not an image', { ...REQUEST, image: { size: 10, type: 'text/plain' } as Blob }, LAUNCH_NOT_AN_IMAGE],
  ])('run() with %s sends nothing and shows why', (_label, request, message) => {
    const { result } = renderHook(() => useLaunchDetector());

    act(() => result.current.run(request));

    expect(mockStreamAnalysis).not.toHaveBeenCalled();
    expect(result.current).toMatchObject({ isRunning: false, error: message });
  });

  it('stop() ends the run without an error', async () => {
    const stream = nextStream();
    const { result } = renderHook(() => useLaunchDetector());
    act(() => result.current.run(REQUEST));
    await stream.emit(SCANNING);

    act(() => result.current.stop());
    await stream.fail(new DOMException('stopped', 'AbortError'));

    expect(stream.signal?.aborted).toBe(true);
    expect(result.current).toMatchObject({ isRunning: false, activeAgent: null, error: null });
  });

  it('a new run stops the one before; the old one changes nothing after', async () => {
    const first = nextStream();
    const second = nextStream();
    const { result } = renderHook(() => useLaunchDetector());
    act(() => result.current.run(REQUEST));
    await first.emit(SCANNING);

    act(() => result.current.run({ ...REQUEST, competitor: 'Globex' }));

    expect(first.signal?.aborted).toBe(true);
    expect(second.request?.competitor).toBe('Globex');
    expect(result.current.outputs).toEqual([]);
    await first.emit(ASSESSING);
    expect(result.current.outputs).toEqual([]);
    expect(result.current.isRunning).toBe(true);
  });

  it('a new run clears the last error and threat level', async () => {
    const first = nextStream();
    nextStream();
    const { result } = renderHook(() => useLaunchDetector());
    act(() => result.current.run(REQUEST));
    await first.emit({ type: 'threat', level: 'low' });
    await first.emit({ type: 'error', message: 'Launch analysis failed.' });

    act(() => result.current.run(REQUEST));

    expect(result.current).toMatchObject({ error: null, threatLevel: null, isRunning: true });
  });

  it('leaving the page closes the stream', () => {
    const stream = nextStream();
    const { result, unmount } = renderHook(() => useLaunchDetector());
    act(() => result.current.run(REQUEST));

    unmount();

    expect(stream.signal?.aborted).toBe(true);
  });
});
