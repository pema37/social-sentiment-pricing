// frontend/app/(dashboard)/analytics/audit/__tests__/page.timestamps.test.tsx
//
// BUG-492: the audit page printed its dates with new Date(value).toLocaleDateString('en-US',
// ...), unguarded: the analysis period in the header ("Sep 11, 2026 — Dec 10, 2026") and the
// day in each bar's tooltip of a product's gap timeline ("Dec 1, 2026: +5.0% (overpriced)").
// A value that does not parse read "Invalid Date", and null the 1970 epoch ("Dec 31, 1969" west
// of UTC). Both now read "Date unknown"; valid dates read exactly as before.
//
// The page's hooks are mocked, as in page.test.tsx.

import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '@testing-library/react';
import type { AuditSummary, PricingGapDay, RetrospectiveAuditResponse } from '@/types/retrospective-audit';

const hooks = vi.hoisted(() => ({ audit: { data: undefined as unknown } }));

vi.mock('@/lib/hooks/use-retrospective-audit', () => ({
  useLatestAudit: () => ({ data: hooks.audit.data, isLoading: false, error: null }),
}));

vi.mock('@/lib/hooks/use-retrospective-audit-report', () => ({
  useExportAuditPdf: () => ({ exportPdf: vi.fn(), loading: false }),
  useEmailAuditPdf: () => ({ sendEmail: vi.fn(), reset: vi.fn(), loading: false, sent: false, error: null }),
}));

vi.mock('@/lib/hooks/use-auth', () => ({
  useUser: () => ({ data: undefined, isLoading: false, error: null }),
}));

import RetrospectiveAuditPage from '@/app/(dashboard)/analytics/audit/page';

// The API may send anything in place of a timestamp, so the fixtures type them loosely.
type GapFromApi = Omit<PricingGapDay, 'date'> & { date?: unknown };
type SummaryFromApi = Omit<AuditSummary, 'analysis_period_start' | 'analysis_period_end'> & {
  analysis_period_start?: unknown;
  analysis_period_end?: unknown;
};

/**
 * Noon on the given 2026 day in the runner's time zone, as the API sends a timestamp (UTC ISO
 * 8601). Its local day is that day in every zone (UTC-12 to UTC+14), so the literal dates below
 * hold wherever the tests run; a fixed instant such as noon UTC is the next day east of UTC+11.
 */
function localNoon(month: number, day: number): string {
  return new Date(2026, month - 1, day, 12).toISOString();
}

const START = localNoon(9, 11);
/** As Pydantic sends it: microseconds and a "+00:00" offset. */
const END = localNoon(12, 10).replace(/\.\d{3}Z$/, '.123456+00:00');
const DEC_1 = localNoon(12, 1);
const DATE = { month: 'short', day: 'numeric', year: 'numeric' } as const;

function gap(date: unknown, gapType: PricingGapDay['gap_type']): PricingGapDay {
  const fromApi: GapFromApi = {
    date,
    your_price: '24.00',
    competitor_avg_price: '22.80',
    optimal_price: '22.80',
    gap_amount: '1.20',
    gap_percent: '5.0',
    gap_type: gapType,
  };
  // The type promises a string timestamp; the API response does not.
  return fromApi as PricingGapDay;
}

function summary(periodStart: unknown, periodEnd: unknown): AuditSummary {
  const fromApi: SummaryFromApi = {
    total_products_analyzed: 1,
    lookback_days: 90,
    analysis_period_start: periodStart,
    analysis_period_end: periodEnd,
    assumed_daily_units: 5,
    total_estimated_impact: '1234.56',
    total_lost_revenue: '1000.00',
    total_missed_margin: '234.56',
    avg_days_overpriced: '12',
    avg_days_underpriced: '3',
    avg_overpriced_gap_percent: '4.2',
    top_loss_products: ['Blue Mug'],
    monthly_projected_loss: '411.52',
    annual_projected_loss: '5007.00',
  };
  // The type promises string timestamps; the API response does not.
  return fromApi as AuditSummary;
}

function audit(periodStart: unknown, periodEnd: unknown, gaps: PricingGapDay[]): RetrospectiveAuditResponse {
  return {
    id: 'audit-1',
    user_id: 'user-1',
    created_at: '2026-12-10T12:00:00Z',
    summary: summary(periodStart, periodEnd),
    sku_results: [
      {
        product_id: 'p-1',
        product_name: 'Blue Mug',
        sku: 'MUG-BLUE',
        category: 'Kitchen',
        current_price: '24.00',
        current_competitor_avg: '22.50',
        current_gap_percent: '6.7',
        competitor_count: 2,
        competitor_names: ['Mugs R Us', 'CupCo'],
        days_overpriced: 60,
        avg_overpriced_gap_percent: '5.1',
        estimated_lost_revenue: '1000.00',
        days_underpriced: 10,
        avg_underpriced_gap_percent: '-3.0',
        estimated_missed_margin: '234.56',
        days_aligned: 20,
        total_estimated_impact: '1234.56',
        daily_gaps: gaps,
      },
    ],
    methodology: 'Daily prices compared with the competitor average over the period.',
  };
}

/** The header's description: the analysis period. */
function period(): string | null {
  return screen.getByText('Retrospective Pricing Audit').nextElementSibling?.textContent ?? null;
}

/** Opens the product's detail panel and returns the tooltips of its gap timeline, in order. */
function gapTooltips(): string[] {
  fireEvent.click(screen.getByText('MUG-BLUE'));
  const timeline = screen.getByText('Pricing Gap Timeline').nextElementSibling;
  return [...(timeline?.querySelectorAll('[title]') ?? [])].map((bar) => bar.getAttribute('title') ?? '');
}

describe('Retrospective audit dates', () => {
  beforeEach(() => {
    hooks.audit.data = undefined;
  });

  it('prints valid dates exactly as before', () => {
    hooks.audit.data = audit(START, END, [gap(DEC_1, 'overpriced')]);
    render(<RetrospectiveAuditPage />);

    const start = new Date(START).toLocaleDateString('en-US', DATE);
    const end = new Date(END).toLocaleDateString('en-US', DATE);
    expect(period()).toBe(`${start} — ${end}`);
    expect(period()).toBe('Sep 11, 2026 — Dec 10, 2026');
    expect(gapTooltips()).toEqual([
      `${new Date(DEC_1).toLocaleDateString('en-US', DATE)}: +5.0% (overpriced)`,
    ]);
    expect(gapTooltips()).toEqual(['Dec 1, 2026: +5.0% (overpriced)']);
  });

  it.each([
    ['"garbage" (it read "Invalid Date")', 'garbage'],
    ['an empty string (it read "Invalid Date")', ''],
    ['null (it read "Dec 31, 1969")', null],
    ['a missing value (it read "Invalid Date")', undefined],
  ])('reads "Date unknown" in the period for %s', (_case, value) => {
    hooks.audit.data = audit(value, END, []);
    const first = render(<RetrospectiveAuditPage />);
    expect(period()).toBe('Date unknown — Dec 10, 2026');
    first.unmount();

    hooks.audit.data = audit(START, value, []);
    render(<RetrospectiveAuditPage />);
    expect(period()).toBe('Sep 11, 2026 — Date unknown');
  });

  it('reads "Date unknown" in the tooltip of a day whose date is missing or does not parse', () => {
    hooks.audit.data = audit(START, END, [
      gap(DEC_1, 'overpriced'),
      gap('garbage', 'underpriced'), // it read "Invalid Date: …"
      gap(null, 'aligned'), // it read "Dec 31, 1969: …"
      gap(undefined, 'overpriced'), // it read "Invalid Date: …"
    ]);
    render(<RetrospectiveAuditPage />);

    expect(gapTooltips()).toEqual([
      'Dec 1, 2026: +5.0% (overpriced)',
      'Date unknown: +5.0% (underpriced)',
      'Date unknown: +5.0% (aligned)',
      'Date unknown: +5.0% (overpriced)',
    ]);
  });
});
