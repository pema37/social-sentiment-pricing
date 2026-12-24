// R9-H (2026-12-16): the shapes come from the stream's reader (lib/api/visual-pricing.ts) and
// the page's hook (lib/hooks/use-visual-pricing.ts); the page parsed the raw frames itself.
import type { VisualPricingAgent, VisualPricingRecommendation } from "@/lib/api/visual-pricing";
import type { VisualPricingMessage, VisualPricingStatus } from "@/lib/hooks/use-visual-pricing";

export type AgentMessage = VisualPricingMessage;
export type PricingRecommendation = VisualPricingRecommendation;
export type AnalysisStatus = VisualPricingStatus;
export type AgentKey = VisualPricingAgent;


