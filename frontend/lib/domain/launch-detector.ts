// frontend/lib/domain/launch-detector.ts

/**
 * Pure rules of the dashboard Launch Detector page (app/(dashboard)/competitors/launches).
 *
 * The form is checked here before anything is sent: the route refuses a name longer than
 * LAUNCH_NAME_MAX_LENGTH characters (422) and a screenshot that is not an image or is larger
 * than LAUNCH_IMAGE_MAX_BYTES (400). The image texts are the route's own (backend
 * core/uploads.py), so the page says the same thing whichever side catches the problem.
 *
 * BUG-545 (2026-12-23): the analysis reads real posts (LAUNCH_SOURCES_NOTE). Until then it read
 * posts made up from the competitor's name, whatever the merchant asked for; they are for
 * "Simulate Launch" only now, and the pages label such a run (LAUNCH_SAMPLE_DATA_NOTE).
 */

import { LAUNCH_IMAGE_MAX_BYTES, LAUNCH_NAME_MAX_LENGTH } from '@/lib/api/launch';

/** What the merchant fills in before a run. */
export interface LaunchForm {
  competitor: string;
  yourProduct: string;
  image?: Blob | null;
}

export const LAUNCH_IMAGE_TOO_LARGE = 'Image too large. Maximum size is 10MB.';
export const LAUNCH_NOT_AN_IMAGE = 'File must be an image (PNG, JPEG, or WebP)';
export const LAUNCH_COMPETITOR_TOO_LONG = `The competitor name is too long (at most ${LAUNCH_NAME_MAX_LENGTH} characters).`;
export const LAUNCH_PRODUCT_TOO_LONG = `The product name is too long (at most ${LAUNCH_NAME_MAX_LENGTH} characters).`;

/** Shown when the server ends the stream without saying the analysis is done. */
export const LAUNCH_ENDED_EARLY = 'The analysis stopped before it finished. Please try again.';
/** Shown when a run fails without a text of its own. */
export const LAUNCH_NOT_RUN = 'The analysis could not be run. Please try again.';

/** What a run reads. The numbers are the backend's (services/ai_trend_analysis/launch_signals.py). */
export const LAUNCH_SOURCES_TITLE = 'What is analysed';
export const LAUNCH_SOURCES_NOTE =
  'The newest public Reddit posts of the last 30 days that name the competitor (20 at most), and ' +
  'the screenshot if you add one. Small shops are seldom named there: finding no post does not mean ' +
  'that nothing was launched.';

/** The checkbox of a simulated run, and the disclosure shown with its results. */
export const LAUNCH_SIMULATE_LABEL = 'Simulate Launch (made-up example posts)';
export const LAUNCH_SAMPLE_DATA_TITLE = 'Sample data';
export const LAUNCH_SAMPLE_DATA_NOTE =
  'This is a simulated run: the posts analysed are made-up examples that announce a launch. They are ' +
  'not collected from your competitors, so the findings and the threat level are a demonstration, ' +
  'not intelligence about your market. A screenshot you add is analysed as given.';

/** What stands in front of the threat level. */
export function launchThreatLabel(run: { isSimulated: boolean; isUnconfirmed: boolean }): string {
  const remarks = [run.isSimulated && 'sample data', run.isUnconfirmed && 'launch not confirmed'].filter(Boolean);
  return remarks.length > 0 ? `Threat Level (${remarks.join(', ')}): ` : 'Threat Level: ';
}

/** The length the route counts: characters (code points), not UTF-16 units. */
function characters(text: string): number {
  return Array.from(text).length;
}

/** Both names are chosen. */
export function isLaunchFormComplete(form: LaunchForm): boolean {
  return form.competitor.trim() !== '' && form.yourProduct.trim() !== '';
}

/**
 * Why the route would refuse this form, or null when it would take it. An incomplete form is
 * not an error here (the run button stays disabled): see isLaunchFormComplete.
 */
export function launchFormError(form: LaunchForm): string | null {
  if (characters(form.competitor) > LAUNCH_NAME_MAX_LENGTH) return LAUNCH_COMPETITOR_TOO_LONG;
  if (characters(form.yourProduct) > LAUNCH_NAME_MAX_LENGTH) return LAUNCH_PRODUCT_TOO_LONG;
  const image = form.image;
  if (image) {
    // No GIF (BUG-720). Which other image types are taken is the route's to say, with this same
    // text (core/uploads.py).
    const type = image.type.toLowerCase();
    if (!type.startsWith('image/') || type === 'image/gif') return LAUNCH_NOT_AN_IMAGE;
    if (image.size > LAUNCH_IMAGE_MAX_BYTES) return LAUNCH_IMAGE_TOO_LARGE;
  }
  return null;
}
