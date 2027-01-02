// frontend/components/features/intelligence/OutcomeDashboard.tsx
'use client';

import { useId, useRef, type ReactNode } from 'react';
import { Card, CardTitle } from '@/components/ui/Card';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import {
  AlertTriangle,
  ArrowRight,
  DollarSign,
  TrendingUp,
  TrendingDown,
  CheckCircle,
  XCircle,
  MinusCircle,
  HelpCircle,
  Clock,
  RefreshCw,
} from 'lucide-react';
import type { LucideIcon } from 'lucide-react';
import { useOutcomeCardPage, useAccuracyStats } from '@/lib/hooks/use-outcomes';
import { formatCurrency } from '@/lib/utils';
import {
  OUTCOME_WINDOWS,
  SUMMARY_REFRESH_FAILED,
  describeOutcomeMeasurement,
  formatAverageScore,
  formatRevenueImpact,
  formatSuccessRate,
  merchantDecisionText,
  noOutcomesText,
  outcomeCountText,
  outcomeResultCell,
  refreshFailedText,
  type LiftDirection,
  type OutcomeLift,
  type OutcomeLiftCell,
  type OutcomeMeasurementKind,
  type OutcomeMeasurementView,
  type OutcomeResultCell,
  type OutcomeWindowState,
  type SummaryFigure,
} from '@/lib/domain/outcomes';
import type { AccuracyStats, OutcomeCardData, OutcomeCardPage, OutcomeLabel, MerchantDecision } from '@/types/outcome';

// ── Helpers ──
// The card's words (result and decision labels, header, measurement states, notices) are in
// lib/domain/outcomes.ts; here they get their icons and colours.

const RESULT_ICONS: Record<OutcomeLabel, LucideIcon> = {
  positive: CheckCircle,
  negative: XCircle,
  neutral: MinusCircle,
  inconclusive: HelpCircle,
};

type MeasurementStatusKind = Exclude<OutcomeMeasurementKind, 'not_recorded'>;

/** The icon and colour of a measurement state shown instead of a lift (BUG-495). */
const STATUS_STYLES: Record<MeasurementStatusKind, { icon: LucideIcon | null; color: string }> = {
  measuring: { icon: Clock, color: 'text-gray-400' },
  awaiting_decision: { icon: Clock, color: 'text-gray-400' },
  complete: { icon: null, color: 'text-gray-500' },
  not_measured: { icon: MinusCircle, color: 'text-gray-500' },
  failed: { icon: AlertTriangle, color: 'text-red-600' },
};

const LIFT_STYLES: Record<LiftDirection, { icon: LucideIcon | null; color: string }> = {
  up: { icon: TrendingUp, color: 'text-green-700' },
  down: { icon: TrendingDown, color: 'text-red-700' },
  flat: { icon: null, color: 'text-gray-500' },
};

/** A window's bar: by its lift; grey when measured without one; pale while due; dashed when it never will be. */
const WINDOW_BAR_COLORS: Record<OutcomeWindowState, string> = {
  up: 'bg-green-400',
  down: 'bg-red-400',
  flat: 'bg-gray-400',
  measured: 'bg-gray-300',
  pending: 'bg-gray-100',
  not_measured: 'border border-dashed border-gray-300',
  not_recorded: 'bg-gray-100',
};

/** Keeps the focus on a region that stays in the page when a "Try again" button goes away. */
const RETRY_REGION_CLASSES = 'rounded-lg focus:outline-none focus-visible:ring-2 focus-visible:ring-blue-500';

/**
 * A value the outcome does not record (or one the card does not know, or one that was never
 * measured): a dash, read out as `text`, with `title` as its tooltip.
 */
function NotRecorded({ text, title = 'Not recorded' }: { text: string; title?: string }) {
  return (
    <span className="text-xs text-gray-400">
      <span aria-hidden="true" title={title}>—</span>
      <span className="sr-only">{text}</span>
    </span>
  );
}

function LiftBadge({ lift }: { lift: OutcomeLift }) {
  const { icon: Icon, color } = LIFT_STYLES[lift.direction];
  return (
    <span className={`inline-flex items-center gap-0.5 text-xs font-medium ${color}`}>
      {Icon && <Icon className="w-3 h-3" aria-hidden="true" />}
      {lift.text}
    </span>
  );
}

// ── Accuracy Summary Strip ──

/**
 * The summary strip: the figures, or (R7-C) an error with a retry when its request failed with
 * nothing loaded (it used to render nothing, so the strip vanished without a word), or loading,
 * as the outcome list does. It is one region that stays in the page: "Try again" moves the focus
 * to it before the button goes away.
 */
function AccuracySummary({ days }: { days: number }) {
  const { data: stats, isError, isFetching, refetch } = useAccuracyStats(days);
  const regionRef = useRef<HTMLDivElement>(null);
  const retry = () => {
    regionRef.current?.focus();
    void refetch();
  };

  let content: ReactNode;
  if (stats) content = <AccuracySummaryItems stats={stats} />;
  else if (isError) content = <AccuracySummaryError onRetry={retry} />;
  else content = <AccuracySummaryLoading />;

  // R9-F: a refresh that fails while figures are shown keeps them and says so, as the list does
  // (the strip used to keep the old figures without a word).
  return (
    <div ref={regionRef} role="region" aria-label="Outcome summary" tabIndex={-1} className={RETRY_REGION_CLASSES}>
      <OutcomeRefreshStatus
        message={stats && isError ? SUMMARY_REFRESH_FAILED : null}
        onRetry={retry}
        isRetrying={isFetching}
      />
      {content}
    </div>
  );
}

function AccuracySummaryLoading() {
  return (
    <div className="grid grid-cols-2 lg:grid-cols-4 gap-4 mb-4">
      {[1, 2, 3, 4].map((i) => (
        <div key={i} className="h-16 bg-gray-100 rounded-lg animate-pulse" />
      ))}
    </div>
  );
}

function AccuracySummaryError({ onRetry }: { onRetry: () => void }) {
  const messageId = useId();
  return (
    <div className="flex items-center justify-between gap-3 mb-4 px-3 py-2 rounded-lg border border-red-200 bg-red-50">
      <div id={messageId} role="alert" className="text-xs">
        <p className="font-medium text-red-800">Couldn&apos;t load the outcome summary</p>
        <p className="text-red-700">Something went wrong while loading the outcome summary.</p>
      </div>
      <Button type="button" variant="secondary" size="sm" className="shrink-0" onClick={onRetry} aria-describedby={messageId}>
        <RefreshCw className="w-3.5 h-3.5 mr-1.5" aria-hidden="true" />
        Try again
      </Button>
    </div>
  );
}

/** A figure as text; a dash is read out as what it means (lib/domain/outcomes.ts SummaryFigure). */
function figure(value: SummaryFigure | string): ReactNode {
  if (typeof value === 'string') return value;
  if (value.srText === null) return value.text;
  return <NotRecorded text={value.srText} title={value.srText} />;
}

function AccuracySummaryItems({ stats }: { stats: AccuracyStats }) {
  // R9-F: the success rate is a percentage and the revenue impact a sum of money in the store's
  // currency, which the API does not name (formatSuccessRate, formatRevenueImpact).
  const summaryItems = [
    {
      label: 'Success Rate',
      value: figure(formatSuccessRate(stats)),
      icon: CheckCircle,
      color: 'text-green-600',
      bg: 'bg-green-50',
    },
    {
      label: 'Total Outcomes',
      value: String(stats.total_outcomes),
      icon: DollarSign,
      color: 'text-blue-600',
      bg: 'bg-blue-50',
    },
    {
      label: 'Revenue Impact, First 7 Days (store currency)',
      value: figure(formatRevenueImpact(stats.total_revenue_impact)),
      icon: TrendingUp,
      color: 'text-purple-600',
      bg: 'bg-purple-50',
    },
    {
      label: 'Avg Score',
      value: figure(formatAverageScore(stats)),
      icon: TrendingUp,
      color: 'text-amber-600',
      bg: 'bg-amber-50',
    },
  ];

  return (
    <div className="grid grid-cols-2 lg:grid-cols-4 gap-4 mb-4">
      {summaryItems.map((item) => (
        <div key={item.label} className="flex items-center gap-3 bg-gray-50 rounded-lg p-3">
          <div className={`p-2 rounded-lg ${item.bg}`}>
            <item.icon className={`w-4 h-4 ${item.color}`} />
          </div>
          <div>
            <p className="text-sm font-semibold text-gray-900">{item.value}</p>
            <p className="text-xs text-gray-500">{item.label}</p>
          </div>
        </div>
      ))}
    </div>
  );
}

// ── Single Outcome Row ──

/**
 * The Result badge. An outcome that never will be measured is a dash read out as "Not measured",
 * and an "inconclusive" one with no window measured yet "Not measured yet" (R9-F: both showed the
 * backend's default "Inconclusive"); a label the card does not know is a dash, read out, not a crash.
 */
function ResultBadge({ cell }: { cell: OutcomeResultCell }) {
  if (cell.type === 'dash') return <NotRecorded text={cell.text} title={cell.text} />;
  const { result } = cell;
  const Icon = RESULT_ICONS[result.label];
  return (
    <Badge variant={result.variant}>
      <Icon className="w-3 h-3 mr-1 inline" aria-hidden="true" />
      {result.text}
    </Badge>
  );
}

/**
 * The Decision cell. A decision the outcome does not record (a backend without the BUG-478 backend
 * half leaves it out), or one the card does not know, is a dash read out as "Decision not
 * recorded", never an empty cell.
 */
function DecisionCell({ decision }: { decision: MerchantDecision | null }) {
  const text = merchantDecisionText(decision);
  if (text === null) return <NotRecorded text="Decision not recorded" />;
  return <span className="text-xs text-gray-500">{text}</span>;
}

/**
 * The Lift column (BUG-495): the lift of the longest measured window, or how far the measurement
 * got. "Measuring" only while a window is still due; an outcome that never will be measured says
 * so, and why when the card knows; a status that is not recorded is a dash, read out.
 */
function LiftCell({ cell }: { cell: OutcomeLiftCell }) {
  if (cell.type === 'not_recorded') return <NotRecorded text={cell.text} />;
  if (cell.type === 'lift') {
    return (
      <div>
        <div>
          <LiftBadge lift={cell.lift} />
          <span className="text-[10px] text-gray-400 ml-1">{cell.lift.window}</span>
        </div>
        {cell.note && <p className="text-[10px] text-red-600">{cell.note}</p>}
      </div>
    );
  }
  const { icon: Icon, color } = STATUS_STYLES[cell.kind];
  return (
    <div className={`text-xs ${color}`}>
      <p className="flex items-center justify-end gap-1">
        {Icon && <Icon className="w-3 h-3 shrink-0" aria-hidden="true" />}
        {cell.label}
      </p>
      {cell.reason && <p className="text-[10px] text-gray-400">{cell.reason}</p>}
    </div>
  );
}

/** The 7, 14 and 30-day windows as bars; each says its state in its tooltip, and all are read out as one image. */
function MeasurementBars({ windows, summary }: Pick<OutcomeMeasurementView, 'windows' | 'summary'>) {
  return (
    <div className="flex-1 min-w-0">
      <div className="flex items-center gap-1" role="img" aria-label={summary}>
        {windows.map((w) => (
          <div key={w.window} className={`h-1.5 flex-1 rounded-full ${WINDOW_BAR_COLORS[w.state]}`} title={w.text} />
        ))}
      </div>
      <div className="flex justify-between text-[10px] text-gray-400 mt-0.5" aria-hidden="true">
        {OUTCOME_WINDOWS.map((window) => (
          <span key={window}>{window}</span>
        ))}
      </div>
    </div>
  );
}

function OutcomeRow({ outcome }: { outcome: OutcomeCardData }) {
  const measurement = describeOutcomeMeasurement(outcome);

  return (
    <div className="flex items-center gap-4 py-3 px-1 border-b border-gray-50 last:border-0 hover:bg-gray-50 rounded-lg transition-colors">
      {/* Outcome label */}
      <div className="w-24 shrink-0">
        <ResultBadge cell={outcomeResultCell(outcome.outcomeLabel, measurement.kind, measurement.anyWindowMeasured)} />
      </div>

      {/* Price change arrow; "CA$1,234.50" twice needs a second line */}
      <div className="flex flex-wrap items-center gap-x-1.5 w-44 shrink-0">
        <span className="text-sm text-gray-700 font-mono">
          {formatCurrency(outcome.priceChange.from, outcome.currency)}
        </span>
        <ArrowRight className="w-3.5 h-3.5 text-gray-400" />
        <span className="text-sm font-semibold text-gray-900 font-mono">
          {formatCurrency(outcome.priceChange.to, outcome.currency)}
        </span>
        <span className={`text-xs ${outcome.priceChange.percent >= 0 ? 'text-green-600' : 'text-red-600'}`}>
          {outcome.priceChange.percent >= 0 ? '+' : ''}{outcome.priceChange.percent.toFixed(1)}%
        </span>
      </div>

      {/* Merchant decision */}
      <div className="w-24 shrink-0">
        <DecisionCell decision={outcome.merchantDecision} />
      </div>

      {/* Confidence */}
      <div className="w-20 shrink-0 text-right">
        <span className="text-xs text-gray-600">
          {(outcome.confidence * 100).toFixed(0)}% conf
        </span>
      </div>

      {/* Revenue lift, or how far the measurement got */}
      <div className="w-32 shrink-0 text-right">
        <LiftCell cell={measurement.liftCell} />
      </div>

      {/* Measurement windows */}
      <MeasurementBars windows={measurement.windows} summary={measurement.summary} />
    </div>
  );
}

// ── Outcome List States ──

function OutcomeListLoading() {
  return (
    <div className="space-y-2" role="status" aria-label="Loading outcomes">
      <span className="sr-only">Loading outcomes…</span>
      {[1, 2, 3, 4, 5].map((i) => (
        <div key={i} className="h-14 bg-gray-100 rounded-lg animate-pulse" />
      ))}
    </div>
  );
}

/** The list request failed and nothing is loaded: that says nothing about whether outcomes exist. */
function OutcomeListError({ onRetry }: { onRetry: () => void }) {
  const messageId = useId();
  return (
    <div className="text-center py-8 text-sm">
      <AlertTriangle className="w-8 h-8 mx-auto mb-2 text-red-400" aria-hidden="true" />
      <div id={messageId} role="alert">
        <p className="font-medium text-gray-900">Couldn&apos;t load your outcomes</p>
        <p className="mt-1 text-gray-500">Something went wrong while loading the outcome list.</p>
      </div>
      <Button type="button" variant="secondary" size="sm" className="mt-4" onClick={onRetry} aria-describedby={messageId}>
        <RefreshCw className="w-3.5 h-3.5 mr-1.5" aria-hidden="true" />
        Try again
      </Button>
    </div>
  );
}

/**
 * The notice of a failed refresh (`message`; null while nothing failed). Its live region is always
 * in the page, empty until a refresh fails, so a screen reader announces the message when it is
 * written: a live region added with its text already in it is often not announced. The button is
 * outside the live region.
 */
function OutcomeRefreshStatus({
  message,
  onRetry,
  isRetrying,
}: {
  message: string | null;
  onRetry: () => void;
  isRetrying: boolean;
}) {
  const messageId = useId();
  return (
    <div
      className={
        message
          ? 'flex items-center justify-between gap-3 mb-3 px-3 py-2 rounded-lg border border-amber-200 bg-amber-50'
          : undefined
      }
    >
      <p id={messageId} role="status" className={message ? 'text-xs text-amber-800' : 'sr-only'}>
        {message}
      </p>
      {message && (
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="shrink-0"
          onClick={onRetry}
          isLoading={isRetrying}
          aria-describedby={messageId}
        >
          Try again
        </Button>
      )}
    </div>
  );
}

/** What the card lists and when an outcome appears (lib/domain/outcomes.ts noOutcomesText). */
function OutcomeListEmpty({ days }: { days: number }) {
  const { title, body } = noOutcomesText(days);
  return (
    <div className="text-center py-8 text-sm text-gray-400">
      <DollarSign className="w-8 h-8 mx-auto mb-2 text-gray-300" aria-hidden="true" />
      <p className="font-medium text-gray-500">{title}</p>
      <p className="mt-1">{body}</p>
    </div>
  );
}

function OutcomeRows({ cards }: { cards: OutcomeCardData[] }) {
  return (
    <div>
      {/* Column headers */}
      <div className="flex items-center gap-4 py-2 px-1 text-[10px] uppercase tracking-wide text-gray-400 font-medium border-b border-gray-100">
        <span className="w-24 shrink-0">Result</span>
        <span className="w-44 shrink-0">Price Change</span>
        <span className="w-24 shrink-0">Decision</span>
        <span className="w-20 shrink-0 text-right">Confidence</span>
        <span className="w-32 shrink-0 text-right">Lift</span>
        <span className="flex-1">Measurement</span>
      </div>

      {cards.map((outcome) => (
        <OutcomeRow key={outcome.id} outcome={outcome} />
      ))}
    </div>
  );
}

interface OutcomeListProps {
  page: OutcomeCardPage | undefined;
  /** The selected period, for the empty state. */
  days: number;
  isError: boolean;
  isRefreshing: boolean;
  onRetry: () => void;
}

/**
 * The outcome list: loading, error, empty or the rows (BUG-491). A failed request with nothing
 * loaded is an error with a retry, never the empty state. A failed refresh keeps the rows already
 * loaded and says so ("loaded earlier" only when there were some).
 *
 * The list is one region that stays in the page in every state. "Try again" moves the focus to it
 * first: the button then goes away (error → loading) or is disabled while the request runs, and
 * the focus would otherwise drop to the page.
 */
function OutcomeList({ page, days, isError, isRefreshing, onRetry }: OutcomeListProps) {
  const regionRef = useRef<HTMLDivElement>(null);
  const retry = () => {
    regionRef.current?.focus();
    onRetry();
  };

  let content: ReactNode;
  if (!page) content = isError ? <OutcomeListError onRetry={retry} /> : <OutcomeListLoading />;
  else if (page.cards.length === 0) content = <OutcomeListEmpty days={days} />;
  else content = <OutcomeRows cards={page.cards} />;

  return (
    <div ref={regionRef} role="region" aria-label="Outcome list" tabIndex={-1} className={RETRY_REGION_CLASSES}>
      <OutcomeRefreshStatus
        message={page && isError ? refreshFailedText(page.cards.length) : null}
        onRetry={retry}
        isRetrying={isRefreshing}
      />
      {content}
    </div>
  );
}

// ── Main Component ──

interface OutcomeDashboardProps {
  days?: number;
}

export function OutcomeDashboard({ days = 30 }: OutcomeDashboardProps) {
  const { data: page, isError, isFetching, refetch } = useOutcomeCardPage({ days, limit: 20 });

  return (
    <Card>
      <div className="flex items-center justify-between mb-1">
        <div className="flex items-center gap-2">
          <DollarSign className="w-5 h-5 text-gray-400" />
          <CardTitle>Outcome Tracking</CardTitle>
        </div>
        {page && page.cards.length > 0 && (
          <span className="text-xs text-gray-400">{outcomeCountText(page.cards.length, page.total)}</span>
        )}
      </div>
      <p className="text-sm text-gray-500 mb-4">
        Recommendation → price change → revenue impact. A result is positive or negative when sales changed by more
        than chance explains. With few sales, most stay inconclusive.
      </p>

      {/* Accuracy summary strip */}
      <AccuracySummary days={days} />

      {/* Outcome list */}
      <OutcomeList
        page={page}
        days={days}
        isError={isError}
        isRefreshing={isFetching}
        onRetry={() => void refetch()}
      />
    </Card>
  );
}



