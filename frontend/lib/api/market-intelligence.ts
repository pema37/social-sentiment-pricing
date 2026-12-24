// frontend/lib/api/market-intelligence.ts

/**
 * Market intelligence API.
 *
 * POST /api/v1/market-intelligence/analyze (backend/api/v1/routes/market_intelligence.py)
 * takes the product as JSON and answers a server-sent event stream: the messages of the Scout
 * (live web search), Analyst and Strategist agents, ended by {"done": true} or
 * {"error": "Market analysis failed."}. The Scout's last message carries the sources it found
 * in `metadata.sources`; the Strategist's last message carries the recommendation in
 * `metadata.recommendation` (null when the Strategist failed).
 *
 * The route requires sign-in and counts against the signed-in user's AI budget (429 when it is
 * spent). It answers 503 when web search is not configured, and 422 for a request over its
 * bounds: a product name of 1 to MARKET_NAME_MAX_LENGTH characters, a brand and a category of
 * at most MARKET_TEXT_MAX_LENGTH, at most MARKET_FEATURES_MAX features of at most
 * MARKET_FEATURE_MAX_LENGTH characters each, a price from MARKET_PRICE_MIN to MARKET_PRICE_MAX,
 * a currency of three capital letters.
 *
 * R9-H (2026-12-16): the dashboard page read this stream with a fetch() of its own, with the
 * session cookie only: no bearer, so it could not work inside the Shopify admin, where the
 * app is framed and no cookie is sent. It is now read with readEventStream, which
 * authenticates like apiClient (session cookies, the bearer token the client holds, one
 * refresh and retry on 401) and rejects with ApiError, carrying the route's text, when the
 * request is refused. This module reads no cookie and no token of its own.
 *
 * BUG-653 (2026-12-23): the form asked for a currency that was never sent, and the card printed
 * "$" whatever it was. The request names it, and the recommendation comes back in it.
 */

import { readEventStream } from './event-stream';

export const MARKET_INTELLIGENCE_STREAM = '/api/v1/market-intelligence/analyze';

/** The route's text for a failed analysis (ANALYSIS_FAILED), also used when a failure has none. */
export const MARKET_ANALYSIS_FAILED = 'Market analysis failed.';

/** The route's bounds (IntelligenceQueryRequest), in characters. */
export const MARKET_NAME_MAX_LENGTH = 200;
export const MARKET_TEXT_MAX_LENGTH = 100;
export const MARKET_FEATURES_MAX = 20;
export const MARKET_FEATURE_MAX_LENGTH = 200;
/** Its bounds for the price (MIN_PRICE and MAX_PRICE there): what a product's price can be. */
export const MARKET_PRICE_MIN = 0.01;
export const MARKET_PRICE_MAX = 99_999_999.99;

/** The three agents of the analysis, in the order they run. */
export const MARKET_AGENTS = ['scout', 'analyst', 'strategist'] as const;

export type MarketAgent = (typeof MARKET_AGENTS)[number];

export interface MarketIntelligenceRequest {
  productName: string;
  /** Above 0; left out when null. */
  currentPrice?: number | null;
  /** The ISO 4217 code of the price and of the recommendation. The route takes USD without one. */
  currency?: string;
  /** Left out when empty. */
  brand?: string;
  /** Left out when empty. */
  category?: string;
  /** Left out when empty. */
  features?: string[];
}

/** A web page the Scout found. Only http(s) addresses are kept: the page links to them. */
export interface MarketSource {
  title: string;
  url: string;
}

/** The Strategist's recommendation (the route's metadata.recommendation, with its numbers read). */
export interface MarketRecommendation {
  recommended_price: number;
  /** The ISO 4217 code of the prices. */
  currency: string;
  /** 0 to 1. */
  confidence: number;
  price_range_low: number;
  price_range_high: number;
  risk_level: string;
  strategy: string;
  reasoning: string;
  key_factors: string[];
  price_change_percent: number;
  sources_used: number;
}

/** One event of the analysis stream. */
export type MarketIntelligenceEvent =
  | { type: 'message'; agent: MarketAgent; content: string; thoughtType?: string; isFinal: boolean }
  | { type: 'sources'; sources: MarketSource[] }
  | { type: 'recommendation'; recommendation: MarketRecommendation }
  | { type: 'error'; message: string }
  | { type: 'done' };

export interface MarketIntelligenceStreamOptions {
  /** Stops the analysis. */
  signal?: AbortSignal;
  /** Called for each event, in order. */
  onEvent: (event: MarketIntelligenceEvent) => void;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isAgent(value: unknown): value is MarketAgent {
  return typeof value === 'string' && (MARKET_AGENTS as readonly string[]).includes(value);
}

/** A finite number from a number or a numeric text, else null. */
function numberOf(value: unknown): number | null {
  if (typeof value === 'number') return Number.isFinite(value) ? value : null;
  if (typeof value === 'string' && value.trim() !== '') {
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

function textOf(value: unknown, fallback: string): string {
  return typeof value === 'string' && value.trim() !== '' ? value : fallback;
}

function isWebAddress(value: unknown): value is string {
  if (typeof value !== 'string') return false;
  try {
    const { protocol } = new URL(value);
    return protocol === 'http:' || protocol === 'https:';
  } catch {
    return false;
  }
}

/**
 * The sources in a frame's metadata: entries with an http(s) address, titled by the address
 * when they have no title. Null when the frame carries no list.
 */
export function parseMarketSources(metadata: unknown): MarketSource[] | null {
  if (!isRecord(metadata) || !Array.isArray(metadata.sources)) return null;
  return metadata.sources.flatMap((source): MarketSource[] => {
    if (!isRecord(source) || !isWebAddress(source.url)) return [];
    return [{ title: textOf(source.title, source.url), url: source.url }];
  });
}

/**
 * The recommendation in a frame's metadata, or null when it has none with a price (the
 * Strategist's failure sends `"recommendation": null`). A missing range is the recommended
 * price, a missing currency is USD, the route's default; other missing fields get a value the
 * card can show.
 */
export function parseMarketRecommendation(metadata: unknown): MarketRecommendation | null {
  if (!isRecord(metadata) || !isRecord(metadata.recommendation)) return null;
  const rec = metadata.recommendation;
  const price = numberOf(rec.recommended_price);
  if (price === null) return null;
  const confidence = numberOf(rec.confidence) ?? 0;
  const sourcesUsed = numberOf(rec.sources_used) ?? 0;
  return {
    recommended_price: price,
    currency: typeof rec.currency === 'string' && /^[A-Z]{3}$/i.test(rec.currency) ? rec.currency.toUpperCase() : 'USD',
    confidence: Math.min(1, Math.max(0, confidence)),
    price_range_low: numberOf(rec.price_range_low) ?? price,
    price_range_high: numberOf(rec.price_range_high) ?? price,
    // Not 'medium': a level the AI did not give (2026-12-21).
    risk_level: textOf(rec.risk_level, 'unknown'),
    strategy: textOf(rec.strategy, ''),
    reasoning: textOf(rec.reasoning, ''),
    key_factors: Array.isArray(rec.key_factors)
      ? rec.key_factors.filter((factor): factor is string => typeof factor === 'string' && factor !== '')
      : [],
    price_change_percent: numberOf(rec.price_change_percent) ?? 0,
    sources_used: Math.max(0, Math.round(sourcesUsed)),
  };
}

/**
 * The events in one frame of the stream. The end and a failure are one event each. An agent's
 * frame is its message (when it names an agent the page knows and has a text), followed, for
 * the Scout's last frame, by its sources and, for the Strategist's last frame, by the
 * recommendation. Anything else is no event: not JSON, an unknown agent, a message without a
 * text.
 */
export function parseMarketEvents(data: string): MarketIntelligenceEvent[] {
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
    return [{ type: 'error', message: message || MARKET_ANALYSIS_FAILED }];
  }
  if (!isAgent(value.agent)) return [];

  const events: MarketIntelligenceEvent[] = [];
  const isFinal = value.is_final === true;
  if (typeof value.content === 'string' && value.content !== '') {
    events.push({
      type: 'message',
      agent: value.agent,
      content: value.content,
      thoughtType: typeof value.thought_type === 'string' && value.thought_type ? value.thought_type : undefined,
      isFinal,
    });
  }
  if (isFinal && value.agent === 'scout') {
    const sources = parseMarketSources(value.metadata);
    if (sources) events.push({ type: 'sources', sources });
  }
  if (isFinal && value.agent === 'strategist') {
    const recommendation = parseMarketRecommendation(value.metadata);
    if (recommendation) events.push({ type: 'recommendation', recommendation });
  }
  return events;
}

/** The route's JSON body: the optional fields only when they have a value. */
export function marketIntelligenceBody(request: MarketIntelligenceRequest): Record<string, unknown> {
  const body: Record<string, unknown> = { product_name: request.productName };
  if (request.currentPrice !== undefined && request.currentPrice !== null) body.current_price = request.currentPrice;
  if (request.currency) body.currency = request.currency;
  if (request.brand) body.brand = request.brand;
  if (request.category) body.category = request.category;
  if (request.features && request.features.length > 0) body.features = request.features;
  return body;
}

export const marketIntelligenceApi = {
  /**
   * Run the analysis and pass each event of its stream to `onEvent` as it arrives. Resolves
   * when the server ends the stream; rejects with ApiError when the request fails (not signed
   * in, the AI budget spent, web search not configured, a request the route refuses, the
   * connection lost), and with the abort reason when `signal` aborts.
   */
  streamAnalysis: async (
    request: MarketIntelligenceRequest,
    { signal, onEvent }: MarketIntelligenceStreamOptions
  ): Promise<void> => {
    await readEventStream(MARKET_INTELLIGENCE_STREAM, {
      method: 'POST',
      body: marketIntelligenceBody(request),
      signal,
      onEvent: ({ data }) => {
        // One frame can hold several events: none is delivered once the caller has stopped.
        for (const event of parseMarketEvents(data)) {
          if (signal?.aborted) return;
          onEvent(event);
        }
      },
    });
  },
};
