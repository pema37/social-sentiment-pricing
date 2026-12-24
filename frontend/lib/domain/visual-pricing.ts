// frontend/lib/domain/visual-pricing.ts

/**
 * Pure rules of the dashboard Visual Pricing page (app/(dashboard)/pricing/visual).
 *
 * R9-H (2026-12-16): the form is checked here before anything is sent, against the bounds the
 * route states (backend/api/v1/routes/visual_pricing.py, core/uploads.py): a product name of
 * at most VISUAL_PRICING_NAME_MAX_LENGTH characters, a price from VISUAL_PRICING_PRICE_MIN to
 * VISUAL_PRICING_PRICE_MAX, at most VISUAL_PRICING_FEATURES_MAX_LENGTH characters of features,
 * and a screenshot of one of the types the page offers, of at most
 * VISUAL_PRICING_IMAGE_MAX_BYTES. The screenshot texts are the ones the page showed before.
 */

import {
  VISUAL_PRICING_CURRENCY_MAX_LENGTH,
  VISUAL_PRICING_FEATURES_MAX_LENGTH,
  VISUAL_PRICING_IMAGE_MAX_BYTES,
  VISUAL_PRICING_NAME_MAX_LENGTH,
  VISUAL_PRICING_PRICE_MAX,
  VISUAL_PRICING_PRICE_MIN,
  type VisualPricingRequest,
} from '@/lib/api/visual-pricing';

/** What the merchant fills in, as the form holds it. */
export interface VisualPricingForm {
  screenshot: Blob | null;
  productName: string;
  /** The price input's text. */
  productPrice: string;
  productCurrency: string;
  /** Comma-separated. */
  productFeatures: string;
}

/** The screenshot types the page offers (those the route takes). */
export const VISUAL_PRICING_SCREENSHOT_TYPES = ['image/png', 'image/jpeg', 'image/webp', 'image/gif'] as const;

export const VISUAL_PRICING_FIELDS_REQUIRED = 'Please fill in all required fields';
export const VISUAL_PRICING_SCREENSHOT_NOT_SUPPORTED = 'Invalid file type. Please upload PNG, JPEG, WebP, or GIF.';
export const VISUAL_PRICING_NAME_TOO_LONG = `The product name is too long (at most ${VISUAL_PRICING_NAME_MAX_LENGTH} characters).`;
export const VISUAL_PRICING_PRICE_NOT_VALID = `The current price must be a number from ${VISUAL_PRICING_PRICE_MIN} to ${VISUAL_PRICING_PRICE_MAX.toLocaleString('en-US')}.`;
export const VISUAL_PRICING_CURRENCY_NOT_VALID = `The currency must be a code of at most ${VISUAL_PRICING_CURRENCY_MAX_LENGTH} characters.`;
export const VISUAL_PRICING_FEATURES_TOO_LONG = `The key features are too long (at most ${VISUAL_PRICING_FEATURES_MAX_LENGTH} characters in all).`;

/** Shown when the server ends the stream without saying the analysis is done. */
export const VISUAL_PRICING_ENDED_EARLY = 'The analysis stopped before it finished. Please try again.';
/** Shown when a run fails without a text of its own. */
export const VISUAL_PRICING_NOT_RUN = 'The analysis could not be run. Please try again.';

/** What the page says about a screenshot that is too large, with its size. */
export function visualPricingScreenshotTooLarge(size: number): string {
  return `File too large (${(size / 1024 / 1024).toFixed(1)}MB). Maximum is 10MB.`;
}

/** The length the route counts: characters (code points), not UTF-16 units. */
function characters(text: string): number {
  return Array.from(text).length;
}

/** Why the page refuses this screenshot, or null when it takes it. */
export function visualPricingScreenshotError(file: Blob): string | null {
  if (!(VISUAL_PRICING_SCREENSHOT_TYPES as readonly string[]).includes(file.type.toLowerCase())) {
    return VISUAL_PRICING_SCREENSHOT_NOT_SUPPORTED;
  }
  if (file.size > VISUAL_PRICING_IMAGE_MAX_BYTES) return visualPricingScreenshotTooLarge(file.size);
  return null;
}

/** The price input as a number, or null when it is not one the route takes. */
export function visualPricingPrice(text: string): number | null {
  if (text.trim() === '') return null;
  const price = Number(text);
  return price >= VISUAL_PRICING_PRICE_MIN && price <= VISUAL_PRICING_PRICE_MAX ? price : null;
}

/** A screenshot, a product name and a price are filled in. */
export function isVisualPricingFormComplete(form: VisualPricingForm): boolean {
  return form.screenshot !== null && form.productName.trim() !== '' && form.productPrice.trim() !== '';
}

/**
 * Why the route would refuse this form, or null when it would take it. An incomplete form is
 * not an error here (the button stays disabled): see isVisualPricingFormComplete.
 */
export function visualPricingFormError(form: VisualPricingForm): string | null {
  if (characters(form.productName.trim()) > VISUAL_PRICING_NAME_MAX_LENGTH) return VISUAL_PRICING_NAME_TOO_LONG;
  if (form.productPrice.trim() !== '' && visualPricingPrice(form.productPrice) === null) {
    return VISUAL_PRICING_PRICE_NOT_VALID;
  }
  const currency = form.productCurrency.trim();
  if (currency === '' || characters(currency) > VISUAL_PRICING_CURRENCY_MAX_LENGTH) {
    return VISUAL_PRICING_CURRENCY_NOT_VALID;
  }
  if (characters(form.productFeatures.trim()) > VISUAL_PRICING_FEATURES_MAX_LENGTH) {
    return VISUAL_PRICING_FEATURES_TOO_LONG;
  }
  return form.screenshot ? visualPricingScreenshotError(form.screenshot) : null;
}

/**
 * The request for a form, or the reason it cannot be sent: the form is incomplete, or the
 * route would refuse it. The texts are sent trimmed.
 */
export function toVisualPricingRequest(
  form: VisualPricingForm
): { request: VisualPricingRequest; error: null } | { request: null; error: string } {
  const refused = visualPricingFormError(form);
  if (refused !== null) return { request: null, error: refused };
  const price = visualPricingPrice(form.productPrice);
  if (!isVisualPricingFormComplete(form) || form.screenshot === null || price === null) {
    return { request: null, error: VISUAL_PRICING_FIELDS_REQUIRED };
  }
  return {
    request: {
      screenshot: form.screenshot,
      productName: form.productName.trim(),
      productPrice: price,
      productCurrency: form.productCurrency.trim(),
      productFeatures: form.productFeatures.trim(),
    },
    error: null,
  };
}
