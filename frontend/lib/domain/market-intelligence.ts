// frontend/lib/domain/market-intelligence.ts

/**
 * Pure rules of the dashboard Market Intelligence page (app/(dashboard)/analytics/market).
 *
 * R9-H (2026-12-16): the form is checked here before anything is sent, against the bounds the
 * route states (IntelligenceQueryRequest in backend/api/v1/routes/market_intelligence.py): a
 * product name of 1 to MARKET_NAME_MAX_LENGTH characters, a brand and a category of at most
 * MARKET_TEXT_MAX_LENGTH, at most MARKET_FEATURES_MAX features of at most
 * MARKET_FEATURE_MAX_LENGTH characters each, a price from MARKET_PRICE_MIN to MARKET_PRICE_MAX
 * when there is one.
 */

import {
  MARKET_FEATURE_MAX_LENGTH,
  MARKET_FEATURES_MAX,
  MARKET_NAME_MAX_LENGTH,
  MARKET_PRICE_MAX,
  MARKET_PRICE_MIN,
  MARKET_TEXT_MAX_LENGTH,
  type MarketIntelligenceRequest,
  type MarketRecommendation,
} from '@/lib/api/market-intelligence';

/** What the merchant fills in, as the form holds it (all texts). */
export interface MarketIntelligenceForm {
  productName: string;
  currentPrice: string;
  /** An ISO 4217 code, chosen from a list (CURRENCY_OPTIONS). */
  currency: string;
  brand: string;
  category: string;
  /** Comma-separated. */
  features: string;
}

export const MARKET_NAME_REQUIRED = 'Product name is required';
export const MARKET_NAME_TOO_LONG = `The product name is too long (at most ${MARKET_NAME_MAX_LENGTH} characters).`;
export const MARKET_PRICE_NOT_VALID = `The current price must be a number from ${MARKET_PRICE_MIN} to ${MARKET_PRICE_MAX.toLocaleString('en-US')}.`;
export const MARKET_BRAND_TOO_LONG = `The brand is too long (at most ${MARKET_TEXT_MAX_LENGTH} characters).`;
export const MARKET_CATEGORY_TOO_LONG = `The category is too long (at most ${MARKET_TEXT_MAX_LENGTH} characters).`;
export const MARKET_TOO_MANY_FEATURES = `Too many key features (at most ${MARKET_FEATURES_MAX}).`;
export const MARKET_FEATURE_TOO_LONG = `A key feature is too long (at most ${MARKET_FEATURE_MAX_LENGTH} characters each).`;

/** Shown when the server ends the stream without saying the analysis is done. */
export const MARKET_ENDED_EARLY = 'The analysis stopped before it finished. Please try again.';
/** Shown when a run fails without a text of its own. */
export const MARKET_NOT_RUN = 'The analysis could not be run. Please try again.';

/** The length the route counts: characters (code points), not UTF-16 units. */
function characters(text: string): number {
  return Array.from(text).length;
}

/** The comma-separated features as the list the route takes: trimmed, without empty ones. */
export function marketFeatures(text: string): string[] {
  return text
    .split(',')
    .map((feature) => feature.trim())
    .filter(Boolean);
}

/** The price input as a number: null when empty, NaN when the route would refuse it. */
function marketPrice(text: string): number | null {
  if (text.trim() === '') return null;
  const price = Number(text);
  return price >= MARKET_PRICE_MIN && price <= MARKET_PRICE_MAX ? price : Number.NaN;
}

/** A product name is filled in. */
export function isMarketFormComplete(form: MarketIntelligenceForm): boolean {
  return form.productName.trim() !== '';
}

/**
 * Why the route would refuse this form, or null when it would take it. An empty name is not an
 * error here (the button stays disabled): see isMarketFormComplete.
 */
export function marketFormError(form: MarketIntelligenceForm): string | null {
  if (characters(form.productName.trim()) > MARKET_NAME_MAX_LENGTH) return MARKET_NAME_TOO_LONG;
  if (Number.isNaN(marketPrice(form.currentPrice))) return MARKET_PRICE_NOT_VALID;
  if (characters(form.brand.trim()) > MARKET_TEXT_MAX_LENGTH) return MARKET_BRAND_TOO_LONG;
  if (characters(form.category.trim()) > MARKET_TEXT_MAX_LENGTH) return MARKET_CATEGORY_TOO_LONG;
  const features = marketFeatures(form.features);
  if (features.length > MARKET_FEATURES_MAX) return MARKET_TOO_MANY_FEATURES;
  if (features.some((feature) => characters(feature) > MARKET_FEATURE_MAX_LENGTH)) return MARKET_FEATURE_TOO_LONG;
  return null;
}

/**
 * The request for a form, or the reason it cannot be sent: no product name, or the route would
 * refuse it. Texts are sent trimmed; empty optional fields are left out. The currency is sent
 * without a price too: the recommendation is made in it.
 */
export function toMarketIntelligenceRequest(
  form: MarketIntelligenceForm
): { request: MarketIntelligenceRequest; error: null } | { request: null; error: string } {
  if (!isMarketFormComplete(form)) return { request: null, error: MARKET_NAME_REQUIRED };
  const refused = marketFormError(form);
  if (refused !== null) return { request: null, error: refused };
  const request: MarketIntelligenceRequest = { productName: form.productName.trim(), currency: form.currency };
  const price = marketPrice(form.currentPrice);
  if (price !== null) request.currentPrice = price;
  if (form.brand.trim()) request.brand = form.brand.trim();
  if (form.category.trim()) request.category = form.category.trim();
  const features = marketFeatures(form.features);
  if (features.length > 0) request.features = features;
  return { request, error: null };
}

/**
 * Where the recommended price sits in the suggested range, in percent (0 to 100) for the
 * range bar: the middle when the range is empty or reversed, the nearer end when the price is
 * outside it.
 */
export function marketRangePosition(
  recommendation: Pick<MarketRecommendation, 'recommended_price' | 'price_range_low' | 'price_range_high'>
): number {
  const { recommended_price: price, price_range_low: low, price_range_high: high } = recommendation;
  if (!(high - low > 0)) return 50;
  const position = ((price - low) / (high - low)) * 100;
  return Math.min(100, Math.max(0, position));
}
