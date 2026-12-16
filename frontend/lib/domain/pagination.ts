// frontend/lib/domain/pagination.ts

/**
 * The 0-based page index to show for a list that now has `totalPages` pages.
 *
 * A page past the end (its last items were acknowledged, resolved or deleted while it was
 * shown) moves back to the new last page, or to the first page when nothing is left. A page
 * within the list stays where it is, and so does any page when the count is not a number.
 */
export function clampPageIndex(page: number, totalPages: number): number {
  if (!Number.isFinite(totalPages)) return Math.max(0, page);
  const lastPage = Math.max(0, Math.floor(totalPages) - 1);
  return Math.max(0, Math.min(page, lastPage));
}

/** What to do with the page index shown, once an answer for it is known (pageIndexDecision). */
export type PageIndexDecision =
  | { action: 'keep' }
  | { action: 'move'; page: number }
  | { action: 'confirm' };

/**
 * What to do with the 0-based page index `page` given an answer with `totalPages` pages:
 *   - 'keep': the page is within the list (or the answer has no usable page count);
 *   - 'move' to `page`: a fresh answer (fetched for the page shown) says it is past the end:
 *     the new last page, the first when nothing is left (clampPageIndex);
 *   - 'confirm': only an answer that was not fetched for the page shown (a cached one, which
 *     may be minutes old) says so: ask again, and decide on that answer.
 *
 * FIXED (2026-12-11, FE-V-1): the alerts inbox moved the page on a cached answer too, so an
 * answer from when the list was shorter sent the merchant back to the first page for as long
 * as it stayed in the cache.
 */
export function pageIndexDecision(
  page: number,
  totalPages: number | undefined,
  answerIsFresh: boolean
): PageIndexDecision {
  const clamped = clampPageIndex(page, totalPages ?? Number.NaN);
  if (clamped === page) return { action: 'keep' };
  return answerIsFresh ? { action: 'move', page: clamped } : { action: 'confirm' };
}
