// frontend/components/features/pricing/autonomous/agent-event.ts

/**
 * What an event of the pipeline stream shows on its card. Pure functions.
 *
 * An agent's "complete" event carries its findings as JSON text in `content` (shown as a list
 * of fields) and `data: { simulated_inputs: boolean }`: whether the run rests on simulated demo
 * data so far. When it does, the backend repeats the flag inside the content ("simulated_inputs":
 * true), which a card that lists every field shows as a raw "simulated inputs: true" row. The flag
 * is read here from either place and left out of the fields: the card shows a badge for it.
 */

import type { AutonomousAgentEvent } from '@/types';
import type { DecisionAction } from './agents';

/** One field of an event's content, as listed on its card. */
export interface AgentEventField {
  key: string;
  /** The key with spaces for underscores. */
  label: string;
  value: string;
}

export interface AgentEventView {
  /** The content's fields; null when the content is plain text, shown as it is. */
  fields: AgentEventField[] | null;
  /** The run rested on simulated demo data when this event was sent. */
  simulated: boolean;
  /** The Strategist's decision, on the event that states it (its "complete" event); null on any other. */
  decision: DecisionAction | null;
}

const SIMULATED_FLAG = 'simulated_inputs';
const DECISIONS: readonly string[] = ['execute', 'hold', 'escalate'];

/** The content as an object of fields, or null when it is not JSON for one (plain text, a list, a number). */
function contentFields(content: string): Record<string, unknown> | null {
  let parsed: unknown;
  try {
    parsed = JSON.parse(content);
  } catch {
    return null;
  }
  return typeof parsed === 'object' && parsed !== null && !Array.isArray(parsed)
    ? (parsed as Record<string, unknown>)
    : null;
}

function isDecision(value: unknown): value is DecisionAction {
  return typeof value === 'string' && DECISIONS.includes(value);
}

function fieldText(value: unknown): string {
  return typeof value === 'object' && value !== null ? JSON.stringify(value) : String(value);
}

/** What `event`'s card shows: its fields, the simulated-data flag, and the Strategist's decision. */
export function viewAgentEvent(event: AutonomousAgentEvent): AgentEventView {
  const content = contentFields(event.content);
  const action = content?.action;

  return {
    fields:
      content &&
      Object.entries(content)
        .filter(([key]) => key !== SIMULATED_FLAG)
        .map(([key, value]) => ({ key, label: key.replace(/_/g, ' '), value: fieldText(value) })),
    simulated: event.data?.[SIMULATED_FLAG] === true || content?.[SIMULATED_FLAG] === true,
    decision: event.agent === 'strategist' && isDecision(action) ? action : null,
  };
}
