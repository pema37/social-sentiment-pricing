// frontend/components/features/intelligence/__tests__/CategoryPerformanceTable.test.tsx

import { describe, it, expect } from 'vitest';
import { render, fireEvent } from '@testing-library/react';
import { CategoryPerformanceTable, formatLift } from '@/components/features/intelligence/CategoryPerformanceTable';
import type { CategoryPerformance } from '@/types/intelligence';

// The lifts are percentages, as GET /api/v1/intelligence/categories sends them (10.0 = +10%).
const categories: CategoryPerformance[] = [
  {
    category_id: 'cat-1',
    category_name: 'Electronics',
    total_recommendations: 150,
    acceptance_rate: 0.72,
    avg_confidence: 0.68,
    avg_revenue_lift_7d: 5.0,
    avg_revenue_lift_14d: 8.0,
    avg_revenue_lift_30d: 12.0,
    confidence_accuracy_corr: 0.65,
    active_experiment: true,
    converged_strategy: null,
    data_quality_score: 0.85,
    merchant_count: 3,
  },
  {
    category_id: 'cat-2',
    category_name: 'Clothing',
    total_recommendations: 80,
    acceptance_rate: 0.55,
    avg_confidence: 0.72,
    avg_revenue_lift_7d: 2.0,
    avg_revenue_lift_14d: 4.0,
    avg_revenue_lift_30d: 6.0,
    confidence_accuracy_corr: 0.58,
    active_experiment: false,
    converged_strategy: 'aggressive',
    data_quality_score: 0.45,
    merchant_count: 2,
  },
  {
    category_id: 'cat-3',
    category_name: 'Home & Garden',
    total_recommendations: 200,
    acceptance_rate: 0.88,
    avg_confidence: 0.75,
    avg_revenue_lift_7d: 8.0,
    avg_revenue_lift_14d: 12.0,
    avg_revenue_lift_30d: 18.0,
    confidence_accuracy_corr: 0.78,
    active_experiment: true,
    converged_strategy: null,
    data_quality_score: 0.92,
    merchant_count: 5,
  },
];

describe('CategoryPerformanceTable', () => {
  it('renders a table with column headers', () => {
    const { container } = render(<CategoryPerformanceTable categories={categories} />);
    const headers = container.querySelectorAll('th');
    expect(headers.length).toBeGreaterThanOrEqual(5);
  });

  it('renders all category rows', () => {
    render(<CategoryPerformanceTable categories={categories} />);
    const text = document.body.textContent ?? '';
    expect(text).toContain('Electronics');
    expect(text).toContain('Clothing');
    expect(text).toContain('Home & Garden');
  });

  it('shows category count', () => {
    render(<CategoryPerformanceTable categories={categories} />);
    expect(document.body.textContent).toContain('3');
  });

  it('renders data quality indicators', () => {
    const { container } = render(<CategoryPerformanceTable categories={categories} />);
    const progressElements = container.querySelectorAll(
      '[role="progressbar"], [class*="progress"], [class*="bg-"][style]',
    );
    expect(progressElements.length).toBeGreaterThanOrEqual(1);
  });

  it('displays acceptance rates', () => {
    render(<CategoryPerformanceTable categories={categories} />);
    const text = document.body.textContent ?? '';
    // Should show percentage values for acceptance rates
    expect(text).toMatch(/72|55|88/);
  });

  it('sorts when clicking column headers', () => {
    const { container } = render(<CategoryPerformanceTable categories={categories} />);
    const sortableHeaders = container.querySelectorAll('th[class*="cursor-pointer"]');
    if (sortableHeaders.length > 0) {
      fireEvent.click(sortableHeaders[0]);
      expect(container.querySelectorAll('tbody tr').length).toBe(3);
    }
  });

  it('renders empty state', () => {
    render(<CategoryPerformanceTable categories={[]} />);
    const text = (document.body.textContent ?? '').toLowerCase();
    expect(text).toMatch(/no categor|no data|0/);
  });

  it('shows loading skeleton', () => {
    const { container } = render(<CategoryPerformanceTable categories={[]} isLoading />);
    expect(container.querySelectorAll('[class*="animate-pulse"]').length).toBeGreaterThan(0);
  });
});

describe('CategoryPerformanceTable lift and acceptance (2026-12-16)', () => {
  // A category exactly as the fixed route answered it on PostgreSQL 15 with the view migration
  // ie002 creates: five merchants, every 7-day lift +10% (avg_lift_7d 10.00), 14-day lifts 0.
  const fromTheRoute: CategoryPerformance = {
    category_id: 'cat-a',
    category_name: null,
    total_recommendations: 5,
    acceptance_rate: null,
    avg_confidence: 0.7,
    avg_revenue_lift_7d: 10.0,
    avg_revenue_lift_14d: 0.0,
    avg_revenue_lift_30d: null,
    confidence_accuracy_corr: null,
    active_experiment: false,
    converged_strategy: null,
    data_quality_score: 0.1,
    merchant_count: 5,
  };

  function cells(row: HTMLTableRowElement): string[] {
    return Array.from(row.querySelectorAll('td')).map((cell) => cell.textContent ?? '');
  }

  it('renders a 10 percent lift as +10.0% (not +1000.0%)', () => {
    const { container } = render(<CategoryPerformanceTable categories={[fromTheRoute]} />);
    const [row] = Array.from(container.querySelectorAll<HTMLTableRowElement>('tbody tr'));

    // Category, Recs, Accept Rate, Avg Confidence, 7d Lift, Data Quality, Status
    const [category, recs, acceptance, confidence, lift] = cells(row);
    expect(category).toBe('cat-a5 merchants');
    expect(recs).toBe('5');
    expect(acceptance).toBe('—');
    expect(confidence).toBe('70.0%');
    expect(lift).toBe('+10.0%');
    expect(container.textContent).not.toContain('1000');
  });

  it('formats lifts as the percentages they are', () => {
    expect(formatLift(10)).toBe('+10.0%');
    expect(formatLift(4.57)).toBe('+4.6%');
    expect(formatLift(-2.5)).toBe('-2.5%');
    expect(formatLift(0)).toBe('0.0%');
    expect(formatLift(-0.04)).toBe('0.0%');
    expect(formatLift(null)).toBe('—');
    expect(formatLift(undefined)).toBe('—');
  });

  it('shows no acceptance rate, in a neutral colour, when the route has none', () => {
    const { container } = render(<CategoryPerformanceTable categories={[fromTheRoute]} />);
    const acceptance = container.querySelectorAll('tbody tr td')[2].querySelector('span');

    expect(acceptance?.textContent).toBe('—');
    expect(acceptance?.className).toBe('text-gray-400');
  });

  it('still colours an acceptance rate when there is one', () => {
    const { container } = render(
      <CategoryPerformanceTable categories={[{ ...fromTheRoute, acceptance_rate: 0.72 }]} />,
    );
    const acceptance = container.querySelectorAll('tbody tr td')[2].querySelector('span');

    expect(acceptance?.textContent).toBe('72.0%');
    expect(acceptance?.className).toBe('text-green-700');
  });

  it('sorts by acceptance rate with null rates last', () => {
    const rows: CategoryPerformance[] = [
      { ...fromTheRoute, category_id: 'none' },
      { ...fromTheRoute, category_id: 'high', acceptance_rate: 0.9 },
      { ...fromTheRoute, category_id: 'low', acceptance_rate: 0.1 },
    ];
    const { container } = render(<CategoryPerformanceTable categories={rows} />);
    const header = Array.from(container.querySelectorAll('th')).find((th) =>
      (th.textContent ?? '').includes('Accept Rate'),
    );
    fireEvent.click(header as HTMLElement);

    const order = Array.from(container.querySelectorAll('tbody tr')).map(
      (row) => row.querySelector('td span')?.textContent,
    );
    expect(order).toEqual(['high', 'low', 'none']);
  });
});



