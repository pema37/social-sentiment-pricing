import * as Sentry from "@sentry/nextjs";
import { stripPii, stripPiiFromBreadcrumb, stripPiiFromTransaction } from "@/lib/sentry";

Sentry.init({
  dsn: process.env.NEXT_PUBLIC_SENTRY_DSN,
  tracesSampleRate: 0.1,
  enabled: process.env.NODE_ENV === "production",
  environment: process.env.NODE_ENV,
  beforeSend: stripPii,
  beforeSendTransaction: stripPiiFromTransaction,
  beforeBreadcrumb: stripPiiFromBreadcrumb,
});



