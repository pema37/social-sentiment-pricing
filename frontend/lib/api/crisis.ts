// frontend/lib/api/crisis.ts

/**
 * Crisis detector API.
 *
 * GET /api/v1/crisis/analyze/stream answers a server-sent event stream. Since 2026-12-15 it
 * requires sign-in, counts against the signed-in user's AI budget (429 when it is spent) and
 * takes a product name of at most 255 characters.
 *
 * It is read with readEventStream, which authenticates like apiClient (session cookies, the
 * bearer token in Shopify embedded mode, one refresh and retry on 401) and rejects when the
 * request fails. Both crisis pages read it with a fetch() of their own before, which did not
 * look at the status: a refused request left the page empty, with the reason only in the
 * console. The demo page sent no credentials at all.
 *
 * Since 2026-12-21 (BUG-544) the dashboard names one of the merchant's products by its id, and
 * the server analyses that product's stored sentiment; it analysed made-up data for any product
 * before. When the product has too few mentions it answers a notice instead of an analysis. The
 * demo page still names a product by its name and gets made-up data.
 */

import { readEventStream } from './event-stream';

export const CRISIS_STREAM = '/api/v1/crisis/analyze/stream';

/** What the page shows when the server reports a failure without a text. */
export const CRISIS_ANALYSIS_FAILED = 'The analysis failed.';

/** The stream ended before the analysis said it was done (a dropped connection, a proxy timeout). */
export const CRISIS_ENDED_EARLY = 'The analysis stopped before it finished. Please try again.';

/** The three agents of the analysis, in the order they run. */
export const CRISIS_STREAM_AGENTS = ['monitor', 'investigator', 'response'] as const;

export type CrisisStreamAgent = (typeof CRISIS_STREAM_AGENTS)[number];

export type CrisisAnalysisRequest =
  /** One of the merchant's products (its id), analysed on its stored sentiment: the dashboard. */
  | { productId: string }
  /** A product's name, analysed on made-up data, and the route's `simulate_crisis`: the demo. */
  | { product: string; simulateCrisis: boolean };

/** One event of the analysis stream. */
export type CrisisStreamEvent =
  | { type: 'message'; agent: CrisisStreamAgent; content: string; thoughtType?: string }
  /** Why there is no analysis (too few mentions): no model was asked. */
  | { type: 'notice'; message: string }
  | { type: 'error'; message: string }
  | { type: 'done' };

export interface CrisisStreamOptions {
  /** Stops the analysis. */
  signal?: AbortSignal;
  /** Called for each event, in order. */
  onEvent: (event: CrisisStreamEvent) => void;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isCrisisAgent(value: unknown): value is CrisisStreamAgent {
  return typeof value === 'string' && (CRISIS_STREAM_AGENTS as readonly string[]).includes(value);
}

/**
 * An event's JSON data as an event of the analysis, or null when it is not one (it is then
 * skipped): not JSON, an agent the pages do not know, or a message without a text.
 */
export function parseCrisisEvent(data: string): CrisisStreamEvent | null {
  let value: unknown;
  try {
    value = JSON.parse(data);
  } catch {
    return null;
  }
  if (!isRecord(value)) return null;

  if (value.done === true) return { type: 'done' };
  if (value.error !== undefined && value.error !== null && value.error !== false) {
    const message = typeof value.error === 'string' ? value.error.trim() : '';
    return { type: 'error', message: message || CRISIS_ANALYSIS_FAILED };
  }
  if (typeof value.notice === 'string' && value.notice.trim()) {
    return { type: 'notice', message: value.notice.trim() };
  }
  if (!isCrisisAgent(value.agent) || typeof value.content !== 'string' || value.content === '') return null;

  return {
    type: 'message',
    agent: value.agent,
    content: value.content,
    thoughtType: typeof value.thought_type === 'string' && value.thought_type ? value.thought_type : undefined,
  };
}

export const crisisApi = {
  /**
   * Run the analysis of a product and pass each event of its stream to `onEvent` as it
   * arrives. Resolves when the server ends the stream; rejects with ApiError when the request
   * fails (not signed in, the AI budget spent, the connection lost), and with the abort
   * reason when `signal` aborts.
   */
  streamAnalysis: async (request: CrisisAnalysisRequest, { signal, onEvent }: CrisisStreamOptions): Promise<void> => {
    await readEventStream(CRISIS_STREAM, {
      params:
        'productId' in request
          ? { product_id: request.productId }
          : { product: request.product, simulate_crisis: request.simulateCrisis },
      signal,
      onEvent: ({ data }) => {
        const event = parseCrisisEvent(data);
        if (event) onEvent(event);
      },
    });
  },
};
