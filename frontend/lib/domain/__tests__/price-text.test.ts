// frontend/lib/domain/__tests__/price-text.test.ts
//
// BUG-624: "29,99" was read as 2999 and "1.299,00 €" as 1.299. The cases are those of price_alone in
// backend/tests/test_price_text.py, but for "1.299": a person's 1299 here, 1.299 in data there.

import { describe, it, expect } from 'vitest';
import { readPrice } from '../price-text';

const NBSP = ' ';

describe('readPrice', () => {
  it.each([
    ['29.99', 29.99],
    [' 29.99 ', 29.99],
    ['$29.99', 29.99],
    ['$1,234.56', 1234.56],
    ['29,99', 29.99],
    ['29,99 €', 29.99],
    ['€29,99', 29.99],
    ['1.299,00 €', 1299],
    [`1${NBSP}299,00${NBSP}€`, 1299],
    ['1 299,00 kr.', 1299],
    ["CHF 1'299.00", 1299],
    ['1.299.000', 1299000],
    ['₹1,29,999.50', 129999.5],
    ['US$29.99', 29.99],
    ['US $29.99', 29.99],
    ['$29.99 CAD', 29.99],
    ['29.99 US$', 29.99],
    ['RM 29.90', 29.9],
    ['S/ 29.90', 29.9],
    ['29,99 euros', 29.99],
    ['1,299', 1299],
    ['1.299', 1299],
    ['0,999', 0.999],
    ['1299.000', 1299],
    ['49', 49],
    ['0', 0],
  ])('%j is %d', (text, price) => {
    expect(readPrice(text)).toBe(price);
  });

  it.each([
    '',
    'free',
    '€',
    'about 29.99',
    '29.99 each',
    '$24.99 - $39.99',
    '20-30',
    '-5',
    '$-5',
    '(5.00)',
    '10%',
    '1.2.3',
    '1,2,3',
    '2026-12-21',
    '1e5',
    'NaN',
    'Infinity',
  ])('%j holds something else, or no price', (text) => {
    expect(readPrice(text)).toBeNull();
  });

  it('reads a long text in linear time', () => {
    const started = performance.now();
    for (const text of ['9'.repeat(50_000) + 'x', '9.'.repeat(50_000) + 'x', '9 '.repeat(50_000), ' '.repeat(50_000) + 'x']) {
      expect(readPrice(text)).toBeNull();
    }
    expect(performance.now() - started).toBeLessThan(2000);
  });
});
