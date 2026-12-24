"use client";

// frontend/components/features/pricing/visual/VisualPricingForm.tsx

/**
 * The input column of the Visual Pricing page: the catalog pre-fill, the screenshot, the
 * product's details, the error of the last run and the buttons.
 *
 * R9-H (2026-12-16): moved out of the page. The form now checks the bounds the route states
 * (lib/domain/visual-pricing.ts) as the merchant types, says what is wrong (role="alert") and
 * keeps the button disabled until the route would take the form. Every field has a label.
 */

import { useId, useState } from "react";
import { ProductSelect } from "@/components/ui/ProductSelect";
import {
  isVisualPricingFormComplete,
  visualPricingFormError,
  type VisualPricingForm as VisualPricingFormValues,
} from "@/lib/domain/visual-pricing";
import { ScreenshotUploader } from "./ScreenshotUploader";
import { VisualPricingError } from "./VisualPricingPanels";
import type { AnalysisStatus } from "./types";
import type { Product } from "@/types";

const INPUT_CLASS =
  "w-full rounded-lg border bg-background px-4 py-3 text-sm placeholder:text-muted-foreground focus:outline-none focus:ring-2 focus:ring-ring disabled:opacity-50";

const CURRENCIES = [
  { value: "USD", label: "USD ($)" },
  { value: "EUR", label: "EUR (€)" },
  { value: "GBP", label: "GBP (£)" },
  { value: "CAD", label: "CAD ($)" },
] as const;

interface VisualPricingFormProps {
  status: AnalysisStatus;
  /** The error of the last run. */
  error: string | null;
  onAnalyze: (form: VisualPricingFormValues) => void;
  onReset: () => void;
}

export function VisualPricingForm({ status, error, onAnalyze, onReset }: VisualPricingFormProps) {
  const [screenshot, setScreenshot] = useState<File | null>(null);
  const [productName, setProductName] = useState("");
  const [productPrice, setProductPrice] = useState("");
  const [productCurrency, setProductCurrency] = useState("USD");
  const [productFeatures, setProductFeatures] = useState("");
  const prefillId = useId();
  const nameId = useId();
  const priceId = useId();
  const currencyId = useId();
  const featuresId = useId();

  const form: VisualPricingFormValues = { screenshot, productName, productPrice, productCurrency, productFeatures };
  const formError = visualPricingFormError(form);
  const isAnalyzing = status === "analyzing";
  const canAnalyze = isVisualPricingFormComplete(form) && formError === null && !isAnalyzing;

  const handleProductSelect = (selected: Product | null) => {
    if (!selected) return;
    setProductName(selected.name ?? "");
    setProductPrice(String(selected.current_price ?? selected.base_price ?? ""));
  };

  const handleReset = () => {
    setScreenshot(null);
    setProductName("");
    setProductPrice("");
    setProductFeatures("");
    onReset();
  };

  return (
    <div className="space-y-6">
      {/* Optional product pre-fill */}
      <div className="rounded-lg border bg-muted/30 p-4">
        <label htmlFor={prefillId} className="block text-sm font-medium mb-2">
          Pre-fill from your catalog <span className="text-muted-foreground font-normal">(optional)</span>
        </label>
        <ProductSelect
          id={prefillId}
          onSelect={handleProductSelect}
          placeholder="— Select a product to pre-fill —"
          disabled={isAnalyzing}
          className={INPUT_CLASS}
        />
        <p className="mt-1 text-xs text-muted-foreground">
          Selecting a product fills in the name and price below automatically
        </p>
      </div>

      <div>
        <h2 className="text-base font-semibold mb-4">1. Upload Competitor Screenshot</h2>
        <ScreenshotUploader
          onFileSelect={setScreenshot}
          selectedFile={screenshot}
          onClear={() => setScreenshot(null)}
          disabled={isAnalyzing}
        />
      </div>

      <div>
        <h2 className="text-base font-semibold mb-4">2. Your Product Details</h2>
        <div className="space-y-4">
          <div>
            <label htmlFor={nameId} className="block text-sm font-medium mb-2">
              Product Name <span className="text-destructive">*</span>
            </label>
            <input
              id={nameId}
              type="text"
              value={productName}
              onChange={(e) => setProductName(e.target.value)}
              placeholder="e.g., Premium Wireless Headphones"
              disabled={isAnalyzing}
              required
              className={INPUT_CLASS}
            />
          </div>

          <div className="grid grid-cols-2 gap-4">
            <div>
              <label htmlFor={priceId} className="block text-sm font-medium mb-2">
                Current Price <span className="text-destructive">*</span>
              </label>
              <input
                id={priceId}
                type="number"
                value={productPrice}
                onChange={(e) => setProductPrice(e.target.value)}
                placeholder="99.99"
                min="0.01"
                step="0.01"
                disabled={isAnalyzing}
                required
                className={INPUT_CLASS}
              />
            </div>
            <div>
              <label htmlFor={currencyId} className="block text-sm font-medium mb-2">
                Currency
              </label>
              <select
                id={currencyId}
                value={productCurrency}
                onChange={(e) => setProductCurrency(e.target.value)}
                disabled={isAnalyzing}
                className={INPUT_CLASS}
              >
                {CURRENCIES.map((currency) => (
                  <option key={currency.value} value={currency.value}>
                    {currency.label}
                  </option>
                ))}
              </select>
            </div>
          </div>

          <div>
            <label htmlFor={featuresId} className="block text-sm font-medium mb-2">
              Key Features <span className="text-muted-foreground">(optional)</span>
            </label>
            <input
              id={featuresId}
              type="text"
              value={productFeatures}
              onChange={(e) => setProductFeatures(e.target.value)}
              placeholder="e.g., Noise canceling, 40hr battery, Premium sound"
              disabled={isAnalyzing}
              className={INPUT_CLASS}
            />
            <p className="mt-1 text-xs text-muted-foreground">Comma-separated list</p>
          </div>
        </div>
      </div>

      {formError && (
        <p role="alert" className="text-sm text-destructive">
          {formError}
        </p>
      )}

      <VisualPricingError message={error} />

      <div className="flex gap-3">
        <button
          type="button"
          onClick={() => onAnalyze(form)}
          disabled={!canAnalyze}
          className="flex-1 rounded-lg bg-primary px-6 py-3 text-sm font-semibold text-primary-foreground transition-all hover:bg-blue-700 disabled:opacity-50 disabled:cursor-not-allowed"
        >
          {isAnalyzing ? "Analyzing..." : "Analyze & Get Pricing"}
        </button>
        {status !== "idle" && (
          <button
            type="button"
            onClick={handleReset}
            disabled={isAnalyzing}
            className="rounded-lg border px-4 py-3 text-sm font-medium text-muted-foreground hover:bg-accent transition-colors disabled:opacity-50"
          >
            Reset
          </button>
        )}
      </div>
    </div>
  );
}
