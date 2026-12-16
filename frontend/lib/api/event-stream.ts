// frontend/lib/api/event-stream.ts

/**
 * Server-sent events read with fetch() instead of EventSource.
 *
 * An EventSource cannot authenticate the way apiClient does: it sends no Authorization
 * header (the Shopify embedded session has only a bearer token, no cookie) and it does not
 * refresh an expired access cookie. readEventStream opens the stream with openStream() from
 * the API client, which does both, and parses the text/event-stream body.
 *
 * It reads one response and does not reconnect: when the server ends the stream, the
 * returned promise resolves.
 */

import { ApiError, openStream, type StreamRequestOptions } from './client';
import { ErrorCodes } from './errors';

/** One dispatched server-sent event. */
export interface ServerSentEvent {
  /** The `event:` field, or "message" when the server named no type. */
  event: string;
  /** The event's `data:` lines, joined with "\n". */
  data: string;
}

/**
 * Incremental parser for a text/event-stream body (the WHATWG "event stream interpretation").
 * push() takes decoded text in chunks of any size; an event is dispatched at the blank line
 * that ends it. Comments (lines starting with ":"), `id:` and `retry:` are skipped: this
 * reader does not reconnect.
 */
export function createEventStreamParser(onEvent: (event: ServerSentEvent) => void) {
  let pending = ''; // the start of a line whose end has not arrived yet
  let skipLeadingLF = false; // the last chunk ended with "\r": a "\n" next completes "\r\n"
  let data: string[] = [];
  let eventType = '';

  function dispatch() {
    // An event with no data line is not dispatched.
    if (data.length > 0) {
      onEvent({ event: eventType || 'message', data: data.join('\n') });
    }
    data = [];
    eventType = '';
  }

  function processLine(line: string) {
    if (line === '') {
      dispatch();
      return;
    }
    if (line.startsWith(':')) return;

    const colon = line.indexOf(':');
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? '' : line.slice(colon + 1);
    if (value.startsWith(' ')) value = value.slice(1);

    if (field === 'data') data.push(value);
    else if (field === 'event') eventType = value;
  }

  return {
    push(chunk: string) {
      if (chunk === '') return;
      let text = chunk;
      if (skipLeadingLF && text.startsWith('\n')) text = text.slice(1);
      skipLeadingLF = text.endsWith('\r');
      if (text === '') return;

      // Lines end with "\r\n", "\n" or "\r". The last piece has no line end yet.
      const lines = (pending + text).split(/\r\n|\r|\n/);
      pending = lines.pop() ?? '';
      lines.forEach(processLine);
    },

    /** The stream ended: an event it did not finish with a blank line is dropped. */
    end() {
      pending = '';
      skipLeadingLF = false;
      data = [];
      eventType = '';
    },
  };
}

export interface EventStreamOptions extends StreamRequestOptions {
  /** Called for each event, in order. Not called any more once `signal` has aborted. */
  onEvent: (event: ServerSentEvent) => void;
}

function abortReason(signal: AbortSignal): unknown {
  return signal.reason ?? new DOMException('The stream was stopped.', 'AbortError');
}

/**
 * Open the event stream at `endpoint` (a path under the API host, like apiClient's) and read
 * it to its end. Resolves when the server ends the stream. Rejects with ApiError when the
 * request fails (also when the connection is lost midway), and with the abort reason when
 * `signal` aborts, whether before the response arrived or while its body was being read.
 */
export async function readEventStream(
  endpoint: string,
  { onEvent, signal, ...request }: EventStreamOptions
): Promise<void> {
  const response = await openStream(endpoint, { ...request, signal });
  if (!response.body) {
    throw new ApiError(response.status, 'The server sent no event stream.', ErrorCodes.UNKNOWN_ERROR);
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  const parser = createEventStreamParser((event) => {
    if (!signal?.aborted) onEvent(event);
  });

  // fetch() ends the body when the signal aborts; cancelling here as well also covers a body
  // that does not watch the signal.
  const stopReading = () => {
    reader.cancel(signal ? abortReason(signal) : undefined).catch(() => {});
  };
  signal?.addEventListener('abort', stopReading, { once: true });

  let readToEnd = false;
  try {
    for (;;) {
      if (signal?.aborted) throw abortReason(signal);
      let chunk: ReadableStreamReadResult<Uint8Array>;
      try {
        chunk = await reader.read();
      } catch {
        if (signal?.aborted) throw abortReason(signal);
        throw new ApiError(
          0,
          'The connection to the server was lost. Please try again.',
          ErrorCodes.NETWORK_ERROR
        );
      }
      if (chunk.done) break;
      parser.push(decoder.decode(chunk.value, { stream: true }));
    }
    readToEnd = true;
    if (signal?.aborted) throw abortReason(signal);
    parser.push(decoder.decode());
    parser.end();
  } finally {
    signal?.removeEventListener('abort', stopReading);
    // Leaving early (an abort, a lost connection, a throwing onEvent): end the request too.
    if (!readToEnd) reader.cancel().catch(() => {});
  }
}
