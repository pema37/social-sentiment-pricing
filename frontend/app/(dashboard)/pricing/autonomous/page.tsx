"use client";

import { useState, useRef, useEffect } from "react";
import { Bot } from "lucide-react";
import {
  AgentEventCard,
  PipelineField,
  PipelineSelect,
  RUN_NOTICE,
  SIMULATED_WRITE,
  SIMULATED_WRITE_SHORT,
  agentDisplay,
} from "@/components/features/pricing/autonomous";
import {
  autonomousCategoryOptions,
  autonomousFormFrom,
  fillFromProduct,
  validateAutonomousInputs,
  type AutonomousInputForm,
} from "@/lib/domain/autonomous-inputs";
import { ProductSelect } from "@/components/ui/ProductSelect";
import { useAutonomousPipeline } from "@/lib/hooks/use-autonomous-pipeline";
import type { AutonomousPipelineConfig as PipelineConfig, Product } from "@/types";

const DEFAULT_CONFIG: PipelineConfig = {
  product_id: "",
  current_price: 99.99,
  product_category: "electronics",
  cost_basis: 45.0,
  margin_floor_pct: 20.0,
};

function PulsingDot({ active }: { active: boolean }) {
  if (!active) return null;
  return (
    <span className="relative flex h-3 w-3">
      <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-emerald-400 opacity-75" />
      <span className="relative inline-flex rounded-full h-3 w-3 bg-emerald-500" />
    </span>
  );
}

export default function AutonomousPipelinePage() {
  // The form holds each field's text. A run starts only with values the backend accepts
  // (lib/domain/autonomous-inputs.ts): `config` is null while any field is invalid.
  const [form, setForm] = useState<AutonomousInputForm>(() => autonomousFormFrom(DEFAULT_CONFIG));
  const { config, errors } = validateAutonomousInputs(form);
  const setField = (field: keyof AutonomousInputForm) => (value: string) =>
    setForm((f) => ({ ...f, [field]: value }));
  // The stream authenticates like apiClient (cookie, embedded bearer, refresh on 401).
  const { events, status, elapsed, run, stop } = useAutonomousPipeline();
  const eventsEndRef = useRef<HTMLDivElement>(null);

  const [product, setProduct] = useState<Product | null>(null);

  // When a product is selected from dropdown, auto-fill price and category
  const handleProductSelect = (selected: Product | null) => {
    setProduct(selected);
    setForm((f) => (selected ? fillFromProduct(f, selected) : { ...f, product_id: "" }));
  };

  useEffect(() => {
    eventsEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [events]);

  return (
    <div className="space-y-6">
      {/* Page Header */}
      <div className="flex items-center justify-between">
        <div className="flex items-center gap-3">
          <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-primary/10">
            <Bot className="h-5 w-5 text-primary" />
          </div>
          <div>
            <h1 className="text-2xl font-bold">Autonomous Pipeline</h1>
            <p className="text-sm text-muted-foreground">{RUN_NOTICE}</p>
          </div>
        </div>
        <div className="flex items-center gap-3">
          <PulsingDot active={status === "running"} />
          <span
            className={`text-sm font-mono px-3 py-1 rounded-full border ${
              status === "idle"
                ? "bg-muted text-muted-foreground border-border"
                : status === "running"
                ? "bg-emerald-500/10 text-emerald-600 border-emerald-500/30"
                : status === "complete"
                ? "bg-blue-500/10 text-blue-600 border-blue-500/30"
                : "bg-destructive/10 text-destructive border-destructive/30"
            }`}
          >
            {status === "running" ? `${(elapsed / 1000).toFixed(1)}s` : status}
          </span>
        </div>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        {/* Left: Configuration */}
        <div className="lg:col-span-1 space-y-4">
          <div className="rounded-lg border bg-card p-4">
            <h2 className="font-semibold mb-4 text-sm">⚙️ Pipeline Configuration</h2>
            <div className="space-y-3">

              {/* Product Dropdown — replaces free-text product_id */}
              <div>
                <label htmlFor="pipeline-product" className="text-xs text-muted-foreground block mb-1">
                  Select Product
                </label>
                <ProductSelect
                  id="pipeline-product"
                  onSelect={handleProductSelect}
                  disabled={status === "running"}
                  className="w-full rounded-lg border bg-background px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring disabled:opacity-50"
                />
                {form.product_id && (
                  <p className="mt-1 text-xs text-muted-foreground font-mono truncate">
                    ID: {form.product_id}
                  </p>
                )}
              </div>

              <PipelineField
                id="pipeline-current-price"
                label="Current Price ($)"
                step="0.01"
                value={form.current_price}
                onChange={setField("current_price")}
                error={errors.current_price}
              />
              <PipelineSelect
                id="pipeline-category"
                label="Category"
                value={form.product_category}
                onChange={setField("product_category")}
                options={autonomousCategoryOptions(form.product_category, product?.category)}
                error={errors.product_category}
              />
              <div className="grid grid-cols-2 gap-3">
                <PipelineField
                  id="pipeline-cost-basis"
                  label="Cost Basis ($)"
                  step="0.01"
                  value={form.cost_basis}
                  onChange={setField("cost_basis")}
                  error={errors.cost_basis}
                />
                <PipelineField
                  id="pipeline-margin-floor"
                  label="Margin Floor (%)"
                  step="0.5"
                  value={form.margin_floor_pct}
                  onChange={setField("margin_floor_pct")}
                  error={errors.margin_floor_pct}
                />
              </div>
            </div>

            <div className="mt-5">
              {status !== "running" ? (
                <button
                  onClick={() => config && run(config)}
                  disabled={!config}
                  className="w-full bg-primary hover:bg-blue-700 text-primary-foreground font-semibold py-3 px-4 rounded-lg transition-colors flex items-center justify-center gap-2 text-sm disabled:opacity-50 disabled:cursor-not-allowed"
                >
                  🚀 Run Autonomous Pipeline
                </button>
              ) : (
                <button
                  onClick={stop}
                  className="w-full bg-destructive hover:bg-destructive/90 text-destructive-foreground font-semibold py-3 px-4 rounded-lg transition-colors flex items-center justify-center gap-2 text-sm"
                >
                  ⏹️ Stop Pipeline
                </button>
              )}
            </div>
          </div>

          {/* Architecture */}
          <div className="rounded-lg border bg-card p-4">
            <h3 className="text-sm font-semibold text-muted-foreground mb-3">
              Pipeline Architecture
            </h3>
            <div className="space-y-2 text-xs">
              {(["scout", "analyst", "strategist"] as const).map((agent) => {
                const cfg = agentDisplay(agent, "dashboard");
                const isActive =
                  status === "running" &&
                  events.length > 0 &&
                  events[events.length - 1]?.agent === agent;
                return (
                  <div
                    key={agent}
                    className={`flex items-center gap-2 p-2 rounded border ${
                      isActive
                        ? `${cfg.bg} ${cfg.border}`
                        : "bg-muted/30 border-transparent"
                    }`}
                  >
                    <span>{cfg.icon}</span>
                    <div className="flex-1">
                      <div
                        className={`font-medium ${
                          isActive ? cfg.color : "text-muted-foreground"
                        }`}
                      >
                        {cfg.label}
                      </div>
                      <div className="text-muted-foreground">{cfg.description}</div>
                    </div>
                    <div className="text-muted-foreground">{cfg.thinkingLevel}</div>
                  </div>
                );
              })}
              <div className="flex items-center gap-2 p-2 rounded bg-muted/30 border border-transparent">
                <span>⛓️</span>
                <div className="flex-1">
                  <div className="font-medium text-muted-foreground">{SIMULATED_WRITE_SHORT}</div>
                  <div className="text-muted-foreground">{SIMULATED_WRITE}</div>
                </div>
              </div>
            </div>
          </div>
        </div>

        {/* Right: Agent Stream */}
        <div className="lg:col-span-2">
          <div className="rounded-lg border bg-card p-4 min-h-96 flex flex-col">
            <div className="flex items-center justify-between mb-4">
              <h2 className="font-semibold text-sm flex items-center gap-2">
                📡 Agent Reasoning Stream
              </h2>
              <span className="text-xs text-muted-foreground">
                {events.length} events · Real-time SSE
              </span>
            </div>

            {events.length === 0 && status === "idle" ? (
              <div className="flex-1 flex items-center justify-center text-muted-foreground">
                <div className="text-center">
                  <div className="text-4xl mb-3">🤖</div>
                  <p className="text-base font-medium">Ready to run</p>
                  <p className="text-sm mt-1 text-muted-foreground">
                    Select a product and click &quot;Run Autonomous Pipeline&quot; to trigger
                    the agents.
                  </p>
                </div>
              </div>
            ) : (
              <div className="flex-1 overflow-y-auto space-y-3 pr-2 max-h-150">
                {events.map((event, i) => (
                  <AgentEventCard key={`${event.agent}-${event.phase}-${i}`} event={event} />
                ))}

                {status === "running" && (
                  <div className="flex items-center gap-2 text-muted-foreground text-sm p-3">
                    <div className="animate-spin h-4 w-4 border-2 border-muted border-t-primary rounded-full" />
                    Agent reasoning in progress...
                  </div>
                )}
                <div ref={eventsEndRef} />
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );
}


