"use client";

// frontend/components/features/alerts/crisis/CrisisDetectorForm.tsx
//
// The Crisis Detector's form: one of the merchant's products, and the run button. The run
// names the product by its id, and the server analyses its stored sentiment (BUG-544).

import { useId, useState } from "react";
import { ProductSelect } from "@/components/ui/ProductSelect";

interface CrisisDetectorFormProps {
  isRunning: boolean;
  onRun: (productId: string) => void;
  onStop: () => void;
}

export function CrisisDetectorForm({ isRunning, onRun, onStop }: CrisisDetectorFormProps) {
  const [productId, setProductId] = useState("");
  const selectId = useId();

  return (
    <div className="rounded-lg border bg-card p-6">
      <div className="flex flex-wrap gap-4 items-end">
        <div className="flex-1 min-w-48">
          <label htmlFor={selectId} className="block text-sm font-medium mb-2">
            Product
          </label>
          <ProductSelect id={selectId} onSelect={(product) => setProductId(product?.id ?? "")} disabled={isRunning} />
          <p className="mt-1 text-xs text-muted-foreground">Reads this product&apos;s mentions from the last 24 hours.</p>
        </div>
        <button
          type="button"
          onClick={isRunning ? onStop : () => onRun(productId)}
          disabled={!isRunning && !productId}
          className={`px-6 py-2 rounded-lg text-sm font-medium transition-colors disabled:opacity-50 disabled:cursor-not-allowed ${
            isRunning
              ? "bg-destructive text-destructive-foreground hover:bg-destructive/90"
              : "bg-primary text-primary-foreground hover:bg-blue-700"
          }`}
        >
          {isRunning ? "Stop" : "Run Analysis"}
        </button>
      </div>
    </div>
  );
}
