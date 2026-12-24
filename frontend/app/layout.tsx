import type { Metadata } from 'next';
import { Providers } from './providers';
import './globals.css';

export const metadata: Metadata = {
  title: 'ActualPrice',
  description: 'AI-powered pricing optimization for e-commerce',
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html lang="en">
      <head>
        <meta
          name="shopify-api-key"
          content={process.env.NEXT_PUBLIC_SHOPIFY_API_KEY || ''}
        />
        {/* App Bridge, for the app inside the Shopify admin (lib/hooks/use-embedded-session.ts).
            An ordinary blocking tag, after the api key it reads and before any other blocking
            script (Next's own async ones come first in the HTML; App Bridge does not count
            them): it refuses to run as async, defer or type="module", and next/script adds its
            scripts as async ones. Without a shop (the standalone pages) it stops with one
            console error and defines nothing; a top-level page whose address names a shop is
            moved into that shop's admin. */}
        {/* eslint-disable-next-line @next/next/no-sync-scripts */}
        <script src="https://cdn.shopify.com/shopifycloud/app-bridge.js" />
      </head>
      <body>
        <Providers>
          {children}
        </Providers>
      </body>
    </html>
  );
}

