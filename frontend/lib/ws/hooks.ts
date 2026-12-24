'use client';

// frontend/lib/ws/hooks.ts
/**
 * WebSocket React Hooks
 * 
 * Provides easy-to-use hooks for real-time updates in React components.
 *
 * FIXED (2026-12-10): each hook's effect depended on the callbacks it was given. Callers pass
 * inline callbacks, new on every render, so every render re-ran the effect and called
 * connect() again (which, while the socket was CONNECTING, opened a second one). The
 * callbacks are now read through a ref; the connection follows only `enabled` (and the
 * product, for sentiment), and is closed when the effect is cleaned up.
 *
 * FIXED (2026-12-23): what was sent while the socket was down is lost, and the unread count and
 * the lists stayed as they were. Every reconnect now refreshes what the channel's messages
 * refresh.
 */

import { useEffect, useState, useCallback, useRef } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { 
  WebSocketClient, 
  createAlertsClient, 
  createPricesClient,
  createSentimentClient 
} from './client';
import { alertKeys, productKeys, sentimentKeys } from '@/lib/api/query-keys';
import type { SentimentAnalyzer, SentimentLabel } from '@/types/sentiment';

// ─────────────────────────────────────────────────────────────────────────────
// Types
// ─────────────────────────────────────────────────────────────────────────────

interface AlertMessage {
  type: 'new_alert';
  data: {
    id: string;
    alert_type: string;
    severity: string;
    title: string;
    message: string;
    product_id?: string;
    created_at: string;
  };
}

/**
 * What backend services/pricing/price_events.py emit_price_changed sends after a committed
 * price change (core/websocket.py broadcast_price_update wraps it). previous_price is null
 * when there was no old price, change_percent is null when the old price is missing or 0,
 * and recommendation_id is null for a change that applied no recommendation.
 */
interface PriceUpdateMessage {
  type: 'price_update';
  product_id: string;
  data: {
    current_price: number;
    previous_price: number | null;
    change_percent: number | null;
    recommendation_id: string | null;
  };
}

interface SentimentUpdateData {
  sentiment_score: number;
  sentiment_label: SentimentLabel;
  confidence: number;
  emotions?: {
    positive: number;
    negative: number;
    neutral: number;
  };
  topics?: string[];
  analyzed_by?: SentimentAnalyzer;
}

interface MentionUpdateData {
  id: string;
  source: string;
  content: string;
  author: string | null;
  author_followers: number | null;
  engagement_count: number | null;
  url: string | null;
  published_at: string | null;
  sentiment_score: number | null;
  sentiment_label: SentimentLabel | null;
}

interface SentimentUpdateMessage {
  type: 'sentiment_update';
  product_id: string;
  data: SentimentUpdateData;
}

interface MentionReceivedMessage {
  type: 'new_mention';
  product_id: string;
  data: MentionUpdateData;
}

interface UseWebSocketOptions {
  enabled?: boolean;
  onConnect?: () => void;
  onDisconnect?: () => void;
}

interface UseWebSocketResult {
  isConnected: boolean;
  connect: () => void;
  disconnect: () => void;
}

/**
 * A ref that always holds the latest `value`. Effects call callbacks through it, so an
 * inline callback that is new on every render does not re-run them.
 */
function useLatestRef<T>(value: T) {
  const ref = useRef(value);
  useEffect(() => {
    ref.current = value;
  });
  return ref;
}

// ─────────────────────────────────────────────────────────────────────────────
// useRealtimeAlerts Hook
// ─────────────────────────────────────────────────────────────────────────────

interface UseRealtimeAlertsOptions extends UseWebSocketOptions {
  onNewAlert?: (alert: AlertMessage['data']) => void;
}

interface UseRealtimeAlertsResult extends UseWebSocketResult {
  latestAlert: AlertMessage['data'] | null;
  alertCount: number;
  clearAlertCount: () => void;
}

export function useRealtimeAlerts(
  options: UseRealtimeAlertsOptions = {}
): UseRealtimeAlertsResult {
  const { enabled = true, onNewAlert, onConnect, onDisconnect } = options;
  
  const clientRef = useRef<WebSocketClient | null>(null);
  const callbacks = useLatestRef({ onNewAlert, onConnect, onDisconnect });
  const queryClient = useQueryClient();
  
  const [isConnected, setIsConnected] = useState(false);
  const [latestAlert, setLatestAlert] = useState<AlertMessage['data'] | null>(null);
  const [alertCount, setAlertCount] = useState(0);

  // Create the client, register the handlers and connect, in one effect that only
  // `enabled` re-runs. The cleanup closes the socket.
  useEffect(() => {
    if (typeof window === 'undefined' || !enabled) return;

    const client = createAlertsClient();
    clientRef.current = client;
    let wasConnected = false;

    // Connection handlers
    const unsubConnect = client.onConnect(() => {
      setIsConnected(true);
      if (wasConnected) queryClient.invalidateQueries({ queryKey: alertKeys.all });
      wasConnected = true;
      callbacks.current.onConnect?.();
      
      // Subscribe to alerts
      client.send({ type: 'subscribe' });
    });

    const unsubDisconnect = client.onDisconnect(() => {
      setIsConnected(false);
      callbacks.current.onDisconnect?.();
    });

    // Message handler for new alerts
    const unsubMessage = client.on('new_alert', (data) => {
      const alertData = (data as AlertMessage).data;
      
      setLatestAlert(alertData);
      setAlertCount((prev) => prev + 1);
      
      // Invalidate alerts query to refresh the list
      queryClient.invalidateQueries({ queryKey: alertKeys.all });
      
      // Call custom handler
      callbacks.current.onNewAlert?.(alertData);
    });

    // Connect
    client.connect();

    return () => {
      unsubConnect();
      unsubMessage();
      client.disconnect(); // reports the disconnection to the handler below, then lets go
      unsubDisconnect();
      if (clientRef.current === client) clientRef.current = null;
    };
  }, [enabled, queryClient, callbacks]);

  const connect = useCallback(() => {
    clientRef.current?.connect();
  }, []);

  const disconnect = useCallback(() => {
    clientRef.current?.disconnect();
  }, []);

  const clearAlertCount = useCallback(() => {
    setAlertCount(0);
  }, []);

  return {
    isConnected,
    connect,
    disconnect,
    latestAlert,
    alertCount,
    clearAlertCount,
  };
}

// ─────────────────────────────────────────────────────────────────────────────
// useRealtimePrices Hook
// ─────────────────────────────────────────────────────────────────────────────

interface UseRealtimePricesOptions extends UseWebSocketOptions {
  onPriceUpdate?: (update: PriceUpdateMessage) => void;
}

interface UseRealtimePricesResult extends UseWebSocketResult {
  latestUpdate: PriceUpdateMessage | null;
}

export function useRealtimePrices(
  options: UseRealtimePricesOptions = {}
): UseRealtimePricesResult {
  const { enabled = true, onPriceUpdate, onConnect, onDisconnect } = options;
  
  const clientRef = useRef<WebSocketClient | null>(null);
  const callbacks = useLatestRef({ onPriceUpdate, onConnect, onDisconnect });
  const queryClient = useQueryClient();
  
  const [isConnected, setIsConnected] = useState(false);
  const [latestUpdate, setLatestUpdate] = useState<PriceUpdateMessage | null>(null);

  // Create the client, register the handlers and connect, in one effect that only
  // `enabled` re-runs. The cleanup closes the socket.
  useEffect(() => {
    if (typeof window === 'undefined' || !enabled) return;

    const client = createPricesClient();
    clientRef.current = client;
    let wasConnected = false;

    const unsubConnect = client.onConnect(() => {
      setIsConnected(true);
      if (wasConnected) queryClient.invalidateQueries({ queryKey: productKeys.all });
      wasConnected = true;
      callbacks.current.onConnect?.();
      client.send({ type: 'subscribe' });
    });

    const unsubDisconnect = client.onDisconnect(() => {
      setIsConnected(false);
      callbacks.current.onDisconnect?.();
    });

    const unsubMessage = client.on('price_update', (data) => {
      const update = data as PriceUpdateMessage;
      
      setLatestUpdate(update);
      
      // Invalidate product queries to refresh prices
      queryClient.invalidateQueries({ queryKey: productKeys.all });
      
      callbacks.current.onPriceUpdate?.(update);
    });

    client.connect();

    return () => {
      unsubConnect();
      unsubMessage();
      client.disconnect(); // reports the disconnection to the handler below, then lets go
      unsubDisconnect();
      if (clientRef.current === client) clientRef.current = null;
    };
  }, [enabled, queryClient, callbacks]);

  const connect = useCallback(() => {
    clientRef.current?.connect();
  }, []);

  const disconnect = useCallback(() => {
    clientRef.current?.disconnect();
  }, []);

  return {
    isConnected,
    connect,
    disconnect,
    latestUpdate,
  };
}

// ─────────────────────────────────────────────────────────────────────────────
// useRealtimeSentiment Hook
// ─────────────────────────────────────────────────────────────────────────────

type SentimentWsMessage = SentimentUpdateMessage | MentionReceivedMessage;

interface UseRealtimeSentimentOptions extends UseWebSocketOptions {
  productId: string;
  onSentimentUpdate?: (update: SentimentUpdateMessage) => void;
  onNewMention?: (mention: MentionReceivedMessage) => void;
}

interface UseRealtimeSentimentResult extends UseWebSocketResult {
  latestUpdate: SentimentWsMessage | null;
}

export function useRealtimeSentiment(
  options: UseRealtimeSentimentOptions
): UseRealtimeSentimentResult {
  const { 
    productId, 
    enabled = true, 
    onSentimentUpdate, 
    onNewMention,
    onConnect, 
    onDisconnect 
  } = options;
  
  const clientRef = useRef<WebSocketClient | null>(null);
  const callbacks = useLatestRef({ onSentimentUpdate, onNewMention, onConnect, onDisconnect });
  const queryClient = useQueryClient();

  const [isConnected, setIsConnected] = useState(false);
  const [latestUpdate, setLatestUpdate] = useState<SentimentWsMessage | null>(null);

  // Initialize client, setup handlers, and connect atomically
  // Merged into one effect to prevent race between client creation and handler
  // registration when productId changes under React 18 concurrent mode.
  useEffect(() => {
    if (typeof window === 'undefined' || !productId || !enabled) return;

    const client = createSentimentClient(productId);
    clientRef.current = client;
    let wasConnected = false;

    const unsubConnect = client.onConnect(() => {
      setIsConnected(true);
      if (wasConnected) queryClient.invalidateQueries({ queryKey: sentimentKeys.all });
      wasConnected = true;
      callbacks.current.onConnect?.();
    });

    const unsubDisconnect = client.onDisconnect(() => {
      setIsConnected(false);
      callbacks.current.onDisconnect?.();
    });

    const unsubSentiment = client.on('sentiment_update', (data) => {
      const update = data as SentimentUpdateMessage;
      setLatestUpdate(update);

      // Invalidate sentiment queries
      queryClient.invalidateQueries({ queryKey: sentimentKeys.all });

      callbacks.current.onSentimentUpdate?.(update);
    });

    const unsubMention = client.on('new_mention', (data) => {
      const mention = data as MentionReceivedMessage;
      setLatestUpdate(mention);

      // Invalidate sentiment queries
      queryClient.invalidateQueries({ queryKey: sentimentKeys.all });

      callbacks.current.onNewMention?.(mention);
    });

    client.connect();

    return () => {
      unsubConnect();
      unsubSentiment();
      unsubMention();
      client.disconnect(); // reports the disconnection to the handler below, then lets go
      unsubDisconnect();
      if (clientRef.current === client) clientRef.current = null;
    };
  }, [enabled, productId, queryClient, callbacks]);

  const connect = useCallback(() => {
    clientRef.current?.connect();
  }, []);

  const disconnect = useCallback(() => {
    clientRef.current?.disconnect();
  }, []);

  return {
    isConnected,
    connect,
    disconnect,
    latestUpdate,
  };
}



