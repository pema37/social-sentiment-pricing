// frontend/lib/domain/__tests__/visual-pricing.test.ts

/**
 * R9-H: the pure rules of the Visual Pricing page (lib/domain/visual-pricing.ts): the bounds
 * of POST /api/v1/visual-pricing/analyze, checked before anything is sent.
 */

import { describe, it, expect } from 'vitest';
import { VISUAL_PRICING_IMAGE_MAX_BYTES } from '@/lib/api/visual-pricing';
import {
  VISUAL_PRICING_CURRENCY_NOT_VALID,
  VISUAL_PRICING_FEATURES_TOO_LONG,
  VISUAL_PRICING_FIELDS_REQUIRED,
  VISUAL_PRICING_NAME_TOO_LONG,
  VISUAL_PRICING_PRICE_NOT_VALID,
  VISUAL_PRICING_SCREENSHOT_NOT_SUPPORTED,
  isVisualPricingFormComplete,
  toVisualPricingRequest,
  visualPricingFormError,
  visualPricingPrice,
  visualPricingScreenshotError,
  type VisualPricingForm,
} from '@/lib/domain/visual-pricing';

function image(type: string, size: number): File {
  const file = new File(['x'], 'shot', { type });
  Object.defineProperty(file, 'size', { value: size });
  return file;
}

const SHOT = image('image/png', 4);
const FORM: VisualPricingForm = {
  screenshot: SHOT,
  productName: 'Trail Shoe',
  productPrice: '99.99',
  productCurrency: 'USD',
  productFeatures: 'Light',
};

describe('visualPricingScreenshotError', () => {
  it('takes the three offered types up to 10MB', () => {
    for (const type of ['image/png', 'image/jpeg', 'image/webp', 'IMAGE/PNG']) {
      expect(visualPricingScreenshotError(image(type, VISUAL_PRICING_IMAGE_MAX_BYTES))).toBeNull();
    }
  });

  it('refuses a GIF, and names the types it takes (BUG-720)', () => {
    expect(visualPricingScreenshotError(image('image/gif', 4))).toBe(
      'Invalid file type. Please upload PNG, JPEG, or WebP.'
    );
  });

  it('refuses another type, and a file over 10MB with its size', () => {
    expect(visualPricingScreenshotError(image('application/pdf', 4))).toBe(VISUAL_PRICING_SCREENSHOT_NOT_SUPPORTED);
    expect(visualPricingScreenshotError(image('image/svg+xml', 4))).toBe(VISUAL_PRICING_SCREENSHOT_NOT_SUPPORTED);
    expect(visualPricingScreenshotError(image('image/png', 12 * 1024 * 1024))).toBe(
      'File too large (12.0MB). Maximum is 10MB.'
    );
    expect(visualPricingScreenshotError(image('image/png', VISUAL_PRICING_IMAGE_MAX_BYTES + 1))).toMatch(
      /Maximum is 10MB\.$/
    );
  });
});

describe('visualPricingPrice', () => {
  it('reads a price the route takes', () => {
    expect(visualPricingPrice('99.99')).toBe(99.99);
    expect(visualPricingPrice(' 5 ')).toBe(5);
    expect(visualPricingPrice('0.01')).toBe(0.01);
    expect(visualPricingPrice('99999999.99')).toBe(99999999.99);
  });

  it.each(['', '  ', '0', '-1', 'abc', 'Infinity', '0.001', '100000000', '1e400'])('is null for "%s"', (text) => {
    expect(visualPricingPrice(text)).toBeNull();
  });
});

describe('isVisualPricingFormComplete', () => {
  it('needs a screenshot, a name and a price', () => {
    expect(isVisualPricingFormComplete(FORM)).toBe(true);
    expect(isVisualPricingFormComplete({ ...FORM, screenshot: null })).toBe(false);
    expect(isVisualPricingFormComplete({ ...FORM, productName: '  ' })).toBe(false);
    expect(isVisualPricingFormComplete({ ...FORM, productPrice: '' })).toBe(false);
  });
});

describe('visualPricingFormError', () => {
  it('takes a form within the bounds, and an incomplete one is not an error', () => {
    expect(visualPricingFormError(FORM)).toBeNull();
    expect(visualPricingFormError({ ...FORM, screenshot: null, productName: '', productPrice: '' })).toBeNull();
  });

  it('counts the name in characters, as the route does', () => {
    expect(visualPricingFormError({ ...FORM, productName: '😀'.repeat(255) })).toBeNull();
    expect(visualPricingFormError({ ...FORM, productName: 'x'.repeat(256) })).toBe(VISUAL_PRICING_NAME_TOO_LONG);
  });

  it('refuses a price outside the bounds, and says which it takes', () => {
    for (const productPrice of ['0', '-3', '0.001', '100000000']) {
      expect(visualPricingFormError({ ...FORM, productPrice })).toBe(VISUAL_PRICING_PRICE_NOT_VALID);
    }
    expect(VISUAL_PRICING_PRICE_NOT_VALID).toBe('The current price must be a number from 0.01 to 99,999,999.99.');
  });

  it('refuses an empty or too long currency', () => {
    expect(visualPricingFormError({ ...FORM, productCurrency: '' })).toBe(VISUAL_PRICING_CURRENCY_NOT_VALID);
    expect(visualPricingFormError({ ...FORM, productCurrency: 'X'.repeat(11) })).toBe(VISUAL_PRICING_CURRENCY_NOT_VALID);
  });

  it('refuses features over 2000 characters in all', () => {
    expect(visualPricingFormError({ ...FORM, productFeatures: 'x'.repeat(2000) })).toBeNull();
    expect(visualPricingFormError({ ...FORM, productFeatures: 'x'.repeat(2001) })).toBe(VISUAL_PRICING_FEATURES_TOO_LONG);
  });

  it('refuses a screenshot the page does not take', () => {
    expect(visualPricingFormError({ ...FORM, screenshot: image('text/plain', 1) })).toBe(
      VISUAL_PRICING_SCREENSHOT_NOT_SUPPORTED
    );
  });
});

describe('toVisualPricingRequest', () => {
  it('builds the request with trimmed texts and the price as a number', () => {
    expect(
      toVisualPricingRequest({ ...FORM, productName: ' Trail Shoe ', productPrice: '120', productFeatures: ' a, b ' })
    ).toEqual({
      request: {
        screenshot: SHOT,
        productName: 'Trail Shoe',
        productPrice: 120,
        productCurrency: 'USD',
        productFeatures: 'a, b',
      },
      error: null,
    });
  });

  it('says why it cannot send an incomplete or refused form', () => {
    expect(toVisualPricingRequest({ ...FORM, screenshot: null })).toEqual({
      request: null,
      error: VISUAL_PRICING_FIELDS_REQUIRED,
    });
    expect(toVisualPricingRequest({ ...FORM, productPrice: '0' })).toEqual({
      request: null,
      error: VISUAL_PRICING_PRICE_NOT_VALID,
    });
  });
});
