// frontend/components/features/__tests__/gemini-copy.test.tsx
//
// BUG-504: these screens said "Gemini 2.0 Flash" (or "Gemini 2.0"), a model Google shut down on
// 2026-06-01; the backend calls gemini-3.6-flash. They now name the model family without a
// version, "Gemini", so the copy stays true when the backend model changes again.

import { describe, it, expect, vi } from 'vitest';
import { render } from '@testing-library/react';
import type { ReactElement, ReactNode } from 'react';
import type { AIInsight } from '@/types/trend-analysis';

vi.mock('@/lib/hooks', () => ({
  useProducts: () => ({ data: { items: [{ id: 'p1', name: 'Product 1' }] }, isLoading: false }),
  useAnalyzeSentiment: () => ({
    mutateAsync: vi.fn(),
    reset: vi.fn(),
    isError: false,
    isSuccess: false,
    isPending: false,
    data: undefined,
    error: null,
  }),
}));

vi.mock('next/link', () => ({
  default: function MockLink({ href, children }: { href: string; children: ReactNode }) {
    return <a href={href}>{children}</a>;
  },
}));

import { AnalyzeModal } from '@/components/features/sentiment/analyze-modal';
import { TrendAnalysisCard } from '@/components/features/trends/TrendAnalysisCard';
import { AIInsightPanel } from '@/components/features/trends/AIInsightPanel';
import { AIAnalysisCard } from '@/components/features/competitors/AIAnalysisCard';
import { AIFeaturesCard } from '@/components/features/dashboard/AIFeaturesCard';

const INSIGHT: AIInsight = {
  title: 'Mugs are trending',
  summary: 'Mentions doubled this week.',
  detailed_analysis: 'More people talk about mugs.',
  key_factors: [],
  data_points_analyzed: 1200,
  generated_at: '2026-12-10T12:00:00Z',
  model_used: 'gemini',
};

/** Every text node of the rendered view, trimmed, without empty ones. */
function texts(container: HTMLElement): string[] {
  const walker = document.createTreeWalker(container, NodeFilter.SHOW_TEXT);
  const found: string[] = [];
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    const text = node.textContent?.trim();
    if (text) found.push(text);
  }
  return found;
}

const SCREENS: ReadonlyArray<readonly [string, () => ReactElement, readonly string[]]> = [
  [
    'AnalyzeModal (AI toggle)',
    () => <AnalyzeModal isOpen onClose={() => {}} defaultProductId="p1" />,
    ['Gemini for more accurate results'],
  ],
  [
    // The line sits under "Run AI Analysis", shown before any analysis has run.
    'TrendAnalysisCard (before a run)',
    () => <TrendAnalysisCard onRunAnalysis={() => {}} />,
    ['Analysis uses Gemini for fast, accurate insights'],
  ],
  ['AIInsightPanel (badge)', () => <AIInsightPanel insight={INSIGHT} />, ['Gemini']],
  [
    'AIAnalysisCard (header)',
    () => <AIAnalysisCard competitorId="c-1" competitorName="Acme" />,
    ['Powered by Gemini'],
  ],
  [
    'AIFeaturesCard (badge and footer)',
    () => <AIFeaturesCard />,
    ['Gemini', 'Powered by Google Gemini • All features work with or without AI'],
  ],
];

describe('Gemini copy without a model version (BUG-504)', () => {
  it.each(SCREENS)('%s names Gemini without a version', (_label, view, expected) => {
    render(view());

    // The whole document: the modal may render outside the test's container.
    const shown = texts(document.body);
    for (const text of expected) {
      expect(shown).toContain(text);
    }
    expect(document.body.textContent).not.toMatch(/Gemini\s*\d|Flash/);
  });
});
