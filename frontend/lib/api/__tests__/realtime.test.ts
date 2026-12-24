// frontend/lib/api/__tests__/realtime.test.ts

/**
 * realtimeApi.createTicket asks POST /api/v1/ws/ticket for the one-time ticket a WebSocket
 * handshake presents (BUG-372: the handshake URL carried the access token before).
 *
 * It goes through apiClient, so it is authenticated like every other call: the session
 * cookies (credentials 'include'), the bearer token in the Authorization header when one is
 * held, and after a 401 one session refresh and one retry.
 *
 * Only the global fetch is mocked (not MSW), so each test sees every request that is sent.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { ApiError } from '@/lib/api/client';
import { realtimeApi } from '@/lib/api/realtime';
import * as apiModule from '@/lib/api';
import { removeAllTokens, setToken } from '@/lib/auth/token';
import type { WsTicket } from '@/types';

const API = 'https://api.example.test';
const TICKET = `${API}/api/v1/ws/ticket`;
const REFRESH = `${API}/api/v1/auth/refresh`;

const fetchMock = vi.fn<typeof fetch>();

/** "METHOD url" of every fetch call, in order. */
function requests(): string[] {
  return fetchMock.mock.calls.map(([input, init]) => `${init?.method ?? 'GET'} ${String(input)}`);
}

/** The headers of the n-th fetch call: the client always sends a plain object. */
function headersOf(n: number): Record<string, string> {
  return (fetchMock.mock.calls[n]?.[1]?.headers ?? {}) as Record<string, string>;
}

function jsonAnswer(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  removeAllTokens();
  // A final 401 does not navigate away from /login (handleAuthError).
  window.history.replaceState({}, '', '/login');
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  removeAllTokens();
  window.history.replaceState({}, '', '/');
});

describe('realtimeApi.createTicket', () => {
  it('POSTs to /api/v1/ws/ticket with the session cookies, and answers the ticket', async () => {
    fetchMock.mockResolvedValueOnce(jsonAnswer(200, { ticket: 'T1', expires_in: 30 }));

    const ticket: WsTicket = await realtimeApi.createTicket();

    expect(ticket).toEqual({ ticket: 'T1', expires_in: 30 });
    expect(requests()).toEqual([`POST ${TICKET}`]);
    const init = fetchMock.mock.calls[0][1];
    expect(init?.credentials).toBe('include');
    expect(init?.cache).toBe('no-store');
    expect(init?.body).toBeUndefined();
    expect(headersOf(0)).not.toHaveProperty('Authorization');
  });

  it('sends the bearer token in a header when one is held, never in the URL', async () => {
    setToken('the-access-token');
    fetchMock.mockResolvedValueOnce(jsonAnswer(200, { ticket: 'T1', expires_in: 30 }));

    await realtimeApi.createTicket();

    expect(headersOf(0).Authorization).toBe('Bearer the-access-token');
    expect(String(fetchMock.mock.calls[0][0])).toBe(TICKET);
  });

  it('refreshes the session once after a 401, then asks again', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Could not validate credentials' }))
      .mockResolvedValueOnce(jsonAnswer(200, { access_token: 'fresh-token' }))
      .mockResolvedValueOnce(jsonAnswer(200, { ticket: 'T2', expires_in: 30 }));

    const ticket = await realtimeApi.createTicket();

    expect(ticket.ticket).toBe('T2');
    expect(requests()).toEqual([`POST ${TICKET}`, `POST ${REFRESH}`, `POST ${TICKET}`]);
    expect(headersOf(2).Authorization).toBe('Bearer fresh-token');
  });

  it('rejects when the session cannot be refreshed, without asking a third time', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Could not validate credentials' }))
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Invalid or expired refresh token' }));

    await expect(realtimeApi.createTicket()).rejects.toMatchObject({ name: 'ApiError', status: 401 });

    expect(requests()).toEqual([`POST ${TICKET}`, `POST ${REFRESH}`]);
  });

  it('rejects with the API\'s message when it has no ticket to give', async () => {
    fetchMock.mockResolvedValueOnce(jsonAnswer(503, { detail: 'Live updates are unavailable right now.' }));

    const failure = await realtimeApi.createTicket().catch((error: unknown) => error);

    expect(failure).toBeInstanceOf(ApiError);
    expect(failure).toMatchObject({ status: 503, message: 'Live updates are unavailable right now.' });
    expect(requests()).toEqual([`POST ${TICKET}`]);
  });

  it('is exported from lib/api like the other API modules', () => {
    expect(apiModule.realtimeApi).toBe(realtimeApi);
  });
});
