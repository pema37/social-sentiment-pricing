"use client";

import { useState, useRef } from "react";
import Image from "next/image";
import Link from "next/link";
import { TrendingUp } from "lucide-react";
import {
  TREND_AGENTS,
  THOUGHT_LABELS,
  DIRECTION_STYLES,
  SIMULATE_OPTIONS,
  CATEGORY_OPTIONS,
} from "@/components/features/trends/market/constants";
import type { MarketTrendScenario, TrendAgent } from "@/lib/api/market-trends-visual";
import { useMarketTrendsVisual } from "@/lib/hooks/use-market-trends-visual";

/** "next_2_weeks" as "next 2 weeks"; a dash when there is nothing to show. */
const readable = (value: string) => value.replace(/_/g, " ") || "—";

export default function MarketTrendsPage() {
  const [product, setProduct] = useState("Wireless Earbuds");
  const [category, setCategory] = useState("electronics");
  const [simulateTrend, setSimulateTrend] = useState<MarketTrendScenario>("neutral");
  const [imageFile, setImageFile] = useState<File | null>(null);
  const [imagePreview, setImagePreview] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const { outputs, activeAgent, forecast, marketData, isRunning, error, run, stop } =
    useMarketTrendsVisual();

  const handleImageChange = (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (file) {
      setImageFile(file);
      const reader = new FileReader();
      reader.onloadend = () => setImagePreview(reader.result as string);
      reader.readAsDataURL(file);
    }
  };

  const clearImage = () => {
    setImageFile(null);
    setImagePreview(null);
    if (fileInputRef.current) fileInputRef.current.value = "";
  };

  const runAnalysis = () =>
    run({ product, category, scenario: simulateTrend, image: imageFile });

  const forecastStyle = forecast
    ? DIRECTION_STYLES[forecast.direction] || DIRECTION_STYLES.stable
    : null;

  return (
    <div className="space-y-6">
      {/* Page Header */}
      <div className="flex items-center gap-3">
        <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-primary/10">
          <TrendingUp className="h-5 w-5 text-primary" />
        </div>
        <div>
          <h1 className="text-2xl font-bold">Market Trends</h1>
          <p className="text-sm text-muted-foreground">
            AI-powered market trend analysis with multimodal support
          </p>
        </div>
        <Link href="/trends/analysis" className="ml-auto text-sm font-medium text-primary hover:underline">
          Analyze your own products
        </Link>
      </div>

      {/* Controls */}
      <div className="rounded-lg border bg-card p-6">
        <div className="grid grid-cols-3 gap-4 mb-4">
          <div>
            <label className="block text-sm font-medium mb-2">Product Name</label>
            <input
              type="text"
              value={product}
              onChange={(e) => setProduct(e.target.value)}
              className="w-full rounded-lg border bg-background px-4 py-2 text-sm placeholder:text-muted-foreground focus:outline-none focus:ring-2 focus:ring-ring disabled:opacity-50"
              disabled={isRunning}
            />
          </div>
          <div>
            <label className="block text-sm font-medium mb-2">Category</label>
            <select
              value={category}
              onChange={(e) => setCategory(e.target.value)}
              className="w-full rounded-lg border bg-background px-4 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring disabled:opacity-50"
              disabled={isRunning}
            >
              {CATEGORY_OPTIONS.map((cat) => (
                <option key={cat} value={cat}>
                  {cat.charAt(0).toUpperCase() + cat.slice(1)}
                </option>
              ))}
            </select>
          </div>
          <div>
            <label className="block text-sm font-medium mb-2">Simulate Trend</label>
            <select
              value={simulateTrend}
              onChange={(e) => setSimulateTrend(e.target.value as MarketTrendScenario)}
              className="w-full rounded-lg border bg-background px-4 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring disabled:opacity-50"
              disabled={isRunning}
            >
              {SIMULATE_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>
        </div>

        {/* Image Upload */}
        <div className="mb-4">
          <label className="block text-sm font-medium mb-2">
            Trend Chart Image{" "}
            <span className="text-muted-foreground font-normal">(optional)</span>
          </label>
          <div className="flex gap-4 items-start">
            <div className="flex-1">
              <input
                ref={fileInputRef}
                type="file"
                accept="image/png,image/jpeg,image/webp"
                onChange={handleImageChange}
                className="w-full rounded-lg border bg-background px-4 py-2 text-sm text-muted-foreground disabled:opacity-50"
                disabled={isRunning}
              />
              <p className="text-xs text-muted-foreground mt-1">
                Upload Google Trends, sales charts, or any trend visualization
              </p>
            </div>
            {imagePreview && (
              <div className="relative h-20 w-20 shrink-0">
                <Image
                  src={imagePreview}
                  alt="Preview"
                  fill
                  className="object-cover rounded border"
                  unoptimized
                />
                <button
                  onClick={clearImage}
                  className="absolute -top-2 -right-2 bg-destructive hover:bg-destructive/90 rounded-full w-5 h-5 text-xs text-white z-10 transition-colors"
                  disabled={isRunning}
                >
                  ✕
                </button>
              </div>
            )}
          </div>
        </div>

        <div className="flex justify-end">
          <button
            onClick={isRunning ? stop : runAnalysis}
            className={`px-6 py-2 rounded-lg text-sm font-medium transition-colors ${
              isRunning
                ? "bg-destructive text-destructive-foreground hover:bg-destructive/90"
                : "bg-primary text-primary-foreground hover:bg-blue-700"
            }`}
          >
            {isRunning ? "Stop" : "Analyze Trends"}
          </button>
        </div>
        {error && (
          <p role="alert" className="mt-3 text-sm text-destructive">
            {error}
          </p>
        )}
      </div>

      {/* Agent Cards */}
      <div className="grid grid-cols-3 gap-4">
        {(Object.keys(TREND_AGENTS) as TrendAgent[]).map((key) => {
          const agent = TREND_AGENTS[key];
          const isActive = activeAgent === key;
          return (
            <div
              key={key}
              className={`p-4 rounded-lg border-2 transition-all ${
                isActive
                  ? `${agent.borderActive} ${agent.bgActive}`
                  : "border-border bg-card"
              }`}
            >
              <div className="flex items-center gap-2">
                <span className="font-medium">{agent.name}</span>
                {isActive && (
                  <span className="relative flex h-2 w-2">
                    <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-blue-400 opacity-75" />
                    <span className="relative inline-flex h-2 w-2 rounded-full bg-blue-500" />
                  </span>
                )}
              </div>
              <div className="text-sm text-muted-foreground">{agent.description}</div>
            </div>
          );
        })}
      </div>

      {/* Forecast Result */}
      {forecast && forecastStyle && (
        <div className={`p-4 rounded-lg border ${forecastStyle.bg} ${forecastStyle.border}`}>
          <div className="grid grid-cols-4 gap-4 text-center">
            <div>
              <div className="text-sm text-muted-foreground">Direction</div>
              <div className={`text-lg font-bold ${forecastStyle.text} uppercase`}>
                {readable(forecast.direction)}
              </div>
            </div>
            <div>
              <div className="text-sm text-muted-foreground">Confidence</div>
              <div className="text-lg font-bold">
                {forecast.confidence === null ? "—" : `${forecast.confidence}%`}
              </div>
            </div>
            <div>
              <div className="text-sm text-muted-foreground">Action</div>
              <div className="text-lg font-bold">{forecast.recommended_action || "—"}</div>
            </div>
            <div>
              <div className="text-sm text-muted-foreground">Timeframe</div>
              <div className="text-lg font-bold">{readable(forecast.timeframe)}</div>
            </div>
          </div>
        </div>
      )}

      {/* Market Data Summary */}
      {marketData && (
        <div className="p-4 rounded-lg border bg-card">
          <div className="text-sm text-muted-foreground mb-2">Market Data Used</div>
          <div className="grid grid-cols-5 gap-4 text-sm">
            <div>
              <span className="text-muted-foreground">Sentiment:</span>{" "}
              <span className="font-medium">{marketData.sentiment_score}</span>
            </div>
            <div>
              <span className="text-muted-foreground">Volume:</span>{" "}
              <span className="font-medium">{marketData.volume_24h.toLocaleString()}</span>
            </div>
            <div>
              <span className="text-muted-foreground">7d Change:</span>{" "}
              <span className={`font-medium ${marketData.price_change_7d >= 0 ? "text-emerald-600" : "text-red-600"}`}>
                {marketData.price_change_7d >= 0 ? "+" : ""}
                {marketData.price_change_7d}%
              </span>
            </div>
            <div>
              <span className="text-muted-foreground">Mentions:</span>{" "}
              <span className="font-medium">{marketData.social_mentions}</span>
            </div>
            <div>
              <span className="text-muted-foreground">Competition:</span>{" "}
              <span className="font-medium capitalize">{marketData.competitor_activity}</span>
            </div>
          </div>
        </div>
      )}

      {/* Output Stream */}
      <div className="rounded-lg border bg-card p-6 min-h-48">
        <h2 className="text-base font-semibold mb-4">Analysis Stream</h2>
        {outputs.length === 0 ? (
          <p className="text-sm text-muted-foreground">
            Run analysis to see market trend insights...
          </p>
        ) : (
          <div className="space-y-2 font-mono text-sm max-h-96 overflow-y-auto">
            {outputs.map((o, i) => {
              const agentInfo = TREND_AGENTS[o.agent];
              const thought = o.thoughtType
                ? THOUGHT_LABELS[o.thoughtType]
                : null;
              return (
                <div key={i} className="flex gap-2">
                  <span className={`${agentInfo?.labelColor || "text-muted-foreground"} font-semibold shrink-0`}>
                    [{agentInfo?.name.split(" ")[0] || o.agent}]
                  </span>
                  {thought && (
                    <span className={`${thought.color} shrink-0`}>
                      [{thought.label}]
                    </span>
                  )}
                  <span className="text-muted-foreground">{o.content}</span>
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
}




