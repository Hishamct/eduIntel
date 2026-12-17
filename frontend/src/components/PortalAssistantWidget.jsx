import { useState, useRef, useEffect } from "react";
import { createPortal } from "react-dom";
import { ChatBubbles } from "./ui";
import apiClient from "../api/client";
import { WS_EVENT_TYPES } from "../realtime/protocol";
import { useWebSocket } from "../realtime/useWebSocket";
import "./PortalAssistantWidget.css";

function getOrCreateSessionId() {
  const key = "portal_assistant_session_id";
  let sessionId = sessionStorage.getItem(key);
  if (!sessionId) {
    sessionId = `session-${Date.now()}-${Math.random().toString(36).slice(2)}`;
    sessionStorage.setItem(key, sessionId);
  }
  return sessionId;
}

function createTurnId() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `turn-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

function nowTimestamp() {
  return new Date().toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" });
}

function toChatBubbleMessage(msg, idx) {
  const isAssistant = msg.role === "assistant";
  return {
    id: msg.id || `${idx}-${msg.role}`,
    senderType: isAssistant ? "institution" : "student",
    senderName: isAssistant ? "Portal Assistant" : "You",
    text: msg.content,
    timestamp: msg.timestamp || "",
  };
}

function PortalAssistantWidgetInner() {
  const [isOpen, setIsOpen] = useState(false);
  const [messages, setMessages] = useState([
    {
      id: "welcome-0",
      role: "assistant",
      content:
        "Hi! I can help you with using the platform — homework upload, the doubt forum, study materials, your dashboard. What do you need?",
      timestamp: nowTimestamp(),
    },
  ]);
  const [input, setInput] = useState("");
  const [isLoading, setIsLoading] = useState(false);
  const sessionIdRef = useRef(getOrCreateSessionId());
  const activeTurnIdRef = useRef(null);
  const scrollRef = useRef(null);

  const { isConnected, sendEvent, subscribe } = useWebSocket({ enabled: isOpen });

  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [messages, isOpen]);

  useEffect(() => {
    const unsubToken = subscribe(WS_EVENT_TYPES.AI_TOKEN, (payload) => {
      const turnId = payload?.client_turn_id;
      const delta = payload?.delta;
      if (!turnId || turnId !== activeTurnIdRef.current || typeof delta !== "string") {
        return;
      }
      setMessages((prev) => {
        const idx = prev.findIndex((m) => m.id === turnId);
        if (idx === -1) {
          return [
            ...prev,
            { id: turnId, role: "assistant", content: delta, timestamp: nowTimestamp() },
          ];
        }
        const updated = [...prev];
        updated[idx] = { ...updated[idx], content: updated[idx].content + delta };
        return updated;
      });
    });

    const unsubDone = subscribe(WS_EVENT_TYPES.AI_DONE, (payload) => {
      const turnId = payload?.client_turn_id;
      if (!turnId || turnId !== activeTurnIdRef.current) {
        return;
      }
      activeTurnIdRef.current = null;
      setIsLoading(false);

      const status = payload?.status;
      setMessages((prev) => {
        const idx = prev.findIndex((m) => m.id === turnId);
        if (status === "BLOCKED") {
          const blockedMsg = {
            id: turnId,
            role: "assistant",
            content: "This response was blocked by safety guardrails.",
            timestamp: nowTimestamp(),
          };
          if (idx === -1) return [...prev, blockedMsg];
          const next = [...prev];
          next[idx] = blockedMsg;
          return next;
        }
        if (status === "TRUNCATED" && idx !== -1) {
          const next = [...prev];
          next[idx] = {
            ...next[idx],
            content: `${next[idx].content}\n\n[Response reached maximum length limit]`,
          };
          return next;
        }
        if (status === "CANCELLED") {
          if (idx === -1) {
            return [
              ...prev,
              { id: turnId, role: "assistant", content: "Generation stopped.", timestamp: nowTimestamp() },
            ];
          }
          const next = [...prev];
          next[idx] = {
            ...next[idx],
            content: next[idx].content ? `${next[idx].content} [Stopped]` : "Generation stopped.",
          };
          return next;
        }
        if (status === "FAILED" && idx === -1) {
          return [
            ...prev,
            {
              id: turnId,
              role: "assistant",
              content:
                payload?.detail || "Sorry, something went wrong reaching the assistant. Please try again.",
              timestamp: nowTimestamp(),
            },
          ];
        }
        return prev;
      });
    });

    const unsubErr = subscribe(WS_EVENT_TYPES.AI_ERROR, (payload) => {
      const turnId = payload?.client_turn_id;
      if (turnId && activeTurnIdRef.current && turnId !== activeTurnIdRef.current) {
        return;
      }
      activeTurnIdRef.current = null;
      setIsLoading(false);
      setMessages((prev) => [
        ...prev,
        {
          id: turnId || `err-${Date.now()}`,
          role: "assistant",
          content:
            payload?.detail || "Sorry, something went wrong reaching the assistant. Please try again.",
          timestamp: nowTimestamp(),
        },
      ]);
    });

    return () => {
      unsubToken();
      unsubDone();
      unsubErr();
    };
  }, [subscribe]);

  async function handleSend() {
    const query = input.trim();
    if (!query || isLoading) return;

    const userMsgId = `user-${Date.now()}`;
    setMessages((prev) => [
      ...prev,
      { id: userMsgId, role: "user", content: query, timestamp: nowTimestamp() },
    ]);
    setInput("");
    setIsLoading(true);

    if (isConnected) {
      const turnId = createTurnId();
      activeTurnIdRef.current = turnId;
      const sent = sendEvent(WS_EVENT_TYPES.AI_PROMPT, {
        session_id: sessionIdRef.current,
        query,
        client_turn_id: turnId,
      });
      if (sent) {
        return;
      }
      activeTurnIdRef.current = null;
    }

    try {
      const { data } = await apiClient.post("/agents/portal-assistant/chat", {
        session_id: sessionIdRef.current,
        query,
      });
      setMessages((prev) => [
        ...prev,
        { id: `http-${Date.now()}`, role: "assistant", content: data.answer, timestamp: nowTimestamp() },
      ]);
    } catch {
      setMessages((prev) => [
        ...prev,
        {
          id: `http-err-${Date.now()}`,
          role: "assistant",
          content: "Sorry, something went wrong reaching the assistant. Please try again.",
          timestamp: nowTimestamp(),
        },
      ]);
    } finally {
      setIsLoading(false);
    }
  }

  function handleStop() {
    if (!isLoading || !isConnected || !activeTurnIdRef.current) return;
    sendEvent(WS_EVENT_TYPES.AI_CANCEL, {
      session_id: sessionIdRef.current,
      client_turn_id: activeTurnIdRef.current,
    });
  }

  function handleKeyDown(e) {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      handleSend();
    }
  }

  const chatBubbleMessages = messages.map(toChatBubbleMessage);

  return (
    <div className="edu-portal-assistant-widget">
      {isOpen && (
        <div className="edu-portal-assistant-panel">
          <div className="edu-portal-assistant-body" ref={scrollRef}>
            <ChatBubbles title="Portal Assistant" messages={chatBubbleMessages} />
            {isLoading && <div className="edu-portal-assistant-typing">Thinking…</div>}
          </div>

          <div className="edu-portal-assistant-input-row">
            <input
              type="text"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={handleKeyDown}
              placeholder="Ask about the platform..."
              disabled={isLoading}
              className="edu-portal-assistant-input"
            />
            {isLoading && isConnected && (
              <button
                type="button"
                onClick={handleStop}
                aria-label="Stop generating"
                className="edu-portal-assistant-stop"
              >
                <span className="material-symbols-outlined" style={{ fontSize: "18px" }}>stop</span>
              </button>
            )}
            <button
              type="button"
              onClick={handleSend}
              disabled={isLoading || !input.trim()}
              aria-label="Send message"
              className="edu-portal-assistant-send"
            >
              <span className="material-symbols-outlined" style={{ fontSize: "18px" }}>send</span>
            </button>
          </div>
        </div>
      )}

      <button
        type="button"
        className="edu-portal-assistant-toggle"
        onClick={() => setIsOpen((v) => !v)}
        aria-label={isOpen ? "Close help assistant" : "Open help assistant"}
      >
        <span className="material-symbols-outlined" style={{ fontSize: "26px" }}>
          {isOpen ? "close" : "chat"}
        </span>
      </button>
    </div>
  );
}

export default function PortalAssistantWidget() {
  return createPortal(<PortalAssistantWidgetInner />, document.body);
}
