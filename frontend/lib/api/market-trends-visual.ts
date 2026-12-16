// frontend/lib/api/market-trends-visual.ts

/**
 * Market trends analysis API: the observer, analyst and forecaster agents behind the dashboard
 * Market Trends page (backend/api/v1/routes/market_trends_visual/router.py, mounted at
 * /api/v1/trends-visual).
 *
 * Both analysis routes require sign-in, take POST only and answer a server-sent event stream:
 *   POST /api/v1/trends-visual/analyze/stream      JSON body (MarketDataInput)
 *   POST /api/v1/trends-visual/analyze/with-image  multipart form: the same fields and `image`
 *
 * BUG-294: until 2026-12-10 the page opened the stream itself with fetch(), in the shape of the
 * hackathon backend that was replaced on 2026-01-30: a GET with ?product&category&simulate_trend
 * (405: there is no GET route) and, with a chart, a multipart POST to the JSON route (rejected).
 * It sent no bearer token either, which the Shopify embedded session needs (it has no cookie),
 * and it never renewed an expired session. The stream is now opened by the shared client
 * (openStream in ./client with method POST), like every other API request.
 *
 * The backend analyzes the market metrics it is given and has no "simulate trend" input, so the
 * page's scenario is sent as the fixed metrics of SCENARIO_METRICS. They are also what the page
 * shows under "Market Data Used".
 */

import { readEventStream } from './event-stream';

// ─────────────────────────────────────────────────────────────────────────────
// Types
// ─────────────────────────────────────────────────────────────────────────────

/** The agents of the analysis (TrendAgent in market_trends_visual/schemas.py). */
export type TrendAgent = 'observer' | 'analyst' | 'forecaster';

/** How an agent labels a message (ThoughtType in services/ai_trend_analysis/ai_clients.py). */
export type ThoughtType = 'observation' | 'analysis' | 'hypothesis' | 'decision' | 'recommendation';

/** The page's "Simulate Trend" choice. */
export type MarketTrendScenario = 'bullish' | 'neutral' | 'bearish';

export type TrendMovement = 'up' | 'stable' | 'down';

/** The market metrics of MarketDataInput (market_trends_visual/schemas.py). */
export interface MarketTrendMetrics {
  /** From -1 to 1. */
  sentiment_score: number;
  sentiment_trend: TrendMovement;
  volume_24h: number;
  volume_trend: TrendMovement;
  /** Percent. */
  price_change_7d: number;
  /** Percent. */
  price_change_30d: number;
  social_mentions: number;
  social_trend: TrendMovement;
  competitor_activity: string;
  market_position: string;
  seasonality: string;
}

/** What the analysis is given: the body of POST /analyze/stream (MarketDataInput). */
export interface MarketTrendsInput extends MarketTrendMetrics {
  product: string;
  category: string;
}

/** What the page asks to analyze. */
export interface MarketTrendsRequest {
  product: string;
  category: string;
  scenario: MarketTrendScenario;
  /** A trend chart for the observer to read. With one, the analysis goes to /analyze/with-image. */
  image?: File | null;
}

/** The forecaster's verdict, from the `forecast` metadata of its last message. */
export interface TrendForecast {
  /** strong_up, up, stable, down or strong_down, in lower case. */
  direction: string;
  /** From 0 to 100; null when the forecaster wrote something that is not a number. */
  confidence: number | null;
  recommended_action: string;
  /** When to act: the forecaster's `timing` (immediate, this_week, ...), or '' when it gave none. */
  timeframe: string;
}

/** One event of the analysis stream. */
export type MarketTrendsEvent =
  | {
      type: 'message';
      agent: TrendAgent;
      content: string;
      thoughtType?: ThoughtType;
      forecast?: TrendForecast;
    }
  | { type: 'done' }
  | { type: 'error'; message: string };

export interface StreamAnalysisOptions {
  /** Stops the request and the reading of its stream. */
  signal?: AbortSignal;
  /** Called for each event, in order. Not called any more once `signal` has aborted. */
  onEvent: (event: MarketTrendsEvent) => void;
}

// ─────────────────────────────────────────────────────────────────────────────
// Request
// ─────────────────────────────────────────────────────────────────────────────

const BASE_URL = '/api/v1/trends-visual';
export const MARKET_TRENDS_STREAM = `${BASE_URL}/analyze/stream`;
export const MARKET_TRENDS_IMAGE_STREAM = `${BASE_URL}/analyze/with-image`;

/**
 * The metrics sent for each scenario. The hackathon backend made up random metrics from a
 * `simulate_trend` parameter; the backend that replaced it takes the metrics themselves (each
 * defaults to 0 or "stable"), so the scenarios are fixed here. MarketDataInput accepts a
 * sentiment_score from -1 to 1, and no negative volume or mention count.
 */
export const SCENARIO_METRICS: Readonly<Record<MarketTrendScenario, Readonly<MarketTrendMetrics>>> = {
  bullish: {
    sentiment_score: 0.7,
    sentiment_trend: 'up',
    volume_24h: 32000,
    volume_trend: 'up',
    price_change_7d: 12,
    price_change_30d: 18,
    social_mentions: 420,
    social_trend: 'up',
    competitor_activity: 'normal',
    market_position: 'mid',
    seasonality: 'normal',
  },
  neutral: {
    sentiment_score: 0.1,
    sentiment_trend: 'stable',
    volume_24h: 12000,
    volume_trend: 'stable',
    price_change_7d: 0.5,
    price_change_30d: 1.2,
    social_mentions: 150,
    social_trend: 'stable',
    competitor_activity: 'normal',
    market_position: 'mid',
    seasonality: 'normal',
  },
  bearish: {
    sentiment_score: -0.6,
    sentiment_trend: 'down',
    volume_24h: 5000,
    volume_trend: 'down',
    price_change_7d: -12,
    price_change_30d: -20,
    social_mentions: 90,
    social_trend: 'down',
    competitor_activity: 'high',
    market_position: 'mid',
    seasonality: 'normal',
  },
};

/** What the analysis of `request` is given: its product and category, and its scenario's metrics. */
export function marketTrendsInput({ product, category, scenario }: MarketTrendsRequest): MarketTrendsInput {
  return { product, category, ...SCENARIO_METRICS[scenario] };
}

/** The form of /analyze/with-image: every field as text (FastAPI converts them), and the chart. */
function imageForm(input: MarketTrendsInput, image: File): FormData {
  const form = new FormData();
  Object.entries(input).forEach(([name, value]) => form.append(name, String(value)));
  form.append('image', image);
  return form;
}

// ─────────────────────────────────────────────────────────────────────────────
// Events
// ─────────────────────────────────────────────────────────────────────────────

const TREND_AGENTS: ReadonlySet<string> = new Set<TrendAgent>(['observer', 'analyst', 'forecaster']);
const THOUGHT_TYPES: ReadonlySet<string> = new Set<ThoughtType>([
  'observation',
  'analysis',
  'hypothesis',
  'decision',
  'recommendation',
]);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isTrendAgent(value: unknown): value is TrendAgent {
  return typeof value === 'string' && TREND_AGENTS.has(value);
}

function isThoughtType(value: unknown): value is ThoughtType {
  return typeof value === 'string' && THOUGHT_TYPES.has(value);
}

function readConfidence(value: unknown): number | null {
  const confidence = typeof value === 'string' ? Number.parseFloat(value) : value;
  return typeof confidence === 'number' && Number.isFinite(confidence) ? confidence : null;
}

/**
 * The forecast in a message's metadata. The forecaster writes it as JSON for a language model to
 * fill in, merged into defaults (service.py _parse_forecaster_json), so its values are checked:
 * without a direction there is no forecast.
 */
function readForecast(value: unknown): TrendForecast | undefined {
  if (!isRecord(value) || typeof value.direction !== 'string' || !value.direction.trim()) return undefined;
  const timeframe = [value.timeframe, value.timing].find(
    (candidate): candidate is string => typeof candidate === 'string' && candidate.trim() !== ''
  );
  return {
    direction: value.direction.trim().toLowerCase(),
    confidence: readConfidence(value.confidence),
    recommended_action: typeof value.recommended_action === 'string' ? value.recommended_action : '',
    timeframe: timeframe ?? '',
  };
}

/**
 * One `data:` frame of the stream, read: an agent message (TrendMessage.to_dict() in schemas.py),
 * the end ({"done": true}) or an error ({"error": "..."}). Null for anything else, which is skipped.
 */
export function parseTrendsEvent(data: string): MarketTrendsEvent | null {
  let value: unknown;
  try {
    value = JSON.parse(data);
  } catch {
    return null; // not JSON: not an event of the analysis
  }
  if (!isRecord(value)) return null;

  if (value.done === true) return { type: 'done' };
  if (value.error !== undefined && value.error !== null && value.error !== false) {
    const message = typeof value.error === 'string' ? value.error.trim() : '';
    return { type: 'error', message: message || 'The analysis failed.' };
  }
  if (!isTrendAgent(value.agent) || typeof value.content !== 'string') return null;

  const metadata = isRecord(value.metadata) ? value.metadata : {};
  return {
    type: 'message',
    agent: value.agent,
    content: value.content,
    thoughtType: isThoughtType(value.thought_type) ? value.thought_type : undefined,
    forecast: readForecast(metadata.forecast),
  };
}

// ─────────────────────────────────────────────────────────────────────────────
// API
// ─────────────────────────────────────────────────────────────────────────────

export const marketTrendsVisualApi = {
  /**
   * Run the analysis of `request` and pass each event of its stream to `onEvent` as it arrives.
   * Resolves when the server ends the stream; rejects with ApiError when the request fails, and
   * with the abort reason when `signal` aborts.
   *
   * The shared client opens the stream (readEventStream, with openStream's method POST): the
   * session cookies, the bearer token of the Shopify embedded session, and after a 401 one
   * refresh of the session and the same body sent once more.
   */
  streamAnalysis: async (request: MarketTrendsRequest, { signal, onEvent }: StreamAnalysisOptions): Promise<void> => {
    const input = marketTrendsInput(request);
    await readEventStream(request.image ? MARKET_TRENDS_IMAGE_STREAM : MARKET_TRENDS_STREAM, {
      method: 'POST',
      body: request.image ? imageForm(input, request.image) : input,
      signal,
      onEvent: ({ data }) => {
        const event = parseTrendsEvent(data);
        if (event) onEvent(event);
      },
    });
  },
};
