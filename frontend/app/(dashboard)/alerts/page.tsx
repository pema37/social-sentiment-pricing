'use client';

// Alerts inbox page
import Link from 'next/link';
import { useAlertStats, useAcknowledgeAllAlerts } from '@/lib/hooks/use-alerts';
import { useAlertsPage } from '@/lib/hooks/use-alerts-page';
import { AlertsList, CrisisDetectionCard } from '@/components/features/alerts';
import { AlertsPager } from '@/components/features/alerts/AlertsPager';
import { NotUpdated } from '@/components/ui';
import type { AlertSeverity, AlertStatus } from '@/types';

export default function AlertsPage() {
  // The filters, the page shown and its answer (the page index follows a shrinking list there)
  const inbox = useAlertsPage();
  const { statusFilter, severityFilter } = inbox;

  const { data: stats, isLoading: areStatsLoading } = useAlertStats();
  const acknowledgeAll = useAcknowledgeAllAlerts();

  const handleAcknowledgeAll = () => {
    if (confirm(`Acknowledge all pending ${severityFilter ? `${severityFilter} ` : ''}alerts?`)) {
      acknowledgeAll.mutate({
        severity: severityFilter || undefined,
      });
    }
  };

  return (
    <div className="p-6 max-w-5xl mx-auto">
      <div className="flex items-center justify-between mb-6">
        <div>
          <h1 className="text-2xl font-bold text-gray-900">Alerts</h1>
          <p className="text-gray-600 mt-1">
            {stats
              ? `${stats.total_unread} unread · ${stats.recent_24h} in last 24h`
              : areStatsLoading ? 'Loading...' : 'The number of unread alerts could not be loaded.'}
          </p>
        </div>

        <div className="flex items-center gap-3">
          <Link href="/alerts/settings" className="px-4 py-2 text-sm font-medium text-blue-600 hover:text-blue-700">
            Alert settings
          </Link>
          <button
            onClick={handleAcknowledgeAll}
            disabled={acknowledgeAll.isPending || !stats?.total_unread}
            className="px-4 py-2 text-sm font-medium text-gray-700 bg-white border border-gray-300 rounded-lg hover:bg-gray-50 disabled:opacity-50 disabled:cursor-not-allowed"
          >
            {acknowledgeAll.isPending ? 'Acknowledging...' : 'Acknowledge All'}
          </button>
        </div>
      </div>

      {/* AI Crisis Detection */}
      <CrisisDetectionCard />

      {/* Filters */}
      <div className="flex gap-4 mb-6">
        <select
          value={statusFilter}
          onChange={(e) => inbox.setStatusFilter(e.target.value as AlertStatus | '')}
          className="px-3 py-2 text-sm border border-gray-300 rounded-lg focus:ring-2 focus:ring-blue-500 focus:border-blue-500"
        >
          <option value="">All statuses</option>
          <option value="pending">Pending</option>
          <option value="acknowledged">Acknowledged</option>
          <option value="resolved">Resolved</option>
        </select>

        <select
          value={severityFilter}
          onChange={(e) => inbox.setSeverityFilter(e.target.value as AlertSeverity | '')}
          className="px-3 py-2 text-sm border border-gray-300 rounded-lg focus:ring-2 focus:ring-blue-500 focus:border-blue-500"
        >
          <option value="">All severities</option>
          <option value="critical">Critical</option>
          <option value="high">High</option>
          <option value="medium">Medium</option>
          <option value="low">Low</option>
        </select>
      </div>

      {/* Stats cards */}
      {stats && (
        <div className="grid grid-cols-4 gap-4 mb-6">
          <div className="bg-white p-4 rounded-lg border border-gray-200">
            <p className="text-sm text-gray-500">Critical</p>
            <p className="text-2xl font-bold text-red-600">{stats.by_severity.critical || 0}</p>
          </div>
          <div className="bg-white p-4 rounded-lg border border-gray-200">
            <p className="text-sm text-gray-500">High</p>
            <p className="text-2xl font-bold text-orange-600">{stats.by_severity.high || 0}</p>
          </div>
          <div className="bg-white p-4 rounded-lg border border-gray-200">
            <p className="text-sm text-gray-500">Medium</p>
            <p className="text-2xl font-bold text-yellow-600">{stats.by_severity.medium || 0}</p>
          </div>
          <div className="bg-white p-4 rounded-lg border border-gray-200">
            <p className="text-sm text-gray-500">Low</p>
            <p className="text-2xl font-bold text-slate-600">{stats.by_severity.low || 0}</p>
          </div>
        </div>
      )}

      {/* Alerts list */}
      {inbox.data && inbox.error && <NotUpdated onRetry={inbox.retry} />}
      <div className="bg-white rounded-lg border border-gray-200 overflow-hidden">
        <AlertsList
          alerts={inbox.data?.items ?? []}
          isLoading={inbox.isLoading}
          error={inbox.data ? null : inbox.error}
        />
      </div>

      <AlertsPager
        page={inbox.page}
        pageSize={inbox.pageSize}
        totalPages={inbox.totalPages}
        total={inbox.data?.total}
        onPrevious={inbox.goToPreviousPage}
        onNext={inbox.goToNextPage}
      />
    </div>
  );
}
