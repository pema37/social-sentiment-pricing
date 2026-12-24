'use client';

// frontend/lib/hooks/use-market-intelligence.ts

/**
 * Runs the analysis of the dashboard Market Intelligence page and collects what its stream
 * reports: the agents' messages, the agent at work, the sources and the recommendation.
 *
 * R9-H (2026-12-16): the page opened the stream itself with fetch() (the session cookie only,
 * no bearer, so it could not work inside the Shopify admin) and showed nothing when the stream
 * ended early. The stream is now read with marketIntelligenceApi.streamAnalysis
 * (lib/api/market-intelligence.ts), which authenticates like apiClient. run() checks the form
 * first (lib/domain/market-intelligence.ts) and stops the run before; stop() ends it and keeps
 * what came; reset() ends it and clears everything; leaving the page ends it too. A refused
 * request (the route's text), an error the server reports in the stream, a lost connection
 * and a stream that ends before the analysis is done all set `error`.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { ApiError } from '@/lib/api/client';
import {
  marketIntelligenceApi,
  type MarketAgent,
  type MarketRecommendation,
  type MarketSource,
} from '@/lib/api/market-intelligence';
import {
  MARKET_ENDED_EARLY,
  MARKET_NOT_RUN,
  toMarketIntelligenceRequest,
  type MarketIntelligenceForm,
} from '@/lib/domain/market-intelligence';

/** One message of an agent, as the page lists it. */
export interface MarketMessage {
  agent: MarketAgent;
  content: string;
  thoughtType?: string;
  /** The agent's last message. */
  isFinal: boolean;
}

export type MarketAnalysisStatus = 'idle' | 'analyzing' | 'complete' | 'error';

/** The API's texts are fixed texts; anything else gets a generic one. */
function failureMessage(failure: unknown): string {
  return failure instanceof ApiError && failure.message.trim() ? failure.message : MARKET_NOT_RUN;
}

export function useMarketIntelligence() {
  const [status, setStatus] = useState<MarketAnalysisStatus>('idle');
  const [messages, setMessages] = useState<MarketMessage[]>([]);
  const [activeAgent, setActiveAgent] = useState<MarketAgent | null>(null);
  const [recommendation, setRecommendation] = useState<MarketRecommendation | null>(null);
  const [sources, setSources] = useState<MarketSource[]>([]);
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
    setSources([]);
    setError(null);
  }, []);

  const run = useCallback(
    (form: MarketIntelligenceForm) => {
      clear();

      // The form refuses these too; a run is never sent with what the route would refuse.
      const { request, error: refused } = toMarketIntelligenceRequest(form);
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

      marketIntelligenceApi
        .streamAnalysis(request, {
          signal: controller.signal,
          onEvent: (event) => {
            if (controller.signal.aborted) return;
            if (event.type === 'done') {
              end(null);
            } else if (event.type === 'error') {
              end(event.message);
            } else if (event.type === 'sources') {
              setSources(event.sources);
            } else if (event.type === 'recommendation') {
              setRecommendation(event.recommendation);
            } else {
              const message: MarketMessage = {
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
          () => end(MARKET_ENDED_EARLY),
          (failure: unknown) => end(failureMessage(failure))
        );
    },
    [clear]
  );

  /** Stops the analysis; what it reported stays on the page. */
  const stop = useCallback(() => {
    runRef.current?.abort();
    runRef.current = null;
    setActiveAgent(null);
    setStatus('idle');
  }, []);

  const reset = useCallback(() => {
    clear();
    setStatus('idle');
  }, [clear]);

  return { status, messages, activeAgent, recommendation, sources, error, run, stop, reset };
}
