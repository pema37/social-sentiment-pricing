// frontend/instrumentation-client.ts
// Next.js loads this file in the browser before the app starts, with either bundler.
//
// It was sentry.client.config.ts until BUG-591 (2026-12-23). @sentry/nextjs puts that file
// into webpack bundles only, and `next build` uses Turbopack since Next.js 16, so no build
// started Sentry in the browser. Do not add it back: a webpack build would load both.

import * as Sentry from "@sentry/nextjs";
import { stripPii, stripPiiFromBreadcrumb, stripPiiFromSpan, stripPiiFromTransaction } from "@/lib/sentry";

Sentry.init({
  dsn: process.env.NEXT_PUBLIC_SENTRY_DSN,
  tracesSampleRate: 0.1,
  replaysSessionSampleRate: 0.1,
  replaysOnErrorSampleRate: 1.0,
  enabled: process.env.NODE_ENV === "production",
  environment: process.env.NODE_ENV,
  beforeSend: stripPii,
  // BUG-352: a password-reset link holds its token in the page URL until the page
  // removes it, so transactions and breadcrumbs are cleaned too, not only errors.
  beforeSendTransaction: stripPiiFromTransaction,
  beforeBreadcrumb: stripPiiFromBreadcrumb,
  // A page's slowest interaction is sent as a span of its own, which only this hook sees.
  beforeSendSpan: stripPiiFromSpan,
  ignoreErrors: [
    "Network request failed",
    "Failed to fetch",
    "AbortError",
  ],
});

// Next.js calls it when an App Router navigation starts; Sentry times the navigation.
export const onRouterTransitionStart = Sentry.captureRouterTransitionStart;
