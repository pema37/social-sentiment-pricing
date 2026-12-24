// Autonomous pipeline components: shared by the demo page (app/demo/autonomous-pipeline) and
// the dashboard page (app/(dashboard)/pricing/autonomous). Pass variant="demo" on the dark demo
// page; the default, "dashboard", is the dashboard page's look.

export { AgentEventCard } from './AgentEventCard';
export { EscalatedBadge } from './EscalatedBadge';
export { PipelineField, PipelineFieldError, PipelineSelect } from './PipelineField';
export { SimulatedDataBadge } from './SimulatedDataBadge';
export { viewAgentEvent, type AgentEventField, type AgentEventView } from './agent-event';
export {
  ESCALATED_STYLES,
  RUN_NOTICE,
  SIMULATED_WRITE,
  SIMULATED_WRITE_SHORT,
  agentDisplay,
  decisionStyle,
  type AgentDisplay,
  type AgentInfo,
  type AgentStyle,
  type DecisionAction,
  type PipelineAgent,
  type PipelineVariant,
} from './agents';
