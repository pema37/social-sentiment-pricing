'use client';

import { useCallback } from 'react';
import { skipToken, useQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import {
  runTrendAnalysis,
  analyzeProductOpportunity,
  detectRisks,
  generateInsight,
  getQuickStats,
} from '@/lib/api/trend-analysis';
import { getErrorMessage } from '@/lib/api/errors';
import { trendAnalysisKeys } from '@/lib/api/query-keys';
import { useToast } from '@/lib/hooks/use-toast';
import { useAuthStore } from '@/lib/stores/auth-store';
import type { TrendAnalysisRequest, TrendAnalysisResponse } from '@/types/trend-analysis';

/**
 * The toast of a failed analysis: what failed, and the API's reason. The four analyses count
 * against the account's AI call budget, which answers 429 once it is spent: the reason then
 * says to try again later (2026-12-21). Before, every failure read "Failed to ...", and a spent
 * budget looked like a broken analysis.
 */
function failureToast(title: string, err: unknown): { title: string; message: string } {
  return { title, message: getErrorMessage(err) };
}

export function useQuickStats() {
  return useQuery({
    queryKey: trendAnalysisKeys.quickStats(),
    queryFn: getQuickStats,
    staleTime: 60_000,
    refetchInterval: 60_000,
  });
}

export function useTrendAnalysis(params?: TrendAnalysisRequest) {
  return useQuery({
    queryKey: trendAnalysisKeys.analysis(params as unknown as Record<string, unknown> | undefined),
    queryFn: () => runTrendAnalysis(params),
    staleTime: 5 * 60_000,
    enabled: false,
  });
}

/**
 * The analysis on the page and its setter, as from useState. It is kept for an hour after the merchant
 * leaves the page: "Open Product" leads away from it, and a new run counts against the AI call limit.
 * It is kept under the account's id: a run can end after another account has signed in on the tab.
 */
export function useLastTrendAnalysis() {
  const queryClient = useQueryClient();
  const userId = useAuthStore((state) => state.user?.id) ?? '';
  const { data = null } = useQuery<TrendAnalysisResponse>({
    queryKey: trendAnalysisKeys.lastAnalysis(userId),
    queryFn: skipToken, // only ever set
    staleTime: Infinity,
    gcTime: 60 * 60_000,
  });
  const setAnalysis = useCallback(
    (analysis: TrendAnalysisResponse) => {
      queryClient.setQueryData(trendAnalysisKeys.lastAnalysis(userId), analysis);
    },
    [queryClient, userId]
  );
  return [data, setAnalysis] as const;
}

export function useRunTrendAnalysis() {
  const queryClient = useQueryClient();
  const { success, error } = useToast();

  return useMutation({
    mutationFn: runTrendAnalysis,
    onSuccess: (data, variables) => {
      queryClient.setQueryData(
        trendAnalysisKeys.analysis(variables as unknown as Record<string, unknown>),
        data
      );
      success('AI trend analysis complete');
    },
    onError: (err) => {
      error(failureToast('Failed to run trend analysis', err));
      console.error('Trend analysis error:', err);
    },
  });
}

export function useProductOpportunity(productId: string) {
  return useQuery({
    queryKey: trendAnalysisKeys.opportunity(productId),
    queryFn: () => analyzeProductOpportunity(productId),
    staleTime: 5 * 60_000,
    enabled: false,
  });
}

export function useAnalyzeProductOpportunity() {
  const queryClient = useQueryClient();
  const { success, error } = useToast();

  return useMutation({
    mutationFn: ({
      productId,
      useModel,
    }: {
      productId: string;
      useModel?: 'openai' | 'gemini';
    }) => analyzeProductOpportunity(productId, useModel),
    onSuccess: (data, { productId }) => {
      queryClient.setQueryData(trendAnalysisKeys.opportunity(productId), data);
      success('Product analysis complete');
    },
    onError: (err) => {
      error(failureToast('Failed to analyze product', err));
      console.error('Product opportunity error:', err);
    },
  });
}

export function useRiskDetection() {
  return useQuery({
    queryKey: trendAnalysisKeys.risks(),
    queryFn: () => detectRisks(),
    staleTime: 5 * 60_000,
    enabled: false,
  });
}

export function useDetectRisks() {
  const queryClient = useQueryClient();
  const { success, error } = useToast();

  return useMutation({
    mutationFn: (useModel?: 'openai' | 'gemini') => detectRisks(useModel),
    onSuccess: (data) => {
      queryClient.setQueryData(trendAnalysisKeys.risks(), data);
      success(`Risk detection complete - found ${data.risks.length} risk(s)`);
    },
    onError: (err) => {
      error(failureToast('Failed to detect risks', err));
      console.error('Risk detection error:', err);
    },
  });
}

export function useGenerateInsight() {
  const queryClient = useQueryClient();
  const { success, error } = useToast();

  return useMutation({
    mutationFn: ({
      days,
      useModel,
    }: {
      days?: number;
      useModel?: 'openai' | 'gemini';
    }) => generateInsight(days, useModel),
    onSuccess: (data, { days = 30 }) => {
      queryClient.setQueryData(trendAnalysisKeys.insight(days), data);
      success('Market insight generated');
    },
    onError: (err) => {
      error(failureToast('Failed to generate insight', err));
      console.error('Insight generation error:', err);
    },
  });
}


