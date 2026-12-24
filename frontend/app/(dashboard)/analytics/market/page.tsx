"use client";

// R9-H (2026-12-16): the page opened the analysis stream itself with fetch() (the session
// cookie only, no bearer: it could not work inside the Shopify admin) and was 558 lines. It
// now arranges components: the run is useMarketIntelligence (marketIntelligenceApi.streamAnalysis
// through the shared API client), the form checks the route's bounds before sending, and a
// refused, failed or interrupted run is shown (role="alert").

import { MarketIntelligenceForm } from "@/components/features/analytics/market-intelligence/MarketIntelligenceForm";
import {
  MarketAgentActivity,
  MarketIntelligenceHeader,
  MarketIntelligenceReady,
  MarketRecommendationCard,
  MarketSources,
} from "@/components/features/analytics/market-intelligence/MarketIntelligencePanels";
import { useMarketIntelligence } from "@/lib/hooks/use-market-intelligence";

export default function MarketIntelligencePage() {
  const { status, messages, activeAgent, recommendation, sources, error, run, stop, reset } = useMarketIntelligence();

  return (
    <div className="space-y-6">
      <MarketIntelligenceHeader />
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-8">
        <div className="space-y-6">
          <MarketIntelligenceForm status={status} error={error} onAnalyze={run} onStop={stop} onReset={reset} />
          <MarketSources sources={sources} />
        </div>
        <div className="space-y-6">
          <MarketAgentActivity messages={messages} activeAgent={activeAgent} isAnalyzing={status === "analyzing"} />
          {recommendation && <MarketRecommendationCard recommendation={recommendation} />}
          {status === "idle" && <MarketIntelligenceReady />}
        </div>
      </div>
    </div>
  );
}
