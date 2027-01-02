// components/products/PriceHistoryCard.tsx
'use client';

import { History, TrendingUp, TrendingDown, Minus } from 'lucide-react';
import { Card } from '@/components/ui/Card';
import { usePriceHistory } from '@/lib/hooks/use-products';
import { priceHistoryRows, type PriceHistoryRow } from '@/lib/domain/price-history';
import { formatLocaleDate } from '@/lib/domain/dates';
import { formatCurrency } from '@/lib/utils';

// ─────────────────────────────────────────────────────────────────────────────
// Types
// ─────────────────────────────────────────────────────────────────────────────

interface PriceHistoryCardProps {
  productId: string;
  /** The product's currency (Product.currency), undefined when it is not known. */
  currency: string | null | undefined;
}

// ─────────────────────────────────────────────────────────────────────────────
// Helpers
// ─────────────────────────────────────────────────────────────────────────────

// BUG-505: through the shared reader of API timestamps; a date it cannot read shows as missing.
function formatDate(dateString: string | null): string {
  return formatLocaleDate(dateString, MISSING_VALUE, 'en-US', {
    month: 'short',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
  });
}

// ─────────────────────────────────────────────────────────────────────────────
// Sub-components
// ─────────────────────────────────────────────────────────────────────────────

function LoadingState() {
  return (
    <Card className="p-6">
      <div className="flex items-center gap-2 mb-4">
        <History className="h-5 w-5 text-gray-500" />
        <h3 className="font-semibold text-gray-900">Price History</h3>
      </div>
      <div className="animate-pulse space-y-3">
        {[1, 2, 3].map(i => (
          <div key={i} className="flex justify-between">
            <div className="h-4 bg-gray-200 rounded w-20" />
            <div className="h-4 bg-gray-200 rounded w-16" />
          </div>
        ))}
      </div>
    </Card>
  );
}

function EmptyState() {
  return (
    <Card className="p-6">
      <div className="flex items-center gap-2 mb-4">
        <History className="h-5 w-5 text-gray-500" />
        <h3 className="font-semibold text-gray-900">Price History</h3>
      </div>
      <p className="text-sm text-gray-500 text-center py-4">
        No price history available yet.
      </p>
    </Card>
  );
}

interface ChangeIconProps {
  change: number;
}

function ChangeIcon({ change }: ChangeIconProps) {
  if (change > 0) {
    return <TrendingUp className="h-4 w-4 text-green-500" />;
  }
  if (change < 0) {
    return <TrendingDown className="h-4 w-4 text-red-500" />;
  }
  return <Minus className="h-4 w-4 text-gray-400" />;
}

/** What is shown for a price or a date that is missing or not valid. */
const MISSING_VALUE = '—';

interface PriceHistoryItemProps {
  row: PriceHistoryRow;
  currency: string | null | undefined;
}

/**
 * One change of the price.
 * FIXED (2026-12-11, audit-r2-3): a price that was missing or not a number read "$NaN"; it
 * reads "—" now, with no change next to it. A valid price is formatted as before.
 */
function PriceHistoryItem({ row, currency }: PriceHistoryItemProps) {
  const change = row.changePercent ?? 0;
  
  const changeColorClass = change > 0
    ? 'text-green-600'
    : change < 0
      ? 'text-red-600'
      : 'text-gray-500';

  return (
    <div className="flex items-center justify-between py-2 border-b border-gray-100 last:border-0">
      <div className="flex items-center gap-2">
        <ChangeIcon change={change} />
        <div>
          <p className="font-medium text-gray-900">
            {row.price !== null ? formatCurrency(row.price, currency) : MISSING_VALUE}
          </p>
          <p className="text-xs text-gray-500">{formatDate(row.date)}</p>
        </div>
      </div>
      <div className="text-right">
        {row.changePercent !== null && (
          <p className={`text-sm font-medium ${changeColorClass}`}>
            {change >= 0 && '+'}
            {change.toFixed(1)}%
          </p>
        )}
        {row.reason && (
          <p className="text-xs text-gray-400 capitalize">{row.reason}</p>
        )}
      </div>
    </div>
  );
}

// ─────────────────────────────────────────────────────────────────────────────
// Main Component
// ─────────────────────────────────────────────────────────────────────────────

export function PriceHistoryCard({ productId, currency }: PriceHistoryCardProps) {
  const { data, isLoading } = usePriceHistory(productId, { limit: 10 });

  if (isLoading) {
    return <LoadingState />;
  }

  const history = priceHistoryRows(data || []);

  if (history.length === 0) {
    return <EmptyState />;
  }

  return (
    <Card className="p-6">
      <div className="flex items-center gap-2 mb-4">
        <History className="h-5 w-5 text-gray-500" />
        <h3 className="font-semibold text-gray-900">Price History</h3>
        <span className="text-xs text-gray-400 ml-auto">
          Last {history.length} changes
        </span>
      </div>

      <div className="space-y-1">
        {history.map((row, index) => (
          <PriceHistoryItem key={row.id ?? index} row={row} currency={currency} />
        ))}
      </div>
    </Card>
  );
}

export default PriceHistoryCard;

