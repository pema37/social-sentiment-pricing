// frontend/types/__tests__/api-contracts.test.ts

/**
 * Compile-time contracts between the hand-written API types and the backend.
 *
 * types/api-generated.ts is generated from the backend's openapi.json. The hand-written types
 * in types/*.ts are what the app uses, and nothing tied them to it: BUG-391 was a `pages`
 * field the API never sends, and reverting `total_pages` to `pages` kept tsc and every test
 * green. These assertions are type-checked by `tsc --noEmit` (tsconfig includes **\/*.ts),
 * so a hand-written type that drifts from the backend schema fails the type check. Under
 * vitest the expectTypeOf calls are no-ops.
 */

import { describe, it, expectTypeOf } from 'vitest';
import type { components, operations, paths } from '@/types/api-generated';
import type {
  AlertFilterParams,
  PaginatedAlerts,
  PaginatedCompetitorProducts,
  PaginatedCompetitors,
  PaginatedMentions,
  PaginatedPricingRules,
  PaginatedProducts,
  PaginatedRecommendations,
  PaginatedResponse,
  SentimentAnalyzer,
  SentimentSummary,
  ShopifyBillingStatusResponse,
  SocialMention,
  Subscription,
  SyncLogsResponse,
} from '@/types';
import type { useRealtimePrices, useRealtimeSentiment } from '@/lib/ws/hooks';

/** The JSON body of the 200 answer to GET `P`, as the backend declares it. */
type GetOk<P extends keyof paths> = paths[P] extends {
  get: { responses: { 200: { content: { 'application/json': infer Body } } } };
}
  ? Body
  : never;

/** A paginated answer without its items: the paging fields and their types. */
type PageFields<T> = Omit<T, 'items'>;

describe('paginated types match the backend PaginatedResponse (schemas/common.py)', () => {
  it('PaginatedResponse<T> has the backend fields', () => {
    type Backend = components['schemas']['PaginatedResponse_PricingRuleResponse_'];
    expectTypeOf<keyof PaginatedResponse<unknown>>().toEqualTypeOf<keyof Backend>();
    expectTypeOf<PageFields<PaginatedResponse<unknown>>>().toEqualTypeOf<PageFields<Backend>>();
  });

  it('PaginatedAlerts is the answer of GET /api/v1/alerts/', () => {
    type Backend = GetOk<'/api/v1/alerts/'>;
    expectTypeOf<keyof PaginatedAlerts>().toEqualTypeOf<keyof Backend>();
    expectTypeOf<PageFields<PaginatedAlerts>>().toEqualTypeOf<PageFields<Backend>>();
  });

  it('PaginatedCompetitors is the answer of GET /api/v1/competitors/', () => {
    type Backend = GetOk<'/api/v1/competitors/'>;
    expectTypeOf<keyof PaginatedCompetitors>().toEqualTypeOf<keyof Backend>();
    expectTypeOf<PageFields<PaginatedCompetitors>>().toEqualTypeOf<PageFields<Backend>>();
  });

  it('PaginatedCompetitorProducts is the answer of GET /api/v1/competitors/products/', () => {
    type Backend = GetOk<'/api/v1/competitors/products/'>;
    expectTypeOf<keyof PaginatedCompetitorProducts>().toEqualTypeOf<keyof Backend>();
    expectTypeOf<PageFields<PaginatedCompetitorProducts>>().toEqualTypeOf<PageFields<Backend>>();
  });

  it('SyncLogsResponse is the answer of GET /api/v1/integrations/{integration_id}/sync/logs', () => {
    type Backend = GetOk<'/api/v1/integrations/{integration_id}/sync/logs'>;
    expectTypeOf<keyof SyncLogsResponse>().toEqualTypeOf<keyof Backend>();
    expectTypeOf<PageFields<SyncLogsResponse>>().toEqualTypeOf<PageFields<Backend>>();
  });

  it('PaginatedMentions is the answer of GET /api/v1/sentiment/mentions/{product_id}', () => {
    type Backend = GetOk<'/api/v1/sentiment/mentions/{product_id}'>;
    expectTypeOf<keyof PaginatedMentions>().toEqualTypeOf<keyof Backend>();
    expectTypeOf<PageFields<PaginatedMentions>>().toEqualTypeOf<PageFields<Backend>>();
  });

  it('PaginatedProducts is the answer of GET /api/v1/products', () => {
    type Backend = GetOk<'/api/v1/products'>;
    expectTypeOf<keyof PaginatedProducts>().toEqualTypeOf<keyof Backend>();
    expectTypeOf<PageFields<PaginatedProducts>>().toEqualTypeOf<PageFields<Backend>>();
  });

  it('PaginatedPricingRules is the answer of GET /api/v1/pricing/rules', () => {
    type Backend = GetOk<'/api/v1/pricing/rules'>;
    expectTypeOf<keyof PaginatedPricingRules>().toEqualTypeOf<keyof Backend>();
    expectTypeOf<PageFields<PaginatedPricingRules>>().toEqualTypeOf<PageFields<Backend>>();
  });

  it('PaginatedRecommendations is the answer of GET /api/v1/pricing/recommendations', () => {
    type Backend = GetOk<'/api/v1/pricing/recommendations'>;
    expectTypeOf<keyof PaginatedRecommendations>().toEqualTypeOf<keyof Backend>();
    expectTypeOf<PageFields<PaginatedRecommendations>>().toEqualTypeOf<PageFields<Backend>>();
  });
});

describe('the billing status says where the plan is paid as the backend does (BUG-980)', () => {
  it('in the answer of GET /api/v1/integrations/shopify/billing/status', () => {
    type Backend = GetOk<'/api/v1/integrations/shopify/billing/status'>;
    type WhereThePlanIsPaid = 'plan_paid_in' | 'paying_store' | 'account_tier';
    expectTypeOf<Pick<ShopifyBillingStatusResponse, WhereThePlanIsPaid>>().toEqualTypeOf<
      Pick<Backend, WhereThePlanIsPaid>
    >();
  });
});

describe('the subscription says who bills the plan as the backend does (BUG-1114)', () => {
  it('in the answer of GET /api/v1/payments/subscription', () => {
    type Backend = GetOk<'/api/v1/payments/subscription'>;
    type WhoBillsThePlan = 'billed_through' | 'on_hold_tier';
    expectTypeOf<Pick<Subscription, WhoBillsThePlan>>().toEqualTypeOf<Pick<Backend, WhoBillsThePlan>>();
  });
});

describe('the sentiment types match the backend schemas (schemas/sentiment.py)', () => {
  it('SocialMention names what the API sends, and no sentiment (BUG-1121)', () => {
    type Backend = components['schemas']['SocialMentionResponse'];
    expectTypeOf<keyof SocialMention>().toEqualTypeOf<keyof Backend>();
    // The generated schema calls the fields that can be null optional; the backend always sends them.
    expectTypeOf<SocialMention>().toEqualTypeOf<Required<Backend>>();
  });

  it('SentimentSummary is the answer of GET /api/v1/sentiment/product/{product_id}/summary', () => {
    expectTypeOf<SentimentSummary>().toEqualTypeOf<GetOk<'/api/v1/sentiment/product/{product_id}/summary'>>();
  });
});

describe('request parameters match what the backend reads', () => {
  it('AlertFilterParams names only query parameters of GET /api/v1/alerts/', () => {
    // FastAPI drops query parameters it does not declare: skip/limit were silently ignored.
    type ListAlertsQuery = NonNullable<operations['list_alerts_api_v1_alerts__get']['parameters']['query']>;
    expectTypeOf<Exclude<keyof AlertFilterParams, keyof ListAlertsQuery>>().toEqualTypeOf<never>();
  });
});

describe('analyzed_by names every analyzer the backend reports', () => {
  // api/v1/routes/sentiment/analysis.py reports "gemini" or "openai" when an AI model scored
  // the text (the hybrid analyzer falls back from Gemini to OpenAI), "vader" otherwise.
  type Reported = 'vader' | 'gemini' | 'openai';

  it('in the analyze answers', () => {
    expectTypeOf<Reported>().toExtend<SentimentAnalyzer>();
  });

  it('in the sentiment_update WebSocket events', () => {
    type Options = Parameters<typeof useRealtimeSentiment>[0];
    type SentimentUpdate = Parameters<NonNullable<Options['onSentimentUpdate']>>[0];
    expectTypeOf<Reported>().toExtend<NonNullable<SentimentUpdate['data']['analyzed_by']>>();
  });
});

describe('price_update WebSocket events carry the payload the backend sends', () => {
  // backend services/pricing/price_events.py emit_price_changed builds `data`, and
  // core/websocket.py broadcast_price_update sends {type: 'price_update', product_id, data}.
  // previous_price is null when there was no old price; change_percent is null when the old
  // price is missing or 0; recommendation_id is null for changes that applied none.
  type BackendPriceUpdateData = {
    current_price: number;
    previous_price: number | null;
    change_percent: number | null;
    recommendation_id: string | null;
  };

  type Options = NonNullable<Parameters<typeof useRealtimePrices>[0]>;
  type PriceUpdate = Parameters<NonNullable<Options['onPriceUpdate']>>[0];

  it('in onPriceUpdate', () => {
    expectTypeOf<PriceUpdate['type']>().toEqualTypeOf<'price_update'>();
    expectTypeOf<PriceUpdate['product_id']>().toEqualTypeOf<string>();
    expectTypeOf<PriceUpdate['data']>().toEqualTypeOf<BackendPriceUpdateData>();
  });

  it('in latestUpdate', () => {
    type Latest = NonNullable<ReturnType<typeof useRealtimePrices>['latestUpdate']>;
    expectTypeOf<Latest>().toEqualTypeOf<PriceUpdate>();
  });
});
