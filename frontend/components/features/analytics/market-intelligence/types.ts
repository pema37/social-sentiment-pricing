// R9-H (2026-12-16): the shapes come from the stream's reader (lib/api/market-intelligence.ts)
// and the page's hook (lib/hooks/use-market-intelligence.ts); the page parsed the raw frames
// itself.
import type { MarketAgent, MarketRecommendation, MarketSource } from "@/lib/api/market-intelligence";
import type { MarketAnalysisStatus, MarketMessage } from "@/lib/hooks/use-market-intelligence";

export type AgentMessage = MarketMessage;
export type PricingRecommendation = MarketRecommendation;
export type SourceLink = MarketSource;
export type AnalysisStatus = MarketAnalysisStatus;
export type AgentKey = MarketAgent;


