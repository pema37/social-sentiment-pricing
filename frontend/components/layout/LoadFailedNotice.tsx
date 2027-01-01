'use client';

// frontend/components/layout/LoadFailedNotice.tsx
//
// One notice above the dashboard's pages while something on the screen could not be loaded
// (BUG-1153). Many cards and lists read only the data of their query, so after a failed request, or
// without a connection, they show what a shop without data sees: 0, "No sync history yet.". This
// says that it is not so, in one place for all of them. A screen that shows its own error goes on
// doing so.

import { useEffect, useRef, useState, useSyncExternalStore } from 'react';
import { notifyManager, onlineManager, useQueryClient, type Query, type QueryCache } from '@tanstack/react-query';
import { Button } from '@/components/ui';
import { parseApiError } from '@/lib/api/errors';

/** Not a refusal (400, 403, 404, 422): that is about one store or product, and its page says so. A 429 or a 5xx is none. */
function isNoAnswer(error: unknown): boolean {
  const { status = 0 } = parseApiError(error);
  return status < 400 || status === 429 || status >= 500;
}

/**
 * The queries in use (by the page that is open or by the bells above it) that got no answer and
 * hold none from before. One that is tried again counts until its answer is there: some are
 * polled, and the notice is not to come and go with them. One whose page is left does not count
 * any more, although the cache keeps it: when the page is opened again, it is asked for anew.
 */
function watchFailures(cache: QueryCache) {
  const failed = new Set<Query>();

  const look = (query: Query) => {
    const { data, status, error, fetchStatus } = query.state;
    const isOffline = fetchStatus === 'paused' && !onlineManager.isOnline();
    if (data !== undefined) failed.delete(query);
    else if (isOffline || (status === 'error' && isNoAnswer(error))) failed.add(query);
    else if (status === 'error') failed.delete(query);
  };

  return {
    subscribe(onChange: () => void) {
      const tell = notifyManager.batchCalls(onChange);
      cache.findAll({ type: 'active' }).forEach(look);
      return cache.subscribe(({ type, query }) => {
        if (type === 'removed' || !query.isActive()) failed.delete(query);
        // Any other event of a query that a page takes up again comes with the old failure.
        else if (type === 'updated' || query.state.fetchStatus === 'paused') look(query);
        tell();
      });
    },
    now: () => [...failed],
  };
}

export function LoadFailedNotice() {
  const queryClient = useQueryClient();
  const [failures] = useState(() => watchFailures(queryClient.getQueryCache()));
  const hasFailed = useSyncExternalStore(
    failures.subscribe,
    () => failures.now().length > 0,
    () => false
  );
  const [isTrying, setIsTrying] = useState(false);
  const place = useRef<HTMLDivElement>(null);
  const isButtonFocused = useRef(false);

  // The button goes with the notice. If it had the focus, that stays in this place: the next Tab
  // goes on from here, not from the top of the document.
  useEffect(() => {
    if (hasFailed || !isButtonFocused.current) return;
    isButtonFocused.current = false;
    if (document.activeElement === document.body) place.current?.focus({ preventScroll: true });
  }, [hasFailed]);

  const tryAgain = async () => {
    if (isTrying) return;
    setIsTrying(true);
    const queries = failures.now();
    await queryClient.refetchQueries({ predicate: (query) => queries.includes(query) });
    setIsTrying(false);
  };

  return (
    <div ref={place} tabIndex={-1} className="focus:outline-none">
      {hasFailed && (
        <div className="mb-6 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-amber-200 bg-amber-50 p-4">
          <p role="alert" className="text-sm text-amber-800">
            Some information could not be loaded. Figures and lists that look empty may not be.
          </p>
          {/* aria-disabled, not disabled: a disabled button loses the focus. */}
          <Button
            variant="secondary"
            size="sm"
            aria-disabled={isTrying}
            onClick={() => void tryAgain()}
            onFocus={() => { isButtonFocused.current = true; }}
            onBlur={() => { isButtonFocused.current = false; }}
          >
            {isTrying ? 'Trying again...' : 'Try again'}
          </Button>
        </div>
      )}
    </div>
  );
}
