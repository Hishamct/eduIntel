/**
 * frontend/src/realtime/useWebSocket.js
 *
 * Phase 9 Steps 9.1 & 9.2: React Hook Managing Authenticated WebSocket Lifecycle & Subscriptions.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { resolveWebSocketUrl } from "./protocol";
import { createApiTicketProvider } from "./ticket";
import { EduIntelWebSocketClient, WS_STATUS } from "./wsClient";

export function useWebSocket({
  path = "/ws",
  url = null,
  enabled = true,
  useTicketAuth = true,
  clientOptions = {},
} = {}) {
  const targetUrl = url || resolveWebSocketUrl(path);
  const clientRef = useRef(null);
  const subscriptionsRef = useRef(new Map());
  const optionsRef = useRef(clientOptions);
  const [status, setStatus] = useState(WS_STATUS.IDLE);
  const [lastError, setLastError] = useState(null);

  useEffect(() => {
    optionsRef.current = clientOptions;
  });

  useEffect(() => {
    if (!enabled) {
      return undefined;
    }

    const resolvedOptions = { ...optionsRef.current };
    if (
      useTicketAuth &&
      resolvedOptions.ticketProvider === undefined
    ) {
      resolvedOptions.ticketProvider = createApiTicketProvider();
    }

    const client = new EduIntelWebSocketClient({
      ...resolvedOptions,
      url: targetUrl,
    });
    clientRef.current = client;

    for (const [eventType, handlers] of subscriptionsRef.current.entries()) {
      for (const handler of handlers) {
        client.subscribe(eventType, handler);
      }
    }

    const unsubStatus = client.onStatusChange((nextStatus) => {
      setStatus(nextStatus);
    });
    const unsubError = client.onError((err) => {
      setLastError(err);
    });

    client.connect();

    return () => {
      unsubStatus();
      unsubError();
      client.disconnect();
      if (clientRef.current === client) {
        clientRef.current = null;
      }
    };
  }, [targetUrl, enabled, useTicketAuth]);

  const sendEvent = useCallback((type, payload = {}, correlationId = null) => {
    if (!clientRef.current) return false;
    return clientRef.current.sendEvent(type, payload, correlationId);
  }, []);

  const subscribe = useCallback((eventType, handler) => {
    if (!subscriptionsRef.current.has(eventType)) {
      subscriptionsRef.current.set(eventType, new Set());
    }
    subscriptionsRef.current.get(eventType).add(handler);

    if (clientRef.current) {
      clientRef.current.subscribe(eventType, handler);
    }

    return () => {
      const set = subscriptionsRef.current.get(eventType);
      if (set) {
        set.delete(handler);
        if (set.size === 0) {
          subscriptionsRef.current.delete(eventType);
        }
      }
      if (clientRef.current) {
        clientRef.current.unsubscribe(eventType, handler);
      }
    };
  }, []);

  const reconnect = useCallback(() => {
    if (!clientRef.current) return;
    clientRef.current.disconnect();
    clientRef.current.connect();
  }, []);

  const effectiveStatus = enabled ? status : WS_STATUS.IDLE;

  return {
    status: effectiveStatus,
    isConnected: effectiveStatus === WS_STATUS.OPEN,
    lastError,
    sendEvent,
    subscribe,
    reconnect,
  };
}
