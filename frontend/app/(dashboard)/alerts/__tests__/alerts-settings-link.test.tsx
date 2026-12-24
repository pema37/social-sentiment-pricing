// frontend/app/(dashboard)/alerts/__tests__/alerts-settings-link.test.tsx

/**
 * The alerts inbox links to /alerts/settings. Until 2026-12-23 no page did: that page is the only
 * one where a merchant sets an alert's threshold, products and daily limit.
 */

import { describe, it, expect, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

vi.mock('@/components/features/alerts/CrisisDetectionCard', () => ({
  CrisisDetectionCard: () => null,
}));

import AlertsPage from '@/app/(dashboard)/alerts/page';

describe('the alerts inbox', () => {
  it('links to the alert settings', () => {
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <AlertsPage />
      </QueryClientProvider>
    );

    expect(screen.getByRole('link', { name: 'Alert settings' }).getAttribute('href')).toBe('/alerts/settings');
  });
});
