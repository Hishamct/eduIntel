/**
 * frontend/src/realtime/protocol.js
 *
 * Phase 9 Step 9.1: Versioned WebSocket Envelope Schema, Close Codes & URL Resolution.
 */

export const WS_PROTOCOL_VERSION = 1;

export const WS_EVENT_TYPES = Object.freeze({
  SYSTEM_WELCOME: "system.welcome",
  SYSTEM_PING: "system.ping",
  SYSTEM_PONG: "system.pong",
  SYSTEM_ACK: "system.ack",
  SYSTEM_ERROR: "system.error",
  SYSTEM_CLOSING: "system.closing",
  AI_PROMPT: "ai.prompt",
  AI_CANCEL: "ai.cancel",
  AI_STARTED: "ai.started",
  AI_TOKEN: "ai.token",
  AI_DONE: "ai.done",
  AI_ERROR: "ai.error",
  CLASSROOM_JOIN: "classroom.join",
  CLASSROOM_LEAVE: "classroom.leave",
  CLASSROOM_ANNOUNCE: "classroom.announce",
  CLASSROOM_JOINED: "classroom.joined",
  CLASSROOM_LEFT: "classroom.left",
  CLASSROOM_ROSTER: "classroom.roster",
  CLASSROOM_ANNOUNCEMENT: "classroom.announcement",
  RAG_PROGRESS: "rag.progress",
  JOB_STATUS: "job.status",
  EXAM_SUBMIT: "exam.submit",
  EXAM_SYNC: "exam.sync",
  EXAM_STARTED: "exam.started",
  EXAM_QUESTION: "exam.question",
  EXAM_TICK: "exam.tick",
  EXAM_RECEIPT: "exam.receipt",
  EXAM_PROGRESS: "exam.progress",
  EXAM_ENDED: "exam.ended",
  EXAM_STATE: "exam.state",
  NOTIFICATION_CREATED: "notification.created",
  NOTIFICATION_READ: "notification.read",
  NOTIFICATION_READ_ALL: "notification.read_all",
  NOTIFICATION_MARK_READ: "notification.mark_read",
  NOTIFICATION_MARK_ALL_READ: "notification.mark_all_read",
});

export const WS_CLOSE_CODES = Object.freeze({
  NORMAL: 1000,
  GOING_AWAY: 1001,
  PROTOCOL_ERROR: 1002,
  UNSUPPORTED_DATA: 1003,
  INVALID_PAYLOAD: 1007,
  POLICY_VIOLATION: 1008,
  MESSAGE_TOO_BIG: 1009,
  TRY_AGAIN_LATER: 1013,
  HEARTBEAT_TIMEOUT: 4000,
  CONNECTION_LIMIT_EXCEEDED: 4008,
  UNAUTHORIZED: 4401,
  FORBIDDEN: 4403,
});

export const WS_NON_RETRYABLE_CLOSE_CODES = new Set([
  WS_CLOSE_CODES.NORMAL,
  WS_CLOSE_CODES.POLICY_VIOLATION,
  WS_CLOSE_CODES.CONNECTION_LIMIT_EXCEEDED,
  WS_CLOSE_CODES.UNAUTHORIZED,
  WS_CLOSE_CODES.FORBIDDEN,
]);

/**
 * Resolves the target WebSocket URL from `VITE_API_URL` (supporting both full
 * backend origins like `http://localhost:8000` and relative reverse-proxy bases
 * like `/api` behind Caddy).
 */
export function resolveWebSocketUrl(path = "/ws", options = {}) {
  const normalizedPath = path.startsWith("/") ? path : `/${path}`;
  const rawBase =
    options.apiUrl !== undefined
      ? options.apiUrl
      : import.meta.env.VITE_API_URL || "http://localhost:8000";

  const trimmedBase = String(rawBase || "").trim();
  if (trimmedBase.startsWith("http://") || trimmedBase.startsWith("https://")) {
    const parsed = new URL(trimmedBase);
    const wsProtocol = parsed.protocol === "https:" ? "wss:" : "ws:";
    const prefix = parsed.pathname === "/" ? "" : parsed.pathname.replace(/\/+$/, "");
    return `${wsProtocol}//${parsed.host}${prefix}${normalizedPath}`;
  }

  const loc =
    options.location ||
    (typeof window !== "undefined"
      ? window.location
      : { protocol: "http:", host: "localhost:5173" });

  const wsProtocol = loc.protocol === "https:" ? "wss:" : "ws:";
  let prefix = trimmedBase === "/" ? "" : trimmedBase.replace(/\/+$/, "");
  if (prefix && !prefix.startsWith("/")) {
    prefix = `/${prefix}`;
  }
  return `${wsProtocol}//${loc.host}${prefix}${normalizedPath}`;
}

export function buildClientEnvelope(type, payload = {}, correlationId = null) {
  const envelope = {
    type,
    version: WS_PROTOCOL_VERSION,
    payload: payload && typeof payload === "object" ? payload : {},
    timestamp: new Date().toISOString(),
  };
  if (correlationId && typeof correlationId === "string") {
    envelope.correlation_id = correlationId;
  }
  return envelope;
}

export function parseServerEnvelope(rawData) {
  if (typeof rawData !== "string" || !rawData.trim()) {
    return null;
  }
  try {
    const decoded = JSON.parse(rawData);
    if (
      !decoded ||
      typeof decoded !== "object" ||
      Array.isArray(decoded) ||
      typeof decoded.type !== "string" ||
      decoded.version !== WS_PROTOCOL_VERSION
    ) {
      return null;
    }
    return decoded;
  } catch {
    return null;
  }
}
