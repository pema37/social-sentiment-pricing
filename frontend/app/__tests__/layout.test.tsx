// frontend/app/__tests__/layout.test.tsx
//
// The App Bridge tag in the page's HTML. App Bridge (cdn.shopify.com/shopifycloud/app-bridge.js)
// checks its own <script> tag when it starts and refuses to run ("Do not use async, defer or
// type=module. Aborting.") unless it is an ordinary, blocking one. next/script adds its scripts
// with document.createElement('script'), which are async: with it `window.shopify` never existed,
// and the app inside the Shopify admin could not sign in.

import { describe, it, expect, vi, afterEach } from 'vitest';
import { renderToStaticMarkup } from 'react-dom/server';

vi.mock('../providers', () => ({
  Providers: ({ children }: { children: React.ReactNode }) => <div data-testid="providers">{children}</div>,
}));

import RootLayout from '../layout';

const APP_BRIDGE = 'https://cdn.shopify.com/shopifycloud/app-bridge.js';

function page(): Document {
  const html = renderToStaticMarkup(
    <RootLayout>
      <p>the page</p>
    </RootLayout>
  );
  return new DOMParser().parseFromString(`<!DOCTYPE html>${html}`, 'text/html');
}

describe('RootLayout: how the page loads App Bridge', () => {
  afterEach(() => vi.unstubAllEnvs());

  it('has the tag itself in the head, once', () => {
    const tags = page().head.querySelectorAll(`script[src="${APP_BRIDGE}"]`);
    expect(tags).toHaveLength(1);
  });

  it('is an ordinary blocking script: not async, not deferred, no module', () => {
    const tag = page().querySelector<HTMLScriptElement>(`script[src="${APP_BRIDGE}"]`);
    expect(tag?.getAttributeNames()).toEqual(['src']);
  });

  it('comes before every other script of the layout, and after the api key it reads', () => {
    vi.stubEnv('NEXT_PUBLIC_SHOPIFY_API_KEY', 'client-id');
    const document = page();
    const order = [...document.querySelectorAll('meta[name="shopify-api-key"], script')];

    expect(order[0].getAttribute('content')).toBe('client-id');
    expect(order[1].getAttribute('src')).toBe(APP_BRIDGE);
  });

  it('renders the page inside the providers', () => {
    expect(page().querySelector('[data-testid="providers"]')?.textContent).toBe('the page');
  });
});
