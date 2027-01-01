// Single alert detail page
'use client';

import { useParams } from 'next/navigation';
import Link from 'next/link';
import { ArrowLeft } from 'lucide-react';
import { ApiError } from '@/lib/api/client';
import { useAlert, useAcknowledgeAlert, useResolveAlert } from '@/lib/hooks/use-alerts';
import { getAlertTypeLabel, notDeliveredText } from '@/lib/domain/alerts';
import { formatTimeAgo, formatTimestamp, parseTimestamp } from '@/lib/domain/dates';
import { AlertBadge, AlertStatusBadge } from '@/components/features/alerts';

export default function AlertDetailPage() {
  const params = useParams();
  const alertId = params.id as string;

  const { data: alert, isLoading, error, isFetching, refetch } = useAlert(alertId);
  const isGone = error instanceof ApiError && error.status === 404;
  const acknowledgeAlert = useAcknowledgeAlert();
  const resolveAlert = useResolveAlert();

  const handleAcknowledge = async () => {
    await acknowledgeAlert.mutateAsync(alertId);
  };

  const handleResolve = async () => {
    await resolveAlert.mutateAsync(alertId);
  };

  if (isLoading) {
    return (
      <div className="p-6 max-w-3xl mx-auto">
        <div className="animate-pulse">
          <div className="h-6 w-32 bg-gray-200 rounded mb-6" />
          <div className="bg-white rounded-lg border border-gray-200 p-6">
            <div className="h-8 w-3/4 bg-gray-200 rounded mb-4" />
            <div className="h-4 w-full bg-gray-100 rounded mb-2" />
            <div className="h-4 w-2/3 bg-gray-100 rounded" />
          </div>
        </div>
      </div>
    );
  }

  const tryAgain = (
    <button
      type="button"
      onClick={() => void refetch()}
      disabled={isFetching}
      className="font-medium text-blue-600 underline disabled:opacity-50"
    >
      Try again
    </button>
  );

  if (!alert || isGone) {
    return (
      <div className="p-6 max-w-3xl mx-auto">
        <Link
          href="/alerts"
          className="inline-flex items-center gap-2 text-sm text-gray-600 hover:text-gray-900 mb-6"
        >
          <ArrowLeft className="w-4 h-4" />
          Back to Alerts
        </Link>
        <div className="bg-white rounded-lg border border-gray-200 p-8 text-center">
          {isGone ? (
            <p className="text-gray-700 font-medium">This alert no longer exists.</p>
          ) : (
            <>
              <p className="text-red-600 font-medium">Failed to load alert</p>
              <p className="text-sm text-gray-500 mt-1">
                {error?.message || 'Alert not found'} {tryAgain}
              </p>
            </>
          )}
        </div>
      </div>
    );
  }

  const isPending = alert.status === 'pending';
  const isAcknowledged = alert.status === 'acknowledged';
  // A missing or unparseable date reads "Unknown" instead of crashing the page (BUG-114).
  const createdAt = parseTimestamp(alert.created_at);

  return (
    <div className="p-6 max-w-3xl mx-auto">
      {/* Back link */}
      <Link
        href="/alerts"
        className="inline-flex items-center gap-2 text-sm text-gray-600 hover:text-gray-900 mb-6"
      >
        <ArrowLeft className="w-4 h-4" />
        Back to Alerts
      </Link>

      {/* A failed reload keeps what is there */}
      {error && (
        <p role="alert" className="mb-4 text-sm text-gray-700">
          This page could not be updated, the alert may have changed. {tryAgain}
        </p>
      )}

      {/* Alert card */}
      <div className="bg-white rounded-lg border border-gray-200 overflow-hidden">
        {/* Header */}
        <div className="p-6 border-b border-gray-100">
          <div className="flex items-start justify-between gap-4">
            <div>
              <div className="flex items-center gap-2 mb-2">
                <AlertBadge severity={alert.severity} />
                <AlertStatusBadge status={alert.status} />
                <span className="text-sm text-gray-500">
                  {getAlertTypeLabel(alert.alert_type)}
                </span>
              </div>
              <h1 className="text-xl font-semibold text-gray-900">{alert.title}</h1>
            </div>

            {/* Actions */}
            <div className="flex items-center gap-2 shrink-0">
              {isPending && (
                <button
                  onClick={handleAcknowledge}
                  disabled={acknowledgeAlert.isPending}
                  className="px-4 py-2 text-sm font-medium text-gray-700 bg-white border border-gray-300 rounded-lg hover:bg-gray-50 disabled:opacity-50"
                >
                  {acknowledgeAlert.isPending ? 'Acknowledging...' : 'Acknowledge'}
                </button>
              )}
              {isAcknowledged && (
                <button
                  onClick={handleResolve}
                  disabled={resolveAlert.isPending}
                  className="px-4 py-2 text-sm font-medium text-white bg-green-600 rounded-lg hover:bg-green-700 disabled:opacity-50"
                >
                  {resolveAlert.isPending ? 'Resolving...' : 'Resolve'}
                </button>
              )}
            </div>
          </div>
        </div>

        {/* Body */}
        <div className="p-6">
          <p className="text-gray-700 whitespace-pre-wrap">{alert.message}</p>
        </div>

        {/* Metadata */}
        <div className="px-6 py-4 bg-gray-50 border-t border-gray-100">
          <dl className="grid grid-cols-2 gap-4 text-sm">
            <div>
              <dt className="text-gray-500">Created</dt>
              <dd className="text-gray-900 mt-0.5">
                {formatTimestamp(alert.created_at)}
                {createdAt && (
                  <span className="text-gray-500 ml-1">
                    ({formatTimeAgo(createdAt)})
                  </span>
                )}
              </dd>
            </div>

            {alert.acknowledged_at && (
              <div>
                <dt className="text-gray-500">Acknowledged</dt>
                <dd className="text-gray-900 mt-0.5">
                  {formatTimestamp(alert.acknowledged_at)}
                </dd>
              </div>
            )}

            {alert.resolved_at && (
              <div>
                <dt className="text-gray-500">Resolved</dt>
                <dd className="text-gray-900 mt-0.5">
                  {formatTimestamp(alert.resolved_at)}
                </dd>
              </div>
            )}

            {alert.channels_failed.length > 0 && (
              <div className="col-span-2">
                <dt className="text-gray-500">Not delivered</dt>
                {alert.channels_failed.map((channel) => (
                  <dd key={channel} className="text-gray-900 mt-0.5">{notDeliveredText(channel)}</dd>
                ))}
              </div>
            )}

            {alert.product_id && (
              <div>
                <dt className="text-gray-500">Related Product</dt>
                <dd className="mt-0.5">
                  <Link
                    href={`/products/${alert.product_id}`}
                    className="text-blue-600 hover:underline"
                  >
                    View Product
                  </Link>
                </dd>
              </div>
            )}

            {alert.recommendation_id && (
              <div>
                <dt className="text-gray-500">Related Recommendation</dt>
                <dd className="mt-0.5">
                  <Link
                    href={`/pricing/recommendations/${alert.recommendation_id}`}
                    className="text-blue-600 hover:underline"
                  >
                    View Recommendation
                  </Link>
                </dd>
              </div>
            )}
          </dl>
        </div>
      </div>
    </div>
  );
}
