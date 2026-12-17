/**
 * frontend/src/realtime/wsClient.js
 *
 * Phase 9 Step 9.1: Framework-agnostic Reconnecting WebSocket Client with
 * Jittered Exponential Backoff, Heartbeat Watchdog & Bounded Send Buffering.
 */

import {
  WS_CLOSE_CODES,
  WS_EVENT_TYPES,
  WS_NON_RETRYABLE_CLOSE_CODES,
  buildClientEnvelope,
  parseServerEnvelope,
  resolveWebSocketUrl,
} from "./protocol";
import { appendTicketQueryParam, isTerminalTicketAuthError } from "./ticket";

export const WS_STATUS = Object.freeze({
  IDLE: "IDLE",
  CONNECTING: "CONNECTING",
  OPEN: "OPEN",
  RECONNECTING: "RECONNECTING",
  CLOSED: "CLOSED",
});

export class EduIntelWebSocketClient {
  constructor(options = {}) {
    this.url = options.url || resolveWebSocketUrl("/ws");
    this.WebSocketImpl =
      options.WebSocketImpl ||
      (typeof WebSocket !== "undefined" ? WebSocket : null);
    this.reconnectBaseMs = options.reconnectBaseMs ?? 1000;
    this.reconnectMaxMs = options.reconnectMaxMs ?? 30000;
    this.heartbeatTimeoutMs = options.heartbeatTimeoutMs ?? 45000;
    this.maxBufferedOutbound = options.maxBufferedOutbound ?? 50;
    this.jitterFn = options.jitterFn || Math.random;
    this.ticketProvider = options.ticketProvider ?? null;

    this.status = WS_STATUS.IDLE;
    this.connectionId = null;
    this.reconnectAttempt = 0;

    this._socket = null;
    this._manualClose = false;
    this._connectGeneration = 0;
    this._reconnectTimer = null;
    this._watchdogTimer = null;
    this._outboundBuffer = [];

    this._eventHandlers = new Map();
    this._statusListeners = new Set();
    this._errorListeners = new Set();
  }

  onStatusChange(listener) {
    this._statusListeners.add(listener);
    return () => this._statusListeners.delete(listener);
  }

  onError(listener) {
    this._errorListeners.add(listener);
    return () => this._errorListeners.delete(listener);
  }

  subscribe(eventType, handler) {
    if (!this._eventHandlers.has(eventType)) {
      this._eventHandlers.set(eventType, new Set());
    }
    const set = this._eventHandlers.get(eventType);
    set.add(handler);
    return () => this.unsubscribe(eventType, handler);
  }

  unsubscribe(eventType, handler) {
    const set = this._eventHandlers.get(eventType);
    if (!set) return;
    set.delete(handler);
    if (set.size === 0) {
      this._eventHandlers.delete(eventType);
    }
  }

  computeReconnectDelayMs(attempt = this.reconnectAttempt) {
    const exp = Math.min(
      this.reconnectMaxMs,
      this.reconnectBaseMs * Math.pow(2, Math.max(0, attempt))
    );
    const jitterMultiplier = 0.8 + this.jitterFn() * 0.4;
    return Math.round(exp * jitterMultiplier);
  }

  async connect() {
    if (!this.WebSocketImpl) {
      this._emitError(new Error("WebSocket implementation unavailable in environment."));
      this._setStatus(WS_STATUS.CLOSED);
      return;
    }
    if (
      this.status === WS_STATUS.CONNECTING ||
      this.status === WS_STATUS.OPEN
    ) {
      return;
    }

    this._manualClose = false;
    this._clearReconnectTimer();
    this._connectGeneration += 1;
    const generation = this._connectGeneration;
    this._setStatus(WS_STATUS.CONNECTING);

    let targetUrl = this.url;
    if (typeof this.ticketProvider === "function") {
      try {
        const result = await this.ticketProvider();
        if (this._manualClose || generation !== this._connectGeneration) {
          return;
        }
        const ticket = typeof result === "string" ? result : result?.ticket;
        if (!ticket) {
          throw new Error("Empty WebSocket ticket returned.");
        }
        targetUrl = appendTicketQueryParam(this.url, ticket);
      } catch (err) {
        if (this._manualClose || generation !== this._connectGeneration) {
          return;
        }
        this._emitError(err instanceof Error ? err : new Error("WebSocket ticket fetch failed."));
        if (isTerminalTicketAuthError(err)) {
          this._setStatus(WS_STATUS.CLOSED);
          return;
        }
        this._scheduleReconnect();
        return;
      }
    }

    if (this._manualClose || generation !== this._connectGeneration) {
      return;
    }

    const socket = new this.WebSocketImpl(targetUrl);
    this._socket = socket;

    socket.onopen = () => {
      if (this._socket !== socket) return;
      this.reconnectAttempt = 0;
      this._setStatus(WS_STATUS.OPEN);
      this._resetWatchdog();
      this._flushOutboundBuffer();
    };

    socket.onmessage = (event) => {
      if (this._socket !== socket) return;
      this._resetWatchdog();
      const envelope = parseServerEnvelope(event?.data);
      if (!envelope) {
        this._emitError(new Error("Received invalid WebSocket envelope from server."));
        return;
      }

      if (envelope.type === WS_EVENT_TYPES.SYSTEM_WELCOME) {
        this.connectionId = envelope.payload?.connection_id || null;
        const serverTimeoutSec = envelope.payload?.heartbeat_timeout_seconds;
        if (typeof serverTimeoutSec === "number" && serverTimeoutSec > 0) {
          this.heartbeatTimeoutMs = Math.round(serverTimeoutSec * 1000) + 2000;
          this._resetWatchdog();
        }
      } else if (envelope.type === WS_EVENT_TYPES.SYSTEM_PING) {
        this.sendEvent(WS_EVENT_TYPES.SYSTEM_PONG, {
          client_ts: new Date().toISOString(),
        });
      }

      this._dispatchEnvelope(envelope);
    };

    socket.onerror = () => {
      if (this._socket !== socket) return;
      this._emitError(new Error("WebSocket transport error."));
    };

    socket.onclose = (event) => {
      if (this._socket !== socket) return;
      this._socket = null;
      this._clearWatchdog();

      const code = typeof event?.code === "number" ? event.code : 1006;
      if (this._manualClose || WS_NON_RETRYABLE_CLOSE_CODES.has(code)) {
        if (!this._manualClose && code !== WS_CLOSE_CODES.NORMAL) {
          this._emitError(
            new Error(`WebSocket closed with non-retryable code ${code}`)
          );
        }
        this._setStatus(WS_STATUS.CLOSED);
        return;
      }

      this._scheduleReconnect();
    };
  }

  disconnect(code = WS_CLOSE_CODES.NORMAL, reason = "Client disconnect") {
    this._manualClose = true;
    this._connectGeneration += 1;
    this._clearReconnectTimer();
    this._clearWatchdog();
    this._outboundBuffer = [];
    const socket = this._socket;
    this._socket = null;
    if (socket && typeof socket.close === "function") {
      try {
        socket.close(code, reason);
      } catch {
        // Ignore close errors on already-torn-down sockets
      }
    }
    this._setStatus(WS_STATUS.CLOSED);
  }

  sendEvent(type, payload = {}, correlationId = null) {
    if (this.status === WS_STATUS.CLOSED || this.status === WS_STATUS.IDLE) {
      return false;
    }

    const encoded = JSON.stringify(buildClientEnvelope(type, payload, correlationId));
    if (this.status === WS_STATUS.OPEN && this._socket && this._socket.readyState === 1) {
      this._socket.send(encoded);
      return true;
    }

    if (this._outboundBuffer.length >= this.maxBufferedOutbound) {
      this._outboundBuffer.shift();
    }
    this._outboundBuffer.push(encoded);
    return true;
  }

  _flushOutboundBuffer() {
    if (!this._socket || this._socket.readyState !== 1) return;
    while (this._outboundBuffer.length > 0 && this.status === WS_STATUS.OPEN) {
      const next = this._outboundBuffer.shift();
      this._socket.send(next);
    }
  }

  _scheduleReconnect() {
    this._clearReconnectTimer();
    this._setStatus(WS_STATUS.RECONNECTING);
    const delayMs = this.computeReconnectDelayMs(this.reconnectAttempt);
    this.reconnectAttempt += 1;
    this._reconnectTimer = setTimeout(() => {
      this._reconnectTimer = null;
      if (!this._manualClose) {
        this.connect();
      }
    }, delayMs);
  }

  _resetWatchdog() {
    this._clearWatchdog();
    if (this.heartbeatTimeoutMs <= 0) return;
    this._watchdogTimer = setTimeout(() => {
      this._watchdogTimer = null;
      if (this._socket && typeof this._socket.close === "function") {
        try {
          this._socket.close(WS_CLOSE_CODES.HEARTBEAT_TIMEOUT, "Client watchdog timeout");
        } catch {
          // Ignore close errors
        }
      }
    }, this.heartbeatTimeoutMs);
  }

  _clearReconnectTimer() {
    if (this._reconnectTimer !== null) {
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = null;
    }
  }

  _clearWatchdog() {
    if (this._watchdogTimer !== null) {
      clearTimeout(this._watchdogTimer);
      this._watchdogTimer = null;
    }
  }

  _setStatus(nextStatus) {
    if (this.status === nextStatus) return;
    this.status = nextStatus;
    for (const listener of this._statusListeners) {
      listener(nextStatus);
    }
  }

  _emitError(error) {
    for (const listener of this._errorListeners) {
      listener(error);
    }
  }

  _dispatchEnvelope(envelope) {
    const specific = this._eventHandlers.get(envelope.type);
    if (specific) {
      for (const handler of specific) {
        handler(envelope.payload, envelope);
      }
    }
    const wildcard = this._eventHandlers.get("*");
    if (wildcard) {
      for (const handler of wildcard) {
        handler(envelope.payload, envelope);
      }
    }
  }
}
