// frontend/lib/domain/__tests__/pagination.test.ts

import { describe, it, expect } from 'vitest';
import { clampPageIndex } from '@/lib/domain/pagination';

describe('clampPageIndex', () => {
  it.each([
    ['the first page', 0, 3, 0],
    ['a middle page', 1, 3, 1],
    ['the last page', 2, 3, 2],
  ])('keeps %s of a list that still has it', (_label, page, totalPages, expected) => {
    expect(clampPageIndex(page, totalPages)).toBe(expected);
  });

  it.each([
    ['one page past the end', 1, 1, 0],
    ['several pages past the end', 4, 2, 1],
  ])('moves %s back to the last page', (_label, page, totalPages, expected) => {
    expect(clampPageIndex(page, totalPages)).toBe(expected);
  });

  it('goes to the first page when nothing is left', () => {
    expect(clampPageIndex(1, 0)).toBe(0);
    expect(clampPageIndex(0, 0)).toBe(0);
  });

  it('never returns a negative index', () => {
    expect(clampPageIndex(-1, 3)).toBe(0);
    expect(clampPageIndex(0, -2)).toBe(0);
  });

  it('keeps the page when the page count is not a number', () => {
    expect(clampPageIndex(2, Number.NaN)).toBe(2);
    expect(clampPageIndex(2, undefined as unknown as number)).toBe(2);
  });
});
