'use client';

// frontend/lib/hooks/use-generate-recommendations.ts
import { useCallback, useEffect, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { toast } from 'sonner';
import { pricingApi } from '@/lib/api';
import { pricingKeys, productKeys } from '@/lib/api/query-keys';
import { pauseBeforeReload, runMessage } from '@/lib/domain/recommendation-run';

/**
 * "Generate Recommendations": asks for them, says what came of it, and loads the recommendations
 * again, and the products, whose price suggestions come from the same run.
 *
 * A long catalogue is worked on in the background (BUG-1041): both are then loaded again a few more
 * times, for as long as the page is open.
 */
export function useGenerateRecommendations() {
  const queryClient = useQueryClient();
  const [isGenerating, setIsGenerating] = useState(false);
  /** Since a run was queued; null: the last one was not. */
  const [reloads, setReloads] = useState<number | null>(null);

  const reload = useCallback(() => {
    void queryClient.invalidateQueries({ queryKey: pricingKeys.recommendations() });
    void queryClient.invalidateQueries({ queryKey: productKeys.all });
  }, [queryClient]);

  useEffect(() => {
    const pause = reloads === null ? null : pauseBeforeReload(reloads);
    if (reloads === null || pause === null) return;
    const timer = setTimeout(() => {
      reload();
      setReloads(reloads + 1);
    }, pause);
    return () => clearTimeout(timer);
  }, [reloads, reload]);

  const generate = useCallback(async () => {
    setIsGenerating(true);
    try {
      const result = await pricingApi.generateRecommendations();
      const { kind, title, description } = runMessage(result);
      toast[kind](title, description ? { description } : undefined);
      setReloads(result.queued ? 0 : null);
      reload();
    } catch (error) {
      console.error('Generate error:', error);
      toast.error('Failed to generate recommendations', {
        description: error instanceof Error ? error.message : 'Please try again',
      });
    } finally {
      setIsGenerating(false);
    }
  }, [reload]);

  return { generate, isGenerating };
}
