// frontend/instrumentation.ts
// Next.js calls register() once in each server runtime (Node.js, and edge for middleware.ts)
// before that runtime answers a request. Until this file existed nothing loaded the two Sentry
// configs, so the server never started Sentry (BUG-591, 2026-12-23).

import * as Sentry from "@sentry/nextjs";

export async function register() {
  if (process.env.NEXT_RUNTIME === "nodejs") {
    await import("./sentry.server.config");
  }
  if (process.env.NEXT_RUNTIME === "edge") {
    await import("./sentry.edge.config");
  }
}

// Next.js calls it with every error it catches while it answers a request.
export const onRequestError = Sentry.captureRequestError;
