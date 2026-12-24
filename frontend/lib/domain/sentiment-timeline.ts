// frontend/lib/domain/sentiment-timeline.ts
// The sentiment page's view of a trend timeline (BUG-492 follow-up).
//
// SentimentChart and MentionVolumeChart leave out a point whose timestamp is missing or does not
// parse (BUG-492), and draw nothing when no point is left. The page decided between its charts
// and its "No sentiment data yet" empty state on the raw timeline, so a timeline whose every
// timestamp was unreadable showed a blank grid. It now decides on the readable points, the same
// ones the charts draw (parseTimestamp is what the charts' formatLocaleDate checks).

import { parseTimestamp } from './dates';

/** A timeline point as the API sends it; only `timestamp` and `mention_count` are read here. */
export interface TimelinePoint {
  timestamp: string;
  mention_count: number;
}

export interface ReadableTimeline<P extends TimelinePoint> {
  /** The points whose timestamp can be placed on a time axis, in their original order. */
  points: P[];
  /**
   * The mentions of those points. A point whose day cannot be read is not counted: the figure is
   * shown as "Last N days", which such a point cannot be shown to belong to, and so it always
   * equals the total of the Mention Volume bars.
   */
  totalMentions: number;
}

/**
 * The points of a trend timeline the charts can draw, and their mention total. A missing timeline
 * gives no points. A non-finite or non-numeric mention_count counts as 0.
 */
export function readableTimeline<P extends TimelinePoint>(
  timeline: readonly P[] | null | undefined
): ReadableTimeline<P> {
  const points = (timeline ?? []).filter((point) => parseTimestamp(point?.timestamp) !== null);
  const totalMentions = points.reduce((sum, point) => {
    const count = Number(point.mention_count);
    return Number.isFinite(count) ? sum + count : sum;
  }, 0);
  return { points, totalMentions };
}
