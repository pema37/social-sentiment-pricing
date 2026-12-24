// frontend/lib/api/visual-pricing.ts

/**
 * Visual pricing API.
 *
 * POST /api/v1/visual-pricing/analyze (backend/api/v1/routes/visual_pricing.py) takes a
 * multipart form (the competitor's screenshot and the merchant's product) and answers a
 * server-sent event stream: the messages of the Scout, Analyst and Strategist agents, ended
 * by {"done": true} or {"error": "Analysis failed. Please try again."}. The Strategist's last
 * message carries the recommendation in `metadata.recommendation`. An agent without a result
 * says why in one message and ends with another that has no text, so there may be no
 * recommendation (BUG-623).
 *
 * The route requires sign-in and counts against the signed-in user's AI budget (429 when it is
 * spent). Before the stream starts it refuses a screenshot that is not an image or is larger
 * than VISUAL_PRICING_IMAGE_MAX_BYTES (400, backend core/uploads.py), and texts or a price
 * outside their bounds (422).
 *
 * R9-H (2026-12-16): the dashboard page read this stream with a fetch() of its own, with the
 * session cookie only: no bearer, so it could not work inside the Shopify admin, where the
 * app is framed and no cookie is sent. It is now read with readEventStream, which
 * authenticates like apiClient (session cookies, the bearer token the client holds, one
 * refresh and retry on 401) and rejects with ApiError, carrying the route's text, when the
 * request is refused. This module reads no cookie and no token of its own.
 */

import { readEventStream } from './event-stream';

export const VISUAL_PRICING_STREAM = '/api/v1/visual-pricing/analyze';

/** The route's text for a failed analysis (ANALYSIS_FAILED), also used when a failure has none. */
export const VISUAL_PRICING_ANALYSIS_FAILED = 'Analysis failed. Please try again.';

/** The route's bounds (NAME_MAX_LENGTH, CURRENCY_MAX_LENGTH, FEATURES_MAX_LENGTH), in characters. */
export const VISUAL_PRICING_NAME_MAX_LENGTH = 255;
export const VISUAL_PRICING_CURRENCY_MAX_LENGTH = 10;
/** The comma-separated features as one text. */
export const VISUAL_PRICING_FEATURES_MAX_LENGTH = 2000;
/** Its bounds for the price: what a product's price can be. */
export const VISUAL_PRICING_PRICE_MIN = 0.01;
export const VISUAL_PRICING_PRICE_MAX = 99_999_999.99;

/** The largest screenshot the route takes (MAX_IMAGE_BYTES in backend/core/uploads.py). */
export const VISUAL_PRICING_IMAGE_MAX_BYTES = 10 * 1024 * 1024;

/** The three agents of the analysis, in the order they run. */
export const VISUAL_PRICING_AGENTS = ['scout', 'analyst', 'strategist'] as const;

export type VisualPricingAgent = (typeof VISUAL_PRICING_AGENTS)[number];

export interface VisualPricingRequest {
  /** The competitor's product page, as an image. */
  screenshot: Blob;
  productName: string;
  /** Above 0. */
  productPrice: number;
  productCurrency: string;
  /** Comma-separated; may be empty. */
  productFeatures: string;
}

/** The Strategist's recommendation (the route's metadata.recommendation, with its numbers read). */
export interface VisualPricingRecommendation {
  recommended_price: number;
  /** The ISO 4217 code of the product's currency. */
  currency: string;
  /** 0 to 1. */
  confidence: number;
  reasoning: string;
  price_change_percent: number;
  strategy: string;
  risk_level: string;
  key_factors: string[];
}

/** One event of the analysis stream. */
export type VisualPricingEvent =
  | { type: 'message'; agent: VisualPricingAgent; content: string; thoughtType?: string; isFinal: boolean }
  | { type: 'recommendation'; recommendation: VisualPricingRecommendation }
  | { type: 'error'; message: string }
  | { type: 'done' };

export interface VisualPricingStreamOptions {
  /** Stops the analysis. */
  signal?: AbortSignal;
  /** Called for each event, in order. */
  onEvent: (event: VisualPricingEvent) => void;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function isAgent(value: unknown): value is VisualPricingAgent {
  return typeof value === 'string' && (VISUAL_PRICING_AGENTS as readonly string[]).includes(value);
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

/**
 * The recommendation in a frame's metadata, or null when it has none with a price. The other
 * fields get a value the card can show when they are missing or not of their type: the card
 * showed "NaN%" for a confidence that was not a number, and failed on a missing risk level.
 * The card printed every price in dollars, whatever currency the merchant had chosen (BUG-623).
 */
export function parseVisualPricingRecommendation(metadata: unknown): VisualPricingRecommendation | null {
  if (!isRecord(metadata) || !isRecord(metadata.recommendation)) return null;
  const rec = metadata.recommendation;
  const price = numberOf(rec.recommended_price);
  if (price === null) return null;
  const confidence = numberOf(rec.confidence) ?? 0;
  return {
    recommended_price: price,
    currency: typeof rec.currency === 'string' && /^[A-Z]{3}$/i.test(rec.currency) ? rec.currency.toUpperCase() : 'USD',
    confidence: Math.min(1, Math.max(0, confidence)),
    reasoning: textOf(rec.reasoning, ''),
    price_change_percent: numberOf(rec.price_change_percent) ?? 0,
    strategy: textOf(rec.strategy, ''),
    risk_level: textOf(rec.risk_level, 'unknown'),
    key_factors: Array.isArray(rec.key_factors)
      ? rec.key_factors.filter((factor): factor is string => typeof factor === 'string' && factor !== '')
      : [],
  };
}

/**
 * The events in one frame of the stream. The end and a failure are one event each. An agent's
 * frame is its message (when it names an agent the page knows and has a text), followed by the
 * recommendation when it is the Strategist's last frame and carries one. Anything else is no
 * event: not JSON, an unknown agent, a message without a text.
 */
export function parseVisualPricingEvents(data: string): VisualPricingEvent[] {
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
    return [{ type: 'error', message: message || VISUAL_PRICING_ANALYSIS_FAILED }];
  }
  if (!isAgent(value.agent)) return [];

  const events: VisualPricingEvent[] = [];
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
  if (value.agent === 'strategist' && isFinal) {
    const recommendation = parseVisualPricingRecommendation(value.metadata);
    if (recommendation) events.push({ type: 'recommendation', recommendation });
  }
  return events;
}

/** The route's form, in the order the page sent it before. */
function visualPricingForm(request: VisualPricingRequest): FormData {
  const form = new FormData();
  form.append('screenshot', request.screenshot);
  form.append('product_name', request.productName);
  form.append('product_price', String(request.productPrice));
  form.append('product_currency', request.productCurrency);
  form.append('product_features', request.productFeatures);
  return form;
}

export const visualPricingApi = {
  /**
   * Run the analysis and pass each event of its stream to `onEvent` as it arrives. Resolves
   * when the server ends the stream; rejects with ApiError when the request fails (not signed
   * in, the AI budget spent, a screenshot or a text the route refuses, the connection lost),
   * and with the abort reason when `signal` aborts.
   */
  streamAnalysis: async (
    request: VisualPricingRequest,
    { signal, onEvent }: VisualPricingStreamOptions
  ): Promise<void> => {
    await readEventStream(VISUAL_PRICING_STREAM, {
      method: 'POST',
      body: visualPricingForm(request),
      signal,
      onEvent: ({ data }) => {
        // One frame can hold two events: none is delivered once the caller has stopped.
        for (const event of parseVisualPricingEvents(data)) {
          if (signal?.aborted) return;
          onEvent(event);
        }
      },
    });
  },
};
