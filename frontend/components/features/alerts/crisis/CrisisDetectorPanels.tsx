"use client";

// frontend/components/features/alerts/crisis/CrisisDetectorPanels.tsx
//
// The Crisis Detector page's panels: header, failure, notice, the three agents and the
// analysis stream. The run itself is useCrisisDetector (lib/hooks/use-crisis-detector.ts).

import { ShieldAlert } from "lucide-react";
import type { CrisisAgentOutput } from "@/lib/hooks/use-crisis-detector";
import { CRISIS_AGENTS, THOUGHT_LABELS } from "./constants";
import type { CrisisAgent } from "./types";

export function CrisisDetectorHeader() {
  return (
    <div className="flex items-center gap-3">
      <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-destructive/10">
        <ShieldAlert className="h-5 w-5 text-destructive" />
      </div>
      <div>
        <h1 className="text-2xl font-bold">Crisis Detector</h1>
        <p className="text-sm text-muted-foreground">AI-powered sentiment crisis monitoring for your products</p>
      </div>
    </div>
  );
}

/** Why the last run failed: a refused request, a failure the stream reported, or a stream cut short. */
export function CrisisDetectorError({ message }: { message: string | null }) {
  if (!message) return null;
  return (
    <div role="alert" className="rounded-lg border border-destructive/50 bg-destructive/10 px-4 py-3 text-sm text-destructive">
      {message}
    </div>
  );
}

/** Why the last run gave no analysis (too few mentions), as the server words it. Not a failure. */
export function CrisisDetectorNotice({ message }: { message: string | null }) {
  if (!message) return null;
  return (
    <div role="status" className="rounded-lg border bg-muted/30 px-4 py-3 text-sm text-muted-foreground">
      {message}
    </div>
  );
}

export function CrisisAgentCards({ activeAgent }: { activeAgent: CrisisAgent | null }) {
  return (
    <div className="grid grid-cols-3 gap-4">
      {(Object.keys(CRISIS_AGENTS) as CrisisAgent[]).map((key) => {
        const agent = CRISIS_AGENTS[key];
        const isActive = activeAgent === key;
        return (
          <div
            key={key}
            className={`p-4 rounded-lg border-2 transition-all ${
              isActive ? `${agent.borderActive} ${agent.bgActive}` : "border-border bg-card"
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
  );
}

export function CrisisAnalysisStream({ outputs }: { outputs: CrisisAgentOutput[] }) {
  return (
    <div className="rounded-lg border bg-card p-6 min-h-48">
      <h2 className="text-base font-semibold mb-4">Analysis Stream</h2>
      {outputs.length === 0 ? (
        <p className="text-sm text-muted-foreground">Select a product and run analysis to see agent thinking...</p>
      ) : (
        <div className="space-y-2 font-mono text-sm max-h-96 overflow-y-auto">
          {outputs.map((output, index) => {
            const agentInfo = CRISIS_AGENTS[output.agent];
            const thought = output.thoughtType ? THOUGHT_LABELS[output.thoughtType] : null;
            return (
              <div key={index} className="flex gap-2">
                <span className={`${agentInfo?.labelColor || "text-muted-foreground"} font-semibold shrink-0`}>
                  [{agentInfo?.name.split(" ")[0] || output.agent}]
                </span>
                {thought && <span className={`${thought.color} shrink-0`}>[{thought.label}]</span>}
                <span className="text-muted-foreground">{output.content}</span>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
