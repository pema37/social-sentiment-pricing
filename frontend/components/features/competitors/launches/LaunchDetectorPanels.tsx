// frontend/components/features/competitors/launches/LaunchDetectorPanels.tsx

/**
 * The read-only parts of the Launch Detector page: its header, the note on what is analysed, the
 * sample-data note of a simulated run, the error of the last run, the agent cards, the threat
 * level and the analysis stream.
 */

import { Rocket } from "lucide-react";
import type { LaunchStreamAgent, LaunchThreatLevel } from "@/lib/api/launch";
import {
  LAUNCH_SAMPLE_DATA_NOTE,
  LAUNCH_SAMPLE_DATA_TITLE,
  LAUNCH_SOURCES_NOTE,
  LAUNCH_SOURCES_TITLE,
  launchThreatLabel,
} from "@/lib/domain/launch-detector";
import type { LaunchAgentOutput } from "@/lib/hooks/use-launch-detector";
import { LAUNCH_AGENTS, THOUGHT_LABELS, THREAT_STYLES } from "./constants";

export function LaunchDetectorHeader() {
  return (
    <div className="flex items-center gap-3">
      <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-primary/10">
        <Rocket className="h-5 w-5 text-primary" aria-hidden="true" />
      </div>
      <div>
        <h1 className="text-2xl font-bold">Launch Detector</h1>
        <p className="text-sm text-muted-foreground">AI-powered competitor product launch detection</p>
      </div>
    </div>
  );
}

/** Says, before any run, what an analysis reads. */
export function LaunchSourcesNotice() {
  return (
    <aside aria-label={LAUNCH_SOURCES_TITLE} className="rounded-lg border bg-muted/30 px-4 py-3 text-sm">
      <p className="font-semibold">{LAUNCH_SOURCES_TITLE}</p>
      <p className="mt-1 text-muted-foreground">{LAUNCH_SOURCES_NOTE}</p>
    </aside>
  );
}

/** With the results of a simulated run: the posts analysed are examples, not the merchant's competitors. */
export function LaunchSampleDataNotice({ isSimulated }: { isSimulated: boolean }) {
  if (!isSimulated) return null;
  return (
    <aside
      aria-label={LAUNCH_SAMPLE_DATA_TITLE}
      className="rounded-lg border border-amber-500/50 bg-amber-500/10 px-4 py-3 text-sm"
    >
      <p className="font-semibold text-amber-700 dark:text-amber-400">{LAUNCH_SAMPLE_DATA_TITLE}</p>
      <p className="mt-1 text-muted-foreground">{LAUNCH_SAMPLE_DATA_NOTE}</p>
    </aside>
  );
}

export function LaunchDetectorError({ message }: { message: string | null }) {
  if (!message) return null;
  return (
    <div
      role="alert"
      className="rounded-lg border border-destructive/50 bg-destructive/10 px-4 py-3 text-sm text-destructive"
    >
      {message}
    </div>
  );
}

export function LaunchAgentCards({ activeAgent }: { activeAgent: LaunchStreamAgent | null }) {
  return (
    <div className="grid grid-cols-3 gap-4">
      {Object.entries(LAUNCH_AGENTS).map(([key, agent]) => {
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
                  <span className="sr-only">Working</span>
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

interface LaunchThreatBadgeProps {
  level: LaunchThreatLevel | null;
  isSimulated: boolean;
  isUnconfirmed: boolean;
}

export function LaunchThreatBadge({ level, isSimulated, isUnconfirmed }: LaunchThreatBadgeProps) {
  if (!level) return null;
  const style = THREAT_STYLES[level] ?? THREAT_STYLES.medium;
  return (
    <div className={`p-4 rounded-lg border ${style.bg} ${style.border}`}>
      <span className="text-sm text-muted-foreground">{launchThreatLabel({ isSimulated, isUnconfirmed })}</span>
      <span className={`font-bold ${style.text} uppercase`}>{level}</span>
    </div>
  );
}

export function LaunchAnalysisStream({ outputs, isSimulated }: { outputs: LaunchAgentOutput[]; isSimulated: boolean }) {
  return (
    <div className="rounded-lg border bg-card p-6 min-h-48">
      <h2 className="text-base font-semibold mb-4">
        Analysis Stream
        {isSimulated && (
          <span className="ml-3 rounded border border-amber-500/50 px-2 py-0.5 text-xs font-medium text-amber-700 dark:text-amber-400">
            {LAUNCH_SAMPLE_DATA_TITLE}
          </span>
        )}
      </h2>
      {outputs.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          Select a competitor and product, then run analysis to detect launches...
        </p>
      ) : (
        <div className="space-y-2 font-mono text-sm max-h-96 overflow-y-auto">
          {outputs.map((o, i) => {
            const agentInfo = LAUNCH_AGENTS[o.agent];
            const thought = o.thoughtType ? THOUGHT_LABELS[o.thoughtType] : null;
            return (
              <div key={i} className="flex gap-2">
                <span className={`${agentInfo?.labelColor || "text-muted-foreground"} font-semibold shrink-0`}>
                  [{agentInfo?.name.split(" ")[0] || o.agent}]
                </span>
                {thought && <span className={`${thought.color} shrink-0`}>[{thought.label}]</span>}
                <span className="text-muted-foreground">{o.content}</span>
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}
