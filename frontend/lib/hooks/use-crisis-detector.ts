'use client';

// frontend/lib/hooks/use-crisis-detector.ts

/**
 * Runs the crisis analysis of the dashboard Crisis Detector page and collects what its stream
 * reports: the agents' messages, the agent at work, a notice and a failure.
 *
 * 2026-12-21 (BUG-544): the server analyses the selected product's stored sentiment. When the
 * product has too few mentions, it sends a notice instead of an analysis. The page held this
 * logic itself, in 234 lines. Like the Launch Detector page, it now arranges components.
 * run(productId) starts an analysis and stops the one before; stop() ends it; leaving the page
 * ends it too. A refused request (the API's fixed text), an error the server reports in the
 * stream, and a stream that ends before the analysis is done all set `error`. A notice sets
 * `notice`.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError } from '@/lib/api/client';
import { CRISIS_ANALYSIS_FAILED, CRISIS_ENDED_EARLY, crisisApi, type CrisisStreamAgent } from '@/lib/api/crisis';

/** One message of an agent, as the page lists it. */
export interface CrisisAgentOutput {
  agent: CrisisStreamAgent;
  content: string;
  thoughtType?: string;
}

/** The API's texts are fixed texts; anything else gets a generic one. */
function failureMessage(failure: unknown): string {
  return failure instanceof ApiError && failure.message.trim() ? failure.message : CRISIS_ANALYSIS_FAILED;
}

export function useCrisisDetector() {
  const [outputs, setOutputs] = useState<CrisisAgentOutput[]>([]);
  const [activeAgent, setActiveAgent] = useState<CrisisStreamAgent | null>(null);
  const [isRunning, setIsRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const runRef = useRef<AbortController | null>(null);

  // Leaving the page stops the analysis: its stream is closed.
  useEffect(() => () => runRef.current?.abort(), []);

  const run = useCallback((productId: string) => {
    // No product selected (the run button is disabled then): nothing to run.
    if (!productId) return;

    runRef.current?.abort();
    const controller = new AbortController();
    runRef.current = controller;
    setOutputs([]);
    setActiveAgent(null);
    setError(null);
    setNotice(null);
    setIsRunning(true);

    // Ends this run once, and closes its stream. Does nothing once it was stopped or replaced.
    const end = (failure: string | null) => {
      if (controller.signal.aborted) return;
      controller.abort();
      setIsRunning(false);
      setActiveAgent(null);
      if (failure !== null) setError(failure);
    };

    crisisApi
      .streamAnalysis(
        { productId },
        {
          signal: controller.signal,
          onEvent: (event) => {
            if (controller.signal.aborted) return;
            if (event.type === 'done') {
              end(null);
            } else if (event.type === 'error') {
              end(event.message);
            } else if (event.type === 'notice') {
              setNotice(event.message);
            } else {
              const output: CrisisAgentOutput = {
                agent: event.agent,
                content: event.content,
                thoughtType: event.thoughtType,
              };
              setActiveAgent(event.agent);
              setOutputs((previous) => [...previous, output]);
            }
          },
        }
      )
      .then(
        // The server ended the stream without saying that the analysis was done.
        () => end(CRISIS_ENDED_EARLY),
        (failure: unknown) => end(failureMessage(failure))
      );
  }, []);

  const stop = useCallback(() => {
    runRef.current?.abort();
    runRef.current = null;
    setIsRunning(false);
    setActiveAgent(null);
  }, []);

  return { outputs, activeAgent, isRunning, error, notice, run, stop };
}
