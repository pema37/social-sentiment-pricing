// frontend/lib/domain/recommendation-run.ts

/**
 * What a merchant reads after "Generate Recommendations", and when the page then looks for the
 * recommendations of a run in the background (BUG-1041, 2026-12-29). Pure functions.
 */

import type { GenerationResult } from '@/types';

export interface RunMessage {
  kind: 'success' | 'info';
  title: string;
  description?: string;
}

export function runMessage(result: GenerationResult): RunMessage {
  if (result.queued) {
    const products = result.products_queued === 1 ? '1 product is' : `${result.products_queued} products are`;
    return {
      kind: 'info',
      title: `${products} being worked on in the background`,
      description: 'New recommendations appear on this page as they are ready. You can leave it meanwhile.',
    };
  }
  const { products_checked, recommendations_created: created, recommendations_applied: applied = 0 } = result;
  if (created > 0) {
    return {
      kind: 'success',
      title: `Generated ${created} recommendation${created > 1 ? 's' : ''} from ${products_checked} products`,
      description:
        applied > 0 ? `${applied} ${applied > 1 ? 'prices were' : 'price was'} changed automatically.` : undefined,
    };
  }
  return {
    kind: 'info',
    title: `Checked ${products_checked} products. No new recommendations needed.`,
    description: 'Products may already be optimally priced or no rules matched.',
  };
}

/**
 * The seconds before each reload while a run may go on in the background. Nothing tells the page when
 * it ends: a minute for a few products, hours for thousands. So the pauses grow, for about an hour.
 */
const RELOAD_PAUSES = [15, 30, 60, 120, 240, 480, 900, 1800];

/** How long to wait before the next reload, in milliseconds, after so many; null: no more of them. */
export function pauseBeforeReload(reloads: number): number | null {
  const seconds = RELOAD_PAUSES[reloads];
  return seconds === undefined ? null : seconds * 1000;
}
