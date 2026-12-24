// frontend/lib/domain/__tests__/price-history.test.ts

/**
 * The rows of a product's price history (GET /api/v1/products/{id}/price-history), as the
 * product page's Price History card shows them.
 *
 * audit-r2-3: the card read a `price` the API does not send (it sends old_price and new_price,
 * Decimals as text) and parsed it as it came, so every row read "$NaN". A price that is missing
 * or not a number is null now (the card shows a dash), and the API's new_price is read.
 */

import { describe, it, expect } from 'vitest';
import { priceHistoryRows, priceValue } from '@/lib/domain/price-history';

/** One entry as the API sends it (backend PriceHistoryEntry; Decimals are sent as text). */
function apiEntry(fields: Record<string, unknown>) {
  return {
    id: 'ph-1',
    product_id: 'p-1',
    old_price: '24.99',
    new_price: '29.99',
    change_percent: '20.01',
    change_reason: 'manual',
    recommendation_id: null,
    revenue_before: null,
    revenue_after: null,
    revenue_impact: null,
    created_at: '2026-12-10T09:30:00Z',
    ...fields,
  };
}

describe('priceValue', () => {
  it.each([
    ['29.99', 29.99],
    [' 19.5 ', 19.5],
    ['0', 0],
    [42, 42],
    [0, 0],
  ])('reads %j as %j', (value, expected) => {
    expect(priceValue(value)).toBe(expected);
  });

  it.each([
    ['missing', undefined],
    ['null', null],
    ['empty', ''],
    ['blank', '   '],
    ['not a number', 'abc'],
    ['a number followed by text', '12abc'],
    ['NaN', Number.NaN],
    ['infinite', Number.POSITIVE_INFINITY],
    ['an object', { amount: 12 }],
    ['a boolean', true],
  ])('is null for a value that is %s', (_label, value) => {
    expect(priceValue(value)).toBeNull();
  });
});

describe('priceHistoryRows', () => {
  it("reads the API's entries: the price after the change, the price before it, and the change", () => {
    const rows = priceHistoryRows([
      apiEntry({ id: 'ph-2', old_price: '24.99', new_price: '29.99', change_reason: 'recommendation_applied' }),
      apiEntry({ id: 'ph-1', old_price: '19.99', new_price: '24.99', created_at: '2026-12-01T08:00:00Z' }),
    ]);

    expect(rows).toHaveLength(2);
    expect(rows[0]).toMatchObject({
      id: 'ph-2',
      price: 29.99,
      previousPrice: 24.99,
      reason: 'recommendation_applied',
      date: '2026-12-10T09:30:00Z',
    });
    expect(rows[0].changePercent).toBeCloseTo(20.008, 3);
    expect(rows[1]).toMatchObject({ id: 'ph-1', price: 24.99, previousPrice: 19.99, date: '2026-12-01T08:00:00Z' });
    expect(rows[1].changePercent).toBeCloseTo(25.013, 3);
  });

  it('knows no price for an entry without new_price and old_price: nothing stands in for them', () => {
    const rows = priceHistoryRows([{ id: 'a', price: '20' }, apiEntry({ id: 'b', old_price: undefined }), apiEntry({})]);

    expect(rows.slice(0, 2).map((row) => [row.price, row.previousPrice, row.changePercent])).toEqual([
      [null, null, null],
      [29.99, null, null],
    ]);
  });

  it('has no price, and no change, for a price that is missing or not a number', () => {
    const rows = priceHistoryRows([
      apiEntry({ id: 'missing', new_price: undefined }),
      apiEntry({ id: 'text', new_price: 'abc' }),
      apiEntry({ id: 'null', new_price: null, old_price: null }),
    ]);

    expect(rows.map((row) => [row.id, row.price, row.changePercent])).toEqual([
      ['missing', null, null],
      ['text', null, null],
      ['null', null, null],
    ]);
  });

  it('has no change from a price of 0, or from a price before it that is not known', () => {
    const rows = priceHistoryRows([
      apiEntry({ id: 'from-zero', old_price: '0', new_price: '10' }),
      apiEntry({ id: 'unknown-before', old_price: 'n/a', new_price: '10' }),
    ]);

    expect(rows[0].changePercent).toBeNull();
    // An unreadable price before it: the older entry's price is not used in its place
    expect(rows[1]).toMatchObject({ previousPrice: null, changePercent: null });
  });

  it('has no date for one that is missing or not a date, and no reason for one that is not text', () => {
    const rows = priceHistoryRows([
      apiEntry({ created_at: 'yesterday', change_reason: 7 }),
      apiEntry({ created_at: undefined, change_reason: '' }),
    ]);

    expect(rows.map((row) => [row.date, row.reason])).toEqual([
      [null, null],
      [null, null],
    ]);
  });

  it('keeps an id only when the entry has one', () => {
    const rows = priceHistoryRows([apiEntry({ id: '' }), apiEntry({ id: 12 }), null, 'not an entry']);

    expect(rows.map((row) => row.id)).toEqual([null, null, null, null]);
    expect(rows.slice(2).map((row) => row.price)).toEqual([null, null]);
  });
});
