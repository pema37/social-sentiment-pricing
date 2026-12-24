'use client';

// frontend/lib/hooks/use-launch-detector.ts

/**
 * Runs the launch analysis of the dashboard Launch Detector page and collects what its stream
 * reports: the agents' messages, the agent at work and the threat level.
 *
 * R9-E (2026-12-16): the page opened the stream itself with fetch() (cookies only, no bearer,
 * so it could not work inside the Shopify admin) and sent every failure to the console. The
 * stream is now read with launchApi.streamAnalysis (lib/api/launch.ts), which authenticates
 * like apiClient. run() checks the form first (lib/domain/launch-detector.ts), starts an
 * analysis and stops the one before; stop() ends it; leaving the page ends it too. A refused
 * request (its fixed text), an error the server reports in the stream and a stream that ends
 * before the analysis is done all set `error`. `isSimulated` says that the results are those of a
 * run on made-up posts (BUG-545), `isUnconfirmed` that the launch the threat level is about may
 * be a rumour.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError } from '@/lib/api/client';
import {
  launchApi,
  type LaunchAnalysisRequest,
  type LaunchStreamAgent,
  type LaunchThreatLevel,
} from '@/lib/api/launch';
import {
  LAUNCH_ENDED_EARLY,
  LAUNCH_NOT_RUN,
  isLaunchFormComplete,
  launchFormError,
} from '@/lib/domain/launch-detector';

/** One message of an agent, as the page lists it. */
export interface LaunchAgentOutput {
  agent: LaunchStreamAgent;
  content: string;
  thoughtType?: string;
}

/** The API's texts are fixed texts; anything else gets a generic one. */
function failureMessage(failure: unknown): string {
  return failure instanceof ApiError && failure.message.trim() ? failure.message : LAUNCH_NOT_RUN;
}

export function useLaunchDetector() {
  const [outputs, setOutputs] = useState<LaunchAgentOutput[]>([]);
  const [activeAgent, setActiveAgent] = useState<LaunchStreamAgent | null>(null);
  const [threatLevel, setThreatLevel] = useState<LaunchThreatLevel | null>(null);
  const [isUnconfirmed, setIsUnconfirmed] = useState(false);
  const [isSimulated, setIsSimulated] = useState(false);
  const [isRunning, setIsRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const runRef = useRef<AbortController | null>(null);

  // Leaving the page stops the analysis: its stream is closed.
  useEffect(() => () => runRef.current?.abort(), []);

  const run = useCallback((request: LaunchAnalysisRequest) => {
    // Without both names there is nothing to run (the run button is disabled then): the route
    // would answer 422, so no request is sent and a run in progress goes on.
    if (!isLaunchFormComplete(request)) return;

    runRef.current?.abort();
    runRef.current = null;
    setOutputs([]);
    setActiveAgent(null);
    setThreatLevel(null);
    setIsUnconfirmed(false);
    setIsSimulated(request.simulateLaunch);

    // The form refuses these too; a run is never sent with what the route would refuse.
    const refused = launchFormError(request);
    if (refused !== null) {
      setIsRunning(false);
      setError(refused);
      return;
    }

    const controller = new AbortController();
    runRef.current = controller;
    setError(null);
    setIsRunning(true);

    // Ends this run once, and closes its stream. Does nothing once it was stopped or replaced.
    const end = (failure: string | null) => {
      if (controller.signal.aborted) return;
      controller.abort();
      setIsRunning(false);
      setActiveAgent(null);
      if (failure !== null) setError(failure);
    };

    launchApi
      .streamAnalysis(request, {
        signal: controller.signal,
        onEvent: (event) => {
          if (controller.signal.aborted) return;
          if (event.type === 'done') {
            end(null);
          } else if (event.type === 'error') {
            end(event.message);
          } else if (event.type === 'threat') {
            setThreatLevel(event.level);
            setIsUnconfirmed(event.unconfirmed === true);
          } else {
            const output: LaunchAgentOutput = {
              agent: event.agent,
              content: event.content,
              thoughtType: event.thoughtType,
            };
            setActiveAgent(event.agent);
            setOutputs((previous) => [...previous, output]);
          }
        },
      })
      .then(
        // The server ended the stream without saying that the analysis was done.
        () => end(LAUNCH_ENDED_EARLY),
        (failure: unknown) => end(failureMessage(failure))
      );
  }, []);

  const stop = useCallback(() => {
    runRef.current?.abort();
    runRef.current = null;
    setIsRunning(false);
    setActiveAgent(null);
  }, []);

  return { outputs, activeAgent, threatLevel, isUnconfirmed, isSimulated, isRunning, error, run, stop };
}
