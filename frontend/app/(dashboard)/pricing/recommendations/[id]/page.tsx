'use client';

// Recommendation Detail Page
// Full details of a price recommendation with actions

import { useState, useCallback } from 'react';
import { useRouter, useParams } from 'next/navigation';
import {
  ArrowLeft,
  TrendingUp,
  TrendingDown,
  CheckCircle2,
  XCircle,
  Package,
  BarChart3,
  FileText,
  ExternalLink,
} from 'lucide-react';
import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';
import { NotUpdated } from '@/components/ui/NotUpdated';
import { ConfidenceIndicator } from '@/components/features/pricing';
import { RecommendationFactors } from '@/components/features/pricing/RecommendationFactors';
import { RecommendationNote } from '@/components/features/pricing/RecommendationNote';
import { RecommendationStatusBadge } from '@/components/features/pricing/RecommendationStatusBadge';
import { RecommendationTimeline } from '@/components/features/pricing/RecommendationTimeline';
import { ReviewReasons } from '@/components/features/pricing/ReviewReasons';
import { ApiError } from '@/lib/api/client';
import { formatTimeAgo } from '@/lib/domain/dates';
import { cn, formatCurrency, formatPercentage } from '@/lib/utils';
import {
  usePricingSettings,
  useRecommendation,
  useApproveRecommendation,
  useRejectRecommendation,
} from '@/lib/hooks/use-pricing';
import { useProduct } from '@/lib/hooks/use-products';

// ============================================
// COMPONENT
// ============================================

export default function RecommendationDetailPage() {
  const router = useRouter();
  const params = useParams();
  const recommendationId = params.id as string;

  // Fetch recommendation
  const {
    data: recommendation,
    isLoading,
    error,
    refetch,
  } = useRecommendation(recommendationId);
  // Deleted since the page was opened, with its product
  const isGone = error instanceof ApiError && error.status === 404;
  const { data: settings } = usePricingSettings();

  // Fetch product details
  const { data: product, isError: isProductError } = useProduct(recommendation?.product_id ?? '');

  // Mutations
  const approveMutation = useApproveRecommendation();
  const rejectMutation = useRejectRecommendation();

  const [showRejectModal, setShowRejectModal] = useState(false);
  const [rejectReason, setRejectReason] = useState('');
  const [rejectError, setRejectError] = useState('');

  const isPending = recommendation?.status === 'pending' && !isGone;
  const isIncrease = Number(recommendation?.change_percent ?? 0) > 0;

  // Handle approve
  const handleApprove = useCallback(async () => {
    try {
      await approveMutation.mutateAsync({ id: recommendationId });
      refetch();
    } catch (error) {
      console.error('Approve error:', error);
    }
  }, [recommendationId, approveMutation, refetch]);

  // Handle reject — open modal
  const handleReject = useCallback(() => {
    setShowRejectModal(true);
    setRejectReason('');
    setRejectError('');
  }, []);

  // Handle reject confirm from modal
  const handleRejectConfirm = useCallback(async () => {
    const trimmed = rejectReason.trim();
    if (trimmed.length < 10) {
      setRejectError('Please provide a more detailed reason (at least 10 characters)');
      return;
    }

    try {
      await rejectMutation.mutateAsync({ id: recommendationId, data: { reason: trimmed } });
      setShowRejectModal(false);
      refetch();
    } catch (error) {
      console.error('Reject error:', error);
    }
  }, [recommendationId, rejectReason, rejectMutation, refetch]);

  // Loading state
  if (isLoading) {
    return (
      <div className="p-6 max-w-4xl mx-auto">
        <Button
          variant="ghost"
          size="sm"
          onClick={() => router.push('/pricing')}
          className="mb-6"
        >
          <ArrowLeft className="h-4 w-4 mr-2" />
          Back to Recommendations
        </Button>

        <div className="space-y-6">
          <div className="animate-pulse">
            <div className="h-8 w-64 bg-gray-200 rounded mb-2" />
            <div className="h-5 w-48 bg-gray-100 rounded" />
          </div>

          {[...Array(3)].map((_, i) => (
            <Card key={i} padding="md">
              <div className="animate-pulse space-y-4">
                <div className="h-6 w-40 bg-gray-200 rounded" />
                <div className="h-20 w-full bg-gray-100 rounded-lg" />
              </div>
            </Card>
          ))}
        </div>
      </div>
    );
  }

  // Error state. Not when a reload in the background fails: the page keeps what was typed.
  if (!recommendation) {
    return (
      <div className="p-6 max-w-4xl mx-auto">
        <Button
          variant="ghost"
          size="sm"
          onClick={() => router.push('/pricing')}
          className="mb-6"
        >
          <ArrowLeft className="h-4 w-4 mr-2" />
          Back to Recommendations
        </Button>

        <Card padding="md" className="bg-red-50 border-red-200">
          <h3 className="text-red-800 font-medium mb-2">Error Loading Recommendation</h3>
          <p className="text-red-600 text-sm mb-4">
            The recommendation could not be found or there was an error loading it.
          </p>
          <Button variant="secondary" size="sm" onClick={() => router.push('/pricing')}>
            Return to Recommendations
          </Button>
        </Card>
      </div>
    );
  }

  return (
    <div className="p-6 max-w-4xl mx-auto">
      {/* Header */}
      <div className="mb-6">
        <Button
          variant="ghost"
          size="sm"
          onClick={() => router.push('/pricing')}
          className="mb-4"
        >
          <ArrowLeft className="h-4 w-4 mr-2" />
          Back to Recommendations
        </Button>

        <div className="flex items-start justify-between">
          <div>
            <h1 className="text-2xl font-bold text-gray-900">
              Price Recommendation
            </h1>
            <p className="text-gray-600 mt-1">
              Created {formatTimeAgo(recommendation.created_at, 'on an unknown date')}
            </p>
          </div>

          <RecommendationStatusBadge recommendation={recommendation} size="md" />
        </div>
      </div>

      <div className="space-y-6">
        {isGone && (
          <p role="alert" className="text-sm text-gray-700">
            This recommendation no longer exists. Its product may have been deleted.
          </p>
        )}
        {error && !isGone && <NotUpdated onRetry={() => refetch()} />}

        {/* Price Change Card */}
        <Card padding="md">
          <h2 className="text-lg font-semibold text-gray-900 mb-4 flex items-center gap-2">
            <BarChart3 className="h-5 w-5 text-gray-600" />
            Price Change
          </h2>

          <div className="flex items-center justify-between p-4 bg-gray-50 rounded-lg">
            <div className="text-center">
              <p className="text-sm text-gray-500 uppercase tracking-wide mb-1">
                Current Price
              </p>
              <p className="text-3xl font-bold text-gray-700">
                {formatCurrency(recommendation.current_price, recommendation.currency)}
              </p>
            </div>

            <div className="flex flex-col items-center px-6">
              {isIncrease ? (
                <TrendingUp className="h-8 w-8 text-green-500 mb-2" />
              ) : (
                <TrendingDown className="h-8 w-8 text-red-500 mb-2" />
              )}
              <span
                className={cn(
                  'px-4 py-2 rounded-full text-lg font-bold',
                  isIncrease
                    ? 'bg-green-100 text-green-800'
                    : 'bg-red-100 text-red-800'
                )}
              >
                {formatPercentage(recommendation.change_percent)}
              </span>
            </div>

            <div className="text-center">
              <p className="text-sm text-gray-500 uppercase tracking-wide mb-1">
                Recommended Price
              </p>
              <p className="text-3xl font-bold text-gray-900">
                {formatCurrency(recommendation.recommended_price, recommendation.currency)}
              </p>
            </div>
          </div>

          {/* Confidence Score */}
          <div className="mt-4 p-4 bg-gray-50 rounded-lg">
            <div className="flex items-center justify-between">
              <span className="text-sm font-medium text-gray-700">Confidence Score</span>
              <ConfidenceIndicator score={recommendation.confidence_score} size="md" />
            </div>
          </div>
        </Card>

        {/* Product Info Card */}
        <Card padding="md">
          <h2 className="text-lg font-semibold text-gray-900 mb-4 flex items-center gap-2">
            <Package className="h-5 w-5 text-gray-600" />
            Product Information
          </h2>

          <div className="grid grid-cols-2 gap-4">
            <div>
              <p className="text-sm text-gray-500 mb-1">Product Name</p>
              <p className="font-medium text-gray-900">
                {product?.name ?? (isProductError ? 'Product name unavailable' : 'Loading...')}
              </p>
            </div>
            <div>
              <p className="text-sm text-gray-500 mb-1">SKU</p>
              <p className="font-medium text-gray-900">
                {product?.sku ?? 'N/A'}
              </p>
            </div>
            <div>
              <p className="text-sm text-gray-500 mb-1">Product ID</p>
              <p className="font-mono text-sm text-gray-600">
                {recommendation.product_id}
              </p>
            </div>
            {product && (
              <div>
                <p className="text-sm text-gray-500 mb-1">View Product</p>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={() => router.push(`/products/${recommendation.product_id}`)}
                  className="p-0 h-auto"
                >
                  <ExternalLink className="h-4 w-4 mr-1" />
                  Open Product
                </Button>
              </div>
            )}
          </div>
        </Card>

        {/* Reasoning Card */}
        <Card padding="md">
          <h2 className="text-lg font-semibold text-gray-900 mb-4 flex items-center gap-2">
            <FileText className="h-5 w-5 text-gray-600" />
            Reasoning
          </h2>

          <p className="text-gray-700 leading-relaxed">
            {recommendation.reasoning}
          </p>
        </Card>

        <RecommendationFactors factors={recommendation.factors} />

        {/* Timeline / Metadata Card ("Applied" only for an applied recommendation) */}
        <RecommendationTimeline
          recommendation={recommendation}
          onViewRule={(ruleId) => router.push(`/pricing/rules/${ruleId}`)}
        />

        {/* Actions */}
        {isPending && (
          <Card padding="md" className="bg-yellow-50 border-yellow-200">
            <h2 className="text-lg font-semibold text-gray-900 mb-4">
              Pending Action Required
            </h2>
            <p className="text-gray-600 mb-4">
              Review the recommendation details above and approve or reject this price change.
            </p>
            <RecommendationNote recommendation={recommendation} />
            <ReviewReasons
              recommendation={recommendation}
              settings={settings}
              autoPricing={product?.auto_pricing_enabled}
            />

            <div className="flex items-center gap-3">
              <Button
                variant="primary"
                onClick={handleApprove}
                disabled={approveMutation.isPending || rejectMutation.isPending}
              >
                <CheckCircle2 className="h-4 w-4 mr-2" />
                Approve
              </Button>
              <Button
                variant="danger"
                onClick={handleReject}
                disabled={approveMutation.isPending || rejectMutation.isPending}
              >
                <XCircle className="h-4 w-4 mr-2" />
                Reject
              </Button>
            </div>
          </Card>
        )}
      </div>

      {/* Reject Reason Modal */}
      {showRejectModal && (
        <div className="fixed inset-0 z-50 flex items-center justify-center">
          <div
            className="absolute inset-0 bg-black/50"
            onClick={() => !rejectMutation.isPending && setShowRejectModal(false)}
            aria-hidden="true"
          />
          <div className="relative bg-white rounded-xl shadow-xl w-full max-w-md mx-4 p-6" role="dialog" aria-modal="true">
            <h2 className="text-lg font-semibold text-gray-900 mb-4">Reject Recommendation</h2>
            <form onSubmit={(e) => { e.preventDefault(); handleRejectConfirm(); }}>
              <div className="mb-4">
                <label htmlFor="rejection-reason" className="block text-sm font-medium text-gray-700 mb-2">
                  Reason for Rejection
                </label>
                <textarea
                  id="rejection-reason"
                  value={rejectReason}
                  onChange={(e) => setRejectReason(e.target.value)}
                  placeholder="Explain why this recommendation should not be applied..."
                  rows={4}
                  className={cn(
                    'w-full px-3 py-2 border rounded-lg text-sm',
                    'focus:outline-none focus:ring-2 focus:ring-blue-500 focus:border-transparent',
                    'placeholder:text-gray-400',
                    rejectError ? 'border-red-300' : 'border-gray-300'
                  )}
                  disabled={rejectMutation.isPending}
                  autoFocus
                />
                {rejectError && <p className="mt-1 text-sm text-red-600">{rejectError}</p>}
              </div>
              <div className="flex justify-end gap-3">
                <Button variant="secondary" size="sm" type="button" onClick={() => setShowRejectModal(false)} disabled={rejectMutation.isPending}>
                  Cancel
                </Button>
                <Button variant="danger" size="sm" type="submit" disabled={rejectMutation.isPending || !rejectReason.trim()}>
                  {rejectMutation.isPending ? 'Rejecting...' : 'Reject'}
                </Button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
}
