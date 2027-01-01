// frontend/components/ui/NotLoaded.tsx

interface NotLoadedProps {
  /** What is missing, as the start of a sentence: "Your products". */
  what: string;
  onRetry: () => void;
}

/** In place of what a failed request would have brought: that is neither 0 nor "none yet". */
export function NotLoaded({ what, onRetry }: NotLoadedProps) {
  return (
    <p role="alert" className="py-6 text-center text-sm text-gray-700">
      {what} could not be loaded.{' '}
      <button type="button" onClick={onRetry} className="font-medium text-blue-600 hover:text-blue-700">
        Try again
      </button>
    </p>
  );
}
