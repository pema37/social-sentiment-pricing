// frontend/components/features/alerts/AlertsPager.tsx

'use client';

interface AlertsPagerProps {
  /** The page shown, from 0. */
  page: number;
  pageSize: number;
  /** The page count of the answer for the page shown; 0 while there is none. */
  totalPages: number;
  /** How many alerts the list holds; undefined while the answer for the page is not there. */
  total: number | undefined;
  onPrevious: () => void;
  onNext: () => void;
}

/**
 * The alerts inbox's pager. Shown when there is more than one page, and also past the first
 * page while its answer loads, so Previous stays reachable.
 */
export function AlertsPager({ page, pageSize, totalPages, total, onPrevious, onNext }: AlertsPagerProps) {
  if (!(totalPages > 1 || page > 0)) {
    return null;
  }

  return (
    <div className="flex items-center justify-between mt-4">
      <p className="text-sm text-gray-600">
        {total !== undefined
          ? `Showing ${page * pageSize + 1} to ${Math.min((page + 1) * pageSize, total)} of ${total}`
          : `Page ${page + 1}`}
      </p>
      <div className="flex gap-2">
        <button
          onClick={onPrevious}
          disabled={page === 0}
          className="px-3 py-1.5 text-sm border border-gray-300 rounded-md hover:bg-gray-50 disabled:opacity-50 disabled:cursor-not-allowed"
        >
          Previous
        </button>
        <button
          onClick={onNext}
          disabled={page >= totalPages - 1}
          className="px-3 py-1.5 text-sm border border-gray-300 rounded-md hover:bg-gray-50 disabled:opacity-50 disabled:cursor-not-allowed"
        >
          Next
        </button>
      </div>
    </div>
  );
}
