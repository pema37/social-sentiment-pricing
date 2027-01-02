// frontend/lib/domain/__tests__/currencies.test.ts

import { describe, it, expect } from 'vitest';
import { CURRENCY_CODES, canBeCompared, foundPriceText } from '../currencies';

describe('canBeCompared', () => {
  it.each([
    ['CAD', 'CAD', true],
    ['CAD', 'EUR', false],
    ['', 'EUR', true],
    ['CAD', null, true],
    [undefined, undefined, true],
  ])('%s and %s: %s', (one, other, comparable) => {
    expect(canBeCompared(one, other)).toBe(comparable);
    expect(canBeCompared(other, one)).toBe(comparable);
  });
});

describe('CURRENCY_CODES', () => {
  it('holds currencies the browser can format, each once and in order', () => {
    expect(CURRENCY_CODES).toEqual([...new Set(CURRENCY_CODES)].sort());
    for (const currency of CURRENCY_CODES) {
      expect(new Intl.NumberFormat('en-US', { style: 'currency', currency }).format(1)).toContain('1');
    }
  });
});

it('foundPriceText has no sign while nobody knows whose "$" it is', () => {
  expect(foundPriceText('1049.9', 'EUR')).toBe('€1,049.90');
  expect(foundPriceText('49.99', '')).toBe('49.99');
  for (const price of [null, '', 'n/a']) expect(foundPriceText(price, 'EUR')).toBe('Price N/A');
});
