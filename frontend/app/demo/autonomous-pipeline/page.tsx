"use client";

import { useState, useRef, useEffect } from "react";
import {
  AgentEventCard,
  PipelineField,
  RUN_NOTICE,
  SIMULATED_WRITE,
  SIMULATED_WRITE_SHORT,
  agentDisplay,
} from "@/components/features/pricing/autonomous";
import {
  autonomousFormFrom,
  validateAutonomousInputs,
  type AutonomousInputForm,
} from "@/lib/domain/autonomous-inputs";
import { useAutonomousPipeline } from "@/lib/hooks/use-autonomous-pipeline";
import type { AutonomousPipelineConfig as PipelineConfig } from "@/types";

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

// How the agents and their events look is in components/features/pricing/autonomous,
// shared with the dashboard's pipeline page.

const DEFAULT_CONFIG: PipelineConfig = {
  product_id: "demo-product-001",
  current_price: 99.99,
  product_category: "electronics",
  cost_basis: 45.0,
  margin_floor_pct: 20.0,
};

// ---------------------------------------------------------------------------
// Pulsing Indicator Component
// ---------------------------------------------------------------------------

function PulsingDot({ active }: { active: boolean }) {
  if (!active) return null;
  return (
    <span className="relative flex h-3 w-3">
      <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-green-400 opacity-75" />
      <span className="relative inline-flex rounded-full h-3 w-3 bg-green-500" />
    </span>
  );
}

// ---------------------------------------------------------------------------
// Main Page Component
// ---------------------------------------------------------------------------

export default function AutonomousPipelinePage() {
  // The form holds each field's text as typed. A run starts only with values the backend
  // accepts (lib/domain/autonomous-inputs.ts): `config` is null while any field is invalid.
  const [form, setForm] = useState<AutonomousInputForm>(() => autonomousFormFrom(DEFAULT_CONFIG));
  const { config, errors } = validateAutonomousInputs(form);
  const setField = (field: keyof AutonomousInputForm) => (value: string) =>
    setForm((f) => ({ ...f, [field]: value }));
  // The stream authenticates like apiClient (cookie, embedded bearer, refresh on 401).
  const { events, status, elapsed, run, stop } = useAutonomousPipeline();
  const eventsEndRef = useRef<HTMLDivElement>(null);

  // Auto-scroll to latest event
  useEffect(() => {
    eventsEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [events]);

  return (
    <div className="min-h-screen bg-zinc-950 text-zinc-100">
      {/* Header */}
      <header className="border-b border-zinc-800 bg-zinc-950/80 backdrop-blur-sm sticky top-0 z-10">
        <div className="max-w-6xl mx-auto px-4 py-4 flex items-center justify-between">
          <div>
            <h1 className="text-xl font-bold flex items-center gap-2">
              <span className="text-2xl">🤖</span> ActualPrice — Autonomous Pipeline
            </h1>
            <p className="text-sm text-zinc-500 mt-1">
              VETROX AGENTIC 3.0 · Track 3: The Hand · Escalates to a human when unsure
            </p>
          </div>
          <div className="flex items-center gap-3">
            <PulsingDot active={status === "running"} />
            <span
              className={`text-sm font-mono px-3 py-1 rounded-full ${
                status === "idle"
                  ? "bg-zinc-800 text-zinc-400"
                  : status === "running"
                  ? "bg-green-900/50 text-green-400"
                  : status === "complete"
                  ? "bg-blue-900/50 text-blue-400"
                  : "bg-red-900/50 text-red-400"
              }`}
            >
              {status === "running" ? `${(elapsed / 1000).toFixed(1)}s` : status}
            </span>
          </div>
        </div>
      </header>

      <main className="max-w-6xl mx-auto px-4 py-6">
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
          {/* Left: Configuration Panel */}
          <div className="lg:col-span-1 space-y-4">
            <div className="rounded-lg border border-zinc-800 bg-zinc-900/50 p-4">
              <h2 className="font-semibold mb-4 flex items-center gap-2">
                <span>⚙️</span> Pipeline Configuration
              </h2>

              <div className="space-y-3">
                <PipelineField
                  id="demo-product-id"
                  label="Product ID"
                  type="text"
                  value={form.product_id}
                  onChange={setField("product_id")}
                  error={errors.product_id}
                  variant="demo"
                />
                <PipelineField
                  id="demo-current-price"
                  label="Current Price ($)"
                  step="0.01"
                  value={form.current_price}
                  onChange={setField("current_price")}
                  error={errors.current_price}
                  variant="demo"
                />
                <div>
                  <label className="text-xs text-zinc-500 block mb-1">Category</label>
                  <select
                    value={form.product_category}
                    onChange={(e) => setField("product_category")(e.target.value)}
                    className="w-full bg-zinc-800 border border-zinc-700 rounded px-3 py-2 text-sm"
                  >
                    <option value="electronics">Electronics</option>
                    <option value="fashion">Fashion</option>
                    <option value="home_goods">Home Goods</option>
                    <option value="software">Software / SaaS</option>
                    <option value="food_beverage">Food & Beverage</option>
                  </select>
                </div>
                <div className="grid grid-cols-2 gap-3">
                  <PipelineField
                    id="demo-cost-basis"
                    label="Cost Basis ($)"
                    step="0.01"
                    value={form.cost_basis}
                    onChange={setField("cost_basis")}
                    error={errors.cost_basis}
                    variant="demo"
                  />
                  <PipelineField
                    id="demo-margin-floor"
                    label="Margin Floor (%)"
                    step="0.5"
                    value={form.margin_floor_pct}
                    onChange={setField("margin_floor_pct")}
                    error={errors.margin_floor_pct}
                    variant="demo"
                  />
                </div>
              </div>

              <div className="mt-5 space-y-2">
                {status !== "running" ? (
                  <button
                    onClick={() => config && run(config)}
                    disabled={!config}
                    className="w-full bg-green-600 hover:bg-green-500 disabled:opacity-50 disabled:cursor-not-allowed disabled:hover:bg-green-600 text-white font-semibold py-3 px-4 rounded-lg transition-colors flex items-center justify-center gap-2"
                  >
                    <span>🚀</span> Run Autonomous Pipeline
                  </button>
                ) : (
                  <button
                    onClick={stop}
                    className="w-full bg-red-600 hover:bg-red-500 text-white font-semibold py-3 px-4 rounded-lg transition-colors flex items-center justify-center gap-2"
                  >
                    <span>⏹️</span> Stop Pipeline
                  </button>
                )}
              </div>
            </div>

            {/* Architecture Quick View */}
            <div className="rounded-lg border border-zinc-800 bg-zinc-900/50 p-4">
              <h3 className="text-sm font-semibold text-zinc-400 mb-3">Pipeline Architecture</h3>
              <div className="space-y-2 text-xs">
                {(["scout", "analyst", "strategist"] as const).map((agent, i) => {
                  const cfg = agentDisplay(agent, "demo");
                  const isActive =
                    status === "running" &&
                    events.length > 0 &&
                    events[events.length - 1]?.agent === agent;
                  return (
                    <div
                      key={agent}
                      className={`flex items-center gap-2 p-2 rounded ${
                        isActive ? cfg.bg + " " + cfg.border + " border" : "bg-zinc-800/30"
                      }`}
                    >
                      <span>{cfg.icon}</span>
                      <div className="flex-1">
                        <div className={`font-medium ${isActive ? cfg.color : "text-zinc-400"}`}>
                          {cfg.label}
                        </div>
                        <div className="text-zinc-600">{cfg.description}</div>
                      </div>
                      <div className="text-zinc-600">thinking: {cfg.thinkingLevel}</div>
                      {i < 2 && <span className="text-zinc-700 ml-1">→</span>}
                    </div>
                  );
                })}
                <div className="flex items-center gap-2 p-2 rounded bg-zinc-800/30">
                  <span>⛓️</span>
                  <div className="flex-1">
                    <div className="font-medium text-zinc-400">{SIMULATED_WRITE_SHORT}</div>
                    <div className="text-zinc-600">{SIMULATED_WRITE}</div>
                  </div>
                </div>
              </div>
            </div>
          </div>

          {/* Right: Agent Reasoning Stream */}
          <div className="lg:col-span-2">
            <div className="rounded-lg border border-zinc-800 bg-zinc-900/50 p-4 min-h-150 flex flex-col">
              <div className="flex items-center justify-between mb-4">
                <h2 className="font-semibold flex items-center gap-2">
                  <span>📡</span> Agent Reasoning Stream
                </h2>
                <span className="text-xs text-zinc-500">
                  {events.length} events · Real-time SSE
                </span>
              </div>

              {events.length === 0 && status === "idle" ? (
                <div className="flex-1 flex items-center justify-center text-zinc-600">
                  <div className="text-center">
                    <div className="text-4xl mb-3">🤖</div>
                    <p className="text-lg font-medium">
                      Ready to run
                    </p>
                    <p className="text-sm mt-1">
                      Click &quot;Run Autonomous Pipeline&quot; to trigger the agents.
                      <br />
                      {RUN_NOTICE}.
                    </p>
                  </div>
                </div>
              ) : (
                <div className="flex-1 overflow-y-auto space-y-3 pr-2">
                  {events.map((event, i) => (
                    <AgentEventCard key={`${event.agent}-${event.phase}-${i}`} event={event} variant="demo" />
                  ))}

                  {status === "running" && (
                    <div className="flex items-center gap-2 text-zinc-500 text-sm p-3">
                      <div className="animate-spin h-4 w-4 border-2 border-zinc-600 border-t-green-400 rounded-full" />
                      Agent reasoning in progress...
                    </div>
                  )}

                  <div ref={eventsEndRef} />
                </div>
              )}
            </div>
          </div>
        </div>
      </main>

      {/* Footer */}
      <footer className="border-t border-zinc-800 mt-12 py-6">
        <div className="max-w-6xl mx-auto px-4 flex items-center justify-between text-xs text-zinc-600">
          <span>ActualPrice — Autonomous Dynamic Pricing for the Decentralized Economy</span>
          <span>VETROX AGENTIC 3.0 · Track 3: The Hand · Powered by Gemini</span>
        </div>
      </footer>
    </div>
  );
}
