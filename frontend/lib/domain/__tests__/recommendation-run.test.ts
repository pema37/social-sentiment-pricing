import { describe, expect, it } from 'vitest';
import { pauseBeforeReload, runMessage } from '../recommendation-run';

const counts = { message: '', products_checked: 8, recommendations_created: 0, results: [] };

describe('runMessage', () => {
  it.each([
    [1, '1 product is being worked on in the background'],
    [26, '26 products are being worked on in the background'],
  ])('says that %i products are worked on in the background', (products, title) => {
    expect(runMessage({ ...counts, products_checked: 0, queued: true, products_queued: products })).toEqual({
      kind: 'info',
      title,
      description: 'New recommendations appear on this page as they are ready. You can leave it meanwhile.',
    });
  });

  it.each([
    [1, undefined, 'Generated 1 recommendation from 8 products', undefined],
    [4, 0, 'Generated 4 recommendations from 8 products', undefined],
    [4, 1, 'Generated 4 recommendations from 8 products', '1 price was changed automatically.'],
    [4, 3, 'Generated 4 recommendations from 8 products', '3 prices were changed automatically.'],
  ])('counts %s new ones, %s of them applied at once', (created, applied, title, description) => {
    expect(runMessage({ ...counts, recommendations_created: created, recommendations_applied: applied })).toEqual({
      kind: 'success',
      title,
      description,
    });
  });

  it('says that there is nothing new', () => {
    expect(runMessage(counts)).toEqual({
      kind: 'info',
      title: 'Checked 8 products. No new recommendations needed.',
      description: 'Products may already be optimally priced or no rules matched.',
    });
  });
});

describe('pauseBeforeReload', () => {
  it('waits longer each time, for about an hour in all', () => {
    const pauses = [];
    for (let pause = pauseBeforeReload(0); pause !== null; pause = pauseBeforeReload(pauses.length)) pauses.push(pause);

    expect(pauses[0]).toBe(15_000);
    expect(pauses).toEqual([...pauses].sort((a, b) => a - b));
    expect(new Set(pauses).size).toBe(pauses.length);
    expect(pauses.reduce((sum, pause) => sum + pause, 0) / 60_000).toBeCloseTo(60, -1);
  });
});
