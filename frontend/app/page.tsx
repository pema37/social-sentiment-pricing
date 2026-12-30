// Root Page
// Shopify's install request goes to the backend; the app inside the admin to its dashboard;
// everyone else to login (design R9 4.3; the rules are in lib/domain/embedded.ts).

import { redirect } from 'next/navigation';
import {
  embeddedEntryPath,
  isShopifyInstallRequest,
  searchParamsFromPage,
  shopifyInstallUrl,
  type PageSearchParams,
} from '@/lib/domain/embedded';

export default async function Home({
  searchParams,
}: {
  searchParams: Promise<PageSearchParams>;
}) {
  const params = searchParamsFromPage(await searchParams);

  // Inside the admin's frame (embedded=1 and a shop): the dashboard, never the install route.
  const embeddedPath = embeddedEntryPath(params);
  if (embeddedPath) {
    redirect(embeddedPath);
  }

  // Shopify's top-level install request: to the backend's install route with every
  // parameter, which checks the signature over the whole query. (The middleware forwards
  // it first, with the raw query; this covers a request that reaches the page.)
  if (isShopifyInstallRequest(params)) {
    const target = shopifyInstallUrl(process.env.NEXT_PUBLIC_API_URL, params.toString());
    if (!target) {
      throw new Error('NEXT_PUBLIC_API_URL environment variable is not set, or not an http(s) address');
    }
    redirect(target);
  }

  // Normal flow: go to login
  redirect('/login');
}
