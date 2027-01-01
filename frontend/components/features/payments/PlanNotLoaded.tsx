// frontend/components/features/payments/PlanNotLoaded.tsx

/**
 * On the website's plan pages when the merchant's plan could not be read (BUG-1156). The pages took it for
 * Free, and offered a merchant the plan they may already pay for. `id`: for the buttons it explains.
 */
export function PlanNotLoaded({ id, className = '' }: { id: string; className?: string }) {
  return (
    <p
      id={id}
      className={`p-4 bg-yellow-50 border border-yellow-200 rounded-lg text-sm text-yellow-800 ${className}`}
    >
      Your current plan could not be loaded, so no plan can be chosen now.
    </p>
  );
}
