// Dashboard Page
// Main overview page with stats, alerts, and product summaries

'use client';

import Link from 'next/link';
import { Package, DollarSign, Users, Bell, RefreshCw, Eye, SearchX, ArrowRight } from 'lucide-react';
import { Card, CardTitle, NotLoaded, NotUpdated, SectionHeader } from '@/components/ui';
import { Button } from '@/components/ui/Button';
import {
  StatCard,
  RecentAlerts,
  ProductSummaryCard,
  SentimentOverview,
  QuickActions,
  PendingRecommendations,
  AIFeaturesCard,
} from '@/components/features/dashboard';
import {
  useDashboardOverview,
  useProductSummaries,
  useRefreshDashboard,
} from '@/lib/hooks/use-analytics';
import { useAlerts } from '@/lib/hooks/use-alerts';
import { useRecommendations } from '@/lib/hooks/use-pricing';
import { useLatestAudit } from '@/lib/hooks/use-retrospective-audit';
import { formatCurrency } from '@/lib/utils';

// =============================================================================
// PRICING AUDIT TEASER CARD
// =============================================================================

function PricingAuditTeaser() {
  const { data: audit, isLoading, error } = useLatestAudit(90);

  // Don't render if no data or no products analyzed
  if (error || (!isLoading && (!audit || audit.summary.total_products_analyzed === 0))) {
    return null;
  }

  if (isLoading) {
    return (
      <div className="h-28 bg-linear-to-r from-red-50 to-orange-50 rounded-xl animate-pulse border border-red-100" />
    );
  }

  const { summary } = audit!;
  const totalImpact = parseFloat(summary.total_estimated_impact);
  const monthlyLoss = parseFloat(summary.monthly_projected_loss);

  // Only show if there's a meaningful impact to report
  if (totalImpact < 1) return null;

  const fmtCurrency = (n: number) => formatCurrency(n, summary.currency, { maximumFractionDigits: 0 });

  return (
    <Link href="/analytics/audit">
      <Card className="bg-linear-to-r from-red-50 to-orange-50 border-red-200 hover:border-red-300 hover:shadow-md transition-all cursor-pointer">
        <div className="flex items-center justify-between p-5">
          <div className="flex items-center gap-4">
            <div className="w-12 h-12 bg-red-100 rounded-xl flex items-center justify-center">
              <SearchX className="w-6 h-6 text-red-600" />
            </div>
            <div>
              <p className="text-sm font-medium text-red-600 uppercase tracking-wider">
                Pricing Audit — Last 90 Days
              </p>
              <p className="text-2xl font-black text-red-700">
                {fmtCurrency(totalImpact)} left on the table
              </p>
              <p className="text-sm text-gray-600">
                {summary.total_products_analyzed} products · Projected {fmtCurrency(monthlyLoss)}/mo at current patterns
              </p>
              <p className="text-xs text-gray-500">
                An estimate: assumes {summary.assumed_daily_units} sales a day of each product
              </p>
            </div>
          </div>
          <div className="flex items-center gap-2 text-red-600">
            <span className="text-sm font-medium hidden sm:block">View Full Audit</span>
            <ArrowRight className="w-5 h-5" />
          </div>
        </div>
      </Card>
    </Link>
  );
}

// =============================================================================
// MAIN PAGE
// =============================================================================

export default function DashboardPage() {
  const refreshDashboard = useRefreshDashboard();

  // Fetch data with React Query hooks
  const overviewQuery = useDashboardOverview();
  const { data: overview, isLoading: overviewLoading } = overviewQuery;
  const productsQuery = useProductSummaries(6);
  const products = productsQuery.data;
  const alertsQuery = useAlerts({ page_size: 5, status: 'pending' });
  const recommendationsQuery = useRecommendations({ status: 'pending', page_size: 5 });

  const handleRefresh = () => {
    refreshDashboard.refresh();
    alertsQuery.refetch();
    recommendationsQuery.refetch();
  };

  // Some of what is shown is from before a reload that failed
  const isOld = [overviewQuery, productsQuery, alertsQuery, recommendationsQuery].some(
    ({ data, error }) => data && error
  );
  /** A number of the overview; a dash when that could not be loaded. */
  const count = (value: number | undefined) => value?.toString() ?? '—';

  return (
    <div className="space-y-6">
      {/* Page header */}
      <SectionHeader
        title="Dashboard"
        description="Monitor your pricing and sentiment analytics"
        action={
          <Button
            variant="secondary"
            size="sm"
            onClick={handleRefresh}
            disabled={overviewQuery.isFetching}
          >
            <RefreshCw className={`w-4 h-4 mr-2 ${overviewQuery.isFetching ? 'animate-spin' : ''}`} />
            Refresh
          </Button>
        }
      />

      {isOld && <NotUpdated onRetry={handleRefresh} />}
      {overviewQuery.error && !overview && <NotLoaded what="Your numbers" onRetry={() => overviewQuery.refetch()} />}

      {/* Stats grid */}
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-6">
        <StatCard
          title="Products Tracked"
          value={count(overview?.total_products)}
          subtitle={
            overview ? `${overview.products_with_auto_pricing} with auto-pricing` : undefined
          }
          icon={Package}
          iconBgColor="bg-blue-50"
          iconColor="text-blue-600"
          isLoading={overviewLoading}
          href="/products"
        />
        <StatCard
          title="Pending Recommendations"
          value={count(overview?.pending_recommendations)}
          subtitle={
            overview ? `${overview.applied_recommendations_7d} applied this week` : undefined
          }
          trend={overview && overview.pending_recommendations > 0 ? 'up' : 'neutral'}
          icon={DollarSign}
          iconBgColor="bg-green-50"
          iconColor="text-green-600"
          isLoading={overviewLoading}
          href="/pricing"
        />
        <StatCard
          title="Active Alerts"
          value={count(overview?.unread_alerts)}
          subtitle={overview ? `${overview.alerts_today} new today` : undefined}
          trend={overview && overview.unread_alerts > 5 ? 'up' : 'neutral'}
          icon={Bell}
          iconBgColor="bg-amber-50"
          iconColor="text-amber-600"
          isLoading={overviewLoading}
          href="/alerts"
        />
        <StatCard
          title="Competitors"
          value={count(overview?.total_competitors)}
          subtitle={overview ? `${overview.total_mentions_24h} mentions (24h)` : undefined}
          icon={Users}
          iconBgColor="bg-purple-50"
          iconColor="text-purple-600"
          isLoading={overviewLoading}
          href="/competitors"
        />
      </div>

      {/* Pricing Audit Teaser — the "you're losing money" banner */}
      <PricingAuditTeaser />

      {/* AI Features Showcase */}
      <AIFeaturesCard />

      {/* Sentiment Overview */}
      <SentimentOverview />

      {/* Quick Actions */}
      <Card>
        <CardTitle className="mb-4">Quick Actions</CardTitle>
        <QuickActions maxItems={6} />
      </Card>

      {/* Main content grid - 3 columns */}
      <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
        {/* Products section - takes 2 columns */}
        <div className="lg:col-span-2">
          <Card>
            <div className="flex items-center justify-between mb-4">
              <CardTitle>Top Products</CardTitle>
              <Link href="/products">
                <Button variant="ghost" size="sm">
                  <Eye className="w-4 h-4 mr-1" />
                  View All
                </Button>
              </Link>
            </div>

            {productsQuery.isLoading ? (
              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                {Array.from({ length: 6 }).map((_, i) => (
                  <div key={i} className="h-32 bg-gray-100 rounded-lg animate-pulse" />
                ))}
              </div>
            ) : products && products.length > 0 ? (
              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                {products.map((product) => (
                  <ProductSummaryCard key={product.id} product={product} />
                ))}
              </div>
            ) : productsQuery.error && !products ? (
              <NotLoaded what="Your products" onRetry={() => productsQuery.refetch()} />
            ) : (
              <div className="flex flex-col items-center justify-center py-8 text-gray-500">
                <Package className="w-8 h-8 mb-2 text-gray-400" />
                <p className="text-sm">No products yet. Add your first product to get started.</p>
              </div>
            )}
          </Card>
        </div>

        {/* Right column - Alerts & Recommendations */}
        <div className="space-y-6">
          {/* Pending Alerts */}
          <Card>
            <div className="flex items-center justify-between mb-4">
              <CardTitle>Pending Alerts</CardTitle>
              <Link href="/alerts">
                <Button variant="ghost" size="sm">
                  View All
                </Button>
              </Link>
            </div>
            {alertsQuery.error && !alertsQuery.data ? (
              <NotLoaded what="Your alerts" onRetry={() => alertsQuery.refetch()} />
            ) : (
              <RecentAlerts alerts={alertsQuery.data?.items ?? []} isLoading={alertsQuery.isLoading} maxItems={5} />
            )}
          </Card>

          {/* Pending Recommendations */}
          <Card>
            <div className="flex items-center justify-between mb-4">
              <CardTitle>Price Recommendations</CardTitle>
              <Link href="/pricing">
                <Button variant="ghost" size="sm">
                  View All
                </Button>
              </Link>
            </div>
            {recommendationsQuery.error && !recommendationsQuery.data ? (
              <NotLoaded what="Your recommendations" onRetry={() => recommendationsQuery.refetch()} />
            ) : (
              <PendingRecommendations
                recommendations={recommendationsQuery.data?.items ?? []}
                isLoading={recommendationsQuery.isLoading}
                maxItems={5}
              />
            )}
          </Card>
        </div>
      </div>
    </div>
  );
}



