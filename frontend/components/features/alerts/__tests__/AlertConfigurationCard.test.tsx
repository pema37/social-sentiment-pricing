// frontend/components/features/alerts/__tests__/AlertConfigurationCard.test.tsx
//
// An alert's own switch and its channels (BUG-1020, 2026-12-29). An alert without any channel is never
// made; the notification settings could store that. Its switch said on, and stayed without effect.

import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';
import type { AlertChannel, AlertConfiguration } from '@/types/alert';

const { update } = vi.hoisted(() => ({ update: vi.fn() }));
vi.mock('@/lib/hooks/use-alerts', () => ({
  useUpdateAlertConfiguration: () => ({ mutate: update, isPending: false }),
  useDeleteAlertConfiguration: () => ({ mutateAsync: vi.fn() }),
}));

import { AlertConfigurationCard } from '../AlertConfigurationCard';

function show(channels: AlertChannel[], is_active = true) {
  const configuration = { id: 'a', name: 'Moves', alert_type: 'price_applied', channels, is_active } as AlertConfiguration;
  render(<AlertConfigurationCard configuration={configuration} onEdit={vi.fn()} />);
}
const sent = () => update.mock.calls.map(([change]) => change);

beforeEach(() => update.mockReset());
afterEach(() => vi.clearAllMocks());

it('shows an alert without a channel as off, and gives it one when it is switched on', () => {
  show([]);
  fireEvent.click(screen.getByRole('button', { name: 'Enable' }));
  expect(sent()).toEqual([{ id: 'a', data: { is_active: true, channels: ['in_app'] } }]);
});

it('switches any other alert without touching its channels', () => {
  show(['email', 'slack'], false);
  fireEvent.click(screen.getByRole('button', { name: 'Enable' }));
  show(['email', 'slack']);
  fireEvent.click(screen.getByRole('button', { name: 'Disable' }));
  expect(sent()).toEqual([
    { id: 'a', data: { is_active: true } },
    { id: 'a', data: { is_active: false } },
  ]);
});

it('says of every alert that it is in the app', () => {
  show(['email']);
  expect(screen.getByText('In-App')).toBeTruthy();
  expect(screen.getByText('Email')).toBeTruthy();
});
