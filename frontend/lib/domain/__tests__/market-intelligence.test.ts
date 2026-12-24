// frontend/lib/domain/__tests__/market-intelligence.test.ts

/**
 * R9-H: the pure rules of the Market Intelligence page (lib/domain/market-intelligence.ts): the
 * bounds of POST /api/v1/market-intelligence/analyze, checked before anything is sent, and
 * the position of the recommended price in its range.
 */

import { describe, it, expect } from 'vitest';
import {
  MARKET_BRAND_TOO_LONG,
  MARKET_CATEGORY_TOO_LONG,
  MARKET_FEATURE_TOO_LONG,
  MARKET_NAME_REQUIRED,
  MARKET_NAME_TOO_LONG,
  MARKET_PRICE_NOT_VALID,
  MARKET_TOO_MANY_FEATURES,
  isMarketFormComplete,
  marketFeatures,
  marketFormError,
  marketRangePosition,
  toMarketIntelligenceRequest,
  type MarketIntelligenceForm,
} from '@/lib/domain/market-intelligence';

const FORM: MarketIntelligenceForm = {
  productName: 'Air Max 90',
  currentPrice: '',
  currency: 'USD',
  brand: '',
  category: '',
  features: '',
};

describe('marketFeatures', () => {
  it('splits on commas, trims and drops empty ones', () => {
    expect(marketFeatures(' Air, ,Retro ,, Leather ')).toEqual(['Air', 'Retro', 'Leather']);
    expect(marketFeatures('')).toEqual([]);
  });
});

describe('isMarketFormComplete', () => {
  it('needs a product name', () => {
    expect(isMarketFormComplete(FORM)).toBe(true);
    expect(isMarketFormComplete({ ...FORM, productName: '   ' })).toBe(false);
  });
});

describe('marketFormError', () => {
  it('takes a form within the bounds', () => {
    expect(marketFormError(FORM)).toBeNull();
    expect(
      marketFormError({
        productName: 'x'.repeat(200),
        currentPrice: '0.01',
        currency: 'USD',
        brand: 'b'.repeat(100),
        category: 'c'.repeat(100),
        features: Array.from({ length: 20 }, () => 'f'.repeat(200)).join(','),
      })
    ).toBeNull();
  });

  it('refuses each field over its bound', () => {
    expect(marketFormError({ ...FORM, productName: 'x'.repeat(201) })).toBe(MARKET_NAME_TOO_LONG);
    expect(marketFormError({ ...FORM, brand: 'b'.repeat(101) })).toBe(MARKET_BRAND_TOO_LONG);
    expect(marketFormError({ ...FORM, category: 'c'.repeat(101) })).toBe(MARKET_CATEGORY_TOO_LONG);
    expect(marketFormError({ ...FORM, features: Array.from({ length: 21 }, (_, i) => `f${i}`).join(',') })).toBe(
      MARKET_TOO_MANY_FEATURES
    );
    expect(marketFormError({ ...FORM, features: `ok, ${'f'.repeat(201)}` })).toBe(MARKET_FEATURE_TOO_LONG);
  });

  it('counts characters, not UTF-16 units', () => {
    expect(marketFormError({ ...FORM, productName: '😀'.repeat(200) })).toBeNull();
  });

  it.each(['0', '-5', 'abc', '0.001', '0.0099', '100000000', '1e400', 'Infinity'])(
    'refuses the price %s, as the route does',
    (currentPrice) => {
      expect(marketFormError({ ...FORM, currentPrice })).toBe(MARKET_PRICE_NOT_VALID);
    }
  );

  it.each(['0.01', '19.99', '99999999.99', '  '])('takes the price "%s"', (currentPrice) => {
    expect(marketFormError({ ...FORM, currentPrice })).toBeNull();
  });

  it('says which prices it takes', () => {
    expect(MARKET_PRICE_NOT_VALID).toBe('The current price must be a number from 0.01 to 99,999,999.99.');
  });
});

describe('toMarketIntelligenceRequest', () => {
  it('builds the request with trimmed texts, leaving out empty fields', () => {
    expect(
      toMarketIntelligenceRequest({
        productName: ' Air Max 90 ',
        currentPrice: '129.5',
        currency: 'GBP',
        brand: ' Nike ',
        category: '',
        features: 'Air, Retro',
      })
    ).toEqual({
      request: {
        productName: 'Air Max 90',
        currentPrice: 129.5,
        currency: 'GBP',
        brand: 'Nike',
        features: ['Air', 'Retro'],
      },
      error: null,
    });
  });

  it('names the currency without a price too: the recommendation is made in it', () => {
    expect(toMarketIntelligenceRequest({ ...FORM, currency: 'EUR' })).toEqual({
      request: { productName: 'Air Max 90', currency: 'EUR' },
      error: null,
    });
  });

  it('says why it cannot send a form', () => {
    expect(toMarketIntelligenceRequest({ ...FORM, productName: '' })).toEqual({ request: null, error: MARKET_NAME_REQUIRED });
    expect(toMarketIntelligenceRequest({ ...FORM, currentPrice: '-1' })).toEqual({
      request: null,
      error: MARKET_PRICE_NOT_VALID,
    });
  });
});

describe('marketRangePosition', () => {
  const at = (recommended_price: number, price_range_low = 100, price_range_high = 200) =>
    marketRangePosition({ recommended_price, price_range_low, price_range_high });

  it('places the price in its range, in percent', () => {
    expect(at(100)).toBe(0);
    expect(at(150)).toBe(50);
    expect(at(200)).toBe(100);
  });

  it('keeps the marker inside the bar for a price outside the range', () => {
    expect(at(50)).toBe(0);
    expect(at(260)).toBe(100);
  });

  it('is the middle for an empty or reversed range', () => {
    expect(at(120, 120, 120)).toBe(50);
    expect(at(120, 200, 100)).toBe(50);
  });
});
