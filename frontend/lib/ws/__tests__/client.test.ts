// frontend/lib/ws/__tests__/client.test.ts

/**
 * WebSocketClient keeps one socket at a time.
 *
 * Until 2026-12-10 connect() returned early only when the socket was OPEN: a call while it
 * was CONNECTING (any re-render of a component using the realtime hooks) opened a second
 * socket and left the first running with its handlers, so each event was handled once per
 * socket.
 *
 * BUG-372 (2026-12-15): the channel clients put the access token in the handshake URL
 * (?token=<jwt>), where the server's handshake log, the proxies on the way and the browser's
 * own tools record it. They now ask POST /api/v1/ws/ticket for a one-time ticket before every
 * connect and reconnect, and the URL carries that. So the URL of a client may be a promise:
 * the socket is opened when it resolves, and a URL that arrives after disconnect(), or after
 * a newer connect() has started, is dropped.
 *
 * 2026-12-23: ten failed attempts in a row (about six minutes) ended the live updates until the
 * page was reloaded. The client now tries again until disconnect(), or until the ticket request
 * is refused because the session is over.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import {
  WebSocketClient,
  createAlertsClient,
  createPricesClient,
  createSentimentClient,
} from '@/lib/ws/client';
import { removeAllTokens, setToken } from '@/lib/auth/token';

class FakeWebSocket {
  static readonly CONNECTING = 0;
  static readonly OPEN = 1;
  static readonly CLOSING = 2;
  static readonly CLOSED = 3;
  static instances: FakeWebSocket[] = [];

  readyState = FakeWebSocket.CONNECTING;
  onopen: (() => void) | null = null;
  onclose: (() => void) | null = null;
  onerror: ((error: unknown) => void) | null = null;
  onmessage: ((event: { data: string }) => void) | null = null;
  close = vi.fn(() => {
    this.readyState = FakeWebSocket.CLOSED;
  });
  send = vi.fn();

  constructor(public url: string) {
    FakeWebSocket.instances.push(this);
  }

  /** The server accepts the connection. */
  open() {
    this.readyState = FakeWebSocket.OPEN;
    this.onopen?.();
  }

  /** The server sends a message (what still reaches onmessage, if anything listens). */
  receive(message: Record<string, unknown>) {
    this.onmessage?.({ data: JSON.stringify(message) });
  }

  /** The server ends the connection. */
  drop() {
    this.readyState = FakeWebSocket.CLOSED;
    this.onclose?.();
  }

  /** The handshake fails: the browser reports an error, whose target holds the URL, and a close. */
  fail() {
    this.onerror?.({ type: 'error', target: this });
    this.drop();
  }
}

/** What listens on window and document, by event, of everything that is added from now on. */
function watchListeners(): () => string[] {
  const watched = [window, document].map((target: EventTarget) => ({
    added: vi.spyOn(target, 'addEventListener'),
    removed: vi.spyOn(target, 'removeEventListener'),
  }));
  return () =>
    watched.flatMap(({ added, removed }) =>
      added.mock.calls
        .filter(([type, handler]) => !removed.mock.calls.some((call) => call[0] === type && call[1] === handler))
        .map(([type]) => type)
    );
}

/** The browser says that the network is back. */
const networkIsBack = () => window.dispatchEvent(new Event('online'));

/** The page is shown or hidden (another tab, a minimised window, a locked screen). */
function pageBecomes(state: DocumentVisibilityState) {
  vi.spyOn(document, 'visibilityState', 'get').mockReturnValue(state);
  document.dispatchEvent(new Event('visibilitychange'));
}

describe('WebSocketClient', () => {
  let client: WebSocketClient;

  beforeEach(() => {
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    client = new WebSocketClient({ url: 'ws://api.example/api/v1/ws/alerts', reconnectInterval: 60_000 });
  });

  afterEach(() => {
    client.disconnect();
    vi.unstubAllGlobals();
  });

  it('opens one socket when connect() is called again while it is connecting', () => {
    client.connect();
    client.connect();
    client.connect();

    expect(FakeWebSocket.instances).toHaveLength(1);
  });

  it('does not open another socket while connected', () => {
    client.connect();
    FakeWebSocket.instances[0].open();

    client.connect();

    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(client.isConnected).toBe(true);
  });

  it('handles each message once, from the current socket only', () => {
    const handler = vi.fn();
    client.on('new_alert', handler);
    client.connect();
    const first = FakeWebSocket.instances[0];
    first.open();
    first.drop(); // the server ends it; connect() replaces it

    client.connect();
    const second = FakeWebSocket.instances[1];
    second.open();
    first.receive({ type: 'new_alert', data: { id: 'stale' } });
    second.receive({ type: 'new_alert', data: { id: 'a-1' } });

    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(handler).toHaveBeenCalledTimes(1);
    expect(handler).toHaveBeenCalledWith({ type: 'new_alert', data: { id: 'a-1' } });
  });

  it('closes and detaches a socket it replaces', () => {
    const disconnected = vi.fn();
    client.onDisconnect(disconnected);
    client.connect();
    const first = FakeWebSocket.instances[0];
    first.open();
    first.readyState = FakeWebSocket.CLOSING; // the server started closing it

    client.connect();

    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(first.onmessage).toBeNull();
    expect(first.onclose).toBeNull();
    expect(disconnected).toHaveBeenCalledTimes(1);
  });

  it('disconnect() closes the socket, reports it, and does not reconnect', () => {
    vi.useFakeTimers();
    try {
      const disconnected = vi.fn();
      client.onDisconnect(disconnected);
      client.connect();
      const socket = FakeWebSocket.instances[0];
      socket.open();

      client.disconnect();
      vi.advanceTimersByTime(10 * 60_000);

      expect(socket.close).toHaveBeenCalledTimes(1);
      expect(socket.onmessage).toBeNull();
      expect(disconnected).toHaveBeenCalledTimes(1);
      expect(client.isConnected).toBe(false);
      expect(FakeWebSocket.instances).toHaveLength(1);
    } finally {
      vi.useRealTimers();
    }
  });

  it('closes a socket that is still connecting when disconnected', () => {
    client.connect();
    const socket = FakeWebSocket.instances[0];

    client.disconnect();
    socket.open(); // too late: nothing listens any more

    expect(socket.close).toHaveBeenCalledTimes(1);
    expect(client.isConnected).toBe(false);
  });
});

/** A promise the test settles when it chooses. */
function deferred<T>() {
  let resolve: (value: T) => void = () => {};
  let reject: (reason: unknown) => void = () => {};
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

/** Lets the pending promise callbacks run. */
async function settle() {
  for (let i = 0; i < 20; i += 1) await Promise.resolve();
}

const urls = () => FakeWebSocket.instances.map((socket) => socket.url);

describe('WebSocketClient with a URL that has to be fetched', () => {
  const ALERTS = 'ws://api.example/api/v1/ws/alerts';
  let client: WebSocketClient;
  let logged: ReturnType<typeof vi.spyOn>[];

  /** Everything the client wrote to the console, as one text. */
  const consoleText = () =>
    logged
      .flatMap((spy) => spy.mock.calls)
      .flat()
      .map((value) => (value instanceof Error ? `${value.name}: ${value.message}` : String(value)))
      .join('\n');

  beforeEach(() => {
    FakeWebSocket.instances = [];
    vi.stubGlobal('WebSocket', FakeWebSocket);
    logged = (['log', 'warn', 'error'] as const).map((level) =>
      vi.spyOn(console, level).mockImplementation(() => {})
    );
    vi.spyOn(Math, 'random').mockReturnValue(0); // nothing is added to a pause
  });

  afterEach(() => {
    client?.disconnect();
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it('opens the socket at the URL the promise resolves with, and not before', async () => {
    const url = deferred<string>();
    client = new WebSocketClient({ url: () => url.promise });
    const connected = vi.fn();
    client.onConnect(connected);

    client.connect();
    await settle();
    expect(FakeWebSocket.instances).toHaveLength(0);
    expect(client.isConnected).toBe(false);

    url.resolve(`${ALERTS}?ticket=T1`);
    await settle();

    expect(urls()).toEqual([`${ALERTS}?ticket=T1`]);
    FakeWebSocket.instances[0].open();
    expect(connected).toHaveBeenCalledTimes(1);
    expect(client.isConnected).toBe(true);
  });

  it('asks for one URL and opens one socket when connect() is called again meanwhile', async () => {
    const url = deferred<string>();
    const source = vi.fn(() => url.promise);
    client = new WebSocketClient({ url: source });

    client.connect();
    client.connect();
    await settle();
    client.connect();
    url.resolve(`${ALERTS}?ticket=T1`);
    await settle();
    client.connect(); // the socket is connecting now

    expect(source).toHaveBeenCalledTimes(1);
    expect(urls()).toEqual([`${ALERTS}?ticket=T1`]);
  });

  it('drops a URL that arrives after disconnect(): no socket is opened', async () => {
    vi.useFakeTimers();
    const url = deferred<string>();
    const source = vi.fn(() => url.promise);
    client = new WebSocketClient({ url: source, reconnectInterval: 1000 });

    client.connect();
    client.disconnect();
    url.resolve(`${ALERTS}?ticket=LATE`);
    await settle();
    await vi.advanceTimersByTimeAsync(10 * 60_000);

    expect(FakeWebSocket.instances).toHaveLength(0);
    expect(source).toHaveBeenCalledTimes(1);
  });

  it('does not retry after a failure that arrives after disconnect()', async () => {
    vi.useFakeTimers();
    const url = deferred<string>();
    const source = vi.fn(() => url.promise);
    client = new WebSocketClient({ url: source, reconnectInterval: 1000 });

    client.connect();
    client.disconnect();
    url.reject(new Error('offline'));
    await settle();
    await vi.advanceTimersByTimeAsync(10 * 60_000);

    expect(FakeWebSocket.instances).toHaveLength(0);
    expect(source).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['the earlier URL arrives last', ['second', 'first']],
    ['the earlier URL arrives first', ['first', 'second']],
  ] as const)('uses the URL of the newest connect() only (%s)', async (_case, order) => {
    const pending = { first: deferred<string>(), second: deferred<string>() };
    const source = vi
      .fn<() => Promise<string>>()
      .mockReturnValueOnce(pending.first.promise)
      .mockReturnValueOnce(pending.second.promise);
    client = new WebSocketClient({ url: source });

    client.connect();
    client.disconnect();
    client.connect(); // a newer connect, while the first URL is still on its way
    for (const which of order) {
      pending[which].resolve(`${ALERTS}?ticket=${which}`);
      await settle();
    }

    expect(source).toHaveBeenCalledTimes(2);
    expect(urls()).toEqual([`${ALERTS}?ticket=second`]);
  });

  it('asks for a new URL for every reconnect, and never opens the same one twice', async () => {
    vi.useFakeTimers();
    let issued = 0;
    const source = vi.fn(async () => `${ALERTS}?ticket=T${(issued += 1)}`);
    client = new WebSocketClient({ url: source, reconnectInterval: 1000 });

    client.connect();
    await settle();
    FakeWebSocket.instances[0].open();
    FakeWebSocket.instances[0].drop(); // the server ends the connection
    await vi.advanceTimersByTimeAsync(1000);
    FakeWebSocket.instances[1].drop(); // refused before it opened
    await vi.advanceTimersByTimeAsync(1500);

    expect(urls()).toEqual([`${ALERTS}?ticket=T1`, `${ALERTS}?ticket=T2`, `${ALERTS}?ticket=T3`]);
    expect(source).toHaveBeenCalledTimes(3);
  });

  it('tries again later when the URL cannot be fetched, each time after a longer pause', async () => {
    vi.useFakeTimers();
    const source = vi
      .fn<() => Promise<string>>()
      .mockRejectedValueOnce(new Error(`could not reach ${ALERTS}?ticket=SECRET`))
      .mockRejectedValueOnce(new Error('503'))
      .mockResolvedValue(`${ALERTS}?ticket=T3`);
    client = new WebSocketClient({ url: source, reconnectInterval: 1000 });

    client.connect();
    await settle();
    expect(source).toHaveBeenCalledTimes(1);
    expect(FakeWebSocket.instances).toHaveLength(0);

    await vi.advanceTimersByTimeAsync(999);
    expect(source).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(1); // 1000 ms after the first failure
    expect(source).toHaveBeenCalledTimes(2);

    await vi.advanceTimersByTimeAsync(1499);
    expect(source).toHaveBeenCalledTimes(2);
    await vi.advanceTimersByTimeAsync(1); // 1500 ms after the second
    expect(source).toHaveBeenCalledTimes(3);

    expect(urls()).toEqual([`${ALERTS}?ticket=T3`]);
    // What could not be fetched is not written to the console: an error text may hold the URL.
    expect(consoleText()).not.toContain('SECRET');
    expect(consoleText()).not.toContain('ticket=');
  });

  it('gives up after maxReconnectAttempts failed fetches', async () => {
    vi.useFakeTimers();
    const source = vi.fn<() => Promise<string>>().mockRejectedValue(new Error('503'));
    client = new WebSocketClient({ url: source, reconnectInterval: 1000, maxReconnectAttempts: 2 });

    client.connect();
    await vi.advanceTimersByTimeAsync(60 * 60_000);
    networkIsBack();
    await vi.advanceTimersByTimeAsync(60 * 60_000);

    expect(source).toHaveBeenCalledTimes(3); // the connect, and two reconnects
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it('connects again after disconnect(), with a URL of its own', async () => {
    let issued = 0;
    client = new WebSocketClient({ url: async () => `${ALERTS}?ticket=T${(issued += 1)}` });

    client.connect();
    await settle();
    FakeWebSocket.instances[0].open();
    client.disconnect();
    client.connect();
    await settle();

    expect(urls()).toEqual([`${ALERTS}?ticket=T1`, `${ALERTS}?ticket=T2`]);
    expect(FakeWebSocket.instances[0].close).toHaveBeenCalledTimes(1);
  });

  it('still opens the socket at once for a URL that needs no fetching', () => {
    client = new WebSocketClient({ url: () => `${ALERTS}?ticket=T1` });

    client.connect();

    expect(urls()).toEqual([`${ALERTS}?ticket=T1`]);
  });

  it('still tries again later when the URL function throws', async () => {
    vi.useFakeTimers();
    const source = vi
      .fn<() => string>()
      .mockImplementationOnce(() => {
        throw new Error('not ready');
      })
      .mockReturnValue(`${ALERTS}?ticket=T2`);
    client = new WebSocketClient({ url: source, reconnectInterval: 1000 });

    client.connect();
    expect(FakeWebSocket.instances).toHaveLength(0);
    await vi.advanceTimersByTimeAsync(1000);

    expect(urls()).toEqual([`${ALERTS}?ticket=T2`]);
  });

  it.each([
    ['a URL that needs no fetching', () => '/api/v1/ws/alerts?ticket=UNUSED'],
    ['a fetched URL', async () => '/api/v1/ws/alerts?ticket=UNUSED'],
  ])('does not write the URL to the console when the socket cannot be made (%s)', async (_case, url) => {
    vi.useFakeTimers();
    vi.stubGlobal(
      'WebSocket',
      class extends FakeWebSocket {
        constructor(url: string) {
          super(url);
          throw new SyntaxError(`Failed to construct 'WebSocket': The URL '${url}' is invalid.`);
        }
      }
    );
    const source = vi.fn(url);
    client = new WebSocketClient({ url: source, reconnectInterval: 1000 });

    client.connect();
    await settle();
    await vi.advanceTimersByTimeAsync(1000);

    expect(source).toHaveBeenCalledTimes(2); // it is retried like any other failure
    expect(logged[2]).toHaveBeenCalled(); // console.error: the failure is reported
    expect(consoleText()).not.toContain('UNUSED');
  });

  describe('while there is no connection', () => {
    let listening: () => string[];
    /** When each attempt was made: when the client asked for its URL, in milliseconds. */
    let attempts: number[];
    /** What the client gets when it asks. */
    let answer: () => Promise<string>;

    const refused = () => Promise.reject(new Error(`503 for ${ALERTS}?ticket=SECRET`));
    const accepted = () => Promise.resolve(`${ALERTS}?ticket=T${attempts.length}`);
    const pauses = () => attempts.slice(1).map((at, index) => at - attempts[index]);
    const latestSocket = () => FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
    const consoleLines = () => logged.flatMap((spy) => spy.mock.calls);

    /** Ten minutes of failed attempts: every pause is 60 seconds long by now. */
    async function tryInVain() {
      client.connect();
      await vi.advanceTimersByTimeAsync(10 * 60_000);
    }

    beforeEach(() => {
      vi.useFakeTimers();
      listening = watchListeners();
      attempts = [];
      answer = refused;
      client = new WebSocketClient({
        url: () => {
          attempts.push(Date.now());
          return answer();
        },
      });
    });

    it('never gives up: the pauses grow to 60 seconds and stay there', async () => {
      client.connect();
      await vi.advanceTimersByTimeAsync(60 * 60_000);

      expect(pauses().slice(0, 10)).toEqual([
        3000, 4500, 6750, 10_125, 15_187, 22_781, 34_171, 51_257, 60_000, 60_000,
      ]);
      expect(attempts.length).toBeGreaterThan(30);
      expect(Math.max(...pauses())).toBe(60_000);
    });

    it('makes each pause up to a fifth longer, at random', async () => {
      vi.mocked(Math.random).mockReturnValueOnce(0).mockReturnValueOnce(0.5).mockReturnValue(0.999999);

      client.connect();
      await vi.advanceTimersByTimeAsync(60 * 60_000);

      expect(pauses().slice(0, 3)).toEqual([3000, 4950, 8099]);
      expect(Math.max(...pauses())).toBe(71_999);
    });

    it('starts with the shortest pause again once it was connected', async () => {
      await tryInVain();
      answer = accepted;
      await vi.advanceTimersByTimeAsync(60_000);
      latestSocket().open();
      const before = attempts.length;

      latestSocket().drop();
      await vi.advanceTimersByTimeAsync(3000);

      expect(attempts).toHaveLength(before + 1);
    });

    it.each([
      ['the network is back', () => networkIsBack()],
      ['the page is visible again', () => pageBecomes('visible')],
      ['both happen together', () => [networkIsBack(), pageBecomes('visible')]],
    ])('tries at once, once, when %s, then after the shortest pauses', async (_case, happens) => {
      await tryInVain();
      const before = attempts.length;

      happens();
      await vi.advanceTimersByTimeAsync(0);
      expect(attempts).toHaveLength(before + 1);

      await vi.advanceTimersByTimeAsync(10_000);
      expect(pauses().slice(before)).toEqual([3000, 4500]);
    });

    it('tries at once again only after 5 seconds', async () => {
      await tryInVain();
      const before = attempts.length;

      networkIsBack();
      await vi.advanceTimersByTimeAsync(4999); // the attempt at once, and the one 3 seconds later
      pageBecomes('visible');
      await vi.advanceTimersByTimeAsync(0);
      expect(attempts).toHaveLength(before + 2);

      await vi.advanceTimersByTimeAsync(1);
      pageBecomes('visible');
      await vi.advanceTimersByTimeAsync(0);
      expect(attempts).toHaveLength(before + 3);
    });

    it('does nothing when the page is hidden, but tries when the network is back behind it', async () => {
      await tryInVain();
      const before = attempts.length;

      pageBecomes('hidden');
      await vi.advanceTimersByTimeAsync(0);
      expect(attempts).toHaveLength(before);

      networkIsBack();
      await vi.advanceTimersByTimeAsync(0);
      expect(attempts).toHaveLength(before + 1);
    });

    it('leaves an attempt that is on its way alone, and takes the shortest pause after it', async () => {
      await tryInVain();
      const url = deferred<string>();
      answer = () => url.promise;
      await vi.advanceTimersByTimeAsync(60_000); // the next attempt waits for its URL
      const before = attempts.length;

      networkIsBack();
      await vi.advanceTimersByTimeAsync(0);
      expect(attempts).toHaveLength(before);

      url.reject(new Error('503'));
      await vi.advanceTimersByTimeAsync(3000);
      expect(attempts).toHaveLength(before + 1);
    });

    it('leaves a working connection alone, and tries at once when it drops right after', async () => {
      answer = accepted;
      client.connect();
      await vi.advanceTimersByTimeAsync(0);
      latestSocket().open();

      networkIsBack();
      pageBecomes('visible');
      await vi.advanceTimersByTimeAsync(0);
      expect(attempts).toHaveLength(1);

      latestSocket().drop();
      networkIsBack();
      await vi.advanceTimersByTimeAsync(0);
      expect(attempts).toHaveLength(2);
    });

    it.each<[string, () => Promise<string>, () => void]>([
      ['while it waits for a URL', () => new Promise<string>(() => {}), () => {}],
      ['while its socket is connecting', accepted, () => {}],
      ['while it is connected', accepted, () => latestSocket().open()],
      ['between two attempts', refused, () => {}],
    ])('leaves no timer and no listener behind after disconnect() %s', async (_case, answers, then) => {
      expect(listening()).toEqual([]); // a client that never connected listens to nothing
      answer = answers;
      client.connect();
      await vi.advanceTimersByTimeAsync(0);
      then();
      expect(listening()).toEqual(['online', 'visibilitychange']);

      client.disconnect();
      expect(listening()).toEqual([]);
      expect(vi.getTimerCount()).toBe(0);

      networkIsBack();
      pageBecomes('visible');
      await vi.advanceTimersByTimeAsync(10 * 60_000);
      expect(attempts).toHaveLength(1);
    });

    it('writes one line when the connection is lost and one when it is back, never the URL', async () => {
      answer = accepted;
      client.connect();
      await vi.advanceTimersByTimeAsync(0);
      latestSocket().open();
      expect(consoleLines()).toHaveLength(0);

      latestSocket().fail();
      answer = refused;
      await vi.advanceTimersByTimeAsync(10 * 60_000); // no URL to be had
      answer = accepted;
      await vi.advanceTimersByTimeAsync(60_000);
      latestSocket().fail(); // a URL, but the handshake is refused
      expect(consoleLines()).toHaveLength(1);

      await vi.advanceTimersByTimeAsync(60_000);
      latestSocket().open();
      expect(consoleLines()).toHaveLength(2);

      latestSocket().fail(); // the next time it is lost
      expect(consoleLines()).toHaveLength(3);
      expect(consoleText()).not.toContain('ticket=');
    });

    it('tries again although a handler throws', async () => {
      answer = accepted;
      client.onDisconnect(() => {
        throw new Error('a bug in the page');
      });
      client.connect();
      await vi.advanceTimersByTimeAsync(0);
      latestSocket().open();

      expect(() => latestSocket().drop()).toThrow('a bug in the page'); // to the browser, which reports it
      await vi.advanceTimersByTimeAsync(3000);

      expect(attempts).toHaveLength(2);
    });

    it('stops when a handler calls disconnect()', async () => {
      answer = accepted;
      client.onDisconnect(() => client.disconnect());
      client.connect();
      await vi.advanceTimersByTimeAsync(0);
      latestSocket().open();

      latestSocket().drop();
      await vi.advanceTimersByTimeAsync(10 * 60_000);

      expect(attempts).toHaveLength(1);
    });
  });
});

describe('the channel clients', () => {
  const API = 'https://api.example.test';
  const TICKET_ROUTE = `${API}/api/v1/ws/ticket`;
  // What sign-in keeps in memory: the access JWT (lib/auth/token.ts).
  const ACCESS_TOKEN = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyLTEifQ.c2lnbmF0dXJl';
  const fetchMock = vi.fn<typeof fetch>();
  let client: WebSocketClient | null;
  let issued: number;

  function ticketAnswer(): Response {
    issued += 1;
    return new Response(JSON.stringify({ ticket: `T${issued}`, expires_in: 30 }), {
      status: 200,
      headers: { 'Content-Type': 'application/json' },
    });
  }

  /** The API refuses a request. */
  const refusal = (status: number) =>
    Promise.resolve(
      new Response(JSON.stringify({ detail: 'Refused.' }), {
        status,
        headers: { 'Content-Type': 'application/json' },
      })
    );

  /** "METHOD url" of every request the client sent, in order. */
  const requests = () => fetchMock.mock.calls.map(([input, init]) => `${init?.method ?? 'GET'} ${String(input)}`);

  beforeEach(() => {
    FakeWebSocket.instances = [];
    issued = 0;
    client = null;
    fetchMock.mockReset();
    fetchMock.mockImplementation(async () => ticketAnswer());
    vi.stubGlobal('WebSocket', FakeWebSocket);
    vi.stubGlobal('fetch', fetchMock);
    vi.stubEnv('NEXT_PUBLIC_API_URL', API);
    vi.spyOn(console, 'log').mockImplementation(() => {});
    vi.spyOn(console, 'error').mockImplementation(() => {});
    vi.spyOn(Math, 'random').mockReturnValue(0); // nothing is added to a pause
    removeAllTokens();
    // A final 401 does not navigate away from /login (lib/api/client.ts handleAuthError).
    window.history.replaceState({}, '', '/login');
  });

  afterEach(() => {
    client?.disconnect();
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.unstubAllEnvs();
    removeAllTokens();
    window.history.replaceState({}, '', '/');
  });

  it.each([
    ['alerts', () => createAlertsClient(), 'wss://api.example.test/api/v1/ws/alerts'],
    ['prices', () => createPricesClient(), 'wss://api.example.test/api/v1/ws/prices'],
    ['sentiment', () => createSentimentClient('prod-1'), 'wss://api.example.test/api/v1/ws/sentiment/prod-1'],
  ])('%s: opens the socket with a ticket, never with the access token', async (_channel, create, channelUrl) => {
    setToken(ACCESS_TOKEN); // signed in: the bearer token is held in memory
    client = create();

    client.connect();
    await vi.waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));

    expect(urls()).toEqual([`${channelUrl}?ticket=T1`]);
    expect(urls().join()).not.toContain('token=');
    expect(urls().join()).not.toContain(ACCESS_TOKEN);
    // The ticket is asked for as every other API call is made: cookies, and the bearer token in a header.
    expect(requests()).toEqual([`POST ${TICKET_ROUTE}`]);
    const init = fetchMock.mock.calls[0][1];
    expect(init?.credentials).toBe('include');
    expect(init?.headers).toMatchObject({ Authorization: `Bearer ${ACCESS_TOKEN}` });
  });

  it('opens the socket with a ticket in the cookie flow too (no bearer token held)', async () => {
    client = createAlertsClient();

    client.connect();
    await vi.waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));

    expect(urls()).toEqual(['wss://api.example.test/api/v1/ws/alerts?ticket=T1']);
    expect(fetchMock.mock.calls[0][1]?.headers).not.toHaveProperty('Authorization');
  });

  it('asks for a new ticket before every reconnect', async () => {
    vi.useFakeTimers();
    client = createAlertsClient();

    client.connect();
    await vi.advanceTimersByTimeAsync(0);
    FakeWebSocket.instances[0].open();
    FakeWebSocket.instances[0].drop();
    await vi.advanceTimersByTimeAsync(3000); // the first reconnect pause

    expect(urls()).toEqual([
      'wss://api.example.test/api/v1/ws/alerts?ticket=T1',
      'wss://api.example.test/api/v1/ws/alerts?ticket=T2',
    ]);
    expect(requests()).toEqual([`POST ${TICKET_ROUTE}`, `POST ${TICKET_ROUTE}`]);
  });

  it.each<[string, (() => Promise<Response>)[]]>([
    ['503: Redis is down', [() => refusal(503)]],
    ['429: too many requests', [() => refusal(429)]],
    ['no answer', [() => Promise.reject(new TypeError('Failed to fetch'))]],
    ['401, and the session cannot be refreshed now', [() => refusal(401), () => refusal(503)]],
  ])('opens no socket while the API has no ticket to give (%s), and tries again later', async (_case, answers) => {
    vi.useFakeTimers();
    answers.forEach((answer) => fetchMock.mockImplementationOnce(answer));
    client = createAlertsClient();

    client.connect();
    await vi.advanceTimersByTimeAsync(0);
    expect(FakeWebSocket.instances).toHaveLength(0);
    expect(requests()).toHaveLength(answers.length);

    await vi.advanceTimersByTimeAsync(3000);

    expect(urls()).toEqual(['wss://api.example.test/api/v1/ws/alerts?ticket=T1']);
    expect(requests()).toHaveLength(answers.length + 1);
  });

  it('stops when the session is over, and starts afresh with the next connect()', async () => {
    vi.useFakeTimers();
    fetchMock.mockImplementation(() => refusal(503));
    client = createAlertsClient();
    client.connect();
    await vi.advanceTimersByTimeAsync(60_000); // the pauses have grown

    fetchMock.mockClear();
    fetchMock.mockImplementation(() => refusal(401));
    await vi.advanceTimersByTimeAsync(10 * 60_000);
    networkIsBack();
    pageBecomes('visible');
    await vi.advanceTimersByTimeAsync(10 * 60_000);

    // One request for a ticket, and the refresh of the API client, which is refused too.
    expect(requests()).toEqual([`POST ${TICKET_ROUTE}`, `POST ${API}/api/v1/auth/refresh`]);
    expect(vi.getTimerCount()).toBe(0);

    fetchMock.mockClear();
    fetchMock.mockImplementation(async () => ticketAnswer()); // signed in again
    fetchMock.mockImplementationOnce(() => refusal(503));
    client.connect();
    await vi.advanceTimersByTimeAsync(3000); // the shortest pause

    expect(requests()).toEqual([`POST ${TICKET_ROUTE}`, `POST ${TICKET_ROUTE}`]);
    expect(urls()).toEqual(['wss://api.example.test/api/v1/ws/alerts?ticket=T1']);
  });

  it.each([
    ['an answer without a ticket', {}],
    ['an empty ticket', { ticket: '', expires_in: 30 }],
    ['a ticket that is no text', { ticket: 42, expires_in: 30 }],
  ])('opens no socket for %s', async (_case, body) => {
    fetchMock.mockImplementation(
      async () => new Response(JSON.stringify(body), { status: 200, headers: { 'Content-Type': 'application/json' } })
    );
    client = createAlertsClient();

    client.connect();
    // The client has handled the answer once it has said that there is no connection.
    await vi.waitFor(() => expect(console.error).toHaveBeenCalledTimes(1));

    expect(FakeWebSocket.instances).toHaveLength(0);
    expect(requests()).toEqual([`POST ${TICKET_ROUTE}`]);
  });

  it('stops waiting for a ticket after 10 seconds, and tries again', async () => {
    vi.useFakeTimers();
    // A request that never answers. Like fetch, it rejects when its signal aborts.
    fetchMock.mockImplementationOnce(
      (_input, init) =>
        new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () => reject(init.signal?.reason));
        })
    );
    client = createAlertsClient();

    client.connect();
    await vi.advanceTimersByTimeAsync(9_999);
    client.connect(); // does nothing while the ticket is on its way
    expect(console.error).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(1); // 10 seconds: the wait is over, like a failed connection
    expect(console.error).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(2999);
    expect(requests()).toEqual([`POST ${TICKET_ROUTE}`]);
    await vi.advanceTimersByTimeAsync(1); // and the first pause

    expect(requests()).toEqual([`POST ${TICKET_ROUTE}`, `POST ${TICKET_ROUTE}`]);
    expect(urls()).toEqual(['wss://api.example.test/api/v1/ws/alerts?ticket=T1']);
  });

  it('does not leave a timer behind once the ticket has arrived', async () => {
    vi.useFakeTimers();
    client = createAlertsClient();

    client.connect();
    await vi.advanceTimersByTimeAsync(0);

    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(vi.getTimerCount()).toBe(0);
  });

  it('writes the product of a sentiment channel into the path, encoded', async () => {
    client = createSentimentClient('a b/c?d');

    client.connect();
    await vi.waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));

    expect(urls()).toEqual(['wss://api.example.test/api/v1/ws/sentiment/a%20b%2Fc%3Fd?ticket=T1']);
  });

  it('writes the ticket into the URL encoded', async () => {
    fetchMock.mockImplementation(
      async () =>
        new Response(JSON.stringify({ ticket: 'a+b/c=&d', expires_in: 30 }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
    );
    client = createPricesClient();

    client.connect();
    await vi.waitFor(() => expect(FakeWebSocket.instances).toHaveLength(1));

    expect(urls()).toEqual(['wss://api.example.test/api/v1/ws/prices?ticket=a%2Bb%2Fc%3D%26d']);
  });
});
