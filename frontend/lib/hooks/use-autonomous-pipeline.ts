'use client';

// frontend/lib/hooks/use-autonomous-pipeline.ts

/**
 * Runs the autonomous pricing pipeline and collects its event stream, for the dashboard and
 * demo pipeline pages.
 *
 * The stream is read with autonomousApi.streamPipeline (fetch, authenticated like apiClient:
 * see lib/api/autonomous.ts). run() starts a run and stops the one before; stop() ends it;
 * unmounting stops it too. A failed request shows as an "error" event with its message, the
 * way the backend reports a failed run.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { autonomousApi } from '@/lib/api/autonomous';
import { parseApiError } from '@/lib/api/errors';
import { refusedInputsText } from '@/lib/domain/autonomous-inputs';
import type {
  AutonomousAgentEvent,
  AutonomousPipelineConfig,
  AutonomousPipelineStatus,
} from '@/types';

/** What a failed request says: of a 422, which input each text is about. */
function failureText(error: unknown): string {
  const { fieldErrors } = parseApiError(error);
  if (fieldErrors) return refusedInputsText(fieldErrors);
  return error instanceof Error && error.message ? error.message : 'The pipeline could not be run.';
}

/** A failed request, shown like the backend's own error event. */
function failureEvent(error: unknown): AutonomousAgentEvent {
  return {
    agent: 'error',
    phase: 'failed',
    content: failureText(error),
    timestamp: new Date().toISOString(),
    is_complete: false,
  };
}

export function useAutonomousPipeline() {
  const [events, setEvents] = useState<AutonomousAgentEvent[]>([]);
  const [status, setStatus] = useState<AutonomousPipelineStatus>('idle');
  const [elapsed, setElapsed] = useState(0);
  const runRef = useRef<AbortController | null>(null);

  // Elapsed time while a run is going.
  useEffect(() => {
    if (status !== 'running') return;
    const start = Date.now();
    const timer = setInterval(() => setElapsed(Date.now() - start), 100);
    return () => clearInterval(timer);
  }, [status]);

  // Leaving the page stops the run: the stream is closed.
  useEffect(() => () => runRef.current?.abort(), []);

  const run = useCallback((config: AutonomousPipelineConfig) => {
    runRef.current?.abort();
    const controller = new AbortController();
    runRef.current = controller;

    setEvents([]);
    setStatus('running');
    setElapsed(0);

    const finish = (final: AutonomousPipelineStatus) => {
      setStatus(final);
      controller.abort();
    };
    const fail = (error: unknown) => {
      if (controller.signal.aborted) return; // stopped, replaced, or already finished
      setEvents((previous) => [...previous, failureEvent(error)]);
      finish('error');
    };

    autonomousApi
      .streamPipeline(config, {
        signal: controller.signal,
        onEvent: (event) => {
          setEvents((previous) => [...previous, event]);
          if (event.agent === 'pipeline' && event.is_complete) finish('complete');
          else if (event.agent === 'error') finish('error');
        },
      })
      .then(
        // The server ended the stream before the pipeline completed.
        () => fail(new Error('The stream ended before the pipeline finished.')),
        fail
      );
  }, []);

  const stop = useCallback(() => {
    runRef.current?.abort();
    runRef.current = null;
    setStatus('idle');
  }, []);

  return { events, status, elapsed, run, stop };
}
