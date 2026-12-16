import * as Sentry from "@sentry/nextjs";
import { stripPii, stripPiiFromBreadcrumb, stripPiiFromTransaction } from "@/lib/sentry";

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
  ignoreErrors: [
    "Network request failed",
    "Failed to fetch",
    "AbortError",
  ],
});
