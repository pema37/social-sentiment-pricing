// @vitest-environment node
// frontend/__tests__/csp-local-images.test.ts
//
// The Visual Pricing form previews the chosen screenshot from URL.createObjectURL, a blob: address.
// The policy's img-src did not list blob:, which neither 'self' nor https: covers, so browsers showed
// a broken image. Only images may come from blob:.

import { describe, it, expect, vi } from 'vitest';
import { NextRequest } from 'next/server';
import { middleware } from '@/middleware';
import nextConfig from '@/next.config';

// next.config.ts wraps itself in Sentry's build plugin when a DSN is set.
vi.mock('@sentry/nextjs', () => ({ withSentryConfig: <T>(config: T): T => config }));

/** The sources of each directive in a policy. */
function directives(policy: string | null | undefined): Map<string, string[]> {
  return new Map(
    (policy ?? '')
      .split(';')
      .map((directive) => directive.trim().split(/\s+/))
      .filter(([name]) => name)
      .map(([name, ...sources]) => [name, sources])
  );
}

async function policies(): Promise<[string, Map<string, string[]>][]> {
  const response = middleware(
    new NextRequest(new URL('/pricing/visual', 'https://app.example'), { headers: { cookie: 'ssp_auth=1' } })
  );
  const headers = ((await nextConfig.headers?.()) ?? []).flatMap((rule) => rule.headers);
  const configured = headers.find((header) => header.key.toLowerCase() === 'content-security-policy');
  return [
    ['middleware.ts', directives(response.headers.get('content-security-policy'))],
    ['next.config.ts', directives(configured?.value)],
  ];
}

describe('the policy and images made in the browser', () => {
  it('lets the preview of a chosen screenshot show', async () => {
    for (const [file, policy] of await policies()) {
      expect(policy.get('img-src'), file).toContain('blob:');
    }
  });

  it('lets nothing else come from blob:', async () => {
    for (const [file, policy] of await policies()) {
      expect(policy.has('default-src'), file).toBe(true);
      const allowed = [...policy].filter(([, sources]) => sources.includes('blob:')).map(([name]) => name);
      expect(allowed, file).toEqual(['img-src']);
    }
  });
});
