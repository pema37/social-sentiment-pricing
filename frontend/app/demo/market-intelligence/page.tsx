"use client";

/**
 * Market Intelligence Demo
 *
 * DeveloperWeek 2026 Hackathon - You.com Challenge Track
 * URL: /demo/market-intelligence
 *
 * Multi-agent pipeline: Scout → Analyst → Strategist
 * Scout uses You.com APIs for live web data with citations.
 */

import React, { useState, useRef, useEffect } from "react";
import {
  isMarketFormComplete,
  marketFormError,
  marketRangePosition,
  type MarketIntelligenceForm,
} from "@/lib/domain/market-intelligence";
import { useMarketIntelligence } from "@/lib/hooks/use-market-intelligence";
import { formatCurrency } from "@/lib/utils";
import { AGENT_CONFIG, THOUGHT_LABELS, CURRENCY_OPTIONS } from "./constants";

export default function MarketIntelligenceDemo() {
  // ─── Form state ───
  const [productName, setProductName] = useState("");
  const [currentPrice, setCurrentPrice] = useState("");
  const [currency, setCurrency] = useState("USD");
  const [brand, setBrand] = useState("");
  const [category, setCategory] = useState("");
  const [features, setFeatures] = useState("");

  // The run of the dashboard's Market Intelligence page: signed in, and a refused run says why.
  // The page asked with a fetch() of its own, without credentials (BUG-714), and did not send
  // the currency chosen here (BUG-653).
  const { status, messages, activeAgent, recommendation, sources, error, run, stop, reset } =
    useMarketIntelligence();
  const streamEndRef = useRef<HTMLDivElement>(null);

  const form: MarketIntelligenceForm = { productName, currentPrice, currency, brand, category, features };
  const formError = marketFormError(form);
  const isAnalyzing = status === "analyzing";
  const canAnalyze = isMarketFormComplete(form) && formError === null && !isAnalyzing;
  const failure = formError ?? error;

  // Auto-scroll as events arrive
  useEffect(() => {
    streamEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages]);

  // ─── Handlers ───

  const handleReset = () => {
    setProductName("");
    setCurrentPrice("");
    setBrand("");
    setCategory("");
    setFeatures("");
    reset();
  };

  // ─── Render ───

  return (
    <div className="min-h-screen bg-gray-950 text-white">
      {/* Header */}
      <header className="border-b border-gray-800 bg-gray-900/50 backdrop-blur-sm sticky top-0 z-10">
        <div className="mx-auto max-w-5xl px-4 py-4">
          <div className="flex items-center justify-between">
            <div>
              <h1 className="font-bold text-xl">Market Intelligence</h1>
              <p className="text-sm text-gray-400">
                Powered by You.com Live Search + Google Gemini Multi-Agent System
              </p>
            </div>
            <a
              href="/demo"
              className="text-sm text-gray-400 hover:text-white transition-colors"
            >
              ← Back to Demo Hub
            </a>
          </div>
        </div>
      </header>

      {/* Main Content */}
      <main className="mx-auto max-w-5xl px-4 py-8">
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-8">
          {/* ─── Left Column: Input Form ─── */}
          <div className="space-y-6">
            <div>
              <h2 className="text-lg font-semibold mb-4">Product Details</h2>
              <div className="space-y-4">
                {/* Product Name */}
                <div>
                  <label className="block text-sm font-medium text-gray-300 mb-2">
                    Product Name <span className="text-red-400">*</span>
                  </label>
                  <input
                    type="text"
                    value={productName}
                    onChange={(e) => setProductName(e.target.value)}
                    placeholder="e.g., Nike Air Max 90"
                    disabled={isAnalyzing}
                    className="w-full rounded-lg border border-gray-700 bg-gray-800 px-4 py-3 text-white placeholder-gray-500 focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500 disabled:opacity-50"
                  />
                </div>

                {/* Price + Currency */}
                <div className="grid grid-cols-2 gap-4">
                  <div>
                    <label
                      htmlFor="market-demo-price"
                      className="block text-sm font-medium text-gray-300 mb-2"
                    >
                      Current Price
                    </label>
                    <input
                      id="market-demo-price"
                      type="number"
                      value={currentPrice}
                      onChange={(e) => setCurrentPrice(e.target.value)}
                      placeholder="129.99"
                      min="0"
                      step="0.01"
                      disabled={isAnalyzing}
                      className="w-full rounded-lg border border-gray-700 bg-gray-800 px-4 py-3 text-white placeholder-gray-500 focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500 disabled:opacity-50"
                    />
                  </div>
                  <div>
                    <label
                      htmlFor="market-demo-currency"
                      className="block text-sm font-medium text-gray-300 mb-2"
                    >
                      Currency
                    </label>
                    <select
                      id="market-demo-currency"
                      value={currency}
                      onChange={(e) => setCurrency(e.target.value)}
                      disabled={isAnalyzing}
                      className="w-full rounded-lg border border-gray-700 bg-gray-800 px-4 py-3 text-white focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500 disabled:opacity-50"
                    >
                      {CURRENCY_OPTIONS.map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>

                {/* Brand */}
                <div>
                  <label className="block text-sm font-medium text-gray-300 mb-2">
                    Brand
                  </label>
                  <input
                    type="text"
                    value={brand}
                    onChange={(e) => setBrand(e.target.value)}
                    placeholder="e.g., Nike"
                    disabled={isAnalyzing}
                    className="w-full rounded-lg border border-gray-700 bg-gray-800 px-4 py-3 text-white placeholder-gray-500 focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500 disabled:opacity-50"
                  />
                </div>

                {/* Category */}
                <div>
                  <label className="block text-sm font-medium text-gray-300 mb-2">
                    Category
                  </label>
                  <input
                    type="text"
                    value={category}
                    onChange={(e) => setCategory(e.target.value)}
                    placeholder="e.g., Running Shoes"
                    disabled={isAnalyzing}
                    className="w-full rounded-lg border border-gray-700 bg-gray-800 px-4 py-3 text-white placeholder-gray-500 focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500 disabled:opacity-50"
                  />
                  <p className="mt-1 text-xs text-gray-500">
                    Enables market trend analysis for this category
                  </p>
                </div>

                {/* Features */}
                <div>
                  <label className="block text-sm font-medium text-gray-300 mb-2">
                    Key Features
                  </label>
                  <input
                    type="text"
                    value={features}
                    onChange={(e) => setFeatures(e.target.value)}
                    placeholder="e.g., Air cushioning, Retro design, Leather upper"
                    disabled={isAnalyzing}
                    className="w-full rounded-lg border border-gray-700 bg-gray-800 px-4 py-3 text-white placeholder-gray-500 focus:border-blue-500 focus:outline-none focus:ring-1 focus:ring-blue-500 disabled:opacity-50"
                  />
                  <p className="mt-1 text-xs text-gray-500">Comma-separated list</p>
                </div>
              </div>
            </div>

            {/* Error */}
            {failure && (
              <div role="alert" className="rounded-lg border border-red-500/30 bg-red-500/10 p-4">
                <p className="font-medium text-red-400">Error</p>
                <p className="text-sm text-red-300/80">{failure}</p>
              </div>
            )}

            {/* Action Buttons */}
            <div className="flex gap-3">
              {isAnalyzing ? (
                <button
                  onClick={stop}
                  className="flex-1 rounded-lg border border-red-500/50 bg-red-500/10 px-6 py-3 font-semibold text-red-400 transition-all hover:bg-red-500/20"
                >
                  ■ Stop Analysis
                </button>
              ) : (
                <button
                  onClick={() => run(form)}
                  disabled={!canAnalyze}
                  className="flex-1 rounded-lg bg-linear-to-r from-blue-500 to-purple-500 px-6 py-3 font-semibold text-white transition-all hover:from-blue-600 hover:to-purple-600 disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  Analyze Market
                </button>
              )}
              {status !== "idle" && !isAnalyzing && (
                <button
                  onClick={handleReset}
                  className="rounded-lg border border-gray-700 px-4 py-3 font-medium text-gray-300 hover:bg-white/5 transition-colors"
                >
                  Reset
                </button>
              )}
            </div>

            {/* Sources */}
            {sources.length > 0 && (
              <div>
                <h3 className="text-sm font-semibold text-gray-300 mb-3">
                  Sources ({sources.length})
                </h3>
                <div className="space-y-2 max-h-60 overflow-y-auto pr-2">
                  {sources.map((src, i) => (
                    <a
                      key={i}
                      href={src.url}
                      target="_blank"
                      rel="noopener noreferrer"
                      className="block rounded-lg border border-gray-800 bg-gray-900/50 p-3 hover:border-gray-600 transition-colors"
                    >
                      <p className="text-sm text-blue-400 truncate">{src.title}</p>
                      <p className="text-xs text-gray-500 truncate">{src.url}</p>
                    </a>
                  ))}
                </div>
              </div>
            )}
          </div>

          {/* ─── Right Column: Results ─── */}
          <div className="space-y-6">
            {/* Agent Stream */}
            {messages.length > 0 && (
              <div className="rounded-xl border border-gray-800 bg-gray-900/30 p-4">
                <h3 className="text-sm font-semibold text-gray-300 mb-4">
                  Agent Activity
                </h3>
                <div className="space-y-3 max-h-125 overflow-y-auto pr-2">
                  {messages.map((msg, i) => {
                    const config = AGENT_CONFIG[msg.agent];
                    const thoughtLabel = msg.thoughtType
                      ? THOUGHT_LABELS[msg.thoughtType] || msg.thoughtType
                      : null;

                    return (
                      <div
                        key={i}
                        className={`rounded-lg border ${config.borderColor} ${config.bgColor} p-3`}
                      >
                        <div className="flex items-center gap-2 mb-1">
                          <span
                            className={`text-xs font-bold ${config.color} uppercase tracking-wide`}
                          >
                            {config.label}
                          </span>
                          {thoughtLabel && (
                            <span className="text-xs text-gray-500">
                              • {thoughtLabel}
                            </span>
                          )}
                          {msg.isFinal && (
                            <span className="text-xs text-green-500 ml-auto">
                              ✓ Complete
                            </span>
                          )}
                        </div>
                        <p className="text-sm text-gray-300 leading-relaxed whitespace-pre-wrap">
                          {msg.content}
                        </p>
                      </div>
                    );
                  })}

                  {/* Loading indicator */}
                  {isAnalyzing && activeAgent && (
                    <div
                      className={`rounded-lg border ${AGENT_CONFIG[activeAgent].borderColor} ${AGENT_CONFIG[activeAgent].bgColor} p-3 animate-pulse`}
                    >
                      <span
                        className={`text-xs font-bold ${AGENT_CONFIG[activeAgent].color} uppercase tracking-wide`}
                      >
                        {AGENT_CONFIG[activeAgent].label}
                      </span>
                      <p className="text-sm text-gray-500 mt-1">
                        {AGENT_CONFIG[activeAgent].description}
                      </p>
                    </div>
                  )}

                  <div ref={streamEndRef} />
                </div>
              </div>
            )}

            {/* Recommendation Card */}
            {recommendation && (
              <div className="rounded-xl border border-emerald-500/30 bg-emerald-500/5 p-6">
                <h3 className="text-sm font-semibold text-emerald-400 uppercase tracking-wide mb-4">
                  Pricing Recommendation
                </h3>

                {/* Price */}
                <div className="text-center mb-6">
                  <p className="text-4xl font-bold text-white">
                    {formatCurrency(recommendation.recommended_price, recommendation.currency)}
                  </p>
                  <p className="text-sm text-gray-400 mt-1">
                    {recommendation.strategy}
                  </p>
                  {recommendation.price_change_percent !== 0 && (
                    <span
                      className={`inline-block mt-2 rounded-full px-3 py-1 text-xs font-medium ${
                        recommendation.price_change_percent > 0
                          ? "bg-green-500/20 text-green-400"
                          : "bg-red-500/20 text-red-400"
                      }`}
                    >
                      {recommendation.price_change_percent > 0 ? "+" : ""}
                      {recommendation.price_change_percent.toFixed(1)}%
                    </span>
                  )}
                </div>

                {/* Confidence & Risk */}
                <div className="grid grid-cols-2 gap-4 mb-6">
                  <div className="rounded-lg bg-gray-800/50 p-3 text-center">
                    <p className="text-xs text-gray-400 mb-1">Confidence</p>
                    <p className="text-lg font-semibold text-white">
                      {(recommendation.confidence * 100).toFixed(0)}%
                    </p>
                    <div className="w-full bg-gray-700 rounded-full h-1.5 mt-2">
                      <div
                        className="bg-emerald-500 h-1.5 rounded-full transition-all"
                        style={{ width: `${recommendation.confidence * 100}%` }}
                      />
                    </div>
                  </div>
                  <div className="rounded-lg bg-gray-800/50 p-3 text-center">
                    <p className="text-xs text-gray-400 mb-1">Risk Level</p>
                    <p
                      className={`text-lg font-semibold capitalize ${
                        recommendation.risk_level === "low"
                          ? "text-green-400"
                          : recommendation.risk_level === "high"
                          ? "text-red-400"
                          : recommendation.risk_level === "medium"
                          ? "text-amber-400"
                          : "text-gray-400" // "unknown": the AI gave no level
                      }`}
                    >
                      {recommendation.risk_level}
                    </p>
                  </div>
                </div>

                {/* Price Range */}
                <div className="rounded-lg bg-gray-800/50 p-3 mb-4">
                  <p className="text-xs text-gray-400 mb-2">Suggested Range</p>
                  <div className="flex items-center justify-between text-sm">
                    <span className="text-gray-300">
                      {formatCurrency(recommendation.price_range_low, recommendation.currency)}
                    </span>
                    <div className="flex-1 mx-3 h-1 bg-gray-700 rounded-full relative">
                      <div
                        className="absolute h-3 w-3 bg-emerald-500 rounded-full top-1/2 -translate-y-1/2"
                        // Kept on the bar: a price outside its range put the dot past an end.
                        style={{ left: `${marketRangePosition(recommendation)}%` }}
                      />
                    </div>
                    <span className="text-gray-300">
                      {formatCurrency(recommendation.price_range_high, recommendation.currency)}
                    </span>
                  </div>
                </div>

                {/* Reasoning */}
                <div className="mb-4">
                  <p className="text-xs text-gray-400 mb-1">Reasoning</p>
                  <p className="text-sm text-gray-300 leading-relaxed">
                    {recommendation.reasoning}
                  </p>
                </div>

                {/* Key Factors */}
                {recommendation.key_factors.length > 0 && (
                  <div>
                    <p className="text-xs text-gray-400 mb-2">Key Factors</p>
                    <div className="flex flex-wrap gap-2">
                      {recommendation.key_factors.map((factor, i) => (
                        <span
                          key={i}
                          className="rounded-full bg-gray-800 px-3 py-1 text-xs text-gray-300"
                        >
                          {factor}
                        </span>
                      ))}
                    </div>
                  </div>
                )}

                {/* Sources count */}
                {recommendation.sources_used > 0 && (
                  <p className="text-xs text-gray-500 mt-4 text-center">
                    Based on {recommendation.sources_used} live web sources via You.com
                  </p>
                )}
              </div>
            )}

            {/* Empty State */}
            {status === "idle" && (
              <div className="rounded-xl border border-gray-800 bg-gray-900/30 p-8 text-center">
                <h3 className="font-medium text-gray-400 mb-2">Ready to Analyze</h3>
                <p className="text-sm text-gray-500">
                  Enter a product name to get AI-powered market intelligence
                  with live web data and pricing recommendations.
                </p>
              </div>
            )}
          </div>
        </div>

        {/* Footer */}
        <div className="mt-12 text-center text-sm text-gray-500">
          <p>
            GetActualPrice.com | DeveloperWeek 2026 • You.com Challenge Track
          </p>
        </div>
      </main>
    </div>
  );
}

