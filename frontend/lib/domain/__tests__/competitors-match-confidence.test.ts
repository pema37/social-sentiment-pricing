// frontend/lib/domain/__tests__/competitors-match-confidence.test.ts
//
// BUG-105: competitorProductToFormData must keep a match confidence of zero. Only a missing
// confidence (null or undefined) falls back to the default '1.0'; any value the record holds
// is shown as it is. The backend stores match_confidence as a non-null Decimal between 0 and 1
// (models/competitor_product.py) and sends it as a string, so zero arrives as "0.00".

import { describe, it, expect } from 'vitest';
import {
  competitorProductToFormData,
  formDataToUpdateCompetitorProduct,
} from '../competitors';
import type { CompetitorProduct } from '@/types/competitor';

/**
 * A record as the form gets it from the network: decoded JSON, which TypeScript cannot vouch
 * for. Used for values the declared type does not allow (a number, null) but a response could
 * still carry.
 */
function overTheWire(record: object): Partial<CompetitorProduct> {
  return JSON.parse(JSON.stringify(record));
}

const confidenceOf = (record: Partial<CompetitorProduct>) =>
  competitorProductToFormData(record).match_confidence;

describe('competitorProductToFormData: match_confidence', () => {
  describe('keeps a confidence of zero', () => {
    it('as the backend sends it ("0.00")', () => {
      expect(confidenceOf({ match_confidence: '0.00' })).toBe('0.00');
    });

    it('as the string "0"', () => {
      expect(confidenceOf({ match_confidence: '0' })).toBe('0');
    });

    it('as the number 0', () => {
      expect(confidenceOf(overTheWire({ match_confidence: 0 }))).toBe('0');
    });
  });

  describe('falls back to 1.0 only when there is no confidence', () => {
    it('null', () => {
      expect(confidenceOf(overTheWire({ match_confidence: null }))).toBe('1.0');
    });

    it('undefined', () => {
      expect(confidenceOf({ match_confidence: undefined })).toBe('1.0');
    });

    it('a record without the field', () => {
      expect(confidenceOf({ competitor_product_name: 'Blue Mug' })).toBe('1.0');
    });
  });

  describe('keeps any other value as it is', () => {
    it('a string confidence', () => {
      expect(confidenceOf({ match_confidence: '0.85' })).toBe('0.85');
    });

    it('full confidence', () => {
      expect(confidenceOf({ match_confidence: '1.00' })).toBe('1.00');
    });

    it('a numeric confidence', () => {
      expect(confidenceOf(overTheWire({ match_confidence: 0.5 }))).toBe('0.5');
    });

    it('an empty string (not null or undefined, so not replaced by 1.0)', () => {
      expect(confidenceOf({ match_confidence: '' })).toBe('');
    });
  });

  it('a zero-confidence link that is edited and saved still sends zero', () => {
    const form = competitorProductToFormData({
      competitor_product_name: 'Blue Mug',
      match_confidence: '0.00',
    });
    expect(formDataToUpdateCompetitorProduct(form).match_confidence).toBe('0.00');
  });
});
