// frontend/lib/domain/__tests__/confidence.test.ts

/**
 * One set of confidence bands for the pricing screens (review F4, 2026-12-23): High from 0.8,
 * Medium from 0.6, Low below. The screens each had their own (0.8 / 0.6, 0.8 / 0.5, 0.7 / 0.5 /
 * 0.3 and 0.5 / 0.3).
 */

import { describe, it, expect } from 'vitest';
import { confidenceLevel, confidenceValue } from '@/lib/domain/confidence';

describe('confidenceLevel', () => {
  it.each([
    [1, 'high'],
    [0.8, 'high'],
    [0.79, 'medium'],
    [0.6, 'medium'],
    [0.59, 'low'],
    [0, 'low'],
  ])('calls %f %s', (score, level) => {
    expect(confidenceLevel(score)).toBe(level);
  });

  it("reads the API's scores, which come as text", () => {
    expect(confidenceLevel('0.80')).toBe('high');
    expect(confidenceLevel('0.65')).toBe('medium');
    expect(confidenceLevel('0.30')).toBe('low');
  });
});

describe('confidenceValue', () => {
  it.each([
    ['0.72', 0.72],
    [0.72, 0.72],
    [1.4, 1],
    [-0.2, 0],
  ])('reads %j as %f', (score, value) => {
    expect(confidenceValue(score)).toBe(value);
  });

  it.each([
    ['missing', undefined],
    ['null', null],
    ['empty', ''],
    ['not a number', 'abc'],
  ])('is 0 for a score that is %s: nothing says that it is sure', (_label, score) => {
    expect(confidenceValue(score)).toBe(0);
    expect(confidenceLevel(score)).toBe('low');
  });
});
