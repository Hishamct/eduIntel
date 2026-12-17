import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { render, screen, act } from "@testing-library/react";

import {
  WS_CLOSE_CODES,
  WS_EVENT_TYPES,
  buildClientEnvelope,
  resolveWebSocketUrl,
} from "../../src/realtime/protocol";
import {
  appendTicketQueryParam,
  createApiTicketProvider,
} from "../../src/realtime/ticket";
import { EduIntelWebSocketClient, WS_STATUS } from "../../src/realtime/wsClient";
import { useWebSocket } from "../../src/realtime/useWebSocket";

class MockWebSocket {
  static instances = [];

  constructor(url) {
    this.url = url;
    this.readyState = 0; // CONNECTING
    this.sent = [];
    this.closeCalls = [];
    this.onopen = null;
    this.onmessage = null;
    this.onerror = null;
    this.onclose = null;
    MockWebSocket.instances.push(this);
  }

  send(data) {
    this.sent.push(data);
  }

  close(code = 1000, reason = "") {
    this.readyState = 3; // CLOSED
    this.closeCalls.push({ code, reason });
    if (typeof this.onclose === "function") {
      this.onclose({ code, reason });
    }
  }

  triggerOpen() {
    this.readyState = 1; // OPEN
    if (typeof this.onopen === "function") {
      this.onopen();
    }
  }

  triggerServerEnvelope(type, payload = {}, correlationId = null) {
    const raw = JSON.stringify(buildClientEnvelope(type, payload, correlationId));
    if (typeof this.onmessage === "function") {
      this.onmessage({ data: raw });
    }
  }

  triggerClose(code = 1006, reason = "") {
    this.readyState = 3;
    if (typeof this.onclose === "function") {
      this.onclose({ code, reason });
    }
  }
}

describe("Phase 9 Steps 9.1 & 9.2: WebSocket Protocol, Ticket Auth & Client", () => {
  beforeEach(() => {
    MockWebSocket.instances = [];
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("resolves WebSocket URLs across http, https, and relative Caddy /api bases", () => {
    expect(resolveWebSocketUrl("/ws", { apiUrl: "http://localhost:8000" })).toBe(
      "ws://localhost:8000/ws"
    );
    expect(resolveWebSocketUrl("/ws", { apiUrl: "https://api.eduintel.in/" })).toBe(
      "wss://api.eduintel.in/ws"
    );
    expect(
      resolveWebSocketUrl("/ws", {
        apiUrl: "/api",
        location: { protocol: "https:", host: "app.eduintel.in" },
      })
    ).toBe("wss://app.eduintel.in/api/ws");
    expect(appendTicketQueryParam("ws://localhost:8000/ws", "abc_123")).toBe(
      "ws://localhost:8000/ws?ticket=abc_123"
    );
  });

  it("handles welcome, auto system.pong reply, and pre-open outbound queue flush", async () => {
    const client = new EduIntelWebSocketClient({
      url: "ws://localhost:8000/ws",
      WebSocketImpl: MockWebSocket,
      heartbeatTimeoutMs: 45000,
    });

    const welcomes = [];
    client.subscribe(WS_EVENT_TYPES.SYSTEM_WELCOME, (payload) => {
      welcomes.push(payload);
    });

    await client.connect();
    expect(client.status).toBe(WS_STATUS.CONNECTING);
    expect(client.sendEvent(WS_EVENT_TYPES.SYSTEM_ACK, { seq: 1 })).toBe(true);

    const sock = MockWebSocket.instances[0];
    expect(sock.sent).toHaveLength(0);

    sock.triggerOpen();
    expect(client.status).toBe(WS_STATUS.OPEN);
    expect(sock.sent).toHaveLength(1);
    expect(JSON.parse(sock.sent[0]).type).toBe(WS_EVENT_TYPES.SYSTEM_ACK);

    sock.triggerServerEnvelope(WS_EVENT_TYPES.SYSTEM_WELCOME, {
      connection_id: "conn-fe-1",
      heartbeat_timeout_seconds: 30,
    });
    expect(welcomes).toHaveLength(1);
    expect(client.connectionId).toBe("conn-fe-1");

    sock.triggerServerEnvelope(WS_EVENT_TYPES.SYSTEM_PING, { server_ts: "now" });
    expect(sock.sent).toHaveLength(2);
    expect(JSON.parse(sock.sent[1]).type).toBe(WS_EVENT_TYPES.SYSTEM_PONG);

    client.disconnect();
    expect(client.status).toBe(WS_STATUS.CLOSED);
  });

  it("mints fresh single-use tickets on connect and reconnect, halting on 401/403", async () => {
    const mockApi = {
      post: vi
        .fn()
        .mockResolvedValueOnce({ data: { ticket: "ticket-one", ws_path: "/ws" } })
        .mockResolvedValueOnce({ data: { ticket: "ticket-two", ws_path: "/ws" } })
        .mockRejectedValueOnce({ response: { status: 401 } }),
    };

    const client = new EduIntelWebSocketClient({
      url: "ws://localhost:8000/ws",
      WebSocketImpl: MockWebSocket,
      ticketProvider: createApiTicketProvider(mockApi),
      reconnectBaseMs: 500,
      jitterFn: () => 0.5,
    });

    await client.connect();
    expect(MockWebSocket.instances).toHaveLength(1);
    expect(MockWebSocket.instances[0].url).toBe("ws://localhost:8000/ws?ticket=ticket-one");
    MockWebSocket.instances[0].triggerOpen();

    MockWebSocket.instances[0].triggerClose(WS_CLOSE_CODES.TRY_AGAIN_LATER, "Restarting");
    expect(client.status).toBe(WS_STATUS.RECONNECTING);

    await vi.advanceTimersByTimeAsync(500);
    expect(MockWebSocket.instances).toHaveLength(2);
    expect(MockWebSocket.instances[1].url).toBe("ws://localhost:8000/ws?ticket=ticket-two");

    // Simulate transient close triggering 3rd connect that hits HTTP 401 -> stops cleanly
    MockWebSocket.instances[1].triggerClose(WS_CLOSE_CODES.TRY_AGAIN_LATER, "Restarting");
    await vi.advanceTimersByTimeAsync(1000);
    expect(client.status).toBe(WS_STATUS.CLOSED);
    expect(MockWebSocket.instances).toHaveLength(2);
  });

  it("aborts in-flight ticket exchange if disconnect() runs before WebSocket opens", async () => {
    let resolveTicket;
    const pendingProvider = vi.fn(
      () =>
        new Promise((res) => {
          resolveTicket = res;
        })
    );

    const client = new EduIntelWebSocketClient({
      url: "ws://localhost:8000/ws",
      WebSocketImpl: MockWebSocket,
      ticketProvider: pendingProvider,
    });

    const connectPromise = client.connect();
    client.disconnect();
    resolveTicket({ ticket: "stale-ticket" });
    await connectPromise;

    expect(MockWebSocket.instances).toHaveLength(0);
    expect(client.status).toBe(WS_STATUS.CLOSED);
  });

  it("applies capped jittered exponential backoff and stops on non-retryable close codes", async () => {
    const client = new EduIntelWebSocketClient({
      url: "ws://localhost:8000/ws",
      WebSocketImpl: MockWebSocket,
      reconnectBaseMs: 1000,
      reconnectMaxMs: 4000,
      jitterFn: () => 0.5,
    });

    expect(client.computeReconnectDelayMs(0)).toBe(1000);
    expect(client.computeReconnectDelayMs(1)).toBe(2000);
    expect(client.computeReconnectDelayMs(5)).toBe(4000);

    await client.connect();
    const sock1 = MockWebSocket.instances[0];
    sock1.triggerOpen();
    sock1.triggerClose(WS_CLOSE_CODES.TRY_AGAIN_LATER, "Restarting");
    expect(client.status).toBe(WS_STATUS.RECONNECTING);

    await vi.advanceTimersByTimeAsync(1000);
    expect(MockWebSocket.instances).toHaveLength(2);

    const sock2 = MockWebSocket.instances[1];
    sock2.triggerClose(WS_CLOSE_CODES.UNAUTHORIZED, "Expired ticket");
    expect(client.status).toBe(WS_STATUS.CLOSED);

    await vi.advanceTimersByTimeAsync(10000);
    expect(MockWebSocket.instances).toHaveLength(2);
  });

  it("triggers watchdog close when server stops sending heartbeats", async () => {
    const client = new EduIntelWebSocketClient({
      url: "ws://localhost:8000/ws",
      WebSocketImpl: MockWebSocket,
      heartbeatTimeoutMs: 5000,
      reconnectBaseMs: 500,
      jitterFn: () => 0.5,
    });

    await client.connect();
    const sock1 = MockWebSocket.instances[0];
    sock1.triggerOpen();

    await vi.advanceTimersByTimeAsync(5000);
    expect(sock1.closeCalls[0].code).toBe(WS_CLOSE_CODES.HEARTBEAT_TIMEOUT);
    expect(client.status).toBe(WS_STATUS.RECONNECTING);

    await vi.advanceTimersByTimeAsync(500);
    expect(MockWebSocket.instances).toHaveLength(2);

    client.disconnect();
  });

  it("manages React useWebSocket hook lifecycle cleanly on mount and unmount", () => {
    function TestProbe() {
      const { status } = useWebSocket({
        url: "ws://localhost:8000/ws",
        useTicketAuth: false,
        clientOptions: { WebSocketImpl: MockWebSocket },
      });
      return <div data-testid="ws-status">{status}</div>;
    }

    const { unmount } = render(<TestProbe />);
    expect(screen.getByTestId("ws-status").textContent).toBe(WS_STATUS.CONNECTING);
    expect(MockWebSocket.instances).toHaveLength(1);

    act(() => {
      MockWebSocket.instances[0].triggerOpen();
    });
    expect(screen.getByTestId("ws-status").textContent).toBe(WS_STATUS.OPEN);

    unmount();
    expect(MockWebSocket.instances[0].closeCalls[0].code).toBe(WS_CLOSE_CODES.NORMAL);
  });
});
