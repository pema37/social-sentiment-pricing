// frontend/lib/domain/__tests__/launch-detector.test.ts

/**
 * R9-E: the Launch Detector form is checked before it is sent (the route's limits), and the
 * page's sample-data disclosure says what the signals are.
 */

import { describe, it, expect } from 'vitest';
import { LAUNCH_IMAGE_MAX_BYTES, LAUNCH_NAME_MAX_LENGTH } from '@/lib/api/launch';
import {
  LAUNCH_COMPETITOR_TOO_LONG,
  LAUNCH_IMAGE_TOO_LARGE,
  LAUNCH_NOT_AN_IMAGE,
  LAUNCH_PRODUCT_TOO_LONG,
  LAUNCH_SAMPLE_DATA_NOTE,
  LAUNCH_SOURCES_NOTE,
  isLaunchFormComplete,
  launchFormError,
  launchThreatLabel,
} from '@/lib/domain/launch-detector';

/** A Blob of `size` bytes without allocating them. */
function fakeImage(size: number, type = 'image/png'): Blob {
  return { size, type } as Blob;
}

describe('isLaunchFormComplete', () => {
  it('needs both names', () => {
    expect(isLaunchFormComplete({ competitor: 'Acme', yourProduct: 'Mug' })).toBe(true);
    expect(isLaunchFormComplete({ competitor: '', yourProduct: 'Mug' })).toBe(false);
    expect(isLaunchFormComplete({ competitor: 'Acme', yourProduct: '' })).toBe(false);
  });

  it('does not count blanks as a name', () => {
    expect(isLaunchFormComplete({ competitor: '   ', yourProduct: 'Mug' })).toBe(false);
    expect(isLaunchFormComplete({ competitor: 'Acme', yourProduct: '\t\n' })).toBe(false);
  });
});

describe('launchFormError', () => {
  it('takes a complete form without an image', () => {
    expect(launchFormError({ competitor: 'Acme', yourProduct: 'Mug' })).toBeNull();
    expect(launchFormError({ competitor: 'Acme', yourProduct: 'Mug', image: null })).toBeNull();
  });

  it('takes names of exactly the limit and refuses one character more', () => {
    const atLimit = 'a'.repeat(LAUNCH_NAME_MAX_LENGTH);
    expect(launchFormError({ competitor: atLimit, yourProduct: atLimit })).toBeNull();
    expect(launchFormError({ competitor: atLimit + 'a', yourProduct: 'Mug' })).toBe(LAUNCH_COMPETITOR_TOO_LONG);
    expect(launchFormError({ competitor: 'Acme', yourProduct: atLimit + 'a' })).toBe(LAUNCH_PRODUCT_TOO_LONG);
  });

  it('counts characters as the route does, not UTF-16 units', () => {
    // 255 emoji are 510 UTF-16 units but 255 characters: the route takes them.
    const emoji = '\u{1F680}'.repeat(LAUNCH_NAME_MAX_LENGTH);
    expect(emoji.length).toBe(2 * LAUNCH_NAME_MAX_LENGTH);
    expect(launchFormError({ competitor: emoji, yourProduct: 'Mug' })).toBeNull();
  });

  it('takes an image of exactly the limit and refuses one byte more', () => {
    expect(launchFormError({ competitor: 'Acme', yourProduct: 'Mug', image: fakeImage(LAUNCH_IMAGE_MAX_BYTES) })).toBeNull();
    expect(
      launchFormError({ competitor: 'Acme', yourProduct: 'Mug', image: fakeImage(LAUNCH_IMAGE_MAX_BYTES + 1) })
    ).toBe(LAUNCH_IMAGE_TOO_LARGE);
  });

  it('refuses a file that is not an image, whatever its size', () => {
    expect(launchFormError({ competitor: 'Acme', yourProduct: 'Mug', image: fakeImage(10, 'application/pdf') })).toBe(
      LAUNCH_NOT_AN_IMAGE
    );
    expect(launchFormError({ competitor: 'Acme', yourProduct: 'Mug', image: fakeImage(10, '') })).toBe(
      LAUNCH_NOT_AN_IMAGE
    );
  });

  it('refuses a GIF, and leaves every other image type to the route (BUG-720)', () => {
    for (const type of ['image/gif', 'IMAGE/GIF']) {
      expect(launchFormError({ competitor: 'Acme', yourProduct: 'Mug', image: fakeImage(10, type) })).toBe(
        LAUNCH_NOT_AN_IMAGE
      );
    }
    for (const type of ['image/png', 'image/jpeg', 'image/webp', 'IMAGE/PNG', 'image/bmp']) {
      expect(launchFormError({ competitor: 'Acme', yourProduct: 'Mug', image: fakeImage(10, type) })).toBeNull();
    }
  });

  it('uses the route texts for the image', () => {
    expect(LAUNCH_IMAGE_TOO_LARGE).toBe('Image too large. Maximum size is 10MB.');
    expect(LAUNCH_NOT_AN_IMAGE).toBe('File must be an image (PNG, JPEG, or WebP)');
  });
});

describe('LAUNCH_SOURCES_NOTE', () => {
  it('says what is read, and that finding nothing proves nothing', () => {
    expect(LAUNCH_SOURCES_NOTE).toMatch(/Reddit posts of the last 30 days that name the competitor \(20 at most\)/);
    expect(LAUNCH_SOURCES_NOTE).toMatch(/finding no post does not mean that nothing was launched/);
  });
});

describe('launchThreatLabel', () => {
  it.each([
    [false, false, 'Threat Level: '],
    [true, false, 'Threat Level (sample data): '],
    [false, true, 'Threat Level (launch not confirmed): '],
    [true, true, 'Threat Level (sample data, launch not confirmed): '],
  ])('simulated: %s, unconfirmed: %s', (isSimulated, isUnconfirmed, label) => {
    expect(launchThreatLabel({ isSimulated, isUnconfirmed })).toBe(label);
  });
});

describe('LAUNCH_SAMPLE_DATA_NOTE', () => {
  it('says the signals are examples and not the merchant’s competitors', () => {
    expect(LAUNCH_SAMPLE_DATA_NOTE).toMatch(/made-up examples/);
    expect(LAUNCH_SAMPLE_DATA_NOTE).toMatch(/not collected from your competitors/);
    // The route does analyse an uploaded screenshot; only the signals are examples.
    expect(LAUNCH_SAMPLE_DATA_NOTE).toMatch(/A screenshot you add is analysed as given/);
  });
});
