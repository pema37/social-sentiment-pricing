// Recommendation Card Component
// Displays a single price recommendation with product info, price change, and status

'use client';

import Link from 'next/link';
import { TrendingUp, TrendingDown, AlertCircle } from 'lucide-react';
import { Card } from '@/components/ui/Card';
import { expiresSoon, expiryText, type AutomationSettings } from '@/lib/domain/recommendation-review';
import { cn, formatCurrency, formatPercentage, formatRelativeTime } from '@/lib/utils';
import { ConfidenceIndicator } from './ConfidenceIndicator';
import { RecommendationNote } from './RecommendationNote';
import { RecommendationStatusBadge } from './RecommendationStatusBadge';
import { ReviewReasons } from './ReviewReasons';
import type { PriceRecommendation } from '@/types';

// ============================================
// TYPES
// ============================================

interface RecommendationCardProps {
  recommendation: PriceRecommendation;
  productName: string;
  productSku?: string | null;
  /** The merchant's pricing settings, for why a pending recommendation was not applied automatically */
  settings?: AutomationSettings;
  /** The product's Auto-Pricing switch, for the same */
  autoPricing?: boolean;
  onApprove?: (id: string) => void;
  onReject?: (id: string) => void;
  onView?: (id: string) => void;
  isLoading?: boolean;
}

// ============================================
// HELPERS
// ============================================

/** Parse "woocommerce, shopify" into ["woocommerce", "shopify"] */
function parsePlatforms(raw?: string | null): string[] {
  if (!raw) return [];
  return raw.split(',').map((p) => p.trim().toLowerCase()).filter(Boolean);
}

/** Capitalize platform name for display */
function displayPlatform(platform: string): string {
  const names: Record<string, string> = {
    shopify: 'Shopify',
    woocommerce: 'WooCommerce',
  };
  return names[platform] || platform.charAt(0).toUpperCase() + platform.slice(1);
}

// ============================================
// COMPONENT
// ============================================

export function RecommendationCard({
  recommendation,
  productName,
  productSku,
  settings,
  autoPricing,
  onApprove,
  onReject,
  onView,
  isLoading = false,
}: RecommendationCardProps) {
  const {
    id,
    current_price,
    recommended_price,
    change_percent,
    confidence_score,
    reasoning,
    status,
    applied_to_platform,
    triggered_rule_id,
    valid_until,
    created_at,
  } = recommendation;

  const currentPriceNum = Number.isFinite(parseFloat(current_price)) ? parseFloat(current_price) : 0;
  const recommendedPriceNum = Number.isFinite(parseFloat(recommended_price)) ? parseFloat(recommended_price) : 0;
  const isPending = status === 'pending';
  const isApplied = status === 'applied';
  const isIncrease = Number(change_percent) > 0;

  // Parse which platforms received the push
  const appliedPlatforms = parsePlatforms(applied_to_platform);

  return (
    <Card padding="sm" className="hover:shadow-md transition-shadow">
      {/* Header: Product + Status */}
      <div className="flex items-start justify-between mb-3">
        <div className="flex-1 min-w-0">
          <h3 className="font-medium text-gray-900 truncate">{productName}</h3>
          {productSku && (
            <p className="text-sm text-gray-500">SKU: {productSku}</p>
          )}
        </div>
        <div className="flex flex-col items-end gap-1">
          <RecommendationStatusBadge recommendation={recommendation} />

          {/* Platform badges — only shown for applied recommendations */}
          {isApplied && appliedPlatforms.length > 0 && (
            <div className="flex flex-wrap gap-1 justify-end">
              {appliedPlatforms.map((platform) => (
                <span
                  key={platform}
                  className="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-medium bg-emerald-50 text-emerald-700 border border-emerald-200"
                >
                  {displayPlatform(platform)}
                </span>
              ))}
            </div>
          )}

          {/* Warning if applied but no platform recorded */}
          {isApplied && appliedPlatforms.length === 0 && (
            <span className="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded text-[10px] font-medium bg-orange-50 text-orange-600 border border-orange-200">
              <AlertCircle className="h-2.5 w-2.5" />
              Platform unknown
            </span>
          )}
        </div>
      </div>

      <RecommendationNote recommendation={recommendation} />
      <ReviewReasons recommendation={recommendation} settings={settings} autoPricing={autoPricing} />

      {/* Price Change */}
      <div className="flex items-center gap-4 mb-4">
        <div className="flex-1">
          <p className="text-xs text-gray-500 uppercase tracking-wide mb-1">
            Current
          </p>
          <p className="text-lg font-semibold text-gray-700">
            {formatCurrency(currentPriceNum, recommendation.currency)}
          </p>
        </div>

        <div className="flex items-center">
          {isIncrease ? (
            <TrendingUp className="h-5 w-5 text-green-500" />
          ) : (
            <TrendingDown className="h-5 w-5 text-red-500" />
          )}
        </div>

        <div className="flex-1 text-right">
          <p className="text-xs text-gray-500 uppercase tracking-wide mb-1">
            Recommended
          </p>
          <p className="text-lg font-semibold text-gray-900">
            {formatCurrency(recommendedPriceNum, recommendation.currency)}
          </p>
        </div>
      </div>

      {/* Change Percent Badge */}
      <div className="flex items-center justify-center mb-4">
        <span
          className={cn(
            'px-3 py-1 rounded-full text-sm font-medium',
            isIncrease
              ? 'bg-green-100 text-green-800'
              : 'bg-red-100 text-red-800'
          )}
        >
          {formatPercentage(change_percent)}
        </span>
      </div>

      {/* Confidence Score */}
      <div className="flex items-center justify-between mb-3 p-2 bg-gray-50 rounded-lg">
        <span className="text-sm text-gray-600">Confidence</span>
        <ConfidenceIndicator score={confidence_score} size="sm" />
      </div>

      {/* Reasoning */}
      <p className="text-sm text-gray-600 mb-4 line-clamp-2">{reasoning}</p>

      {triggered_rule_id && (
        <p className="text-xs text-gray-500 mb-4">
          Triggered by a pricing rule.{' '}
          <Link href={`/pricing/rules/${triggered_rule_id}`} className="text-blue-600 hover:text-blue-800">
            View Rule
          </Link>
        </p>
      )}

      {/* Footer: Time + Actions */}
      <div className="flex items-center justify-between pt-3 border-t border-gray-100">
        <div className="text-xs text-gray-500">
          <span>{formatRelativeTime(created_at)}</span>
          {isPending && (
            <span
              className={cn('ml-2', expiresSoon(valid_until) && 'text-orange-600 font-medium')}
            >
              · {expiryText(valid_until)}
            </span>
          )}
        </div>

        <div className="flex items-center gap-2">
          {onView && (
            <button onClick={() => onView(id)} className="px-3 py-1 text-sm text-blue-600 hover:text-blue-800">
              View Details
            </button>
          )}
          {isPending && onReject && (
            <button
              onClick={() => onReject(id)}
              disabled={isLoading}
              className="px-3 py-1 text-sm text-red-600 hover:bg-red-50 rounded-lg transition-colors disabled:opacity-50"
            >
              Reject
            </button>
          )}
          {isPending && onApprove && (
            <button
              onClick={() => onApprove(id)}
              disabled={isLoading}
              className="px-3 py-1 text-sm text-white bg-green-600 hover:bg-green-700 rounded-lg transition-colors disabled:opacity-50"
            >
              Approve
            </button>
          )}
        </div>
      </div>
    </Card>
  );
}


