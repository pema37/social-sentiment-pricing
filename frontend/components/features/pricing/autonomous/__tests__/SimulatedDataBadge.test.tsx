// frontend/components/features/pricing/autonomous/__tests__/SimulatedDataBadge.test.tsx

import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';
import { SimulatedDataBadge } from '@/components/features/pricing/autonomous';

describe('SimulatedDataBadge', () => {
  it('says "Simulated demo data"', () => {
    const { container } = render(<SimulatedDataBadge />);

    expect(container.textContent).toBe('Simulated demo data');
  });

  it("never shows the flag's own name, in its text or its tooltip", () => {
    const { container } = render(<SimulatedDataBadge variant="demo" />);

    expect(container.innerHTML).not.toMatch(/simulated[_ ]inputs/i);
    expect(screen.getByText('Simulated demo data').getAttribute('title')).toBe(
      "The agents' market data in this run is simulated demo data, not measured."
    );
  });

  it('is drawn for the dark demo page and for the light dashboard page', () => {
    const { rerender } = render(<SimulatedDataBadge variant="demo" />);
    const demo = screen.getByText('Simulated demo data').className;
    rerender(<SimulatedDataBadge variant="dashboard" />);
    const dashboard = screen.getByText('Simulated demo data').className;

    expect(demo).toContain('text-zinc-300');
    expect(dashboard).toContain('text-slate-600');
    expect(dashboard).not.toContain('text-zinc-300');
  });

  it('looks like the dashboard page by default', () => {
    const { rerender } = render(<SimulatedDataBadge />);
    const byDefault = screen.getByText('Simulated demo data').className;
    rerender(<SimulatedDataBadge variant="dashboard" />);

    expect(screen.getByText('Simulated demo data').className).toBe(byDefault);
  });

  it('is not drawn as a success or as a warning', () => {
    render(<SimulatedDataBadge variant="demo" />);

    expect(screen.getByText('Simulated demo data').className).not.toMatch(/green|emerald|orange|amber|red/);
  });
});
