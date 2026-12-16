// frontend/lib/api/__tests__/intelligence-calibration-days.test.ts
//
// BUG-479: the calibration request carries the Intelligence page's time range as `days`
// (GET /api/v1/intelligence/calibration?days=N, 1-365 on the server). Without a window the
// request is the all-time one it always was. The shared client is mocked: these tests pin the
// endpoint and the params intelligenceApi.calibration hands it.

import { describe, it, expect, vi, beforeEach } from 'vitest';

const mockGet = vi.hoisted(() => vi.fn());

vi.mock('@/lib/api/client', () => ({
  api: {
    get: (...args: unknown[]) => mockGet(...args),
    post: vi.fn(),
    put: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
}));

import { intelligenceApi } from '@/lib/api/intelligence';

const URL = '/api/v1/intelligence/calibration';

describe('intelligenceApi.calibration with a time window', () => {
  beforeEach(() => {
    mockGet.mockReset();
    mockGet.mockResolvedValue([]);
  });

  it.each([30, 60, 90])('sends days=%i', async (days) => {
    await intelligenceApi.calibration(undefined, days);

    expect(mockGet).toHaveBeenCalledTimes(1);
    expect(mockGet.mock.calls[0]).toStrictEqual([URL, { days }]);
  });

  it('sends the category and the window together', async () => {
    await intelligenceApi.calibration('cat-1', 60);

    expect(mockGet.mock.calls[0]).toStrictEqual([URL, { category_id: 'cat-1', days: 60 }]);
  });

  it('sends no days param at all without a window', async () => {
    await intelligenceApi.calibration();
    await intelligenceApi.calibration('cat-1');

    expect(mockGet.mock.calls).toStrictEqual([
      [URL, {}],
      [URL, { category_id: 'cat-1' }],
    ]);
  });

  it('sends a window the server will refuse instead of dropping it for an all-time report', async () => {
    // 0 is falsy: a truthiness check would turn it into the all-time request.
    await intelligenceApi.calibration(undefined, 0);

    expect(mockGet.mock.calls[0]).toStrictEqual([URL, { days: 0 }]);
  });

  it('returns the reports of that window', async () => {
    const reports = [{ category_id: null, sample_count: 12, calibration_method: 'insufficient_data' }];
    mockGet.mockResolvedValueOnce(reports);

    await expect(intelligenceApi.calibration(undefined, 30)).resolves.toBe(reports);
  });

  it('rejects with the client error when the request fails', async () => {
    const failure = new Error('days: Input should be less than or equal to 365');
    mockGet.mockRejectedValueOnce(failure);

    await expect(intelligenceApi.calibration(undefined, 400)).rejects.toBe(failure);
  });
});
