// A product with too few mentions is listed without a verdict (2026-12-30): it is no crisis, shows no
// drop, and "all products have stable sentiment" is not said beside it.

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock('@/lib/api/client', () => ({ api: { get } }));

import { CrisisDetectionCard } from '../CrisisDetectionCard';

const TOO_FEW =
  'Too few mentions to judge Serum: 1 in the last 24 hours, 0 in the 24 hours before. At least 10 in each are needed.';

const judged = {
  product_id: 'product-1',
  product_name: 'Cream',
  severity: 'critical',
  sentiment_drop: 90,
  current_sentiment: -0.5,
  previous_sentiment: 0.4,
  period_hours: 24,
  negative_mentions: 12,
  sample_texts: ['It broke in a day'],
  ai_summary: 'Reports of breakage.',
  recommended_actions: ['Reply to reviews'],
  ai_powered: true,
  too_few_mentions: false,
};
const tooFew = {
  ...judged,
  product_id: 'product-2',
  product_name: 'Serum',
  severity: 'watch',
  negative_mentions: 1,
  ai_summary: TOO_FEW,
  recommended_actions: ['Read the mentions'],
  ai_powered: false,
  too_few_mentions: true,
};

const STABLE = /All products have stable sentiment/;

async function scan(answer: { crises_detected: number; alerts: unknown[] }) {
  get.mockResolvedValue({ scan_period_hours: 24, ai_powered: false, ...answer });
  render(<CrisisDetectionCard />);
  fireEvent.click(screen.getByRole('button', { name: 'Run Crisis Scan' }));
  await screen.findByText('Scanned last 24 hours');
}

describe('the crisis scan card', () => {
  beforeEach(() => get.mockReset());

  it('lists a product with too few mentions, and calls it no crisis', async () => {
    await scan({ crises_detected: 0, alerts: [tooFew] });

    expect(screen.getByText('No crises detected')).toBeTruthy();
    expect(screen.getByText(TOO_FEW)).toBeTruthy();
    expect(screen.getByText('Mentions: 1')).toBeTruthy();
    expect(screen.queryByText(/^Drop:/)).toBeNull();
    expect(screen.queryByText(STABLE)).toBeNull();
  });

  it('shows the drop of a product with a verdict', async () => {
    await scan({ crises_detected: 1, alerts: [judged, tooFew] });

    expect(screen.getByText('1 potential crisis detected')).toBeTruthy();
    expect(screen.getAllByText(/^Drop:/).map((drop) => drop.textContent)).toEqual(['Drop: 90%']);
  });

  it('says that all is stable when nothing is listed', async () => {
    await scan({ crises_detected: 0, alerts: [] });

    expect(screen.getByText(STABLE)).toBeTruthy();
  });
});
