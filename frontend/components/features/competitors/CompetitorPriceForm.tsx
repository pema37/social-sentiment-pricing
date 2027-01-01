'use client';

// Type in what a competitor's product costs today: the daily job cannot read every page (BUG-1146)
import { useId, useState } from 'react';
import { useUpdateCompetitorProduct } from '@/lib/hooks/use-competitors';
import type { CompetitorProduct } from '@/types';

interface CompetitorPriceFormProps {
  competitorProduct: CompetitorProduct;
  onClose: () => void;
}

export function CompetitorPriceForm({ competitorProduct, onClose }: CompetitorPriceFormProps) {
  const { id, currency } = competitorProduct;
  const [price, setPrice] = useState('');
  const inputId = useId();
  const updateProduct = useUpdateCompetitorProduct();

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    updateProduct.mutate({ id, data: { current_price: price } }, { onSuccess: onClose });
  };

  return (
    <form onSubmit={handleSubmit} className="flex flex-wrap items-center gap-2 mt-2">
      <label htmlFor={inputId} className="text-xs text-gray-600">
        Their price today{currency && ` (${currency})`}
      </label>
      <input
        id={inputId}
        type="number"
        min="0.01"
        max="99999999.99"
        step="0.01"
        required
        autoFocus
        value={price}
        onChange={(e) => setPrice(e.target.value)}
        className="w-28 px-2 py-1 text-sm border border-gray-300 rounded"
      />
      <button
        type="submit"
        disabled={updateProduct.isPending}
        className="px-2 py-1 text-xs font-medium text-white bg-blue-600 rounded hover:bg-blue-700 disabled:opacity-50"
      >
        {updateProduct.isPending ? 'Saving...' : 'Save'}
      </button>
      <button type="button" onClick={onClose} className="px-2 py-1 text-xs text-gray-600 hover:text-gray-900">
        Cancel
      </button>
    </form>
  );
}
