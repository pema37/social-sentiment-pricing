// components/ui/ProductSelect.tsx
'use client';

import { useProducts } from '@/lib/hooks/use-products';
import type { Product } from '@/types';

interface ProductSelectProps {
  id: string;
  /** The product the merchant chose, or null for the first line. */
  onSelect: (product: Product | null) => void;
  placeholder?: string;
  disabled?: boolean;
  className?: string;
}

const FIELD =
  'w-full rounded-lg border bg-background px-4 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-ring disabled:opacity-50';

/**
 * A select with every product of the merchant, by name. In its place stands why there is nothing to
 * choose: a list that could not be loaded read "sync your store first" (BUG-992).
 */
export function ProductSelect({
  id,
  onSelect,
  placeholder = '— Select a product —',
  disabled = false,
  className = FIELD,
}: ProductSelectProps) {
  const { data, isFetching, isError, refetch } = useProducts('all');
  const products = data?.items ?? [];

  if (products.length === 0) {
    return (
      <div role={isError && !isFetching ? 'alert' : undefined} className={`${className} text-muted-foreground`}>
        {isFetching ? (
          'Loading products...'
        ) : isError ? (
          <>
            Your products could not be loaded.{' '}
            <button type="button" onClick={() => void refetch()} className="font-medium text-foreground underline">
              Try again
            </button>
          </>
        ) : (
          'No products found — sync your store first'
        )}
      </div>
    );
  }

  return (
    <select
      id={id}
      defaultValue=""
      onChange={(e) => onSelect(products.find((product) => product.id === e.target.value) ?? null)}
      disabled={disabled}
      className={className}
    >
      <option value="">{placeholder}</option>
      {products.map((product) => (
        <option key={product.id} value={product.id}>
          {product.name}
          {product.sku ? ` (${product.sku})` : ''}
        </option>
      ))}
    </select>
  );
}
