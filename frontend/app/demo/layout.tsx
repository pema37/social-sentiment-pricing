import type { Metadata } from 'next';
import { DemoEmbeddedGate } from './embedded-gate';

export const metadata: Metadata = {
  title: 'ActualPrice Demo - AI-Powered Dynamic Pricing | Gemini API Developer Competition',
  description: "Experience ActualPrice: it reads social sentiment with AI, checks your competitors' prices once a day, and recommends prices. Built with Google Gemini.",
  keywords: ['AI pricing', 'dynamic pricing', 'e-commerce', 'sentiment analysis', 'Google Gemini', 'ActualPrice'],
  openGraph: {
    title: 'ActualPrice - AI-Powered Dynamic Pricing',
    description: 'AI-powered pricing that watches social sentiment and recommends prices that you approve or have applied for you.',
    type: 'website',
  },
};

export default function DemoLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <div className="min-h-screen">
      <DemoEmbeddedGate>{children}</DemoEmbeddedGate>
    </div>
  );
}

