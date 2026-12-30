// frontend/components/features/analytics/__tests__/AlertsBreakdownChart.test.tsx
//
// "By Status" shows every status an alert can have, each in a colour of its own. The API sent no
// counts by status until 2026-12-29, so the chart had never been drawn: "sent" and "failed" had no
// colour and would both have been grey.

import type { ReactNode } from 'react';
import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';

vi.mock('recharts', () => {
  const Children = ({ children }: { children?: ReactNode }) => <>{children}</>;
  const Nothing = () => null;
  return {
    ResponsiveContainer: Children,
    PieChart: Children,
    Pie: ({ data, children }: { data: { name: string; value: number }[]; children?: ReactNode }) => (
      <ul aria-label={data.map(({ name, value }) => `${name} ${value}`).join(', ')}>{children}</ul>
    ),
    Cell: ({ fill }: { fill: string }) => <li>{fill}</li>,
    BarChart: Nothing,
    Bar: Nothing,
    XAxis: Nothing,
    YAxis: Nothing,
    CartesianGrid: Nothing,
    Legend: Nothing,
    Tooltip: Nothing,
  };
});

vi.mock('@/lib/hooks/use-analytics', () => ({
  useAlertAnalytics: () => ({
    data: {
      total_alerts_7d: 15,
      by_type: {},
      by_severity: {},
      by_status: { pending: 5, sent: 4, failed: 3, acknowledged: 2, resolved: 1 },
      avg_resolution_time_hours: null,
    },
    isLoading: false,
  }),
}));

import { AlertsBreakdownChart } from '../AlertsBreakdownChart';

describe('the alerts by status', () => {
  it('has a colour of its own for every status', () => {
    render(<AlertsBreakdownChart />);

    const slices = screen.getByRole('list', { name: 'Pending 5, Sent 4, Failed 3, Acknowledged 2, Resolved 1' });
    const colours = Array.from(slices.children, (slice) => slice.textContent);
    expect(colours).toHaveLength(5);
    expect(new Set(colours).size).toBe(5);
    expect(colours).not.toContain('#9ca3af'); // the colour of a status the chart does not know
  });
});
