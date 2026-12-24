/**
 * Visual Pricing Demo - Shared Types: the page's names for the types of the analysis.
 */

import type { VisualPricingAgent, VisualPricingRecommendation } from "@/lib/api/visual-pricing";
import type { VisualPricingMessage } from "@/lib/hooks/use-visual-pricing";

export type AgentMessage = VisualPricingMessage;

export type PricingRecommendation = VisualPricingRecommendation;

export type AgentKey = VisualPricingAgent;
