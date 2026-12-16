// frontend/lib/api/__tests__/client-stream-and-blob.test.ts

/**
 * Two requests of the API client (lib/api/client.ts) whose answer apiClient cannot hand back:
 *  - openStream with `method: 'POST'` and a `body`: an event stream behind a POST route (the
 *    market trends analysis: a JSON body, or a multipart form with a chart);
 *  - postBlob, also api.postBlob: a POST whose answer is not JSON (the audit PDF).
 * Both are sent and authenticated like apiClient's requests: the session cookies, the bearer
 * token of the Shopify embedded session, one session refresh and one retry after a 401, and an
 * ApiError for every failure.
 *
 * Only the global fetch is mocked (not MSW), so each test sees every request the client sends,
 * the session refresh (POST /api/v1/auth/refresh) included.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { ApiError, api, apiClient, openStream, postBlob } from '@/lib/api/client';
import { ErrorCodes } from '@/lib/api/errors';
import { getBearerToken, removeAllTokens, setToken } from '@/lib/auth/token';

const API = 'https://api.example.test';
const STREAM = '/api/v1/trends-visual/analyze/stream';
const IMAGE_STREAM = '/api/v1/trends-visual/analyze/with-image';
const GET_STREAM = '/api/v1/autonomous/stream/prod-42';
const PDF = '/api/v1/audit/retrospective/pdf';
const REFRESH = `${API}/api/v1/auth/refresh`;
const PDF_BYTES = '%PDF-1.4\n% retrospective audit\n%%EOF\n';

const fetchMock = vi.fn<typeof fetch>();

/** The URL and the RequestInit of the n-th fetch call. */
function sent(n: number): { url: string; init: RequestInit } {
  const call = fetchMock.mock.calls[n];
  if (!call) throw new Error(`there is no fetch call ${n}`);
  const [input, init] = call;
  return { url: String(input), init: init ?? {} };
}

/** The headers of the n-th fetch call: the client always sends a plain object. */
function headersOf(n: number): Record<string, string> {
  return sent(n).init.headers as Record<string, string>;
}

/** "METHOD url" of every fetch call, in order. */
function requests(): string[] {
  return fetchMock.mock.calls.map(([input, init]) => `${init?.method ?? 'GET'} ${String(input)}`);
}

/** A text/event-stream answer. */
function streamAnswer(): Response {
  return new Response('data: {"done": true}\n\n', {
    status: 200,
    headers: { 'Content-Type': 'text/event-stream' },
  });
}

/** A JSON answer, the way FastAPI sends its errors. */
function jsonAnswer(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });
}

/** POST /api/v1/auth/refresh, answered: the client keeps the new access token in memory. */
function refreshAnswer(accessToken = 'fresh-token'): Response {
  return jsonAnswer(200, { access_token: accessToken, token_type: 'bearer' });
}

/** POST /api/v1/audit/retrospective/pdf, answered. */
function pdfAnswer(): Response {
  return new Response(PDF_BYTES, { status: 200, headers: { 'Content-Type': 'application/pdf' } });
}

/** The value a promise rejects with (fails the test when it resolves). */
async function rejectionOf(promise: Promise<unknown>): Promise<unknown> {
  return promise.then(
    () => {
      throw new Error('expected a rejection');
    },
    (reason: unknown) => reason
  );
}

/** What a caller can read from an ApiError, as a plain object (fails the test for anything else). */
function readingOf(error: unknown) {
  if (!(error instanceof ApiError)) throw new Error(`expected an ApiError, got ${String(error)}`);
  const { name, status, code, message, details, fieldErrors } = error;
  return { name, status, code, message, details, fieldErrors };
}

/**
 * The error answers both requests normalise like apiClient (parseErrorMessage, getErrorCode).
 * Every message here is FastAPI's `detail`, or the status text when there is no JSON body: what
 * the client says for these does not depend on how parseErrorMessage reads the deployed
 * backend's `error` key (see ERROR_BODIES below for those bodies).
 */
const FAILED_ANSWERS = [
  {
    status: 422,
    answer: () => jsonAnswer(422, { detail: [{ loc: ['body', 'product'], msg: 'Field required', type: 'missing' }] }),
    expected: {
      message: 'Field required',
      code: ErrorCodes.VALIDATION_ERROR,
      details: { detail: [{ loc: ['body', 'product'], msg: 'Field required', type: 'missing' }] },
      fieldErrors: { product: ['Field required'] },
    },
  },
  {
    status: 503,
    answer: () => jsonAnswer(503, { detail: 'The AI provider is not configured.' }),
    expected: {
      message: 'The AI provider is not configured.',
      code: ErrorCodes.SERVER_ERROR,
      details: { detail: 'The AI provider is not configured.' },
    },
  },
  {
    // core/deps.py refuses a request from another site, in FastAPI's own shape.
    status: 403,
    answer: () => jsonAnswer(403, { detail: 'Origin not allowed' }),
    expected: {
      message: 'Origin not allowed',
      code: ErrorCodes.AUTHORIZATION_ERROR,
      details: { detail: 'Origin not allowed' },
    },
  },
  {
    // The Railway edge while the backend restarts: not JSON.
    status: 502,
    answer: () => new Response('<html>Bad Gateway</html>', { status: 502, headers: { 'Content-Type': 'text/html' } }),
    expected: {
      message: 'Server is starting up. Please try again in a moment.',
      code: ErrorCodes.SERVER_ERROR,
      details: {},
    },
  },
];

/**
 * Error bodies of the deployed backend (backend/core/exception_handlers.py), which put their
 * text in `error`, with or without FastAPI's `detail`. Which text the client shows for them is
 * parseErrorMessage's business (lib/api/__tests__/error-messages.test.ts); here a POST stream and
 * postBlob only have to show the same as api.post. So these tests hold whichever way
 * parseErrorMessage reads `error`.
 */
const ERROR_BODIES: [kind: string, status: number, code: string, body: Record<string, unknown>][] = [
  [
    'an HTTPException with `error` only',
    403,
    ErrorCodes.AUTHORIZATION_ERROR,
    { error: 'Origin not allowed', status_code: 403, correlation_id: 'corr-1' },
  ],
  [
    'an HTTPException with `detail` and `error`',
    403,
    ErrorCodes.AUTHORIZATION_ERROR,
    { detail: 'Inactive user', error: 'Inactive user', status_code: 403, correlation_id: 'corr-2' },
  ],
  [
    'an HTTPException whose `detail`, and so `error`, is a list of field errors',
    422,
    ErrorCodes.VALIDATION_ERROR,
    {
      detail: [{ loc: ['body', 'lookback_days'], msg: 'Input should be less than or equal to 365' }],
      error: [{ loc: ['body', 'lookback_days'], msg: 'Input should be less than or equal to 365' }],
      status_code: 422,
      correlation_id: 'corr-3',
    },
  ],
  ['an unhandled exception', 500, ErrorCodes.SERVER_ERROR, { error: 'Internal server error', correlation_id: 'corr-4' }],
  [
    'a database error',
    503,
    ErrorCodes.SERVER_ERROR,
    { error: 'A database error occurred. Please try again later.', correlation_id: 'corr-5' },
  ],
];

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  vi.stubEnv('NEXT_PUBLIC_API_URL', API);
  removeAllTokens();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  removeAllTokens();
  window.history.replaceState({}, '', '/');
});

// ─────────────────────────────────────────────────────────────────────────────
// openStream with a POST
// ─────────────────────────────────────────────────────────────────────────────

describe('openStream with method POST', () => {
  const BODY = { product: 'Wireless Earbuds', category: 'electronics', sentiment_score: 0.1 };

  it('POSTs a JSON body with the session cookies, a JSON Content-Type and the Accept of a stream', async () => {
    const answer = streamAnswer();
    fetchMock.mockResolvedValueOnce(answer);

    const response = await openStream(STREAM, { method: 'POST', body: BODY });

    expect(response).toBe(answer);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    const { url, init } = sent(0);
    expect(url).toBe(`${API}${STREAM}`);
    expect(init).toMatchObject({ method: 'POST', credentials: 'include', cache: 'no-store' });
    // No session token in memory (the cookie flow): no Authorization header.
    expect(init.headers).toEqual({ Accept: 'text/event-stream', 'Content-Type': 'application/json' });
    expect(init.body).toBe(JSON.stringify(BODY));
  });

  it('sends the bearer token of the Shopify embedded session, the header apiClient sends', async () => {
    setToken('shopify-session-token');
    fetchMock.mockResolvedValueOnce(streamAnswer()).mockResolvedValueOnce(jsonAnswer(200, { ok: true }));

    await openStream(STREAM, { method: 'POST', body: BODY });
    await api.post('/api/v1/products', BODY);

    expect(headersOf(0)).toEqual({
      Accept: 'text/event-stream',
      'Content-Type': 'application/json',
      Authorization: 'Bearer shopify-session-token',
    });
    expect(headersOf(0).Authorization).toBe(headersOf(1).Authorization);
    expect(sent(0).init.credentials).toBe(sent(1).init.credentials);
  });

  it('sends a FormData as it is, without a Content-Type of its own (fetch adds the multipart boundary)', async () => {
    const form = new FormData();
    form.append('product', 'Wireless Earbuds');
    form.append('image', new File(['chart-bytes'], 'trend.png', { type: 'image/png' }));
    fetchMock.mockResolvedValueOnce(streamAnswer());

    await openStream(IMAGE_STREAM, { method: 'POST', body: form });

    const { url, init } = sent(0);
    expect(url).toBe(`${API}${IMAGE_STREAM}`);
    expect(init.method).toBe('POST');
    expect(init.body).toBe(form);
    expect(init.headers).toEqual({ Accept: 'text/event-stream' });
  });

  it.each([
    ['Blob', () => new Blob(['{"product":"Desk Lamp"}'], { type: 'application/json' })],
    ['File', () => new File(['chart-bytes'], 'trend.png', { type: 'image/png' })],
    ['URLSearchParams', () => new URLSearchParams({ product: 'Desk Lamp' })],
  ])('sends a %s as it is, with the Content-Type fetch gives it', async (_kind, makeBody) => {
    const body = makeBody();
    fetchMock.mockResolvedValueOnce(streamAnswer());

    await openStream(STREAM, { method: 'POST', body });

    expect(sent(0).init.body).toBe(body);
    expect(sent(0).init.headers).toEqual({ Accept: 'text/event-stream' });
  });

  it('sends no body and no Content-Type when it is given none', async () => {
    fetchMock.mockResolvedValueOnce(streamAnswer());

    await openStream(STREAM, { method: 'POST' });

    expect(sent(0).init.method).toBe('POST');
    expect(sent(0).init.body).toBeUndefined();
    expect(sent(0).init.headers).toEqual({ Accept: 'text/event-stream' });
  });

  it('adds `params` as the query string, as for a GET', async () => {
    fetchMock.mockResolvedValueOnce(streamAnswer());

    await openStream(STREAM, { method: 'POST', body: BODY, params: { locale: 'en', skip: undefined } });

    expect(sent(0).url).toBe(`${API}${STREAM}?locale=en`);
    expect(sent(0).init).toMatchObject({ method: 'POST', body: JSON.stringify(BODY) });
  });

  it.each([
    ['a JSON body', () => BODY],
    ['a FormData', () => {
      const form = new FormData();
      form.append('image', new File(['chart-bytes'], 'trend.png', { type: 'image/png' }));
      return form;
    }],
  ])('on a 401 refreshes the session once, then sends %s once more with the new token', async (_kind, makeBody) => {
    const body = makeBody();
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Could not validate credentials' }))
      .mockResolvedValueOnce(refreshAnswer('fresh-token'))
      .mockResolvedValueOnce(streamAnswer());

    const response = await openStream(STREAM, { method: 'POST', body });

    expect(response.ok).toBe(true);
    expect(requests()).toEqual([`POST ${API}${STREAM}`, `POST ${REFRESH}`, `POST ${API}${STREAM}`]);
    expect(sent(1).init.credentials).toBe('include'); // the refresh cookie
    expect(sent(2).init.body).toBe(sent(0).init.body);
    expect(headersOf(2)).toMatchObject({ Accept: 'text/event-stream', Authorization: 'Bearer fresh-token' });
    expect(headersOf(2)['Content-Type']).toBe(headersOf(0)['Content-Type']);
  });

  it('gives up after one retry: a second 401 rejects with an authentication ApiError and ends the session', async () => {
    window.history.replaceState({}, '', '/login'); // handleAuthError does not navigate away from /login
    setToken('expired-token');
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Token expired' }))
      .mockResolvedValueOnce(refreshAnswer('fresh-token'))
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Not authenticated' }));

    const error = await rejectionOf(openStream(STREAM, { method: 'POST', body: BODY }));

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({
      status: 401,
      code: ErrorCodes.AUTHENTICATION_ERROR,
      message: 'Not authenticated',
      details: { detail: 'Not authenticated' },
    });
    expect(requests()).toEqual([`POST ${API}${STREAM}`, `POST ${REFRESH}`, `POST ${API}${STREAM}`]);
    expect(getBearerToken()).toBeNull(); // handleAuthError cleared the refreshed token
  });

  it('does not retry when the session cannot be refreshed: an authentication ApiError, and the session ends', async () => {
    window.history.replaceState({}, '', '/login');
    setToken('expired-token');
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Could not validate credentials' }))
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Invalid refresh token' }));

    const error = await rejectionOf(openStream(STREAM, { method: 'POST', body: BODY }));

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({
      status: 401,
      code: ErrorCodes.AUTHENTICATION_ERROR,
      message: 'Your session has expired. Please log in again.',
    });
    expect(requests()).toEqual([`POST ${API}${STREAM}`, `POST ${REFRESH}`]);
    expect(getBearerToken()).toBeNull();
  });

  it.each(FAILED_ANSWERS)(
    'a $status answer rejects with an ApiError carrying the status, the code, the message and the body',
    async ({ status, answer, expected }) => {
      setToken('session-token');
      fetchMock.mockResolvedValueOnce(answer());

      const error = await rejectionOf(openStream(STREAM, { method: 'POST', body: BODY }));

      expect(error).toBeInstanceOf(ApiError);
      expect(error).toMatchObject({ status, ...expected });
      expect(requests()).toEqual([`POST ${API}${STREAM}`]); // only a 401 calls for a refresh
      expect(getBearerToken()).toBe('session-token');
    }
  );

  it('rejects with a network ApiError when the server cannot be reached', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));

    const error = await rejectionOf(openStream(STREAM, { method: 'POST', body: BODY }));

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 0, code: ErrorCodes.NETWORK_ERROR });
    expect(sent(0).init.method).toBe('POST');
  });

  it('rejects with the abort, not a network error, when stopped before the answer', async () => {
    const controller = new AbortController();
    fetchMock.mockImplementationOnce(
      (_input, init) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () => reject(init.signal?.reason));
        })
    );

    const opening = openStream(STREAM, { method: 'POST', body: BODY, signal: controller.signal });
    controller.abort();

    await expect(opening).rejects.toMatchObject({ name: 'AbortError' });
    expect(sent(0).init.method).toBe('POST');
    expect(sent(0).init.signal).toBe(controller.signal);
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// openStream with a GET: what every caller sent before `method` and `body` existed
// ─────────────────────────────────────────────────────────────────────────────

describe('openStream with method GET, the default', () => {
  const SENT_BY_A_GET: RequestInit = {
    method: 'GET',
    cache: 'no-store',
    credentials: 'include',
    headers: { Accept: 'text/event-stream' },
    signal: undefined,
  };

  it('sends what it always sent: no body, no Content-Type, the params as a query string', async () => {
    fetchMock.mockResolvedValueOnce(streamAnswer());

    await openStream(GET_STREAM, { params: { current_price: 59.5 } });

    expect(sent(0).url).toBe(`${API}${GET_STREAM}?current_price=59.5`);
    expect(sent(0).init).toStrictEqual(SENT_BY_A_GET);
  });

  it('sends no body even when given one, with method GET or none', async () => {
    fetchMock.mockResolvedValueOnce(streamAnswer()).mockResolvedValueOnce(streamAnswer());

    await openStream(GET_STREAM, { method: 'GET', body: { ignored: true } });
    await openStream(GET_STREAM, { body: { ignored: true } });

    expect(sent(0).init).toStrictEqual(SENT_BY_A_GET);
    expect(sent(1).init).toStrictEqual(SENT_BY_A_GET);
  });

  it('on a 401 still refreshes once and repeats the GET', async () => {
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Not authenticated' }))
      .mockResolvedValueOnce(refreshAnswer('fresh-token'))
      .mockResolvedValueOnce(streamAnswer());

    await openStream(GET_STREAM);

    expect(requests()).toEqual([`GET ${API}${GET_STREAM}`, `POST ${REFRESH}`, `GET ${API}${GET_STREAM}`]);
    expect(headersOf(2)).toEqual({ Accept: 'text/event-stream', Authorization: 'Bearer fresh-token' });
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// postBlob
// ─────────────────────────────────────────────────────────────────────────────

describe('postBlob', () => {
  const BODY = { lookback_days: 90 };

  it('is api.postBlob', () => {
    expect(postBlob).toBeTypeOf('function');
    expect(api.postBlob).toBe(postBlob);
  });

  it('POSTs JSON exactly as api.post does, and resolves with the answer as a Blob', async () => {
    setToken('app-bridge-session-token');
    fetchMock.mockResolvedValueOnce(pdfAnswer()).mockResolvedValueOnce(jsonAnswer(200, { ok: true }));

    const pdf = await api.postBlob(PDF, BODY);
    await api.post(PDF, BODY);

    expect(pdf).toBeInstanceOf(Blob);
    expect(pdf.type).toBe('application/pdf');
    expect(await pdf.text()).toBe(PDF_BYTES);
    expect(sent(0).url).toBe(`${API}${PDF}`);
    expect(sent(0).init).toMatchObject({
      method: 'POST',
      credentials: 'include',
      cache: 'no-store',
      body: JSON.stringify(BODY),
    });
    expect(sent(0).init.headers).toEqual({
      'Content-Type': 'application/json',
      Authorization: 'Bearer app-bridge-session-token',
    });
    // The same request as api.post's, to the header.
    expect(sent(0).init).toStrictEqual(sent(1).init);
  });

  it('sends no Authorization header in the cookie flow (no token in memory)', async () => {
    fetchMock.mockResolvedValueOnce(pdfAnswer());

    await postBlob(PDF, BODY);

    expect(sent(0).init.headers).toEqual({ 'Content-Type': 'application/json' });
  });

  it('reads the answer apiClient rejects: apiClient reads every 2xx body as JSON', async () => {
    fetchMock.mockResolvedValueOnce(pdfAnswer()).mockResolvedValueOnce(pdfAnswer());

    const asJson = await rejectionOf(apiClient(PDF, { method: 'POST', body: BODY }));
    const asBlob = await postBlob(PDF, BODY);

    // How apiClient reports it (today a NETWORK_ERROR) is apiClient's business: it rejects.
    expect(asJson).toBeInstanceOf(ApiError);
    expect(await asBlob.text()).toBe(PDF_BYTES);
  });

  it('resolves a 204 with an empty Blob, not undefined', async () => {
    fetchMock.mockResolvedValueOnce(new Response(null, { status: 204 }));

    const empty = await postBlob(PDF, BODY);

    expect(empty).toBeInstanceOf(Blob);
    expect(empty.size).toBe(0);
  });

  it('on a 401 refreshes the session once, then asks once more with the new token', async () => {
    setToken('expired-session-token');
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Token expired' }))
      .mockResolvedValueOnce(refreshAnswer('refreshed-session-token'))
      .mockResolvedValueOnce(pdfAnswer());

    const pdf = await postBlob(PDF, BODY);

    expect(await pdf.text()).toBe(PDF_BYTES);
    expect(requests()).toEqual([`POST ${API}${PDF}`, `POST ${REFRESH}`, `POST ${API}${PDF}`]);
    expect(headersOf(0).Authorization).toBe('Bearer expired-session-token');
    expect(headersOf(2).Authorization).toBe('Bearer refreshed-session-token');
    expect(sent(2).init.body).toBe(JSON.stringify(BODY));
  });

  it('gives up after one retry: a second 401 rejects with an authentication ApiError and ends the session', async () => {
    window.history.replaceState({}, '', '/login');
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Could not validate credentials' }))
      .mockResolvedValueOnce(refreshAnswer('fresh-token'))
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Could not validate credentials' }));

    const error = await rejectionOf(postBlob(PDF, BODY));

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({
      status: 401,
      code: ErrorCodes.AUTHENTICATION_ERROR,
      message: 'Your session has expired. Please log in again.',
      details: { detail: 'Could not validate credentials' },
    });
    expect(requests()).toEqual([`POST ${API}${PDF}`, `POST ${REFRESH}`, `POST ${API}${PDF}`]);
    expect(getBearerToken()).toBeNull();
  });

  it('does not retry when the session cannot be refreshed', async () => {
    window.history.replaceState({}, '', '/login');
    setToken('expired-session-token');
    fetchMock
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Could not validate credentials' }))
      .mockResolvedValueOnce(jsonAnswer(401, { detail: 'Invalid refresh token' }));

    const error = await rejectionOf(postBlob(PDF, BODY));

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 401, code: ErrorCodes.AUTHENTICATION_ERROR });
    expect(requests()).toEqual([`POST ${API}${PDF}`, `POST ${REFRESH}`]);
    expect(getBearerToken()).toBeNull();
  });

  it.each(FAILED_ANSWERS)(
    'a $status answer rejects with an ApiError carrying the status, the code, the message and the body',
    async ({ status, answer, expected }) => {
      fetchMock.mockResolvedValueOnce(answer());

      const error = await rejectionOf(postBlob(PDF, BODY));

      expect(error).toBeInstanceOf(ApiError);
      expect(error).toMatchObject({ status, ...expected });
      expect(fetchMock).toHaveBeenCalledTimes(1);
    }
  );

  it('rejects a 500 with the reason the backend gave', async () => {
    fetchMock.mockResolvedValueOnce(jsonAnswer(500, { detail: 'PDF generation failed' }));

    const error = await rejectionOf(postBlob(PDF, BODY));

    expect(error).toMatchObject({ status: 500, code: ErrorCodes.SERVER_ERROR, message: 'PDF generation failed' });
  });

  it('rejects with a network ApiError when no answer comes back', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));

    const error = await rejectionOf(postBlob(PDF, BODY));

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({
      status: 0,
      code: ErrorCodes.NETWORK_ERROR,
      message: 'Unable to connect to server. Please check your internet connection.',
    });
  });

  it('rejects with a network ApiError when the answer breaks off while its body is read', async () => {
    const brokenOff = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(new TextEncoder().encode('%PDF-1.4\n'));
        controller.error(new TypeError('terminated'));
      },
    });
    fetchMock.mockResolvedValueOnce(new Response(brokenOff, { status: 200 }));

    const error = await rejectionOf(postBlob(PDF, BODY));

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 0, code: ErrorCodes.NETWORK_ERROR, message: 'Network error. Please try again.' });
  });
});

// ─────────────────────────────────────────────────────────────────────────────
// The deployed backend's error bodies: the ApiError api.post gives, whatever it says
// ─────────────────────────────────────────────────────────────────────────────

describe("openStream with method POST and postBlob reject the deployed backend's errors as api.post does", () => {
  it.each(ERROR_BODIES)('%s (%i)', async (_kind, status, code, body) => {
    fetchMock.mockImplementation(async () => jsonAnswer(status, body));

    const byApiPost = readingOf(await rejectionOf(api.post(STREAM, { product: 'Desk Lamp' })));
    const byStream = readingOf(await rejectionOf(openStream(STREAM, { method: 'POST', body: { product: 'Desk Lamp' } })));
    const byPostBlob = readingOf(await rejectionOf(postBlob(PDF, { lookback_days: 90 })));

    expect(byStream).toEqual(byApiPost);
    expect(byPostBlob).toEqual(byApiPost);
    // What does not depend on how the body is read.
    expect(byApiPost).toMatchObject({ name: 'ApiError', status, code, details: body });
    expect(byApiPost.message).not.toBe('');
    expect(requests()).toEqual([`POST ${API}${STREAM}`, `POST ${API}${STREAM}`, `POST ${API}${PDF}`]);
  });
});
