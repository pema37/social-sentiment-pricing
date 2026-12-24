// frontend/components/features/pricing/autonomous/__tests__/EscalatedBadge.test.tsx

import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { EscalatedBadge } from '@/components/features/pricing/autonomous';

describe('EscalatedBadge', () => {
  it('says the decision was escalated for human review', () => {
    render(<EscalatedBadge />);

    screen.getByText('Escalated for human review');
  });

  it.each(['demo', 'dashboard'] as const)('is a warning on the %s page: orange, never the success green', (variant) => {
    render(<EscalatedBadge variant={variant} />);
    const badge = screen.getByText('Escalated for human review');

    expect(badge.className).toMatch(/text-orange-/);
    expect(badge.className).toMatch(/bg-orange-/);
    expect(badge.className).not.toMatch(/green|emerald/);
  });

  it('has its own colours on each page', () => {
    const { rerender } = render(<EscalatedBadge variant="demo" />);
    const demo = screen.getByText('Escalated for human review').className;
    rerender(<EscalatedBadge variant="dashboard" />);

    expect(screen.getByText('Escalated for human review').className).not.toBe(demo);
  });

  it('hides its warning sign from screen readers, which read the words', () => {
    render(<EscalatedBadge />);

    const sign = screen.getByText('⚠');
    expect(sign.getAttribute('aria-hidden')).toBe('true');
  });

  it('takes the classes that place it in a row', () => {
    render(<EscalatedBadge className="ml-auto" />);

    expect(screen.getByText('Escalated for human review').className).toContain('ml-auto');
  });
});
