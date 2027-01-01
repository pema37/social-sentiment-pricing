// frontend/components/ui/NotUpdated.tsx

interface NotUpdatedProps {
  onRetry: () => void;
}

/** One line above what a page goes on showing after a reload that failed. */
export function NotUpdated({ onRetry }: NotUpdatedProps) {
  return (
    <p role="alert" className="text-sm text-gray-700">
      Could not be updated, what you see may be old.{' '}
      <button type="button" onClick={onRetry} className="font-medium text-blue-600 hover:text-blue-700">
        Try again
      </button>
    </p>
  );
}
