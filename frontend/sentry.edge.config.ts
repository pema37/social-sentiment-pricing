import * as Sentry from "@sentry/nextjs";
import { sentryEnvironment, stripPii, stripPiiFromBreadcrumb, stripPiiFromTransaction } from "@/lib/sentry";

Sentry.init({
  dsn: process.env.NEXT_PUBLIC_SENTRY_DSN,
  tracesSampleRate: 0.1,
  enabled: process.env.NODE_ENV === "production",
  environment: sentryEnvironment(),
  beforeSend: stripPii,
  beforeSendTransaction: stripPiiFromTransaction,
  beforeBreadcrumb: stripPiiFromBreadcrumb,
});



