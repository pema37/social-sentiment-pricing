// frontend/lib/api/launch.ts

/**
 * Launch detector API.
 *
 * POST /api/v1/launch/analyze/stream answers a server-sent event stream: what is read (Reddit
 * posts that name the competitor; made-up posts with `simulateLaunch`, BUG-545), then the
 * messages of the three launch agents, ended by {"done": true} or {"error": "..."}. The route requires
 * sign-in. Since 2026-12-15 it also counts against the signed-in user's AI budget (429 when
 * it is spent), takes names of 1 to LAUNCH_NAME_MAX_LENGTH characters (422 otherwise) and
 * checks the screenshot before the stream starts: 400 when it is not an image or is larger
 * than LAUNCH_IMAGE_MAX_BYTES.
 *
 * It is read with readEventStream, which authenticates like apiClient (session cookies, the
 * bearer token the client holds, one refresh and retry on 401) and rejects when the request
 * fails. This module reads no cookie and no token of its own.
 *
 * The request is always the POST, with or without a screenshot: the route's GET variant
 * takes the same names and runs the same analysis.
 */

import { readEventStream } from './event-stream';

export const LAUNCH_STREAM = '/api/v1/launch/analyze/stream';

/** What a page shows when the server reports a failure without a text. */
export const LAUNCH_ANALYSIS_FAILED = 'The analysis failed.';

/** The longest competitor or product name the route takes (NAME_MAX_LENGTH in the backend route). */
export const LAUNCH_NAME_MAX_LENGTH = 255;

/** The largest screenshot the route takes (MAX_IMAGE_BYTES in backend/core/uploads.py). */
export const LAUNCH_IMAGE_MAX_BYTES = 10 * 1024 * 1024;

/** The three agents of the analysis, in the order they run. */
export const LAUNCH_STREAM_AGENTS = ['scanner', 'validator', 'assessor'] as const;

export type LaunchStreamAgent = (typeof LAUNCH_STREAM_AGENTS)[number];

/** The threat levels of the assessor's verdict, lowest first. */
export const LAUNCH_THREAT_LEVELS = ['none', 'low', 'medium', 'high', 'critical'] as const;

export type LaunchThreatLevel = (typeof LAUNCH_THREAT_LEVELS)[number];

export interface LaunchAnalysisRequest {
  /** The competitor's name. */
  competitor: string;
  /** The name of the merchant's own product. */
  yourProduct: string;
  /** The route's `simulate_launch` field: made-up posts that announce a launch are analysed, not real ones. */
  simulateLaunch: boolean;
  /** A screenshot of the competitor's product, for the agents to look at. */
  image?: Blob | null;
}

/** One event of the analysis stream. */
export type LaunchStreamEvent =
  | { type: 'message'; agent: LaunchStreamAgent; content: string; thoughtType?: string }
  | { type: 'threat'; level: LaunchThreatLevel; /** The launch it is about may be a rumour. */ unconfirmed?: true }
  | { type: 'error'; message: string }
  | { type: 'done' };

export interface LaunchStreamOptions {
  /** Stops the analysis. */
  signal?: AbortSignal;
  /** Called for each event, in order. */
  onEvent: (event: LaunchStreamEvent) => void;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isLaunchAgent(value: unknown): value is LaunchStreamAgent {
  return typeof value === 'string' && (LAUNCH_STREAM_AGENTS as readonly string[]).includes(value);
}

function isThreatLevel(value: unknown): value is LaunchThreatLevel {
  return typeof value === 'string' && (LAUNCH_THREAT_LEVELS as readonly string[]).includes(value);
}

/** The threat level in a frame's `metadata.assessment`, when it carries one the pages know. */
function threatOf(metadata: unknown): LaunchStreamEvent | null {
  if (!isRecord(metadata) || !isRecord(metadata.assessment)) return null;
  const level = metadata.assessment.threat_level;
  if (!isThreatLevel(level)) return null;
  return metadata.launch_confirmed === false ? { type: 'threat', level, unconfirmed: true } : { type: 'threat', level };
}

/**
 * The events in one frame of the stream. The end and a failure are one event each. An
 * agent's frame is its message (when it names an agent the pages know and has a text),
 * followed by the threat level when the frame carries the assessor's verdict. Anything else
 * is no event: not JSON, an unknown agent, a message without a text.
 */
export function parseLaunchEvents(data: string): LaunchStreamEvent[] {
  let value: unknown;
  try {
    value = JSON.parse(data);
  } catch {
    return [];
  }
  if (!isRecord(value)) return [];

  if (value.done === true) return [{ type: 'done' }];
  if (value.error !== undefined && value.error !== null && value.error !== false) {
    const message = typeof value.error === 'string' ? value.error.trim() : '';
    return [{ type: 'error', message: message || LAUNCH_ANALYSIS_FAILED }];
  }

  const events: LaunchStreamEvent[] = [];
  if (isLaunchAgent(value.agent) && typeof value.content === 'string' && value.content !== '') {
    events.push({
      type: 'message',
      agent: value.agent,
      content: value.content,
      thoughtType: typeof value.thought_type === 'string' && value.thought_type ? value.thought_type : undefined,
    });
  }
  const threat = threatOf(value.metadata);
  if (threat) events.push(threat);
  return events;
}

/** The route's form: the screenshot only when there is one. */
function launchForm(request: LaunchAnalysisRequest): FormData {
  const form = new FormData();
  form.append('competitor', request.competitor);
  form.append('your_product', request.yourProduct);
  form.append('simulate_launch', String(request.simulateLaunch));
  if (request.image) form.append('image', request.image);
  return form;
}

export const launchApi = {
  /**
   * Run the launch analysis and pass each event of its stream to `onEvent` as it arrives.
   * Resolves when the server ends the stream; rejects with ApiError when the request fails
   * (not signed in, the AI budget spent, a screenshot the route refuses, the connection
   * lost), and with the abort reason when `signal` aborts.
   */
  streamAnalysis: async (request: LaunchAnalysisRequest, { signal, onEvent }: LaunchStreamOptions): Promise<void> => {
    await readEventStream(LAUNCH_STREAM, {
      method: 'POST',
      body: launchForm(request),
      signal,
      onEvent: ({ data }) => {
        // One frame can hold two events: none is delivered once the caller has stopped.
        for (const event of parseLaunchEvents(data)) {
          if (signal?.aborted) return;
          onEvent(event);
        }
      },
    });
  },
};
