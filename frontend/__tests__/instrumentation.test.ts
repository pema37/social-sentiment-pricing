// @vitest-environment node
// frontend/__tests__/instrumentation.test.ts
//
// BUG-591 (2026-12-23): who starts Sentry, and with which hooks.
//
// `next build` on Next.js 16 bundles with Turbopack, and @sentry/nextjs puts
// sentry.client.config.ts into the browser's bundle through its webpack plugin only. The server
// and edge configs were loaded by nothing either: that is the work of instrumentation.ts, which
// the app did not have. So a built app never started Sentry, and the hooks of lib/sentry.ts
// never ran. Next.js itself loads instrumentation-client.ts in the browser and instrumentation.ts
// on the server, with either bundler.
//
// What the hooks take out of an event is in lib/__tests__/sentry-redaction.test.ts.

import { existsSync } from 'node:fs';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest';

const ROOT = join(__dirname, '..');
const DSN = 'https://public@o0.ingest.sentry.io/1';

const sdk = vi.hoisted(() => ({
  init: vi.fn(),
  captureRouterTransitionStart: vi.fn(),
  captureRequestError: vi.fn(),
}));
vi.mock('@sentry/nextjs', () => sdk);

beforeEach(() => {
  vi.resetModules();
  sdk.init.mockClear();
  vi.stubEnv('NODE_ENV', 'production');
  vi.stubEnv('NEXT_PUBLIC_SENTRY_DSN', DSN);
  vi.stubEnv('VERCEL_ENV', undefined);
  vi.stubEnv('VERCEL_GIT_COMMIT_REF', undefined);
});

afterEach(() => {
  vi.doUnmock('@/sentry.server.config');
  vi.doUnmock('@/sentry.edge.config');
  vi.unstubAllEnvs();
});

/** What a file hands to Sentry.init when it is loaded, and lib/sentry.ts as that file sees it. */
async function started(load: () => Promise<unknown>) {
  await load();
  expect(sdk.init).toHaveBeenCalledTimes(1);
  return { options: sdk.init.mock.calls[0][0], hooks: await import('@/lib/sentry') };
}

const STARTERS: [string, () => Promise<unknown>][] = [
  ['instrumentation-client.ts', () => import('@/instrumentation-client')],
  ['sentry.server.config.ts', () => import('@/sentry.server.config')],
  ['sentry.edge.config.ts', () => import('@/sentry.edge.config')],
];

describe.each(STARTERS)('%s', (_file, load) => {
  it('starts Sentry once, with the hooks that clean errors, transactions and breadcrumbs', async () => {
    const { options, hooks } = await started(load);

    expect(options).toMatchObject({
      dsn: DSN,
      tracesSampleRate: 0.1,
      enabled: true,
      environment: 'production',
    });
    expect(options.beforeSend).toBe(hooks.stripPii);
    expect(options.beforeSendTransaction).toBe(hooks.stripPiiFromTransaction);
    expect(options.beforeBreadcrumb).toBe(hooks.stripPiiFromBreadcrumb);
  });

  it('gives Sentry nowhere to send to without a DSN', async () => {
    vi.stubEnv('NEXT_PUBLIC_SENTRY_DSN', undefined);

    const { options } = await started(load);

    expect(options.dsn).toBeUndefined();
  });

  it('is off outside production', async () => {
    vi.stubEnv('NODE_ENV', 'development');

    const { options } = await started(load);

    expect(options.enabled).toBe(false);
    expect(options.environment).toBe('development');
  });

  // BUG-1129: staging and production are a Vercel project each, and NODE_ENV and VERCEL_ENV are
  // "production" in what either serves. The staging project previews main, too, with staging's API.
  it.each([
    ['staging', 'develop', 'production'],
    ['production', 'main', 'production'],
    ['preview', 'fix/some-bug', 'preview'],
    ['preview', 'main', 'preview'],
  ])('files events under %s when Vercel deploys %s as %s', async (environment, branch, kind) => {
    vi.stubEnv('VERCEL_GIT_COMMIT_REF', branch);
    vi.stubEnv('VERCEL_ENV', kind);

    const { options } = await started(load);

    expect(options.environment).toBe(environment);
  });
});

describe('instrumentation-client.ts, in the browser', () => {
  it('keeps the errors out that sentry.client.config.ts kept out', async () => {
    const { options } = await started(() => import('@/instrumentation-client'));

    expect(options.ignoreErrors).toEqual(['Network request failed', 'Failed to fetch', 'AbortError']);
  });

  // The browser has no environment variables: it knows what next.config.ts names, as of the build.
  it('gets what Vercel says about the deployment from the build', async () => {
    vi.stubEnv('NEXT_PUBLIC_SENTRY_DSN', undefined); // else the config is Sentry's wrapping of it
    vi.stubEnv('VERCEL_GIT_COMMIT_REF', 'develop');
    vi.stubEnv('VERCEL_ENV', 'production');

    const { default: config } = await import('@/next.config');

    expect(config.env).toMatchObject({ VERCEL_GIT_COMMIT_REF: 'develop', VERCEL_ENV: 'production' });
  });

  // The browser sends a page's slowest interaction as a span of its own, which only this hook sees.
  it('cleans the spans that are sent outside a transaction', async () => {
    const { options, hooks } = await started(() => import('@/instrumentation-client'));

    expect(options.beforeSendSpan).toBeTypeOf('function');
    expect(options.beforeSendSpan).toBe(hooks.stripPiiFromSpan);
  });

  it('hands the App Router navigations to Sentry', async () => {
    const { onRouterTransitionStart } = await import('@/instrumentation-client');

    expect(onRouterTransitionStart).toBe(sdk.captureRouterTransitionStart);
  });

  // A webpack build (next build --webpack) still injects that file, and would start Sentry twice.
  it.each(['ts', 'js'])('has no sentry.client.config.%s beside it', (extension) => {
    expect(existsSync(join(ROOT, `sentry.client.config.${extension}`))).toBe(false);
  });
});

describe('instrumentation.ts, on the server', () => {
  it.each([
    ['nodejs', ['sentry.server.config']],
    ['edge', ['sentry.edge.config']],
    [undefined, []],
  ])('with NEXT_RUNTIME %s, register() loads %j', async (runtime, expected) => {
    const loaded: string[] = [];
    vi.doMock('@/sentry.server.config', () => {
      loaded.push('sentry.server.config');
      return {};
    });
    vi.doMock('@/sentry.edge.config', () => {
      loaded.push('sentry.edge.config');
      return {};
    });
    vi.stubEnv('NEXT_RUNTIME', runtime);

    const { register } = await import('@/instrumentation');
    expect(loaded).toEqual([]);
    await register();

    expect(loaded).toEqual(expected);
  });

  it('hands the errors Next.js catches while it answers a request to Sentry', async () => {
    const { onRequestError } = await import('@/instrumentation');

    expect(onRequestError).toBe(sdk.captureRequestError);
  });
});
