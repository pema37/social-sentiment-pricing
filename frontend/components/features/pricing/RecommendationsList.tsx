'use client';

// Recommendations List Component
// The review queue: the recommendations of the status tab shown, as the API filters and pages them

import { useState } from 'react';
import { Inbox, Filter } from 'lucide-react';
import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';
import { Pagination } from '@/components/ui/Pagination';
import { usePricingSettings, useRecommendationQueue } from '@/lib/hooks/use-pricing';
import { NotUpdated } from '@/components/ui/NotUpdated';
import { useProductLabels } from '@/lib/hooks/use-products';
import { RecommendationCard } from './RecommendationCard';
import { cn } from '@/lib/utils';
import type { RecommendationStatus } from '@/types';

// ============================================
// TYPES
// ============================================

interface RecommendationsListProps {
  /** Map of product IDs to product names, for the products the page has loaded; the rest are fetched */
  productNames: Record<string, string>;
  /** Map of product IDs to SKUs */
  productSkus?: Record<string, string | null>;
  /** Map of product IDs to their Auto-Pricing switches */
  productAutoPricing?: Record<string, boolean>;
  /** Current filter status */
  filterStatus?: RecommendationStatus | 'all';
  /** Callback when filter changes */
  onFilterChange?: (status: RecommendationStatus | 'all') => void;
  /** Callback when approve is clicked */
  onApprove?: (id: string) => void;
  /** Callback when reject is clicked */
  onReject?: (id: string) => void;
  /** Callback when view details is clicked */
  onView?: (id: string) => void;
  /** Loading state for actions */
  actionLoadingId?: string;
  /** Empty state message override */
  emptyMessage?: string;
  /** Show filter tabs */
  showFilters?: boolean;
  /** Additional CSS classes */
  className?: string;
}

// ============================================
// FILTER CONFIG
// ============================================

const filterTabs: { value: RecommendationStatus | 'all'; label: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'pending', label: 'Pending' },
  { value: 'approved', label: 'Approved' },
  { value: 'applied', label: 'Applied' },
  { value: 'rejected', label: 'Rejected' },
  { value: 'expired', label: 'Expired' },
];

// ============================================
// EMPTY STATE
// ============================================

function EmptyState({
  filterStatus,
  customMessage,
}: {
  filterStatus?: RecommendationStatus | 'all';
  customMessage?: string;
}) {
  const getMessage = () => {
    if (customMessage) return customMessage;

    switch (filterStatus) {
      case 'pending':
        return 'No pending recommendations. Your prices are up to date!';
      case 'approved':
        return 'No approved recommendations yet.';
      case 'applied':
        return 'No recommendations have been applied yet.';
      case 'rejected':
        return 'No rejected recommendations.';
      case 'expired':
        return 'No expired recommendations.';
      default:
        return 'No price recommendations found. They will appear here when the pricing engine generates suggestions.';
    }
  };

  return (
    <div className="flex flex-col items-center justify-center py-12 px-4 text-center">
      <div className="w-12 h-12 bg-gray-100 rounded-full flex items-center justify-center mb-4">
        <Inbox className="h-6 w-6 text-gray-400" />
      </div>
      <h3 className="text-sm font-medium text-gray-900 mb-1">
        No Recommendations
      </h3>
      <p className="text-sm text-gray-500 max-w-sm">{getMessage()}</p>
    </div>
  );
}

// ============================================
// ERROR STATE
// ============================================

function LoadError({ onRetry }: { onRetry: () => void }) {
  return (
    <Card padding="md" className="bg-red-50 border-red-200">
      <h3 className="text-red-800 font-medium mb-2">Error Loading Recommendations</h3>
      <p className="text-red-600 text-sm mb-4">Something went wrong while fetching recommendations.</p>
      <Button variant="secondary" size="sm" onClick={onRetry}>
        Try Again
      </Button>
    </Card>
  );
}

// ============================================
// LOADING SKELETON
// ============================================

export function RecommendationsListSkeleton({ count = 3 }: { count?: number }) {
  return (
    <div className="space-y-4">
      {Array.from({ length: count }).map((_, i) => (
        <div
          key={i}
          className="bg-white border border-gray-200 rounded-xl p-4 animate-pulse"
        >
          {/* Header */}
          <div className="flex items-start justify-between mb-3">
            <div>
              <div className="h-5 w-40 bg-gray-200 rounded mb-2" />
              <div className="h-4 w-24 bg-gray-100 rounded" />
            </div>
            <div className="h-6 w-20 bg-gray-200 rounded-full" />
          </div>

          {/* Price */}
          <div className="flex items-center gap-4 mb-4">
            <div className="flex-1">
              <div className="h-3 w-16 bg-gray-100 rounded mb-2" />
              <div className="h-6 w-20 bg-gray-200 rounded" />
            </div>
            <div className="h-5 w-5 bg-gray-200 rounded" />
            <div className="flex-1 text-right">
              <div className="h-3 w-16 bg-gray-100 rounded mb-2 ml-auto" />
              <div className="h-6 w-20 bg-gray-200 rounded ml-auto" />
            </div>
          </div>

          {/* Confidence */}
          <div className="h-10 bg-gray-50 rounded-lg mb-3" />

          {/* Reasoning */}
          <div className="h-4 w-full bg-gray-100 rounded mb-2" />
          <div className="h-4 w-3/4 bg-gray-100 rounded mb-4" />

          {/* Footer */}
          <div className="flex items-center justify-between pt-3 border-t border-gray-100">
            <div className="h-4 w-32 bg-gray-100 rounded" />
            <div className="flex gap-2">
              <div className="h-8 w-16 bg-gray-200 rounded-lg" />
              <div className="h-8 w-20 bg-gray-200 rounded-lg" />
            </div>
          </div>
        </div>
      ))}
    </div>
  );
}

// ============================================
// FILTER TABS
// ============================================

function FilterTabs({
  value,
  onChange,
  total,
}: {
  value: RecommendationStatus | 'all';
  onChange: (status: RecommendationStatus | 'all') => void;
  /** How many recommendations the tab shown has, on all its pages */
  total?: number;
}) {
  return (
    <div className="flex items-center gap-1 p-1 bg-gray-100 rounded-lg overflow-x-auto scrollbar-hide">
      {filterTabs.map((tab) => {
        const isActive = value === tab.value;

        return (
          <button
            key={tab.value}
            onClick={() => onChange(tab.value)}
            className={cn(
              'shrink-0 px-2.5 sm:px-3 py-1.5 text-xs sm:text-sm font-medium rounded-lg whitespace-nowrap transition-colors',
              isActive
                ? 'bg-white text-gray-900 shadow-sm'
                : 'text-gray-600 hover:text-gray-900'
            )}
          >
            {tab.label}
            {isActive && !!total && (
              <span className="ml-1 sm:ml-1.5 px-1.5 py-0.5 text-xs rounded-full bg-gray-100">{total}</span>
            )}
          </button>
        );
      })}
    </div>
  );
}

// ============================================
// MAIN COMPONENT
// ============================================

export function RecommendationsList({
  productNames,
  productSkus,
  productAutoPricing,
  filterStatus = 'all',
  onFilterChange,
  onApprove,
  onReject,
  onView,
  actionLoadingId,
  emptyMessage,
  showFilters = true,
  className,
}: RecommendationsListProps) {
  const { data, page, pageSize, setPage, error, retry } = useRecommendationQueue(filterStatus);
  const recommendations = data?.items ?? [];
  const { data: settings } = usePricingSettings();

  // Approve changes a live price: the card has to say which product it is for.
  const products = useProductLabels(
    recommendations.map((recommendation) => recommendation.product_id).filter((id) => !productNames[id])
  );
  const nameOf = (id: string) =>
    productNames[id] ||
    products[id]?.name ||
    (products[id]?.isLoading ? 'Loading product name...' : 'Product name unavailable');

  // Until the first answer, the skeleton alone, as the page shows it while it loads.
  const [isOpen, setIsOpen] = useState(false);
  if (!isOpen && (data || error)) setIsOpen(true);
  if (!isOpen) return <RecommendationsListSkeleton />;

  return (
    <div className={cn('space-y-4', className)}>
      {/* Filter Tabs - Scrollable on mobile */}
      {showFilters && onFilterChange && (
        <div className="flex items-center gap-2 sm:gap-3 overflow-x-auto pb-1">
          <Filter className="h-4 w-4 text-gray-400 shrink-0" />
          <FilterTabs value={filterStatus} onChange={onFilterChange} total={data?.total} />
        </div>
      )}

      {/* Recommendations */}
      {data && error && <NotUpdated onRetry={retry} />}
      {!data && (error ? <LoadError onRetry={retry} /> : <RecommendationsListSkeleton />)}
      {data && recommendations.length === 0 && (
        <EmptyState filterStatus={filterStatus} customMessage={emptyMessage} />
      )}
      {data && recommendations.length > 0 && (
        <div className="space-y-4">
          {recommendations.map((recommendation) => (
            <RecommendationCard
              key={recommendation.id}
              recommendation={recommendation}
              productName={nameOf(recommendation.product_id)}
              productSku={productSkus?.[recommendation.product_id] ?? products[recommendation.product_id]?.sku}
              settings={settings}
              autoPricing={
                productAutoPricing?.[recommendation.product_id] ?? products[recommendation.product_id]?.autoPricing
              }
              onApprove={onApprove}
              onReject={onReject}
              onView={onView}
              isLoading={actionLoadingId === recommendation.id}
            />
          ))}
          <Pagination
            page={page}
            totalPages={data.total_pages}
            total={data.total}
            pageSize={pageSize}
            onPageChange={setPage}
          />
        </div>
      )}
    </div>
  );
}
