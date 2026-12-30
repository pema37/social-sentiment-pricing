'use client';

import { useMemo } from 'react';
import { PieChart, Pie, Cell, Tooltip, ResponsiveContainer } from 'recharts';
import { useSentimentSummary } from '@/lib/hooks';
import { SENTIMENT_NAMES, sentimentShares, type SentimentShare } from '@/lib/domain/sentiment';

const PIE_COLORS = {
  positive: '#10b981',
  neutral: '#6b7280',
  negative: '#ef4444',
};

function countAndPercent({ count, percent }: SentimentShare): string {
  return `${count} (${percent}%)`;
}

interface SentimentBreakdownProps {
  productId: string;
}

export function SentimentBreakdown({ productId }: SentimentBreakdownProps) {
  const { data: summary, isPending } = useSentimentSummary(productId);
  const shares = useMemo(() => sentimentShares(summary), [summary]);

  if (isPending) {
    return (
      <div className="flex items-center justify-center h-48">
        <div className="animate-spin rounded-full h-6 w-6 border-b-2 border-blue-600" />
      </div>
    );
  }

  // null is an answer (no analysis yet), undefined is none: the request failed.
  if (summary === undefined) {
    return (
      <div role="alert" className="flex items-center justify-center h-48 text-red-500 text-sm">
        The sentiment breakdown could not be loaded. Reload the page to try again.
      </div>
    );
  }

  if (shares.length === 0) {
    return (
      <div className="flex items-center justify-center h-48 text-gray-400 text-sm">
        No data available
      </div>
    );
  }

  return (
    <div className="flex items-center gap-6">
      <div className="w-44 h-44">
        <ResponsiveContainer width="100%" height="100%">
          <PieChart>
            <Pie
              data={shares}
              cx="50%"
              cy="50%"
              innerRadius={40}
              outerRadius={65}
              paddingAngle={2}
              dataKey="count"
            >
              {shares.map((share) => (
                <Cell key={share.kind} fill={PIE_COLORS[share.kind]} />
              ))}
            </Pie>
            <Tooltip formatter={(_count, _name, slice) => [countAndPercent(slice.payload), 'Mentions']} />
          </PieChart>
        </ResponsiveContainer>
      </div>
      <div className="flex flex-col gap-3">
        {shares.map((share) => (
          <div key={share.kind} className="flex items-center gap-2">
            <div
              className="w-3 h-3 rounded-full"
              style={{ backgroundColor: PIE_COLORS[share.kind] }}
            />
            <span className="text-sm text-gray-600 w-16">{SENTIMENT_NAMES[share.kind]}</span>
            <span className="text-sm font-medium">{countAndPercent(share)}</span>
          </div>
        ))}
      </div>
    </div>
  );
}
