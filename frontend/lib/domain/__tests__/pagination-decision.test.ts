// frontend/lib/domain/__tests__/pagination-decision.test.ts

/**
 * FE-V-1: the alerts inbox moved the page index on a cached answer, which may be minutes old
 * (an answer from when the list was shorter): the merchant was sent back to the first page for
 * as long as the answer stayed in the cache (5 minutes). Only an answer fetched for the page
 * shown moves it now; a cached one is asked again first.
 */

import { describe, it, expect } from 'vitest';
import { pageIndexDecision } from '@/lib/domain/pagination';

describe('pageIndexDecision', () => {
  it.each([
    ['a fresh answer', true],
    ['a cached answer', false],
  ])('keeps a page that %s still has', (_label, fresh) => {
    expect(pageIndexDecision(1, 3, fresh)).toEqual({ action: 'keep' });
    expect(pageIndexDecision(0, 0, fresh)).toEqual({ action: 'keep' });
  });

  it('moves a page past the end of a fresh answer to its new last page', () => {
    expect(pageIndexDecision(2, 2, true)).toEqual({ action: 'move', page: 1 });
    expect(pageIndexDecision(1, 0, true)).toEqual({ action: 'move', page: 0 });
  });

  it('asks again before moving a page that only a cached answer says is past the end', () => {
    expect(pageIndexDecision(2, 2, false)).toEqual({ action: 'confirm' });
    expect(pageIndexDecision(1, 0, false)).toEqual({ action: 'confirm' });
  });

  it('keeps the page when the page count is not a number, fresh or not', () => {
    expect(pageIndexDecision(2, Number.NaN, true)).toEqual({ action: 'keep' });
    expect(pageIndexDecision(2, undefined, false)).toEqual({ action: 'keep' });
  });
});
