// frontend/components/features/pricing/visual/VisualPricingPanels.tsx

/**
 * The read-only parts of the Visual Pricing page: its header, the error of the last run and
 * the note shown before a run. R9-H (2026-12-16): moved out of the page, unchanged but for
 * the error, which is now announced (role="alert").
 */

import { Camera } from "lucide-react";

export function VisualPricingHeader() {
  return (
    <div className="flex items-center gap-3">
      <div className="flex h-10 w-10 items-center justify-center rounded-lg bg-primary/10">
        <Camera className="h-5 w-5 text-primary" aria-hidden="true" />
      </div>
      <div>
        <h1 className="text-2xl font-bold">Visual Pricing</h1>
        <p className="text-sm text-muted-foreground">
          Upload a competitor screenshot and get AI-powered pricing recommendations
        </p>
      </div>
    </div>
  );
}

/** Why the last run failed or was refused, with the server's text when it gave one. */
export function VisualPricingError({ message }: { message: string | null }) {
  if (!message) return null;
  return (
    <div role="alert" className="rounded-lg border border-destructive/30 bg-destructive/10 p-4">
      <p className="font-medium text-destructive text-sm">Error</p>
      <p className="text-sm text-destructive mt-1">{message}</p>
    </div>
  );
}

export function VisualPricingReady() {
  return (
    <div className="rounded-xl border bg-muted/30 p-8 text-center">
      <h3 className="font-medium text-muted-foreground mb-2">Ready to Analyze</h3>
      <p className="text-sm text-muted-foreground">
        Upload a competitor product screenshot and enter your product details to get AI-powered pricing
        recommendations.
      </p>
    </div>
  );
}
