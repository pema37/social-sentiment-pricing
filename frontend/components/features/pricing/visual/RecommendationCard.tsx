"use client";

import React from "react";
import { formatCurrency } from "@/lib/utils";
import { PricingRecommendation } from "./types";

interface RecommendationCardProps {
  recommendation: PricingRecommendation;
}

export function RecommendationCard({ recommendation }: RecommendationCardProps) {
  const isIncrease = recommendation.price_change_percent > 0;
  const isDecrease = recommendation.price_change_percent < 0;

  const riskStyles: Record<string, string> = {
    low: "text-emerald-600 bg-emerald-500/10 border-emerald-500/30",
    medium: "text-yellow-600 bg-yellow-500/10 border-yellow-500/30",
    high: "text-red-600 bg-red-500/10 border-red-500/30",
    // The AI gave no risk level: no level's colour (it showed as a medium risk).
    unknown: "text-muted-foreground bg-muted/50 border-border",
  };

  const riskStyle = riskStyles[recommendation.risk_level] || riskStyles.unknown;

  return (
    <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/5 p-6">
      <div className="flex items-start justify-between mb-4">
        <div>
          <h3 className="text-lg font-semibold">Pricing Recommendation</h3>
          <p className="text-sm text-muted-foreground">{recommendation.strategy}</p>
        </div>
        <span className={`rounded-full px-3 py-1 text-xs font-medium border ${riskStyle}`}>
          {recommendation.risk_level.toUpperCase()} RISK
        </span>
      </div>

      <div className="grid grid-cols-2 gap-4 mb-4">
        <div className="rounded-lg bg-muted/50 p-4 text-center">
          <p className="text-sm text-muted-foreground mb-1">Recommended Price</p>
          <p className="text-3xl font-bold">
            {formatCurrency(recommendation.recommended_price, recommendation.currency)}
          </p>
        </div>
        <div className="rounded-lg bg-muted/50 p-4 text-center">
          <p className="text-sm text-muted-foreground mb-1">Price Change</p>
          <p className={`text-3xl font-bold ${isIncrease ? "text-emerald-600" : isDecrease ? "text-red-600" : "text-muted-foreground"}`}>
            {isIncrease ? "+" : ""}
            {Number(recommendation.price_change_percent).toFixed(1)}%
          </p>
        </div>
      </div>

      <div className="mb-4">
        <div className="flex items-center justify-between mb-2">
          <span className="text-sm text-muted-foreground">Confidence</span>
          <span className="text-sm font-medium">
            {Math.round(Number(recommendation.confidence) * 100)}%
          </span>
        </div>
        <div className="h-2 rounded-full bg-muted overflow-hidden">
          <div
            className="h-full rounded-full bg-emerald-500 transition-all duration-500"
            style={{ width: `${Number(recommendation.confidence) * 100}%` }}
          />
        </div>
      </div>

      <div className="mb-4">
        <p className="text-sm text-muted-foreground mb-2">Reasoning</p>
        <p className="text-sm">{recommendation.reasoning}</p>
      </div>

      {recommendation.key_factors.length > 0 && (
        <div>
          <p className="text-sm text-muted-foreground mb-2">Key Factors</p>
          <div className="flex flex-wrap gap-2">
            {recommendation.key_factors.map((factor) => (
              <span key={factor} className="rounded-full bg-muted border px-3 py-1 text-xs text-muted-foreground">
                {factor}
              </span>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}



