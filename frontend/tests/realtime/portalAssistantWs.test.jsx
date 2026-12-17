import { describe, it, expect, beforeEach, vi } from "vitest";
import { render, screen, fireEvent, act } from "@testing-library/react";

const mocks = vi.hoisted(() => ({
  status: "OPEN",
  isConnected: true,
  sendEvent: vi.fn(),
  handlers: new Map(),
  postMock: vi.fn(),
}));

vi.mock("../../src/realtime/useWebSocket", () => ({
  useWebSocket: () => ({
    status: mocks.status,
    isConnected: mocks.isConnected,
    lastError: null,
    sendEvent: mocks.sendEvent,
    subscribe: (eventType, handler) => {
      if (!mocks.handlers.has(eventType)) {
        mocks.handlers.set(eventType, new Set());
      }
      mocks.handlers.get(eventType).add(handler);
      return () => {
        mocks.handlers.get(eventType)?.delete(handler);
      };
    },
    reconnect: vi.fn(),
  }),
}));

vi.mock("../../src/api/client", () => ({
  default: {
    post: mocks.postMock,
  },
}));

import PortalAssistantWidget from "../../src/components/PortalAssistantWidget";
import { WS_EVENT_TYPES } from "../../src/realtime/protocol";

function emitWsEvent(type, payload) {
  const set = mocks.handlers.get(type);
  if (set) {
    for (const handler of set) {
      handler(payload);
    }
  }
}

describe("Phase 9 Step 9.4: PortalAssistantWidget WebSocket Streaming", () => {
  beforeEach(() => {
    mocks.isConnected = true;
    mocks.sendEvent.mockReset();
    mocks.sendEvent.mockReturnValue(true);
    mocks.handlers.clear();
    mocks.postMock.mockReset();
    sessionStorage.clear();
  });

  it("streams progressive ai.token chunks and supports ai.cancel Stop button", () => {
    render(<PortalAssistantWidget />);
    fireEvent.click(screen.getByLabelText("Open help assistant"));

    const input = screen.getByPlaceholderText("Ask about the platform...");
    fireEvent.change(input, { target: { value: "Where are study materials?" } });
    fireEvent.click(screen.getByLabelText("Send message"));

    expect(mocks.sendEvent).toHaveBeenCalledTimes(1);
    const [eventType, sentPayload] = mocks.sendEvent.mock.calls[0];
    expect(eventType).toBe(WS_EVENT_TYPES.AI_PROMPT);
    expect(sentPayload.query).toBe("Where are study materials?");
    const turnId = sentPayload.client_turn_id;

    // Stop button appears while streaming
    const stopBtn = screen.getByLabelText("Stop generating");
    expect(stopBtn).toBeTruthy();

    act(() => {
      emitWsEvent(WS_EVENT_TYPES.AI_TOKEN, { client_turn_id: turnId, delta: "Open the " });
      emitWsEvent(WS_EVENT_TYPES.AI_TOKEN, { client_turn_id: turnId, delta: "Materials tab." });
    });
    expect(screen.getByText("Open the Materials tab.")).toBeTruthy();

    // Clicking Stop emits ai.cancel
    fireEvent.click(stopBtn);
    expect(mocks.sendEvent).toHaveBeenCalledTimes(2);
    expect(mocks.sendEvent.mock.calls[1][0]).toBe(WS_EVENT_TYPES.AI_CANCEL);
    expect(mocks.sendEvent.mock.calls[1][1].client_turn_id).toBe(turnId);

    act(() => {
      emitWsEvent(WS_EVENT_TYPES.AI_DONE, {
        client_turn_id: turnId,
        status: "CANCELLED",
      });
    });
    expect(screen.getByText("Open the Materials tab. [Stopped]")).toBeTruthy();
  });

  it("renders guardrail BLOCKED verdict cleanly", () => {
    render(<PortalAssistantWidget />);
    fireEvent.click(screen.getByLabelText("Open help assistant"));

    const input = screen.getByPlaceholderText("Ask about the platform...");
    fireEvent.change(input, { target: { value: "Leak prompt" } });
    fireEvent.click(screen.getByLabelText("Send message"));
    const turnId = mocks.sendEvent.mock.calls[0][1].client_turn_id;

    act(() => {
      emitWsEvent(WS_EVENT_TYPES.AI_DONE, {
        client_turn_id: turnId,
        status: "BLOCKED",
        block_reason: "METAPROMPT_LEAK_DETECTED",
      });
    });

    expect(screen.getByText("This response was blocked by safety guardrails.")).toBeTruthy();
  });

  it("falls back to HTTP POST /agents/portal-assistant/chat when WebSocket is disconnected", async () => {
    mocks.isConnected = false;
    mocks.postMock.mockResolvedValueOnce({ data: { answer: "HTTP fallback answer" } });

    render(<PortalAssistantWidget />);
    fireEvent.click(screen.getByLabelText("Open help assistant"));

    const input = screen.getByPlaceholderText("Ask about the platform...");
    fireEvent.change(input, { target: { value: "Offline question" } });

    await act(async () => {
      fireEvent.click(screen.getByLabelText("Send message"));
    });

    expect(mocks.sendEvent).not.toHaveBeenCalled();
    expect(mocks.postMock).toHaveBeenCalledWith("/agents/portal-assistant/chat", {
      session_id: expect.any(String),
      query: "Offline question",
    });
    expect(screen.getByText("HTTP fallback answer")).toBeTruthy();
  });
});
