"use client";

// frontend/components/features/competitors/launches/LaunchDetectorForm.tsx

import { useId, useState } from "react";
import { useCompetitors } from "@/lib/hooks/use-competitors";
import { ProductSelect } from "@/components/ui/ProductSelect";
import type { LaunchAnalysisRequest } from "@/lib/api/launch";
import { LAUNCH_SIMULATE_LABEL, isLaunchFormComplete, launchFormError } from "@/lib/domain/launch-detector";
import { LaunchImagePicker } from "./LaunchImagePicker";

interface LaunchDetectorFormProps {
  isRunning: boolean;
  onRun: (request: LaunchAnalysisRequest) => void;
  onStop: () => void;
}

const SELECT_CLASS =
  "w-full rounded-lg border bg-background px-4 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring disabled:opacity-50";
const PLACEHOLDER_CLASS = "w-full rounded-lg border bg-muted/30 px-4 py-2 text-sm text-muted-foreground";

/**
 * The Launch Detector's controls: a saved competitor, one of the merchant's products, an
 * optional screenshot and "Simulate Launch", which is off until the merchant ticks it: its
 * posts are made up (BUG-545). What the route would refuse (a name or a
 * screenshot over its limits) is shown here and not sent (lib/domain/launch-detector.ts).
 */
export function LaunchDetectorForm({ isRunning, onRun, onStop }: LaunchDetectorFormProps) {
  const competitorId = useId();
  const productId = useId();
  const [competitor, setCompetitor] = useState("");
  const [yourProduct, setYourProduct] = useState("");
  const [simulateLaunch, setSimulateLaunch] = useState(false);
  const [image, setImage] = useState<File | null>(null);

  const { data: competitorsData, isLoading: competitorsLoading, isError: competitorsError } = useCompetitors("all");
  const competitors = competitorsData?.items.filter((c) => c.is_active) ?? [];

  const request: LaunchAnalysisRequest = { competitor, yourProduct, simulateLaunch, image };
  const formError = launchFormError(request);
  const canRun = isLaunchFormComplete(request) && formError === null && !isRunning;

  return (
    <div className="rounded-lg border bg-card p-6">
      <div className="grid grid-cols-2 gap-4 mb-4">
        <div>
          <label htmlFor={competitorId} className="block text-sm font-medium mb-2">
            Competitor
          </label>
          {competitorsLoading ? (
            <div className={PLACEHOLDER_CLASS}>Loading competitors...</div>
          ) : competitors.length === 0 ? (
            <div className={PLACEHOLDER_CLASS}>
              {competitorsError ? "Your competitors could not be loaded. Reload the page." : "No competitors saved — add some first"}
            </div>
          ) : (
            <select
              id={competitorId}
              value={competitor}
              onChange={(e) => setCompetitor(e.target.value)}
              disabled={isRunning}
              className={SELECT_CLASS}
            >
              <option value="">— Select a competitor —</option>
              {competitors.map((c) => (
                <option key={c.id} value={c.name}>
                  {c.name}
                  {c.website ? ` · ${c.website}` : ""}
                </option>
              ))}
            </select>
          )}
        </div>

        <div>
          <label htmlFor={productId} className="block text-sm font-medium mb-2">
            Your Product
          </label>
          <ProductSelect
            id={productId}
            onSelect={(product) => setYourProduct(product?.name ?? "")}
            placeholder="— Select your product —"
            disabled={isRunning}
            className={SELECT_CLASS}
          />
        </div>
      </div>

      <LaunchImagePicker image={image} showPreview={formError === null} disabled={isRunning} onChange={setImage} />

      {formError && (
        <p role="alert" className="mb-4 text-sm text-destructive">
          {formError}
        </p>
      )}

      <div className="flex gap-4 items-center">
        <label className="flex items-center gap-2 cursor-pointer">
          <input
            type="checkbox"
            checked={simulateLaunch}
            onChange={(e) => setSimulateLaunch(e.target.checked)}
            disabled={isRunning}
            className="w-4 h-4 rounded border-border"
          />
          <span className="text-sm text-muted-foreground">{LAUNCH_SIMULATE_LABEL}</span>
        </label>
        <div className="flex-1" />
        <button
          type="button"
          onClick={isRunning ? onStop : () => onRun(request)}
          disabled={!isRunning && !canRun}
          className={`px-6 py-2 rounded-lg text-sm font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed ${
            isRunning
              ? "bg-destructive text-destructive-foreground hover:bg-destructive/90"
              : "bg-primary text-primary-foreground hover:bg-blue-700"
          }`}
        >
          {isRunning ? "Stop" : "Detect Launch"}
        </button>
      </div>
    </div>
  );
}
