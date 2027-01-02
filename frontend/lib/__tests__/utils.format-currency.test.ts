// frontend/lib/__tests__/utils.format-currency.test.ts
//
// BUG-687 (2026-12-31): one way to write an amount, in the currency the API names.

import { describe, it, expect } from 'vitest';
import { currencySign, formatCurrency } from '@/lib/utils';

describe('formatCurrency', () => {
  it.each([
    ['USD', '$1,234.50'],
    ['CAD', 'CA$1,234.50'],
    ['EUR', '€1,234.50'],
    ['GBP', '£1,234.50'],
    ['CHF', 'CHF 1,234.50'],
    ['JPY', '¥1,235'],
  ])('writes an amount in %s', (currency, text) => {
    expect(formatCurrency(1234.5, currency).replace(/\u00a0/g, ' ')).toBe(text);
  });

  it.each([undefined, null, '', 'E', 'EURO', '12.'])('writes dollars when the currency is %j', (currency) => {
    expect(formatCurrency(1234.5, currency)).toBe('$1,234.50');
    expect(currencySign(currency)).toBe('$');
  });

  it('reads an amount sent as text, and takes one that is missing or no number for 0', () => {
    expect(formatCurrency('19.99', 'EUR')).toBe('€19.99');
    for (const amount of [null, undefined, '', 'n/a', NaN]) expect(formatCurrency(amount, 'EUR')).toBe('€0.00');
  });

  it('leaves the decimals out where they say nothing', () => {
    expect(formatCurrency('1234.56', 'EUR', { maximumFractionDigits: 0 })).toBe('€1,235');
  });
});

it('currencySign says what stands before an amount', () => {
  expect(['USD', 'CAD', 'EUR', 'CHF'].map(currencySign)).toEqual(['$', 'CA$', '€', 'CHF']);
});
