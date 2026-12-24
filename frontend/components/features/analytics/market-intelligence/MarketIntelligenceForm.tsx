"use client";

// frontend/components/features/analytics/market-intelligence/MarketIntelligenceForm.tsx

/**
 * The input column of the Market Intelligence page: the catalog pre-fill, the product's
 * details, the error of the last run and the buttons.
 *
 * R9-H (2026-12-16): moved out of the page. The form now checks the bounds the route states
 * (lib/domain/market-intelligence.ts) as the merchant types, says what is wrong
 * (role="alert") and keeps the button disabled until the route would take the form. Every
 * field has a label.
 */

import { useId, useState } from "react";
import { ProductSelect } from "@/components/ui/ProductSelect";
import {
  isMarketFormComplete,
  marketFormError,
  type MarketIntelligenceForm as MarketIntelligenceFormValues,
} from "@/lib/domain/market-intelligence";
import { CURRENCY_OPTIONS } from "./constants";
import { MarketIntelligenceError } from "./MarketIntelligencePanels";
import type { AnalysisStatus } from "./types";
import type { Product } from "@/types";

const INPUT_CLASS =
  "w-full rounded-lg border bg-background px-4 py-3 text-sm placeholder:text-muted-foreground focus:outline-none focus:ring-2 focus:ring-ring disabled:opacity-50";

interface MarketIntelligenceFormProps {
  status: AnalysisStatus;
  /** The error of the last run. */
  error: string | null;
  onAnalyze: (form: MarketIntelligenceFormValues) => void;
  onStop: () => void;
  onReset: () => void;
}

export function MarketIntelligenceForm({ status, error, onAnalyze, onStop, onReset }: MarketIntelligenceFormProps) {
  const [productName, setProductName] = useState("");
  const [currentPrice, setCurrentPrice] = useState("");
  const [currency, setCurrency] = useState("USD");
  const [brand, setBrand] = useState("");
  const [category, setCategory] = useState("");
  const [features, setFeatures] = useState("");
  const ids = {
    prefill: useId(),
    name: useId(),
    price: useId(),
    currency: useId(),
    brand: useId(),
    category: useId(),
    features: useId(),
  };

  const form: MarketIntelligenceFormValues = { productName, currentPrice, currency, brand, category, features };
  const formError = marketFormError(form);
  const isAnalyzing = status === "analyzing";
  const canAnalyze = isMarketFormComplete(form) && formError === null && !isAnalyzing;

  const handleProductSelect = (selected: Product | null) => {
    if (!selected) return;
    setProductName(selected.name ?? "");
    setCurrentPrice(String(selected.current_price ?? selected.base_price ?? ""));
    setCategory(selected.category ?? "");
  };

  const handleReset = () => {
    setProductName("");
    setCurrentPrice("");
    setBrand("");
    setCategory("");
    setFeatures("");
    onReset();
  };

  const textField = (
    id: string,
    label: string,
    value: string,
    onChange: (value: string) => void,
    placeholder: string
  ) => (
    <div>
      <label htmlFor={id} className="block text-sm font-medium mb-2">
        {label}
      </label>
      <input
        id={id}
        type="text"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        disabled={isAnalyzing}
        className={INPUT_CLASS}
      />
    </div>
  );

  return (
    <div className="space-y-6">
      {/* Optional product pre-fill */}
      <div className="rounded-lg border bg-muted/30 p-4">
        <label htmlFor={ids.prefill} className="block text-sm font-medium mb-2">
          Pre-fill from your catalog <span className="text-muted-foreground font-normal">(optional)</span>
        </label>
        <ProductSelect
          id={ids.prefill}
          onSelect={handleProductSelect}
          placeholder="— Select a product to pre-fill —"
          disabled={isAnalyzing}
          className={INPUT_CLASS}
        />
        <p className="mt-1 text-xs text-muted-foreground">
          Selecting a product fills in name, price, and category below automatically
        </p>
      </div>

      <div className="rounded-lg border bg-card p-6">
        <h2 className="text-base font-semibold mb-4">Product Details</h2>
        <div className="space-y-4">
          <div>
            <label htmlFor={ids.name} className="block text-sm font-medium mb-2">
              Product Name <span className="text-destructive">*</span>
            </label>
            <input
              id={ids.name}
              type="text"
              value={productName}
              onChange={(e) => setProductName(e.target.value)}
              placeholder="e.g., Nike Air Max 90"
              disabled={isAnalyzing}
              required
              className={INPUT_CLASS}
            />
          </div>

          <div className="grid grid-cols-2 gap-4">
            <div>
              <label htmlFor={ids.price} className="block text-sm font-medium mb-2">
                Current Price
              </label>
              <input
                id={ids.price}
                type="number"
                value={currentPrice}
                onChange={(e) => setCurrentPrice(e.target.value)}
                placeholder="129.99"
                min="0.01"
                step="0.01"
                disabled={isAnalyzing}
                className={INPUT_CLASS}
              />
            </div>
            <div>
              <label htmlFor={ids.currency} className="block text-sm font-medium mb-2">
                Currency
              </label>
              <select
                id={ids.currency}
                value={currency}
                onChange={(e) => setCurrency(e.target.value)}
                disabled={isAnalyzing}
                className={INPUT_CLASS}
              >
                {CURRENCY_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </div>
          </div>

          {textField(ids.brand, "Brand", brand, setBrand, "e.g., Nike")}
          {textField(ids.category, "Category", category, setCategory, "e.g., Running Shoes")}
          <div>
            {textField(
              ids.features,
              "Key Features",
              features,
              setFeatures,
              "e.g., Air cushioning, Retro design, Leather upper"
            )}
            <p className="mt-1 text-xs text-muted-foreground">Comma-separated list</p>
          </div>
        </div>
      </div>

      {formError && (
        <p role="alert" className="text-sm text-destructive">
          {formError}
        </p>
      )}

      <MarketIntelligenceError message={error} />

      <div className="flex gap-3">
        {isAnalyzing ? (
          <button
            type="button"
            onClick={onStop}
            className="flex-1 rounded-lg border border-destructive/50 bg-destructive/10 px-6 py-3 text-sm font-semibold text-destructive transition-all hover:bg-destructive/15"
          >
            ■ Stop Analysis
          </button>
        ) : (
          <button
            type="button"
            onClick={() => onAnalyze(form)}
            disabled={!canAnalyze}
            className="flex-1 rounded-lg bg-primary px-6 py-3 text-sm font-semibold text-primary-foreground transition-all hover:bg-blue-700 disabled:opacity-50 disabled:cursor-not-allowed"
          >
            Analyze Market
          </button>
        )}
        {status !== "idle" && !isAnalyzing && (
          <button
            type="button"
            onClick={handleReset}
            className="rounded-lg border px-4 py-3 text-sm font-medium text-muted-foreground hover:bg-accent transition-colors"
          >
            Reset
          </button>
        )}
      </div>
    </div>
  );
}
