"use client";

import { useState, useRef } from "react";
import Image from "next/image";
import { useMarketTrendsVisual } from "@/lib/hooks/use-market-trends-visual";
import {
  TREND_AGENTS,
  THOUGHT_LABELS,
  DIRECTION_STYLES,
  SIMULATE_OPTIONS,
  CATEGORY_OPTIONS,
} from "./constants";

import type { TrendAgent, SimulateTrend } from "./types";

/** "next_2_weeks" as "next 2 weeks"; a dash when the forecaster gave nothing. */
const readable = (value: string) => value.replace(/_/g, " ") || "—";

export default function MarketTrendsDemo() {
  const [product, setProduct] = useState("Wireless Earbuds");
  const [category, setCategory] = useState("electronics");
  const [simulateTrend, setSimulateTrend] = useState<SimulateTrend>("neutral");
  const [imageFile, setImageFile] = useState<File | null>(null);
  const [imagePreview, setImagePreview] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  // The run of the dashboard's Market Trends page: signed in, and a refused run says why. The page
  // asked with a fetch() of its own, without credentials and with a GET the backend does not have,
  // and showed nothing (BUG-714).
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

  const forecastStyle = forecast
    ? DIRECTION_STYLES[forecast.direction] || DIRECTION_STYLES.stable
    : null;

  return (
    <div className="min-h-screen bg-gray-950 text-white p-8">
      <div className="max-w-5xl mx-auto">
        <div className="flex items-center justify-between mb-2">
          <h1 className="text-3xl font-bold">Market Trends</h1>
          <a
            href="/demo"
            className="text-sm text-gray-400 hover:text-white transition-colors"
          >
            ← Back to Demo Hub
          </a>
        </div>
        <p className="text-gray-400 mb-8">
          AI-powered market trend analysis with multimodal support
        </p>

        {/* Controls */}
        <div className="bg-gray-900 rounded-lg p-6 mb-8">
          <div className="grid grid-cols-3 gap-4 mb-4">
            <div>
              <label className="block text-sm text-gray-400 mb-2">
                Product Name
              </label>
              <input
                type="text"
                value={product}
                onChange={(e) => setProduct(e.target.value)}
                className="w-full bg-gray-800 border border-gray-700 rounded px-4 py-2 text-white placeholder-gray-500 focus:border-blue-500 focus:outline-none"
                disabled={isRunning}
              />
            </div>
            <div>
              <label className="block text-sm text-gray-400 mb-2">
                Category
              </label>
              <select
                value={category}
                onChange={(e) => setCategory(e.target.value)}
                className="w-full bg-gray-800 border border-gray-700 rounded px-4 py-2 text-white focus:border-blue-500 focus:outline-none"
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
              <label className="block text-sm text-gray-400 mb-2">
                Simulate Trend
              </label>
              <select
                value={simulateTrend}
                onChange={(e) =>
                  setSimulateTrend(e.target.value as SimulateTrend)
                }
                className="w-full bg-gray-800 border border-gray-700 rounded px-4 py-2 text-white focus:border-blue-500 focus:outline-none"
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
            <label className="block text-sm text-gray-400 mb-2">
              Trend Chart Image (optional)
            </label>
            <div className="flex gap-4 items-start">
              <div className="flex-1">
                <input
                  ref={fileInputRef}
                  type="file"
                  accept="image/png,image/jpeg,image/webp,image/gif"
                  onChange={handleImageChange}
                  className="w-full bg-gray-800 border border-gray-700 rounded px-4 py-2 text-sm text-white"
                  disabled={isRunning}
                />
                <p className="text-xs text-gray-500 mt-1">
                  Upload Google Trends, sales charts, or any trend visualization
                </p>
              </div>
              {imagePreview && (
                <div className="relative h-20 w-20 shrink-0">
                  <Image
                    src={imagePreview}
                    alt="Preview"
                    fill
                    className="object-cover rounded border border-gray-700"
                    unoptimized
                  />
                  <button
                    onClick={clearImage}
                    className="absolute -top-2 -right-2 bg-red-600 hover:bg-red-700 rounded-full w-5 h-5 text-xs z-10 transition-colors"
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
              onClick={
                isRunning
                  ? stop
                  : () => run({ product, category, scenario: simulateTrend, image: imageFile })
              }
              className={`px-6 py-2 rounded font-medium ${
                isRunning
                  ? "bg-red-600 hover:bg-red-700"
                  : "bg-blue-600 hover:bg-blue-700"
              }`}
            >
              {isRunning ? "Stop" : "Analyze Trends"}
            </button>
          </div>
        </div>

        {error && (
          <div
            role="alert"
            className="mb-8 rounded-lg border border-red-800 bg-red-950/50 px-4 py-3 text-sm text-red-300"
          >
            {error}
          </div>
        )}

        {/* Agent Cards */}
        <div className="grid grid-cols-3 gap-4 mb-8">
          {(Object.keys(TREND_AGENTS) as TrendAgent[]).map((key) => {
            const agent = TREND_AGENTS[key];
            const isActive = activeAgent === key;
            return (
              <div
                key={key}
                className={`p-4 rounded-lg border-2 transition-all ${
                  isActive
                    ? `${agent.borderActive} ${agent.bgActive}`
                    : "border-gray-800 bg-gray-900"
                }`}
              >
                <div className="flex items-center gap-2">
                  <span className="font-medium text-white">{agent.name}</span>
                  {isActive && (
                    <span className="relative flex h-2 w-2">
                      <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-blue-400 opacity-75" />
                      <span className="relative inline-flex h-2 w-2 rounded-full bg-blue-500" />
                    </span>
                  )}
                </div>
                <div className="text-sm text-gray-500">{agent.description}</div>
              </div>
            );
          })}
        </div>

        {/* Forecast Result */}
        {forecast && forecastStyle && (
          <div
            className={`mb-6 p-4 rounded-lg border ${forecastStyle.bg} ${forecastStyle.border}`}
          >
            <div className="grid grid-cols-4 gap-4 text-center">
              <div>
                <div className="text-sm text-gray-400">Direction</div>
                <div
                  className={`text-lg font-bold ${forecastStyle.text} uppercase`}
                >
                  {readable(forecast.direction)}
                </div>
              </div>
              <div>
                <div className="text-sm text-gray-400">Confidence</div>
                <div className="text-lg font-bold text-white">
                  {forecast.confidence === null ? "—" : `${forecast.confidence}%`}
                </div>
              </div>
              <div>
                <div className="text-sm text-gray-400">Action</div>
                <div className="text-lg font-bold text-white">
                  {readable(forecast.recommended_action)}
                </div>
              </div>
              <div>
                <div className="text-sm text-gray-400">Timeframe</div>
                <div className="text-lg font-bold text-white">
                  {readable(forecast.timeframe)}
                </div>
              </div>
            </div>
          </div>
        )}

        {/* Market Data Summary */}
        {marketData && (
          <div className="mb-6 p-4 rounded-lg bg-gray-900 border border-gray-800">
            <div className="text-sm text-gray-400 mb-2">Market Data Used</div>
            <div className="grid grid-cols-5 gap-4 text-sm">
              <div>
                <span className="text-gray-500">Sentiment:</span>{" "}
                <span className="font-medium text-white">
                  {marketData.sentiment_score}
                </span>
              </div>
              <div>
                <span className="text-gray-500">Volume:</span>{" "}
                <span className="font-medium text-white">
                  {marketData.volume_24h.toLocaleString()}
                </span>
              </div>
              <div>
                <span className="text-gray-500">7d Change:</span>{" "}
                <span
                  className={`font-medium ${
                    marketData.price_change_7d >= 0
                      ? "text-green-400"
                      : "text-red-400"
                  }`}
                >
                  {marketData.price_change_7d >= 0 ? "+" : ""}
                  {marketData.price_change_7d}%
                </span>
              </div>
              <div>
                <span className="text-gray-500">Mentions:</span>{" "}
                <span className="font-medium text-white">
                  {marketData.social_mentions}
                </span>
              </div>
              <div>
                <span className="text-gray-500">Competition:</span>{" "}
                <span className="font-medium text-white capitalize">
                  {marketData.competitor_activity}
                </span>
              </div>
            </div>
          </div>
        )}

        {/* Output Stream */}
        <div className="bg-gray-900 rounded-lg p-6 min-h-100">
          <h2 className="text-lg font-semibold mb-4">Analysis Stream</h2>
          {outputs.length === 0 ? (
            <p className="text-gray-500">
              Run analysis to see market trend insights...
            </p>
          ) : (
            <div className="space-y-2 font-mono text-sm max-h-125 overflow-y-auto">
              {outputs.map((o, i) => {
                const agentInfo = TREND_AGENTS[o.agent];
                const thought = o.thoughtType
                  ? THOUGHT_LABELS[o.thoughtType]
                  : null;
                return (
                  <div key={i} className="flex gap-2">
                    <span
                      className={`${
                        agentInfo?.labelColor || "text-gray-400"
                      } font-semibold shrink-0`}
                    >
                      [{agentInfo?.name.split(" ")[0] || o.agent}]
                    </span>
                    {thought && (
                      <span className={`${thought.color} shrink-0`}>
                        [{thought.label}]
                      </span>
                    )}
                    <span className="text-gray-300">{o.content}</span>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {/* Footer */}
        <div className="mt-12 text-center text-sm text-gray-500">
          <p>
            GetActualPrice.com | Google Gemini API Developer Competition • February
            2026
          </p>
        </div>
      </div>
    </div>
  );
}




