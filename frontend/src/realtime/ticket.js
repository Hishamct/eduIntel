/**
 * frontend/src/realtime/ticket.js
 *
 * Phase 9 Step 9.2: Ephemeral Single-Use WebSocket Ticket Exchange Helpers.
 */

import apiClient from "../api/client";

export function appendTicketQueryParam(wsUrl, ticket) {
  const encoded = encodeURIComponent(String(ticket || ""));
  try {
    const parsed = new URL(wsUrl);
    parsed.searchParams.set("ticket", String(ticket || ""));
    return parsed.toString();
  } catch {
    const separator = wsUrl.includes("?") ? "&" : "?";
    return `${wsUrl}${separator}ticket=${encoded}`;
  }
}

export function isTerminalTicketAuthError(err) {
  const status = err?.response?.status ?? err?.status;
  return status === 401 || status === 403;
}

export function createApiTicketProvider(client = apiClient) {
  return async () => {
    const response = await client.post("/ws/ticket");
    const data = response?.data;
    if (!data || typeof data.ticket !== "string" || !data.ticket.trim()) {
      throw new Error("Invalid WebSocket ticket response from server.");
    }
    return {
      ticket: data.ticket.trim(),
      wsPath: data.ws_path || "/ws",
      expiresInSeconds: data.expires_in_seconds,
      institutionId: data.institution_id,
      role: data.role,
    };
  };
}
