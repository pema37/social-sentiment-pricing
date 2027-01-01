// Single alert item component
'use client';

import Link from 'next/link';
import { getAlertTypeLabel } from '@/lib/domain/alerts';
import { formatTimeAgo } from '@/lib/domain/dates';
import { AlertBadge } from './AlertBadge';
import { AlertStatusBadge } from './AlertStatusBadge';
import { useAcknowledgeAlert, useResolveAlert } from '@/lib/hooks/use-alerts';
import { useToast } from '@/lib/hooks/use-toast';
import type { Alert } from '@/types';

interface AlertItemProps {
  alert: Alert;
  /** The merchant follows the title to the alert's own page: the bell closes. */
  onOpen?: () => void;
}

export function AlertItem({ alert, onOpen }: AlertItemProps) {
  const acknowledgeAlert = useAcknowledgeAlert();
  const resolveAlert = useResolveAlert();
  const toast = useToast();

  const isPending = alert.status === 'pending';
  const isAcknowledged = alert.status === 'acknowledged';

  const handleAcknowledge = () => {
    acknowledgeAlert.mutate(alert.id, {
      onError: () => toast.error('Failed to acknowledge alert'),
    });
  };

  const handleResolve = () => {
    resolveAlert.mutate(alert.id, {
      onError: () => toast.error('Failed to resolve alert'),
    });
  };

  return (
    <div
      className={`p-4 border-b border-gray-100 hover:bg-gray-50 transition-colors ${
        isPending ? 'bg-blue-50/30' : ''
      }`}
    >
      <div className="flex items-start justify-between gap-4">
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-2 mb-1">
            <AlertBadge severity={alert.severity} size="sm" />
            <AlertStatusBadge status={alert.status} size="sm" />
            <span className="text-xs text-gray-500">
              {getAlertTypeLabel(alert.alert_type)}
            </span>
          </div>
          
          {/* The message is cut to two lines here; the alert's own page shows all of it. */}
          <h4 className="font-medium text-gray-900 truncate">
            <Link href={`/alerts/${alert.id}`} onClick={onOpen} className="hover:underline">
              {alert.title}
            </Link>
          </h4>
          <p className="text-sm text-gray-600 mt-1 line-clamp-2">{alert.message}</p>
          
          {/* A bad created_at must not throw: this also renders in the shell's NotificationBell (BUG-481). */}
          <p className="text-xs text-gray-400 mt-2">
            {formatTimeAgo(alert.created_at, 'Date unknown')}
          </p>
        </div>

        <div className="flex items-center gap-2 shrink-0">
          {isPending && (
            <button
              onClick={handleAcknowledge}
              disabled={acknowledgeAlert.isPending}
              className="px-3 py-1.5 text-xs font-medium text-gray-700 bg-white border border-gray-300 rounded-md hover:bg-gray-50 disabled:opacity-50"
            >
              {acknowledgeAlert.isPending ? 'Acknowledging...' : 'Acknowledge'}
            </button>
          )}
          
          {isAcknowledged && (
            <button
              onClick={handleResolve}
              disabled={resolveAlert.isPending}
              className="px-3 py-1.5 text-xs font-medium text-white bg-green-600 rounded-md hover:bg-green-700 disabled:opacity-50"
            >
              {resolveAlert.isPending ? 'Resolving...' : 'Resolve'}
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
