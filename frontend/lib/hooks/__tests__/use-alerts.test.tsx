// frontend/lib/hooks/__tests__/use-alerts.test.tsx
//
// What a change of an alert does to the answers that are loaded (2026-12-30): the page shows it at once,
// also when the reload after it fails, and the dashboard's number of alerts follows.

import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import type { Alert, AlertConfiguration, PaginatedAlerts } from '@/types';

const api = vi.hoisted(() => ({
  getById: vi.fn(),
  getAll: vi.fn(),
  getConfigurations: vi.fn(),
  acknowledge: vi.fn(),
  resolve: vi.fn(),
  acknowledgeAll: vi.fn(),
  createConfiguration: vi.fn(),
  updateConfiguration: vi.fn(),
  deleteConfiguration: vi.fn(),
}));
vi.mock('@/lib/api', () => ({ alertsApi: api }));

import { alertKeys, analyticsKeys } from '@/lib/api/query-keys';
import {
  useAcknowledgeAlert,
  useAcknowledgeAllAlerts,
  useAlert,
  useAlertConfigurations,
  useAlerts,
  useCreateAlertConfiguration,
  useDeleteAlertConfiguration,
  useResolveAlert,
  useUpdateAlertConfiguration,
} from '../use-alerts';

const alert = (id: string, status = 'pending') => ({ id, status }) as Alert;
const configuration = (id: string, name = id) => ({ id, name }) as AlertConfiguration;

let queryClient: QueryClient;
const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
);
const show = <T,>(hook: () => T) => renderHook(hook, { wrapper }).result;
/** From now on every reload fails. */
const loseTheConnection = () =>
  [api.getById, api.getAll, api.getConfigurations].forEach((get) => get.mockRejectedValue(new Error('offline')));

beforeEach(() => {
  queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  queryClient.setQueryData(analyticsKeys.dashboard(), { unread_alerts: 2 });
  api.getById.mockResolvedValue(alert('a'));
  api.getAll.mockResolvedValue({ items: [alert('a'), alert('b')], total: 2 });
  api.getConfigurations.mockResolvedValue([configuration('a'), configuration('b')]);
});
afterEach(() => vi.resetAllMocks());

const isDashboardOutdated = () => queryClient.getQueryState(analyticsKeys.dashboard())?.isInvalidated;

it.each([
  ['acknowledged', useAcknowledgeAlert, api.acknowledge],
  ['resolved', useResolveAlert, api.resolve],
])('an alert that was %s shows it without a reload', async (status, useChange, answer) => {
  const page = show(() => useAlert('a'));
  const list = show(() => useAlerts({ page_size: 5 }));
  await waitFor(() => expect([page.current.isSuccess, list.current.isSuccess]).toEqual([true, true]));
  loseTheConnection();
  answer.mockResolvedValue(alert('a', status));

  await show(() => useChange()).current.mutateAsync('a');

  expect(queryClient.getQueryData<Alert>(alertKeys.detail('a'))?.status).toBe(status);
  const items = queryClient.getQueryData<PaginatedAlerts>(alertKeys.list({ page_size: 5 }))?.items;
  expect(items?.map((one) => one.status)).toEqual([status, 'pending']);
  expect(isDashboardOutdated()).toBe(true);
});

it('acknowledging all of them loads the dashboard again', async () => {
  api.acknowledgeAll.mockResolvedValue({ acknowledged_count: 2 });
  await show(() => useAcknowledgeAllAlerts()).current.mutateAsync(undefined);
  expect(isDashboardOutdated()).toBe(true);
});

// The form starts from this list: with the old values in it, a second edit put them back.
it('a saved configuration is in the list at once, also when the reload fails', async () => {
  const list = show(() => useAlertConfigurations());
  await waitFor(() => expect(list.current.isSuccess).toBe(true));
  loseTheConnection();
  const names = async () => {
    await waitFor(() => expect(list.current.isFetching).toBe(false));
    return list.current.data?.map((one) => one.name);
  };

  api.updateConfiguration.mockResolvedValue(configuration('b', 'renamed'));
  await show(() => useUpdateAlertConfiguration()).current.mutateAsync({ id: 'b', data: { name: 'renamed' } });
  expect(await names()).toEqual(['a', 'renamed']);

  api.createConfiguration.mockResolvedValue(configuration('c'));
  await show(() => useCreateAlertConfiguration()).current.mutateAsync({ name: 'c', alert_type: 'price_applied' });
  expect(await names()).toEqual(['c', 'a', 'renamed']);

  await show(() => useDeleteAlertConfiguration()).current.mutateAsync('a');
  expect(await names()).toEqual(['c', 'renamed']);
});
