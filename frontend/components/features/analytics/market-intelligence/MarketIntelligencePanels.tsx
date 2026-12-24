"use client";

// frontend/components/features/analytics/market-intelligence/MarketIntelligencePanels.tsx

/**
 * The read-only parts of the Market Intelligence page: its header, the error of the last run,
 * the sources, the agents' activity, the recommendation and the note shown before a run.
 * R9-H (2026-12-16): moved out of the page as they were, but for the error, which is now
 * announced (role="alert"), and the range marker, which stays inside the bar
 * (marketRangePosition).
 */

import { useEffect, useRef } from "react";
import { Globe } from "lucide-react";
import { marketRangePosition } from "@/lib/domain/market-intelligence";
import { formatCurrency } from "@/lib/utils";
import { AGENT_CONFIG, THOUGHT_LABELS } from "./constants";
import type { AgentKey, AgentMessage, PricingRecommendation, SourceLink } from "./types";

export function MarketIntelligenceHeader() {
  return (
    <div className="flex items-center gap-3">
      <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-primary/10">
        <Globe className="h-5 w-5 text-primary" aria-hidden="true" />
      </div>
      <div>
        <h1 className="text-2xl font-bold">Market Intelligence</h1>
        <p className="text-sm text-muted-foreground">Live web search + AI multi-agent pricing analysis</p>
      </div>
    </div>
  );
}

/** Why the last run failed or was refused, with the server's text when it gave one. */
export function MarketIntelligenceError({ message }: { message: string | null }) {
  if (!message) return null;
  return (
    <div role="alert" className="rounded-lg border border-destructive/30 bg-destructive/10 p-4">
      <p className="font-medium text-destructive text-sm">Error</p>
      <p className="text-sm text-destructive mt-1">{message}</p>
    </div>
  );
}

export function MarketSources({ sources }: { sources: SourceLink[] }) {
  if (sources.length === 0) return null;
  return (
    <div>
      <h3 className="text-sm font-semibold mb-3">Sources ({sources.length})</h3>
      <div className="space-y-2 max-h-60 overflow-y-auto pr-2">
        {sources.map((src, i) => (
          <a
            key={`${i}-${src.url}`}
            href={src.url}
            target="_blank"
            rel="noopener noreferrer"
            className="block rounded-lg border bg-muted/30 p-3 hover:border-primary/50 transition-colors"
          >
            <p className="text-sm text-primary truncate">{src.title}</p>
            <p className="text-xs text-muted-foreground truncate">{src.url}</p>
          </a>
        ))}
      </div>
    </div>
  );
}

interface MarketAgentActivityProps {
  messages: AgentMessage[];
  activeAgent: AgentKey | null;
  isAnalyzing: boolean;
}

export function MarketAgentActivity({ messages, activeAgent, isAnalyzing }: MarketAgentActivityProps) {
  const streamEndRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    streamEndRef.current?.scrollIntoView?.({ behavior: "smooth" });
  }, [messages]);

  if (messages.length === 0) return null;
  const active = isAnalyzing && activeAgent ? AGENT_CONFIG[activeAgent] : null;

  return (
    <div className="rounded-xl border bg-card p-4">
      <h3 className="text-sm font-semibold mb-4">Agent Activity</h3>
      <div className="space-y-3 max-h-96 overflow-y-auto pr-2">
        {messages.map((msg, i) => {
          const config = AGENT_CONFIG[msg.agent];
          const thoughtLabel = msg.thoughtType ? THOUGHT_LABELS[msg.thoughtType] || msg.thoughtType : null;
          return (
            <div key={i} className={`rounded-lg border ${config.borderColor} ${config.bgColor} p-3`}>
              <div className="flex items-center gap-2 mb-1">
                <span className={`text-xs font-bold ${config.color} uppercase tracking-wide`}>{config.label}</span>
                {thoughtLabel && <span className="text-xs text-muted-foreground">• {thoughtLabel}</span>}
                {msg.isFinal && <span className="text-xs text-emerald-600 ml-auto">✓ Complete</span>}
              </div>
              <p className="text-sm text-muted-foreground leading-relaxed whitespace-pre-wrap">{msg.content}</p>
            </div>
          );
        })}

        {active && (
          <div className={`rounded-lg border ${active.borderColor} ${active.bgColor} p-3 animate-pulse`}>
            <span className={`text-xs font-bold ${active.color} uppercase tracking-wide`}>{active.label}</span>
            <p className="text-sm text-muted-foreground mt-1">{active.description}</p>
          </div>
        )}
        <div ref={streamEndRef} />
      </div>
    </div>
  );
}

export function MarketRecommendationCard({ recommendation }: { recommendation: PricingRecommendation }) {
  const change = recommendation.price_change_percent;
  const risk = recommendation.risk_level;
  // In the merchant's currency: every price read as dollars (BUG-653).
  const price = (amount: number) => formatCurrency(amount, recommendation.currency);

  return (
    <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/5 p-6">
      <h3 className="text-sm font-semibold text-emerald-600 uppercase tracking-wide mb-4">Pricing Recommendation</h3>

      <div className="text-center mb-6">
        <p className="text-4xl font-bold">{price(recommendation.recommended_price)}</p>
        <p className="text-sm text-muted-foreground mt-1">{recommendation.strategy}</p>
        {change !== 0 && (
          <span
            className={`inline-block mt-2 rounded-full px-3 py-1 text-xs font-medium ${
              change > 0 ? "bg-emerald-500/20 text-emerald-600" : "bg-red-500/20 text-red-600"
            }`}
          >
            {change > 0 ? "+" : ""}
            {change.toFixed(1)}%
          </span>
        )}
      </div>

      <div className="grid grid-cols-2 gap-4 mb-6">
        <div className="rounded-lg bg-muted/50 p-3 text-center">
          <p className="text-xs text-muted-foreground mb-1">Confidence</p>
          <p className="text-lg font-semibold">{(recommendation.confidence * 100).toFixed(0)}%</p>
          <div className="w-full bg-muted rounded-full h-1.5 mt-2">
            <div
              className="bg-emerald-500 h-1.5 rounded-full transition-all"
              style={{ width: `${recommendation.confidence * 100}%` }}
            />
          </div>
        </div>
        <div className="rounded-lg bg-muted/50 p-3 text-center">
          <p className="text-xs text-muted-foreground mb-1">Risk Level</p>
          <p
            className={`text-lg font-semibold capitalize ${
              risk === "low"
                ? "text-emerald-600"
                : risk === "high"
                  ? "text-red-600"
                  : risk === "medium"
                    ? "text-amber-600"
                    : "text-muted-foreground" // "unknown": the AI gave no level
            }`}
          >
            {risk}
          </p>
        </div>
      </div>

      <div className="rounded-lg bg-muted/50 p-3 mb-4">
        <p className="text-xs text-muted-foreground mb-2">Suggested Range</p>
        <div className="flex items-center justify-between text-sm">
          <span>{price(recommendation.price_range_low)}</span>
          <div className="flex-1 mx-3 h-1 bg-muted rounded-full relative">
            <div
              className="absolute h-3 w-3 bg-emerald-500 rounded-full top-1/2 -translate-y-1/2"
              style={{ left: `${marketRangePosition(recommendation)}%` }}
            />
          </div>
          <span>{price(recommendation.price_range_high)}</span>
        </div>
      </div>

      <div className="mb-4">
        <p className="text-xs text-muted-foreground mb-1">Reasoning</p>
        <p className="text-sm leading-relaxed">{recommendation.reasoning}</p>
      </div>

      {recommendation.key_factors.length > 0 && (
        <div>
          <p className="text-xs text-muted-foreground mb-2">Key Factors</p>
          <div className="flex flex-wrap gap-2">
            {recommendation.key_factors.map((factor, i) => (
              <span key={i} className="rounded-full bg-muted border px-3 py-1 text-xs text-muted-foreground">
                {factor}
              </span>
            ))}
          </div>
        </div>
      )}

      {recommendation.sources_used > 0 && (
        <p className="text-xs text-muted-foreground mt-4 text-center">
          Based on {recommendation.sources_used} live web sources
        </p>
      )}
    </div>
  );
}

export function MarketIntelligenceReady() {
  return (
    <div className="rounded-xl border bg-muted/30 p-8 text-center">
      <h3 className="font-medium text-muted-foreground mb-2">Ready to Analyze</h3>
      <p className="text-sm text-muted-foreground">
        Enter a product name to get AI-powered market intelligence with live web data and pricing recommendations.
      </p>
    </div>
  );
}
