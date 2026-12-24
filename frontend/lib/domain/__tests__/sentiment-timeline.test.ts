// frontend/lib/domain/__tests__/sentiment-timeline.test.ts
//
// BUG-492 follow-up: the sentiment page decides between its charts and its empty state on the
// points the charts can draw, and counts their mentions only. readableTimeline keeps a point
// exactly when parseTimestamp reads its timestamp, which is when the charts' formatLocaleDate
// gives a label.

import { describe, it, expect } from 'vitest';
import { readableTimeline, type TimelinePoint } from '../sentiment-timeline';
import { formatLocaleDate } from '../dates';

interface Point extends TimelinePoint {
  score: number;
}

// The API may send an off-contract timestamp or count, so fixtures type the fields loosely.
interface PointFromApi {
  timestamp: unknown;
  score: number;
  mention_count: unknown;
}

function point(timestamp: unknown, mentionCount: unknown = 1, score = 0.5): Point {
  const fromApi: PointFromApi = { timestamp, score, mention_count: mentionCount };
  return fromApi as Point;
}

const UNREADABLE: ReadonlyArray<readonly [string, unknown]> = [
  ['null', null],
  ['undefined', undefined],
  ['an empty string', ''],
  ['a blank string', '   '],
  ['an unparseable string', 'garbage'],
  ['an out-of-range ISO string', '2026-13-45T99:00:00Z'],
  ['a number', 1765000000],
];

describe('readableTimeline', () => {
  it('keeps every readable point, in order, and totals their mentions', () => {
    const timeline = [
      point('2026-12-08T00:00:00Z', 3),
      point('2026-12-09T00:00:00+00:00', 4),
      point('2026-12-10T00:00:00.123456Z', 5),
    ];

    const { points, totalMentions } = readableTimeline(timeline);

    expect(points).toEqual(timeline);
    expect(points[0]).toBe(timeline[0]);
    expect(totalMentions).toBe(12);
  });

  it.each(UNREADABLE)('leaves out a point whose timestamp is %s, and its mentions', (_label, timestamp) => {
    const readable = point('2026-12-10T00:00:00Z', 5);

    const { points, totalMentions } = readableTimeline([point(timestamp, 40), readable]);

    expect(points).toEqual([readable]);
    expect(totalMentions).toBe(5);
  });

  it('gives no points and no mentions when every timestamp is unreadable', () => {
    const { points, totalMentions } = readableTimeline(UNREADABLE.map(([, timestamp]) => point(timestamp, 7)));

    expect(points).toEqual([]);
    expect(totalMentions).toBe(0);
  });

  it.each([
    ['undefined', undefined],
    ['null', null],
    ['an empty timeline', []],
  ])('gives no points and no mentions for %s', (_label, timeline) => {
    expect(readableTimeline<Point>(timeline)).toEqual({ points: [], totalMentions: 0 });
  });

  it('keeps exactly the points the charts can label', () => {
    const timeline = [...UNREADABLE.map(([, timestamp]) => point(timestamp)), point('2026-12-10T00:00:00Z')];
    const labelled = timeline.filter(
      (p) => formatLocaleDate(p.timestamp, null, 'en-US', { month: 'short', day: 'numeric' }) !== null
    );

    expect(readableTimeline(timeline).points).toEqual(labelled);
  });

  it.each([
    ['a numeric string', '4', 9],
    ['null', null, 5],
    ['NaN', Number.NaN, 5],
    ['Infinity', Number.POSITIVE_INFINITY, 5],
    ['a non-numeric string', 'many', 5],
  ])('counts a mention_count of %s as a number, or 0', (_label, mentionCount, expected) => {
    const timeline = [point('2026-12-09T00:00:00Z', mentionCount), point('2026-12-10T00:00:00Z', 5)];

    expect(readableTimeline(timeline).totalMentions).toBe(expected);
  });
});
