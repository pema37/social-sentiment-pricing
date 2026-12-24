"use client";

// R9-H (2026-12-16): the page opened the analysis stream itself with fetch() (the session
// cookie only, no bearer: it could not work inside the Shopify admin) and was 332 lines. It
// now arranges components: the run is useVisualPricing (visualPricingApi.streamAnalysis
// through the shared API client), the form checks the route's bounds before sending, and a
// refused, failed or interrupted run is shown (role="alert").

import { AgentStream } from "@/components/features/pricing/visual/AgentStream";
import { RecommendationCard } from "@/components/features/pricing/visual/RecommendationCard";
import { VisualPricingForm } from "@/components/features/pricing/visual/VisualPricingForm";
import { VisualPricingHeader, VisualPricingReady } from "@/components/features/pricing/visual/VisualPricingPanels";
import { useVisualPricing } from "@/lib/hooks/use-visual-pricing";

export default function VisualPricingPage() {
  const { status, messages, activeAgent, recommendation, error, run, reset } = useVisualPricing();

  return (
    <div className="space-y-6">
      <VisualPricingHeader />
      <div className="grid grid-cols-1 lg:grid-cols-2 gap-8">
        <VisualPricingForm status={status} error={error} onAnalyze={run} onReset={reset} />
        <div className="space-y-6">
          <AgentStream messages={messages} activeAgent={activeAgent} />
          {recommendation && <RecommendationCard recommendation={recommendation} />}
          {status === "idle" && <VisualPricingReady />}
        </div>
      </div>
    </div>
  );
}
