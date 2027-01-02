// frontend/components/features/__tests__/prices-in-their-currency.test.tsx
//
// BUG-687 (2026-12-31): every price of the merchant's own products was shown in dollars, whatever their
// store sells in. Each screen gets prices in euros here, and must not show a "$".

import type { ReactElement } from 'react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

const mockApi = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), put: vi.fn(), patch: vi.fn(), delete: vi.fn() }));

vi.mock('@/lib/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api/client')>()),
  api: mockApi,
}));
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), back: vi.fn(), replace: vi.fn() }),
  useParams: () => ({ id: 'x-1' }),
  usePathname: () => '/',
  useSearchParams: () => new URLSearchParams(),
}));

import AuditPage from '@/app/(dashboard)/analytics/audit/page';
import DashboardPage from '@/app/(dashboard)/dashboard/page';
import IntegrationPage from '@/app/(dashboard)/integrations/[id]/page';
import RecommendationPage from '@/app/(dashboard)/pricing/recommendations/[id]/page';
import RulesPage from '@/app/(dashboard)/pricing/rules/page';
import ProductPage from '@/app/(dashboard)/products/[id]/page';
import NewProductPage from '@/app/(dashboard)/products/new/page';
import { AlertConfigurationForm } from '@/components/features/alerts/AlertConfigurationForm';
import { AutoLinkModal } from '@/components/features/competitors/AutoLinkModal';
import { LinkProductForm } from '@/components/features/competitors/LinkProductForm';
import { DiagnosticPanel } from '@/components/features/integrations/diagnostic-panel';
import { IntegrationCard } from '@/components/features/integrations/IntegrationCard';
import { OutcomeDashboard } from '@/components/features/intelligence/OutcomeDashboard';
import { apiRecommendation } from '@/components/features/pricing/__tests__/recommendation-api';
import { RecommendationCard } from '@/components/features/pricing/RecommendationCard';
import { ImportCSVModal } from '@/components/features/products/ImportCSVModal';
import { PriceSuggestionModal } from '@/components/features/products/PriceSuggestionModal';
import { ProductCard } from '@/components/features/products/ProductCard';
import { ProductForm } from '@/components/features/products/ProductForm';
import { ProductRow } from '@/components/features/products/ProductRow';
import { OpportunityCard } from '@/components/features/trends/OpportunityCard';
import { fakePricingRule, fakeProduct } from '@/lib/testing';
import type { Product } from '@/types';
import type { MatchedProduct } from '@/types/competitor-matching';
import type { Integration } from '@/types/integration';
import type { PricingOpportunity } from '@/types/trend-analysis';

const PRODUCT = fakeProduct({
  id: 'x-1', base_price: 1299.5, current_price: 1234.5, min_price: 1000, max_price: 1500, keywords: [], currency: 'EUR',
}) as unknown as Product;
const STORE: Integration = {
  id: 'x-1', user_id: 'u-1', platform: 'shopify', store_url: 'demo.myshopify.com', store_name: 'Demo', status: 'active',
  error_message: null, scopes: [], last_sync_at: null, sync_status: 'idle', products_synced: 1, settings: {}, currency: 'EUR',
  created_at: '2026-12-01T10:00:00Z', updated_at: '2026-12-01T10:00:00Z',
};
const RECOMMENDATION = apiRecommendation({
  id: 'x-1', product_id: 'x-1', current_price: '1234.50', recommended_price: '1190.00', currency: 'EUR',
  factors: { currency: 'EUR', match_details: { rule_type: 'competitor_fallback', competitor_price: 1180 } },
});
const OPPORTUNITY = {
  opportunity_type: 'price_decrease', product_id: 'x-1', product_name: 'Mug', current_price: '1234.50', suggested_price: '1190.00',
  currency: 'EUR', expected_impact: '+2% sales', confidence: 'high', confidence_score: 0.9, reasoning: 'Rivals are cheaper.',
  valid_until: '2099-01-01T00:00:00Z', triggers: [],
} as PricingOpportunity;
const FOUND = {
  title: 'Their mug', url: 'https://rival.example/mug', price: '1180.00', currency: 'EUR', merchant: 'Rival', merchant_domain: 'rival.example',
  image_url: null, rating: null, reviews_count: null, confidence_score: 0.9, confidence_percent: 90, source: 'serpapi_google_shopping', in_stock: true,
} as MatchedProduct;

const pageOf = (...items: unknown[]) => ({ items, total: items.length, page: 1, page_size: 100, total_pages: 1 });
const SKU = {
  product_id: 'x-1', product_name: 'Mug', sku: 'MUG', category: null, current_price: '1234.50', currency: 'GBP', current_competitor_avg: '1180.00',
  current_gap_percent: '4.6', competitor_count: 1, competitor_names: ['Rival'], days_overpriced: 60, avg_overpriced_gap_percent: '4.6',
  estimated_lost_revenue: '3456.00', days_underpriced: 0, avg_underpriced_gap_percent: null, estimated_missed_margin: '0', days_aligned: 30,
  total_estimated_impact: '3456.00', daily_gaps: [],
};
const AUDIT = {
  id: 'a-1', user_id: 'u-1', created_at: '2026-12-10T12:00:00Z', methodology: '', sku_results: [SKU],
  summary: {
    total_products_analyzed: 4, lookback_days: 90, analysis_period_start: '2026-09-11T12:00:00Z', analysis_period_end: '2026-12-10T12:00:00Z',
    assumed_daily_units: 5, currency: 'EUR', products_in_other_currencies: 1, total_estimated_impact: '9876.00', total_lost_revenue: '9000.00',
    total_missed_margin: '876.00', avg_days_overpriced: '12', avg_days_underpriced: '3', avg_overpriced_gap_percent: '4.2', top_loss_products: [],
    monthly_projected_loss: '3292.00', annual_projected_loss: '39504.00',
  },
};
const OUTCOME = {
  id: 'o-1', product_id: 'x-1', price_before: '1234.50', price_after: '1190.00', price_change_percent: '-3.6', currency: 'EUR',
  outcome_score: '0.5', outcome_label: 'positive', original_confidence: '0.8', price_applied_at: '2026-12-01T10:00:00Z',
  measured_at: '2026-12-08T10:00:00Z',
};
const SUMMARY = {
  id: 'x-1', name: 'Mug', current_price: '1234.50', base_price: '1299.50', currency: 'EUR', price_change_percent: -5, sentiment_score: null,
  mention_count_24h: 0, has_pending_recommendation: true, auto_pricing_enabled: false,
};

/** The API: the answer of the first path that the endpoint ends with. */
const ANSWERS: [path: string, answer: unknown][] = [
  ['/x-1/price-suggestion?use_ai=false', {
    product_id: 'x-1', current_price: '1234.50', suggested_price: '1190.00', change_percent: '-3.6', reasoning: 'Rivals are cheaper.',
    confidence: '0.65', factors: { data_source: 'competitor_only', competitor_avg_price: '1180.00' },
  }],
  ['/x-1/price-history', [{ id: 'h-1', product_id: 'x-1', old_price: '1299.50', new_price: '1210.00', change_reason: 'manual', created_at: '2026-12-10T09:30:00Z' }]],
  ['/x-1/sync-status', {
    product_id: 'x-1', product_name: 'Mug', has_links: true, available_integrations: [], links: [{
      link_id: 'l-1', integration_id: 'x-1', platform: 'shopify', store_url: 'demo.myshopify.com', external_product_id: '111', sync_enabled: true,
      last_synced_at: '2026-12-01T10:30:00Z', external_price: 1222, currency: 'EUR',
    }],
  }],
  ['/integrations/x-1/links', { total: 2, links: [{ id: 'l-1', external_product_id: '111', external_price: 1222 }, { id: 'l-2', external_product_id: '112', external_price: 1444 }] }],
  ['/integrations/x-1', STORE],
  ['/integrations/', { integrations: [STORE], total: 1 }],
  ['/diagnostic/integration-health', {
    user_id: 'u-1', issues: [], integrations: [],
    summary: { total_integrations: 1, active_integrations: 1, total_products: 2, total_links: 1, issues_found: 0 },
    products: {
      'x-1': {
        product_name: 'Mug', sku: null, current_price: 1234.5, currency: 'EUR', total_platforms: 1, active_push_targets: 1,
        platforms_linked: [{ platform: 'shopify', external_price: 1222, currency: 'EUR', would_push: true }],
      },
      'x-2': { product_name: 'Cup', sku: null, current_price: null, currency: 'EUR', total_platforms: 0, active_push_targets: 0, platforms_linked: [] },
    },
  }],
  ['/pricing/recommendations/x-1', RECOMMENDATION],
  ['/pricing/recommendations', pageOf(RECOMMENDATION)],
  ['/pricing/rules', pageOf(fakePricingRule({ min_price: '1000.00', max_price: '1500.00' }))],
  ['/analytics/products', [SUMMARY]],
  ['/audit/retrospective/latest', AUDIT],
  ['/outcomes/', pageOf(OUTCOME)],
  ['/products/x-1', PRODUCT],
  ['/products', pageOf(PRODUCT)],
  ['/competitors/', pageOf()],
  ['/alerts/', pageOf()],
];

const show = (element: ReactElement) =>
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{element}</QueryClientProvider>
  );

/** The page's text, once it holds all of `texts`. */
async function textWith(...texts: string[]): Promise<string> {
  await waitFor(() => texts.forEach((text) => expect(document.body.textContent).toContain(text)), { timeout: 10_000 });
  return document.body.textContent ?? '';
}

beforeEach(() => {
  vi.clearAllMocks();
  mockApi.get.mockImplementation(async (endpoint: string) => {
    const found = ANSWERS.find(([path]) => endpoint.endsWith(path));
    if (!found) throw new Error(`no answer for ${endpoint}`);
    return found[1];
  });
});

const nothing = () => undefined;

describe('shows no dollars for a store that sells in euros:', () => {
  it.each<[string, ReactElement, ...string[]]>([
    ["the products list's card", <ProductCard key="1" product={PRODUCT} onPriceSuggestion={nothing} onDelete={nothing} />, '€1,299.50', '€1,234.50'],
    [
      "the products list's row",
      <table key="1"><tbody><ProductRow product={PRODUCT} onPriceSuggestion={nothing} onDelete={nothing} /></tbody></table>,
      '€1,299.50', '€1,234.50',
    ],
    ["the products list's price suggestion", <PriceSuggestionModal key="1" product={PRODUCT} onClose={nothing} />, '€1,234.50', '€1,190.00'],
    [
      "a product's page", <ProductPage key="1" />,
      'Current Price€1,234.50', 'Base Price€1,299.50', '€1,000.00 - €1,500.00', // what it is
      '€1,190.00', 'Average competitor price: €1,180.00', // the suggestion
      '€1,210.00', // its history
      'Price: €1,222.00', // its store
    ],
    ['the form of a product', <ProductForm key="1" product={PRODUCT} />, 'Base Price *€', 'Cost €', 'Min Price €', 'Max Price €'],
    ['the form of a new product', <NewProductPage key="1" />, 'Base Price *€'],
    ['the products to choose for an alert', <AlertConfigurationForm key="1" onSubmit={nothing} onCancel={nothing} />, '€1,234.50'],
    ['the products to link a competitor to', <LinkProductForm key="1" onSubmit={async () => undefined} onCancel={nothing} />, 'Test Product - €1,234.50'],
    [
      'the competitors found',
      <AutoLinkModal key="1" isOpen onClose={nothing} onConfirm={nothing} products={[FOUND]} productName="Mug" />,
      '€1,180.00',
    ],
    ['the card of a recommendation', <RecommendationCard key="1" recommendation={RECOMMENDATION} productName="Mug" />, '€1,234.50', '€1,190.00'],
    ["a recommendation's page", <RecommendationPage key="1" />, '€1,234.50', '€1,190.00', 'Competitor price€1,180.00'],
    ['the rules', <RulesPage key="1" />, 'Floor: €1,000.00', 'Ceiling: €1,500.00'],
    ["a store's card", <IntegrationCard key="1" integration={STORE} />, '€1,222.00 – €1,444.00'],
    ["a store's page", <IntegrationPage key="1" />, '€1,222.00', '€1,444.00'],
    ['the outcomes', <OutcomeDashboard key="1" />, '€1,234.50', '€1,190.00'],
    ['an opportunity', <OpportunityCard key="1" opportunity={OPPORTUNITY} />, '€1,234.50', '€1,190.00'],
    [
      'the dashboard', <DashboardPage key="1" />,
      '€9,876 left on the table', 'Projected €3,292/mo', '€1,234.50-5.0% from base', '€1,234.50€1,190.00',
    ],
  ])('%s', async (_name, element, ...prices) => {
    show(element);
    expect(await textWith(...prices)).not.toContain('$');
  });

  it('the diagnosis of the stores, with "N/A" for a product without a price', async () => {
    show(<DiagnosticPanel />);
    fireEvent.click(screen.getByRole('button', { name: 'Run Diagnostic' }));
    expect(await textWith('€1,234.50', '€1,222.00', '−€12.50', 'N/A')).not.toMatch(/\$|€N/);
  });

  it('the products of a CSV file, once the stores have said their currency', async () => {
    show(<ImportCSVModal isOpen onClose={nothing} onSuccess={nothing} />);
    const file = new File(['name,sku,base_price,cost\nMug,MUG,1299.5,800'], 'mugs.csv');
    fireEvent.change(document.querySelector('input[type="file"]') as HTMLInputElement, { target: { files: [file] } });
    expect(await textWith('€1,299.50', '€800.00')).not.toContain('$');
  });
});

it('the audit adds up the products of one currency, says how many it left out, and lists each in its own', async () => {
  show(<AuditPage />);
  const text = await textWith('€9,876', '€9,000', '€876', '€3,292/mo', '€39,504/yr', 'Products sold in another currency, not counted: 1');
  expect(text).toContain('£1,235');
  expect(text).toContain('£1,180');
  expect(text).not.toContain('$');

  fireEvent.click(screen.getByText('Mug'));
  expect(await textWith('£3,456')).not.toContain('$');
});
