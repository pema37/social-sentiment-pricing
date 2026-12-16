// frontend/app/(dashboard)/intelligence/__tests__/page-calibration-days.test.tsx
//
// BUG-479: the page's 30/60/90-day selector reached only the outcome panel. The calibration
// chart asked for the all-time report, and showed the dashboard payload's all-time report
// whenever its own request had no data. Now the chart asks for the selected window and shows
// only that window's report: a loading state while it loads, nothing if it failed.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import React, { type ReactNode } from 'react';

interface Report {
  sample_count: number;
}
interface CalibrationState {
  data?: Report[];
  isLoading: boolean;
  isError?: boolean;
}

/** What useCalibration answers for each window; a window not listed has its report (sample_count = days). */
const calibrationByWindow = vi.hoisted(() => new Map<number, CalibrationState>());
/** sample_count of the all-time report (the dashboard payload's, and useCalibration's without a window). */
const ALL_TIME = vi.hoisted(() => 999);

vi.mock('@/components/features/intelligence', () => ({
  IEHealthBanner: function M() {
    return <div data-testid="ie-health-banner" />;
  },
  ExperimentStatusCard: function M() {
    return <div data-testid="experiment-status-card" />;
  },
  CalibrationChart: function M({ reports, isLoading }: { reports: Report[]; isLoading?: boolean }) {
    return (
      <div data-testid="calibration-chart" data-loading={String(Boolean(isLoading))}>
        {reports.length ? reports.map((r) => r.sample_count).join(',') : 'no report'}
      </div>
    );
  },
  DriftAlertsList: function M() {
    return <div data-testid="drift-alerts-list" />;
  },
  CategoryPerformanceTable: function M() {
    return <div data-testid="category-performance-table" />;
  },
  OutcomeDashboard: function M({ days }: { days: number }) {
    return <div data-testid="outcome-dashboard">days={days}</div>;
  },
}));

vi.mock('@/components/ui', () => ({
  SectionHeader: function M({ action }: { action: ReactNode }) {
    return <div data-testid="section-header">{action}</div>;
  },
}));

vi.mock('@/components/ui/Button', () => ({
  Button: function M({ children, onClick }: { children: ReactNode; onClick?: () => void }) {
    return <button onClick={onClick}>{children}</button>;
  },
}));

vi.mock('lucide-react', () => ({
  RefreshCw: function M() {
    return <span>R</span>;
  },
  Brain: function M() {
    return <span>B</span>;
  },
}));

vi.mock('@/lib/hooks/use-intelligence', () => ({
  // The dashboard payload has loaded, with its all-time calibration report.
  useIEDashboard: vi.fn().mockReturnValue({
    data: {
      health: { status: 'healthy' },
      top_categories: [],
      active_drift_alerts: [],
      recent_calibration: { sample_count: ALL_TIME },
    },
    isLoading: false,
    isFetching: false,
  }),
  useExperiments: vi.fn().mockReturnValue({ data: [], isLoading: false }),
  useCalibration: vi.fn((_categoryId?: string, days?: number) => {
    if (days === undefined) return { data: [{ sample_count: ALL_TIME }], isLoading: false };
    return calibrationByWindow.get(days) ?? { data: [{ sample_count: days }], isLoading: false };
  }),
  useDriftAlerts: vi.fn().mockReturnValue({ data: [], isLoading: false }),
  useCategoryPerformance: vi.fn().mockReturnValue({ data: [], isLoading: false }),
  intelligenceKeys: { all: ['intelligence'] },
}));

import IntelligencePage from '@/app/(dashboard)/intelligence/page';
import { useCalibration } from '@/lib/hooks/use-intelligence';

function renderPage() {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <IntelligencePage />
    </QueryClientProvider>,
  );
}

const chart = () => screen.getByTestId('calibration-chart');

describe('Intelligence page: the calibration chart follows the time range', () => {
  beforeEach(() => {
    vi.mocked(useCalibration).mockClear();
    calibrationByWindow.clear();
  });

  it('asks for the selected window, 30 days at first', () => {
    renderPage();

    expect(vi.mocked(useCalibration).mock.lastCall).toEqual([undefined, 30]);
    expect(chart().textContent).toBe('30');
    expect(screen.getByTestId('outcome-dashboard').textContent).toBe('days=30');
  });

  it.each([60, 90])('asks for %i days when that range is picked, like the outcome panel', (days) => {
    renderPage();

    fireEvent.click(screen.getByText(`${days} days`));

    expect(vi.mocked(useCalibration).mock.lastCall).toEqual([undefined, days]);
    expect(chart().textContent).toBe(String(days));
    expect(screen.getByTestId('outcome-dashboard').textContent).toBe(`days=${days}`);
  });

  it("shows the chart's loading state, not the dashboard's all-time report, while the window loads", () => {
    calibrationByWindow.set(60, { data: undefined, isLoading: true });
    renderPage();

    fireEvent.click(screen.getByText('60 days'));

    expect(chart().dataset.loading).toBe('true');
    expect(chart().textContent).not.toContain(String(ALL_TIME));
  });

  it("shows no report, not the dashboard's all-time one, when the window's request failed", () => {
    calibrationByWindow.set(90, { data: undefined, isLoading: false, isError: true });
    renderPage();

    fireEvent.click(screen.getByText('90 days'));

    expect(chart().dataset.loading).toBe('false');
    expect(chart().textContent).toBe('no report');
  });
});
