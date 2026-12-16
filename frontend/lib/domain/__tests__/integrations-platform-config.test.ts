// frontend/lib/domain/__tests__/integrations-platform-config.test.ts
//
// BUG-476: getPlatformConfig is the one place that turns an integration's platform, as the API
// sent it, into its PLATFORM_CONFIGS entry. It returns null for anything PLATFORM_CONFIGS has no
// own entry for, so the integration card and the detail page can show a generic name and icon
// instead of crashing on config.logo (or showing "Object" for an inherited key).

import { describe, it, expect } from 'vitest';
import { PLATFORM_CONFIGS } from '@/types/integration';
import * as domain from '@/lib/domain';
import { getPlatformConfig, UNKNOWN_PLATFORM_NAME } from '../integrations';

describe('getPlatformConfig', () => {
  it.each(['shopify', 'woocommerce'] as const)('returns the PLATFORM_CONFIGS entry for %s', (platform) => {
    expect(getPlatformConfig(platform)).toBe(PLATFORM_CONFIGS[platform]);
  });

  it('returns the matching config for every platform in PLATFORM_CONFIGS', () => {
    const platforms = Object.keys(PLATFORM_CONFIGS);
    expect(platforms.length).toBeGreaterThan(0);
    for (const platform of platforms) {
      expect(getPlatformConfig(platform)?.id).toBe(platform);
    }
  });

  it.each([
    ['a platform the frontend does not know yet', 'bigcommerce'],
    ['an empty string', ''],
    ['null', null],
    ['undefined', undefined],
    ['a number', 42],
    ['a boolean', true],
    ['an empty object', {}],
    // A property lookup turns these into the key 'shopify'; they are still not a platform string.
    ['an array holding a known platform', ['shopify']],
    ['an object whose toString gives a known platform', { toString: () => 'shopify' }],
    // Exact match only: the backend sends the lower-case enum values.
    ['a known platform in another case', 'Shopify'],
    ['a known platform with spaces around it', ' shopify '],
    ['the inherited key "constructor"', 'constructor'],
    ['the inherited key "toString"', 'toString'],
    ['the inherited key "__proto__"', '__proto__'],
    ['the inherited key "hasOwnProperty"', 'hasOwnProperty'],
    ['the inherited key "valueOf"', 'valueOf'],
  ])('returns null for %s', (_label, platform) => {
    expect(getPlatformConfig(platform)).toBeNull();
  });
});

describe('UNKNOWN_PLATFORM_NAME', () => {
  it('is the label shown for a platform without a config', () => {
    expect(UNKNOWN_PLATFORM_NAME).toBe('Unknown platform');
  });
});

describe('lib/domain barrel', () => {
  // lib/domain/index.ts re-exports this module with `export *`; a same-named export in another
  // domain module would make the name ambiguous there.
  it('re-exports the platform helpers from this module', () => {
    expect(typeof domain.getPlatformConfig).toBe('function');
    expect(domain.getPlatformConfig).toBe(getPlatformConfig);
    expect(domain.UNKNOWN_PLATFORM_NAME).toBe('Unknown platform');
  });
});
