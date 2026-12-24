'use client';

// frontend/lib/hooks/use-visual-pricing.ts

/**
 * Runs the analysis of the dashboard Visual Pricing page and collects what its stream reports:
 * the agents' messages, the agent at work and the recommendation.
 *
 * R9-H (2026-12-16): the page opened the stream itself with fetch() (the session cookie only,
 * no bearer, so it could not work inside the Shopify admin) and showed nothing when the stream
 * ended early. The stream is now read with visualPricingApi.streamAnalysis
 * (lib/api/visual-pricing.ts), which authenticates like apiClient. run() checks the form first
 * (lib/domain/visual-pricing.ts) and stops the run before; reset() stops it and clears
 * everything; leaving the page stops it too. A refused request (the route's text), an error
 * the server reports in the stream, a lost connection and a stream that ends before the
 * analysis is done all set `error`.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError } from '@/lib/api/client';
import {
  visualPricingApi,
  type VisualPricingAgent,
  type VisualPricingRecommendation,
} from '@/lib/api/visual-pricing';
import {
  VISUAL_PRICING_ENDED_EARLY,
  VISUAL_PRICING_NOT_RUN,
  toVisualPricingRequest,
  type VisualPricingForm,
} from '@/lib/domain/visual-pricing';

/** One message of an agent, as the page lists it. */
export interface VisualPricingMessage {
  agent: VisualPricingAgent;
  content: string;
  thoughtType?: string;
  /** The agent's last message. */
  isFinal: boolean;
}

export type VisualPricingStatus = 'idle' | 'analyzing' | 'complete' | 'error';

/** The API's texts are fixed texts; anything else gets a generic one. */
function failureMessage(failure: unknown): string {
  return failure instanceof ApiError && failure.message.trim() ? failure.message : VISUAL_PRICING_NOT_RUN;
}

export function useVisualPricing() {
  const [status, setStatus] = useState<VisualPricingStatus>('idle');
  const [messages, setMessages] = useState<VisualPricingMessage[]>([]);
  const [activeAgent, setActiveAgent] = useState<VisualPricingAgent | null>(null);
  const [recommendation, setRecommendation] = useState<VisualPricingRecommendation | null>(null);
  const [error, setError] = useState<string | null>(null);
  const runRef = useRef<AbortController | null>(null);

  // Leaving the page stops the analysis: its stream is closed.
  useEffect(() => () => runRef.current?.abort(), []);

  const clear = useCallback(() => {
    runRef.current?.abort();
    runRef.current = null;
    setMessages([]);
    setActiveAgent(null);
    setRecommendation(null);
    setError(null);
  }, []);

  const run = useCallback(
    (form: VisualPricingForm) => {
      clear();

      // The form refuses these too; a run is never sent with what the route would refuse.
      const { request, error: refused } = toVisualPricingRequest(form);
      if (request === null) {
        setStatus('idle');
        setError(refused);
        return;
      }

      const controller = new AbortController();
      runRef.current = controller;
      setStatus('analyzing');

      // Ends this run once, and closes its stream. Does nothing once it was stopped or replaced.
      const end = (failure: string | null) => {
        if (controller.signal.aborted) return;
        controller.abort();
        setActiveAgent(null);
        setStatus(failure === null ? 'complete' : 'error');
        if (failure !== null) setError(failure);
      };

      visualPricingApi
        .streamAnalysis(request, {
          signal: controller.signal,
          onEvent: (event) => {
            if (controller.signal.aborted) return;
            if (event.type === 'done') {
              end(null);
            } else if (event.type === 'error') {
              end(event.message);
            } else if (event.type === 'recommendation') {
              setRecommendation(event.recommendation);
            } else {
              const message: VisualPricingMessage = {
                agent: event.agent,
                content: event.content,
                thoughtType: event.thoughtType,
                isFinal: event.isFinal,
              };
              setActiveAgent(event.agent);
              setMessages((previous) => [...previous, message]);
            }
          },
        })
        .then(
          // The server ended the stream without saying that the analysis was done.
          () => end(VISUAL_PRICING_ENDED_EARLY),
          (failure: unknown) => end(failureMessage(failure))
        );
    },
    [clear]
  );

  const reset = useCallback(() => {
    clear();
    setStatus('idle');
  }, [clear]);

  return { status, messages, activeAgent, recommendation, error, run, reset };
}
