// frontend/components/features/pricing/autonomous/agents.ts

/**
 * How the autonomous pipeline's agents are named and coloured, on both pipeline pages (the demo
 * page and the dashboard's).
 *
 * The labels say what the pipeline does. Its last step is a simulated on-chain write: nothing is
 * sent to a chain and no store price is changed (backend
 * services/ai_trend_analysis/autonomous_orchestrator.py). The pages' own lists called it
 * "On-Chain Execution" and "BNB Chain smart contract write".
 */

/** The page a component is drawn on: the demo page is dark, the dashboard page light. */
export type PipelineVariant = 'demo' | 'dashboard';

/** The `agent` of a stream event: an agent, the simulated write, the end of the run, or a failure. */
export type PipelineAgent = 'scout' | 'analyst' | 'strategist' | 'execution' | 'pipeline' | 'error';

/** The Strategist's decision (the `action` of its "complete" event). */
export type DecisionAction = 'execute' | 'hold' | 'escalate';

export interface AgentInfo {
  icon: string;
  label: string;
  description: string;
  /** The agent's Gemini thinking level; "n/a" for a step that asks no model. */
  thinkingLevel: string;
}

/** Text colour, background and border: Tailwind classes. */
export interface AgentStyle {
  color: string;
  bg: string;
  border: string;
}

export interface AgentDisplay extends AgentInfo, AgentStyle {}

/**
 * When a run happens, and who decides when the agents are unsure. Nothing runs the pipeline on a
 * schedule (backend workers/celery_app.py has no entry for it), and an unsure decision is
 * escalated: the pages said "24/7 on a schedule" and "zero human intervention".
 */
export const RUN_NOTICE = 'A run starts when you start it, and escalates to a human when unsure';

/** The write the pipeline ends in, in full; SIMULATED_WRITE_SHORT where space is short. */
export const SIMULATED_WRITE = 'Simulated on-chain write (no store price is changed)';
export const SIMULATED_WRITE_SHORT = 'Simulated write';

const AGENT_INFO: Record<PipelineAgent, AgentInfo> = {
  scout: {
    icon: '🔍',
    label: 'Scout Agent',
    description: 'Market surveillance & signal detection',
    thinkingLevel: 'minimal',
  },
  analyst: {
    icon: '📊',
    label: 'Analyst Agent',
    description: 'Sentiment analysis & risk assessment',
    thinkingLevel: 'medium',
  },
  strategist: {
    icon: '💰',
    label: 'Strategist Agent',
    description: 'Price optimization & simulated write',
    thinkingLevel: 'high',
  },
  execution: {
    icon: '⛓️',
    label: SIMULATED_WRITE_SHORT,
    description: SIMULATED_WRITE,
    thinkingLevel: 'n/a',
  },
  pipeline: {
    icon: '✅',
    label: 'Pipeline',
    description: 'Complete',
    thinkingLevel: 'n/a',
  },
  error: {
    icon: '❌',
    label: 'Error',
    description: 'Pipeline error',
    thinkingLevel: 'n/a',
  },
};

const AGENT_STYLES: Record<PipelineVariant, Record<PipelineAgent, AgentStyle>> = {
  demo: {
    scout: { color: 'text-blue-400', bg: 'bg-blue-950/40', border: 'border-blue-800/50' },
    analyst: { color: 'text-amber-400', bg: 'bg-amber-950/40', border: 'border-amber-800/50' },
    strategist: { color: 'text-emerald-400', bg: 'bg-emerald-950/40', border: 'border-emerald-800/50' },
    execution: { color: 'text-purple-400', bg: 'bg-purple-950/40', border: 'border-purple-800/50' },
    pipeline: { color: 'text-green-400', bg: 'bg-green-950/40', border: 'border-green-800/50' },
    error: { color: 'text-red-400', bg: 'bg-red-950/40', border: 'border-red-800/50' },
  },
  dashboard: {
    scout: { color: 'text-blue-500', bg: 'bg-blue-500/5', border: 'border-blue-500/30' },
    analyst: { color: 'text-amber-500', bg: 'bg-amber-500/5', border: 'border-amber-500/30' },
    strategist: { color: 'text-emerald-500', bg: 'bg-emerald-500/5', border: 'border-emerald-500/30' },
    execution: { color: 'text-purple-500', bg: 'bg-purple-500/5', border: 'border-purple-500/30' },
    pipeline: { color: 'text-emerald-500', bg: 'bg-emerald-500/5', border: 'border-emerald-500/30' },
    error: { color: 'text-destructive', bg: 'bg-destructive/5', border: 'border-destructive/30' },
  },
};

/**
 * The look of a decision escalated to a human: a warning. Orange, so that it reads as neither
 * the Strategist's own success green nor the Analyst's amber.
 */
export const ESCALATED_STYLES: Record<PipelineVariant, AgentStyle> = {
  demo: { color: 'text-orange-300', bg: 'bg-orange-950/40', border: 'border-orange-600/60' },
  dashboard: { color: 'text-orange-700', bg: 'bg-orange-500/5', border: 'border-orange-500/40' },
};

function isPipelineAgent(agent: string): agent is PipelineAgent {
  return Object.prototype.hasOwnProperty.call(AGENT_INFO, agent);
}

/**
 * How to show `agent` on a page. A name the pages do not know is shown as the "pipeline" step,
 * as both pages always did.
 */
export function agentDisplay(agent: string, variant: PipelineVariant): AgentDisplay {
  const known = isPipelineAgent(agent) ? agent : 'pipeline';
  return { ...AGENT_INFO[known], ...AGENT_STYLES[variant][known] };
}

/** The colours of a card for `decision`: the warning ones when it was escalated, else `own`. */
export function decisionStyle(decision: DecisionAction | null, variant: PipelineVariant, own: AgentStyle): AgentStyle {
  return decision === 'escalate' ? ESCALATED_STYLES[variant] : own;
}
