// Sentiment API
import { api, apiClient, ApiError } from './client';
import type {
  AnalyzeRequest,
  AnalyzeResponse,
  PaginatedMentions,
  PaginatedResponse,
  AIStatusResponse,
  SentimentSource,
  SentimentSummary,
} from '@/types';

/**
 * The JSON body of POST /api/v1/sentiment/analyze and POST /api/v1/sentiment/analyze/{product_id}:
 * the backend's SentimentAnalyzeRequest (backend/schemas/sentiment.py), field for field.
 * lib/api/__tests__/sentiment.test.ts checks it against the generated schema
 * (types/api-generated.ts) and checks the bodies sent.
 */
export interface SentimentAnalyzeBody {
  /** The text to analyze. Required: the backend answers 422 for an empty one. */
  text: string;
  /**
   * Where the text came from. The backend defaults it to 'manual' and answers 422 for an
   * analyzer name ('gemini', 'openai', 'vader'); no SentimentSource is one.
   */
  source?: SentimentSource;
  author?: string | null;
  url?: string | null;
}

/** What analyzeOnly takes: the body's text and source, and use_ai (a query parameter). */
export interface AnalyzeOnlyRequest {
  text: string;
  source?: SentimentSource;
  use_ai?: boolean;
}

/**
 * The query of both analyze routes: use_ai=true when asked for, else none (the routes default
 * use_ai to false). Sent through the client's params, which encodes each value.
 */
function analyzeQuery(useAi: boolean | undefined): { use_ai: true } | undefined {
  return useAi ? { use_ai: true } : undefined;
}

export const sentimentApi = {
  // Analyze text for sentiment (without saving)
  analyzeOnly: (data: AnalyzeOnlyRequest) => {
    const body: SentimentAnalyzeBody = { text: data.text, source: data.source };
    return apiClient<AnalyzeResponse>('/api/v1/sentiment/analyze', {
      method: 'POST',
      body,
      params: analyzeQuery(data.use_ai),
    });
  },

  // Analyze text AND save to database for a product
  analyze: (data: AnalyzeRequest) => {
    const { product_id, content, source, author, url, use_ai } = data;
    // AnalyzeRequest is the app's shape (the Analyze form's), which names the text `content`
    // as SocialMention does; the backend field is `text`. product_id goes in the path (one
    // encoded segment) and use_ai in the query: neither is a body field.
    const body: SentimentAnalyzeBody = {
      text: content,
      source: source || 'manual', // the backend's default, sent explicitly
      author,
      url,
    };
    return apiClient<AnalyzeResponse>(`/api/v1/sentiment/analyze/${encodeURIComponent(product_id)}`, {
      method: 'POST',
      body,
      params: analyzeQuery(use_ai),
    });
  },

  // Get sentiment results for a product: one page of them (the route answers PaginatedResponse[SentimentResponse])
  getByProduct: (productId: string) =>
    api.get<PaginatedResponse<AnalyzeResponse>>(`/api/v1/sentiment/product/${productId}`),

  // Get how many of a product's analyses are positive, neutral and negative, or null when it has
  // none yet: the route answers 404 then.
  getSummary: async (productId: string): Promise<SentimentSummary | null> => {
    try {
      return await api.get<SentimentSummary>(`/api/v1/sentiment/product/${productId}/summary`);
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) return null;
      throw error;
    }
  },

  // Get social mentions for a product
  getMentions: (productId: string, params?: { page?: number; page_size?: number }) =>
    api.get<PaginatedMentions>(`/api/v1/sentiment/mentions/${productId}`, params),

  // Check AI status
  getAIStatus: () =>
    api.get<AIStatusResponse>('/api/v1/sentiment/ai-status'),
};


