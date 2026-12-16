// frontend/lib/api/autonomous.ts

/**
 * Autonomous pricing pipeline API.
 *
 * GET /api/v1/autonomous/stream/{product_id} requires sign-in and answers a server-sent
 * event stream. It is read with readEventStream, which authenticates like apiClient (session
 * cookies, the bearer token in Shopify embedded mode, one refresh and retry on 401). Until
 * 2026-12-10 both pipeline pages read it with an EventSource, which sends cookies only: the
 * embedded app could not run the pipeline at all, and once the 60-minute access cookie had
 * expired every run failed with a 401 until some other request refreshed the session.
 */

import { readEventStream } from './event-stream';
import type { AutonomousAgentEvent, AutonomousPipelineConfig } from '@/types';

function isAgentEvent(value: unknown): value is AutonomousAgentEvent {
  if (typeof value !== 'object' || value === null) return false;
  const event = value as Record<string, unknown>;
  return typeof event.agent === 'string' && typeof event.content === 'string';
}

/** An event's JSON data, or null when it is not an agent event (it is then skipped). */
function parseAgentEvent(data: string): AutonomousAgentEvent | null {
  try {
    const value: unknown = JSON.parse(data);
    return isAgentEvent(value) ? value : null;
  } catch {
    return null;
  }
}

export const autonomousApi = {
  /**
   * Run the pipeline on a product and pass each agent event to `onEvent` as it arrives.
   * Resolves when the server ends the stream; rejects with ApiError when the request fails,
   * and with the abort reason when `signal` aborts.
   */
  streamPipeline: (
    config: AutonomousPipelineConfig,
    options: { signal?: AbortSignal; onEvent: (event: AutonomousAgentEvent) => void }
  ) =>
    readEventStream(`/api/v1/autonomous/stream/${encodeURIComponent(config.product_id)}`, {
      params: {
        current_price: config.current_price,
        product_category: config.product_category,
        cost_basis: config.cost_basis,
        margin_floor_pct: config.margin_floor_pct,
      },
      signal: options.signal,
      onEvent: (message) => {
        const event = parseAgentEvent(message.data);
        if (event) options.onEvent(event);
      },
    }),
};
