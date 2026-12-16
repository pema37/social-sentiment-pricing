// Autonomous pricing pipeline types
// Source: backend services/ai_trend_analysis/autonomous_orchestrator.py (AgentStreamEvent)
// and api/v1/routes/autonomous_pipeline.py (GET /api/v1/autonomous/stream/{product_id}).
// The stream is text/event-stream, so these are not in api-generated.ts.

/**
 * One event of the pipeline stream: an agent's step (scout, analyst, strategist,
 * execution), the end of the run (agent "pipeline", is_complete) or a failure (agent "error").
 */
export interface AutonomousAgentEvent {
  agent: string;
  phase: string;
  content: string;
  timestamp: string;
  is_complete: boolean;
  data?: Record<string, unknown> | null;
}

/** What the pipeline runs on: the query of GET /api/v1/autonomous/stream/{product_id}. */
export interface AutonomousPipelineConfig {
  product_id: string;
  current_price: number;
  product_category: string;
  cost_basis: number;
  margin_floor_pct: number;
}

export type AutonomousPipelineStatus = 'idle' | 'running' | 'complete' | 'error';
