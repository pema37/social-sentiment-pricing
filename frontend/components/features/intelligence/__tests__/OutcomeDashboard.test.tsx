import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import React, { type ReactNode } from 'react';

// R5-A: the dashboard reads its list from useOutcomeCardPage (the cards with the total of the
// list route) instead of useOutcomeCards (the cards only), so the mock answers that hook with a
// page, { cards, total }. It also reads isError, isFetching and refetch now (BUG-491).

// vi.hoisted runs BEFORE vi.mock hoisting — safe to reference in factories
const mocks = vi.hoisted(() => ({
  useOutcomeCardPage: vi.fn(),
  useAccuracyStats: vi.fn(),
}));

vi.mock('lucide-react', () => ({
  AlertTriangle: function I() { return <span />; },
  ArrowRight: function I() { return <span />; },
  DollarSign: function I() { return <span />; },
  TrendingUp: function I() { return <span />; },
  TrendingDown: function I() { return <span />; },
  CheckCircle: function I() { return <span />; },
  XCircle: function I() { return <span />; },
  MinusCircle: function I() { return <span />; },
  HelpCircle: function I() { return <span />; },
  Clock: function I() { return <span />; },
  RefreshCw: function I() { return <span />; },
}));

vi.mock('@/lib/hooks/use-outcomes', () => ({
  useOutcomeCardPage: (...a: unknown[]) => mocks.useOutcomeCardPage(...a),
  useAccuracyStats: (...a: unknown[]) => mocks.useAccuracyStats(...a),
  useOutcomeDashboard: vi.fn().mockReturnValue({ accuracy: null, calibration: null, isLoading: false }),
  useOutcomes: vi.fn().mockReturnValue({ data: [], isLoading: false }),
  useConfidenceCalibration: vi.fn().mockReturnValue({ data: null, isLoading: false }),
  outcomeKeys: { all: ['outcomes'] },
}));

import { OutcomeDashboard } from '@/components/features/intelligence/OutcomeDashboard';

function Wrapper({ children }: { children: ReactNode }) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

// Fixtures using exact OutcomeCardData interface (camelCase fields)
const accuracy = {
  total_outcomes: 85,
  success_count: 62,
  success_rate: 0.729,
  avg_revenue_lift: 0.087,
  revenue_impact: 12500,
};

const outcomes = [
  {
    id: 'out-1',
    productId: 'prod-1',
    outcomeLabel: 'positive' as const,
    outcomeScore: 0.85,
    priceChange: { from: 49.99, to: 54.99, percent: 10 },
    currency: null,
    confidence: 0.78,
    confidenceBreakdown: { elasticity: 0.8, position: 0.7, urgency: null, dataQuality: 0.9 },
    merchantDecision: 'accepted' as const,
    measurementWindows: [
      { window: '7d', measured: true, lift: 0.05 },
      { window: '14d', measured: true, lift: 0.08 },
    ],
    measurementStatus: 'complete' as const,
    appliedAt: '2026-02-10T00:00:00Z',
    hasEvidence: true,
  },
  {
    id: 'out-2',
    productId: 'prod-2',
    outcomeLabel: 'positive' as const,
    outcomeScore: 0.72,
    priceChange: { from: 19.99, to: 14.99, percent: -25 },
    currency: null,
    confidence: 0.65,
    confidenceBreakdown: { elasticity: 0.6, position: 0.7, urgency: null, dataQuality: 0.8 },
    merchantDecision: 'modified' as const,
    measurementWindows: [
      { window: '7d', measured: true, lift: 0.12 },
    ],
    measurementStatus: 'in_progress' as const,
    appliedAt: '2026-02-15T00:00:00Z',
    hasEvidence: true,
  },
  {
    id: 'out-3',
    productId: 'prod-3',
    outcomeLabel: 'negative' as const,
    outcomeScore: 0,
    priceChange: { from: 9.99, to: 12.99, percent: 30 },
    currency: null,
    confidence: 0.55,
    confidenceBreakdown: { elasticity: null, position: null, urgency: null, dataQuality: 0.5 },
    merchantDecision: 'rejected' as const,
    measurementWindows: [],
    measurementStatus: 'pending' as const,
    appliedAt: '2026-02-18T00:00:00Z',
    hasEvidence: false,
  },
];

describe('OutcomeDashboard', () => {
  beforeEach(() => {
    mocks.useAccuracyStats.mockReturnValue({ data: accuracy, isLoading: false, isError: false });
    mocks.useOutcomeCardPage.mockReturnValue({
      data: { cards: outcomes, total: outcomes.length },
      isLoading: false,
      isError: false,
    });
  });

  it('asks for the latest 20 outcomes of the selected window', () => {
    render(<OutcomeDashboard days={60} />, { wrapper: Wrapper });
    expect(mocks.useOutcomeCardPage).toHaveBeenCalledWith({ days: 60, limit: 20 });
  });

  it('renders accuracy summary', () => {
    render(<OutcomeDashboard />, { wrapper: Wrapper });
    const t = document.body.textContent ?? '';
    expect(t).toContain('Success Rate');
    expect(t).toContain('Revenue Impact');
  });

  it('says when a result is positive or negative', () => {
    render(<OutcomeDashboard />, { wrapper: Wrapper });
    expect(screen.getByText(/positive or negative when sales changed by more than chance explains/)).toBeTruthy();
  });

  it('renders outcome cards', () => {
    render(<OutcomeDashboard />, { wrapper: Wrapper });
    const t = document.body.textContent ?? '';
    // Prices should be visible
    expect(t).toMatch(/49\.99|54\.99/);
    expect(t).toMatch(/19\.99|14\.99/);
  });

  it('displays merchant decisions', () => {
    render(<OutcomeDashboard />, { wrapper: Wrapper });
    const t = (document.body.textContent ?? '').toLowerCase();
    expect(t).toMatch(/accepted/);
    expect(t).toMatch(/modified/);
    expect(t).toMatch(/rejected/);
  });

  it('shows measurement data', () => {
    render(<OutcomeDashboard />, { wrapper: Wrapper });
    const t = document.body.textContent ?? '';
    expect(t).toMatch(/7d|14d|30d/);
  });

  it('shows loading state', () => {
    mocks.useAccuracyStats.mockReturnValue({ data: undefined, isLoading: true, isError: false });
    mocks.useOutcomeCardPage.mockReturnValue({ data: undefined, isLoading: true, isError: false });
    const { container } = render(<OutcomeDashboard />, { wrapper: Wrapper });
    expect(container.querySelectorAll('[class*="animate-pulse"]').length).toBeGreaterThan(0);
    expect(screen.getByRole('status', { name: 'Loading outcomes' })).toBeTruthy();
  });

  it('shows empty state', () => {
    mocks.useAccuracyStats.mockReturnValue({ data: { total_outcomes: 0, success_count: 0, success_rate: 0, revenue_impact: 0 }, isLoading: false, isError: false });
    mocks.useOutcomeCardPage.mockReturnValue({ data: { cards: [], total: 0 }, isLoading: false, isError: false });
    render(<OutcomeDashboard />, { wrapper: Wrapper });
    expect((document.body.textContent ?? '').toLowerCase()).toMatch(/no.*outcome|no data|get started/);
    expect(screen.queryByRole('alert')).toBeNull();
  });

  // BUG-491: a failed list request has no data and isLoading false; it used to fall into the
  // empty state ("No measured outcomes yet").
  it('shows an error with a retry, not the empty state, when the list request failed', () => {
    const refetch = vi.fn();
    mocks.useOutcomeCardPage.mockReturnValue({ data: undefined, isLoading: false, isError: true, refetch });
    render(<OutcomeDashboard />, { wrapper: Wrapper });

    expect(screen.getByRole('alert').textContent).toMatch(/Couldn.t load your outcomes/);
    expect(document.body.textContent).not.toMatch(/No measured outcomes yet/);
    expect(screen.queryByRole('status', { name: 'Loading outcomes' })).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it('keeps the outcomes it has after a failed refresh, says so, and offers a retry', () => {
    const refetch = vi.fn();
    mocks.useOutcomeCardPage.mockReturnValue({
      data: { cards: outcomes, total: outcomes.length },
      isLoading: false,
      isError: true,
      isFetching: false,
      refetch,
    });
    render(<OutcomeDashboard />, { wrapper: Wrapper });

    expect(document.body.textContent).toMatch(/Couldn.t refresh the outcome list/);
    expect(document.body.textContent).toMatch(/49\.99/);
    expect(screen.queryByRole('alert')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it('disables the retry while the refresh is running', () => {
    mocks.useOutcomeCardPage.mockReturnValue({
      data: { cards: outcomes, total: outcomes.length },
      isLoading: false,
      isError: true,
      isFetching: true,
      refetch: vi.fn(),
    });
    render(<OutcomeDashboard />, { wrapper: Wrapper });

    expect(screen.getByRole('button', { name: 'Try again' }).hasAttribute('disabled')).toBe(true);
  });

  it('counts every outcome of the window in the header, not only the 20 shown', () => {
    mocks.useOutcomeCardPage.mockReturnValue({ data: { cards: outcomes, total: 134 }, isLoading: false, isError: false });
    render(<OutcomeDashboard />, { wrapper: Wrapper });
    expect(screen.getByText('Latest 3 of 134 outcomes')).toBeTruthy();
  });

  it('shows a dash read out as "Decision not recorded" for a card without a decision', () => {
    const [first] = outcomes;
    mocks.useOutcomeCardPage.mockReturnValue({
      data: { cards: [{ ...first, merchantDecision: null, measurementStatus: null }], total: 1 },
      isLoading: false,
      isError: false,
    });
    render(<OutcomeDashboard />, { wrapper: Wrapper });

    expect(screen.getByText('Decision not recorded')).toBeTruthy();
    expect(document.body.textContent).not.toMatch(/undefined|NaN|null/);
  });

  // R7-C (R5-A review): a decision value the card does not know left the cell blank
  // (decisionLabel[value] was undefined; for "constructor" it was a function React cannot render).
  it('shows the same dash for a decision value it does not know', () => {
    const [first] = outcomes;
    mocks.useOutcomeCardPage.mockReturnValue({
      data: {
        cards: [
          { ...first, merchantDecision: 'escalated' },
          { ...first, id: 'out-9', merchantDecision: 'constructor' },
        ],
        total: 2,
      },
      isLoading: false,
      isError: false,
    });
    render(<OutcomeDashboard />, { wrapper: Wrapper });

    expect(screen.getAllByText('Decision not recorded')).toHaveLength(2);
    expect(document.body.textContent).not.toMatch(/escalated|constructor|function|undefined/);
  });

  // R7-C: an outcome label the card does not know threw while rendering (labelConfig[label].icon of
  // undefined), taking the whole card down; now that row's Result cell is a dash, read out.
  it('shows a dash for a result label it does not know, and the other rows as usual', () => {
    const [first] = outcomes;
    mocks.useOutcomeCardPage.mockReturnValue({
      data: {
        cards: [
          first,
          { ...first, id: 'out-8', outcomeLabel: 'surprising' },
          { ...first, id: 'out-9', outcomeLabel: 'constructor' },
        ],
        total: 3,
      },
      isLoading: false,
      isError: false,
    });
    render(<OutcomeDashboard />, { wrapper: Wrapper });

    expect(screen.getAllByText('Result not recorded')).toHaveLength(2);
    expect(screen.getAllByText('Positive')).toHaveLength(1);
    expect(document.body.textContent).not.toMatch(/surprising|constructor|undefined/);
  });

  // R7-C (BUG-491 follow-up): the summary strip rendered nothing when its request failed.
  it('shows an error with a retry for the summary strip when its request failed', () => {
    const refetch = vi.fn();
    mocks.useAccuracyStats.mockReturnValue({ data: undefined, isLoading: false, isError: true, refetch });
    render(<OutcomeDashboard />, { wrapper: Wrapper });

    expect(screen.getByRole('alert').textContent).toMatch(/Couldn.t load the outcome summary/);
    expect(document.body.textContent).toMatch(/49\.99/);

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });
});



