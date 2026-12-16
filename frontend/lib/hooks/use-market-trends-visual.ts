'use client';

// frontend/lib/hooks/use-market-trends-visual.ts

/**
 * Runs the market trends analysis of the dashboard Market Trends page and collects what its
 * stream reports: the agents' messages, the agent at work, the forecast and, once the analysis
 * is done, the market data it was given.
 *
 * The stream is read with marketTrendsVisualApi.streamAnalysis, which authenticates like
 * apiClient (see lib/api/market-trends-visual.ts). run() starts an analysis and stops the one
 * before; stop() ends it; leaving the page ends it too. A failed request, an error the server
 * reports in the stream and a stream that ends before the analysis is done all set `error`.
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import {
  marketTrendsInput,
  marketTrendsVisualApi,
  type MarketTrendsInput,
  type MarketTrendsRequest,
  type ThoughtType,
  type TrendAgent,
  type TrendForecast,
} from '@/lib/api/market-trends-visual';

/** One message of an agent, as the page lists it. */
export interface TrendAgentOutput {
  agent: TrendAgent;
  content: string;
  thoughtType?: ThoughtType;
}

const ENDED_EARLY = 'The analysis stopped before it finished. Please try again.';
const NOT_RUN = 'The analysis could not be run. Please try again.';

function failureMessage(failure: unknown): string {
  return failure instanceof Error && failure.message ? failure.message : NOT_RUN;
}

export function useMarketTrendsVisual() {
  const [outputs, setOutputs] = useState<TrendAgentOutput[]>([]);
  const [activeAgent, setActiveAgent] = useState<TrendAgent | null>(null);
  const [forecast, setForecast] = useState<TrendForecast | null>(null);
  const [marketData, setMarketData] = useState<MarketTrendsInput | null>(null);
  const [isRunning, setIsRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const runRef = useRef<AbortController | null>(null);

  // Leaving the page stops the analysis: its stream is closed.
  useEffect(() => () => runRef.current?.abort(), []);

  const run = useCallback((request: MarketTrendsRequest) => {
    runRef.current?.abort();
    const controller = new AbortController();
    runRef.current = controller;

    setOutputs([]);
    setActiveAgent(null);
    setForecast(null);
    setMarketData(null);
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

    marketTrendsVisualApi
      .streamAnalysis(request, {
        signal: controller.signal,
        onEvent: (event) => {
          if (controller.signal.aborted) return;
          if (event.type === 'done') {
            setMarketData(marketTrendsInput(request));
            end(null);
          } else if (event.type === 'error') {
            end(event.message);
          } else {
            if (event.content) {
              const output: TrendAgentOutput = {
                agent: event.agent,
                content: event.content,
                thoughtType: event.thoughtType,
              };
              setActiveAgent(event.agent);
              setOutputs((previous) => [...previous, output]);
            }
            if (event.forecast) setForecast(event.forecast);
          }
        },
      })
      .then(
        // The server ended the stream without saying that the analysis was done.
        () => end(ENDED_EARLY),
        (failure: unknown) => end(failureMessage(failure))
      );
  }, []);

  const stop = useCallback(() => {
    runRef.current?.abort();
    runRef.current = null;
    setIsRunning(false);
    setActiveAgent(null);
  }, []);

  return { outputs, activeAgent, forecast, marketData, isRunning, error, run, stop };
}
