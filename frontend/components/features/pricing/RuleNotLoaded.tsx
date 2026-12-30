// frontend/components/features/pricing/RuleNotLoaded.tsx

'use client';

import { Button } from '@/components/ui/Button';
import { Card } from '@/components/ui/Card';

/** In place of the form, when the rule to edit or to copy could not be loaded. */
export function RuleNotLoaded({ onBack }: { onBack: () => void }) {
  return (
    <Card padding="md" className="bg-red-50 border-red-200">
      <h3 className="text-red-800 font-medium mb-2">Error Loading Rule</h3>
      <p className="text-red-600 text-sm mb-4">
        The rule could not be found or there was an error loading it.
      </p>
      <Button variant="secondary" size="sm" onClick={onBack}>
        Return to Rules
      </Button>
    </Card>
  );
}
