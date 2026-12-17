/**
 * frontend/src/components/NotificationCenter.jsx
 *
 * Phase 9 Step 9.7: Real-Time Persistent Notification Bell & Popover Center.
 *
 * - Hydrates recent inbox notifications via REST (`GET /notifications/`).
 * - Subscribes to `notification.created`, `notification.read`, and
 *   `notification.read_all` over the single shared `/ws` connection.
 * - Uses WebSocket `notification.mark_read` / `notification.mark_all_read` when
 *   connected, and falls back to REST `PATCH` / `POST` when disconnected.
 */

import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import apiClient from "../api/client";
import { WS_EVENT_TYPES } from "../realtime/protocol";
import { useWebSocket } from "../realtime/useWebSocket";
import { WS_STATUS } from "../realtime/wsClient";

const SEVERITY_COLORS = {
  critical: "#EF4444",
  warning: "#F59E0B",
  info: "#2563EB",
};

const CATEGORY_LABELS = {
  attendance: "Attendance",
  grading: "Grading",
  homework: "Homework",
  assignment: "Assignment",
  timetable: "Timetable",
  announcement: "Announcement",
  exam: "Exam",
  rag: "Study Material",
  system: "System",
};

function formatTimestamp(isoString) {
  if (!isoString) return "";
  try {
    const date = new Date(isoString);
    if (Number.isNaN(date.getTime())) return "";
    return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  } catch {
    return "";
  }
}

export default function NotificationCenter({
  enabled = true,
  wsClientOptions = {},
  initialUnreadCount = 0,
}) {
  const navigate = useNavigate();
  const [isOpen, setIsOpen] = useState(false);
  const [items, setItems] = useState([]);
  const [unreadCount, setUnreadCount] = useState(initialUnreadCount);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const containerRef = useRef(null);

  const { status, sendEvent, subscribe } = useWebSocket({
    path: "/ws",
    enabled,
    clientOptions: wsClientOptions,
  });

  // Initial REST catch-up when enabled
  useEffect(() => {
    if (!enabled) {
      return undefined;
    }
    let active = true;
    async function loadNotifications() {
      setLoading(true);
      setError("");
      try {
        const res = await apiClient.get("/notifications/", {
          params: { limit: 30 },
        });
        if (!active) return;
        const data = res?.data || {};
        setItems(Array.isArray(data.items) ? data.items : []);
        if (typeof data.unread_count === "number") {
          setUnreadCount(data.unread_count);
        }
      } catch {
        if (!active) return;
        setError("Unable to load notifications");
      } finally {
        if (active) {
          setLoading(false);
        }
      }
    }
    loadNotifications();
    return () => {
      active = false;
    };
  }, [enabled]);

  // Real-time WebSocket event subscriptions
  useEffect(() => {
    if (!enabled) {
      return undefined;
    }

    const unsubCreated = subscribe(WS_EVENT_TYPES.NOTIFICATION_CREATED, (envelope) => {
      const payload = envelope?.payload || {};
      const incoming = payload.notification;
      if (incoming && incoming.id) {
        setItems((prev) => {
          const withoutDup = prev.filter((n) => n.id !== incoming.id);
          return [incoming, ...withoutDup].slice(0, 30);
        });
      }
      if (typeof payload.unread_count === "number") {
        setUnreadCount(payload.unread_count);
      } else if (incoming && !incoming.read_at) {
        setUnreadCount((prev) => prev + 1);
      }
    });

    const unsubRead = subscribe(WS_EVENT_TYPES.NOTIFICATION_READ, (envelope) => {
      const payload = envelope?.payload || {};
      const targetId = payload.notification_id;
      const readAt = payload.read_at || new Date().toISOString();
      if (targetId) {
        setItems((prev) =>
          prev.map((item) =>
            item.id === targetId && !item.read_at ? { ...item, read_at: readAt } : item
          )
        );
      }
      if (typeof payload.unread_count === "number") {
        setUnreadCount(payload.unread_count);
      }
    });

    const unsubReadAll = subscribe(WS_EVENT_TYPES.NOTIFICATION_READ_ALL, (envelope) => {
      const payload = envelope?.payload || {};
      const nowIso = new Date().toISOString();
      setItems((prev) =>
        prev.map((item) => (item.read_at ? item : { ...item, read_at: nowIso }))
      );
      if (typeof payload.unread_count === "number") {
        setUnreadCount(payload.unread_count);
      } else {
        setUnreadCount(0);
      }
    });

    return () => {
      unsubCreated();
      unsubRead();
      unsubReadAll();
    };
  }, [enabled, subscribe]);

  // Close popover on outside click
  useEffect(() => {
    function handleClickOutside(event) {
      if (containerRef.current && !containerRef.current.contains(event.target)) {
        setIsOpen(false);
      }
    }
    document.addEventListener("mousedown", handleClickOutside);
    return () => document.removeEventListener("mousedown", handleClickOutside);
  }, []);

  const handleMarkRead = async (notificationId, event) => {
    if (event) {
      event.stopPropagation();
    }
    if (!notificationId) return;

    const alreadyRead = items.find((item) => item.id === notificationId)?.read_at;
    if (status === WS_STATUS.OPEN) {
      const sent = sendEvent(WS_EVENT_TYPES.NOTIFICATION_MARK_READ, {
        notification_id: notificationId,
      });
      if (sent) {
        if (!alreadyRead) {
          const nowIso = new Date().toISOString();
          setItems((prev) =>
            prev.map((item) =>
              item.id === notificationId ? { ...item, read_at: nowIso } : item
            )
          );
          setUnreadCount((prev) => Math.max(0, prev - 1));
        }
        return;
      }
    }

    try {
      const res = await apiClient.patch(`/notifications/${notificationId}/read`);
      const data = res?.data || {};
      const readAt = data.read_at || new Date().toISOString();
      setItems((prev) =>
        prev.map((item) => (item.id === notificationId ? { ...item, read_at: readAt } : item))
      );
      if (typeof data.unread_count === "number") {
        setUnreadCount(data.unread_count);
      } else if (!alreadyRead) {
        setUnreadCount((prev) => Math.max(0, prev - 1));
      }
    } catch {
      setError("Failed to mark notification as read");
    }
  };

  const handleMarkAllRead = async () => {
    if (status === WS_STATUS.OPEN) {
      const sent = sendEvent(WS_EVENT_TYPES.NOTIFICATION_MARK_ALL_READ, {});
      if (sent) {
        const nowIso = new Date().toISOString();
        setItems((prev) =>
          prev.map((item) => (item.read_at ? item : { ...item, read_at: nowIso }))
        );
        setUnreadCount(0);
        return;
      }
    }

    try {
      const res = await apiClient.post("/notifications/read-all");
      const data = res?.data || {};
      const nowIso = new Date().toISOString();
      setItems((prev) =>
        prev.map((item) => (item.read_at ? item : { ...item, read_at: nowIso }))
      );
      setUnreadCount(typeof data.unread_count === "number" ? data.unread_count : 0);
    } catch {
      setError("Failed to mark all notifications as read");
    }
  };

  const handleNotificationSelect = async (item) => {
    if (!item.read_at) {
      await handleMarkRead(item.id);
    }
    setIsOpen(false);
    if (item.target_url) {
      navigate(item.target_url);
    }
  };

  return (
    <div ref={containerRef} style={{ position: "relative" }}>
      <button
        type="button"
        onClick={() => setIsOpen((prev) => !prev)}
        title="Notifications"
        aria-label="Notifications"
        aria-expanded={isOpen}
        data-testid="notification-bell-button"
        style={{
          position: "relative",
          width: "40px",
          height: "40px",
          borderRadius: "12px",
          border: "1px solid rgba(226, 232, 240, 0.8)",
          backgroundColor: "rgba(255, 255, 255, 0.7)",
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
          cursor: "pointer",
          color: "#475569",
          transition: "all 0.2s ease",
        }}
        onMouseEnter={(e) => {
          e.currentTarget.style.backgroundColor = "#FFFFFF";
          e.currentTarget.style.color = "#0F172A";
        }}
        onMouseLeave={(e) => {
          e.currentTarget.style.backgroundColor = "rgba(255, 255, 255, 0.7)";
          e.currentTarget.style.color = "#475569";
        }}
      >
        <span className="material-symbols-outlined" style={{ fontSize: "20px" }}>
          notifications
        </span>
        {unreadCount > 0 && (
          <span
            data-testid="notification-unread-badge"
            style={{
              position: "absolute",
              top: "-4px",
              right: "-4px",
              minWidth: "18px",
              height: "18px",
              padding: "0 4px",
              borderRadius: "999px",
              backgroundColor: "#EF4444",
              color: "#FFFFFF",
              fontSize: "10px",
              fontWeight: 700,
              display: "flex",
              alignItems: "center",
              justifyContent: "center",
              boxShadow: "0 2px 4px rgba(239, 68, 68, 0.35)",
            }}
          >
            {unreadCount > 99 ? "99+" : unreadCount}
          </span>
        )}
      </button>

      {isOpen && (
        <div
          role="region"
          aria-label="Notification Center"
          data-testid="notification-popover"
          style={{
            position: "absolute",
            right: 0,
            top: "calc(100% + 8px)",
            width: "360px",
            maxHeight: "440px",
            backgroundColor: "rgba(255, 255, 255, 0.98)",
            backdropFilter: "blur(16px)",
            border: "1px solid rgba(226, 232, 240, 0.9)",
            borderRadius: "16px",
            boxShadow: "0 16px 36px -6px rgba(15, 23, 42, 0.16)",
            zIndex: 120,
            display: "flex",
            flexDirection: "column",
            overflow: "hidden",
          }}
        >
          <div
            style={{
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              padding: "12px 16px",
              borderBottom: "1px solid #E2E8F0",
            }}
          >
            <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
              <span style={{ fontSize: "14px", fontWeight: 700, color: "#0F172A" }}>
                Notifications
              </span>
              <span
                style={{
                  fontSize: "11px",
                  fontWeight: 600,
                  color: status === WS_STATUS.OPEN ? "#059669" : "#64748B",
                  backgroundColor:
                    status === WS_STATUS.OPEN ? "#ECFDF5" : "#F1F5F9",
                  padding: "2px 8px",
                  borderRadius: "999px",
                }}
              >
                {status === WS_STATUS.OPEN ? "Live" : "Offline"}
              </span>
            </div>

            <button
              type="button"
              onClick={handleMarkAllRead}
              disabled={unreadCount === 0}
              style={{
                background: "transparent",
                border: "none",
                fontSize: "12px",
                fontWeight: 600,
                color: unreadCount === 0 ? "#94A3B8" : "#2563EB",
                cursor: unreadCount === 0 ? "default" : "pointer",
              }}
            >
              Mark all read
            </button>
          </div>

          <div style={{ overflowY: "auto", maxHeight: "360px", padding: "8px" }}>
            {loading && items.length === 0 && (
              <p
                style={{
                  fontSize: "13px",
                  color: "#64748B",
                  textAlign: "center",
                  padding: "20px 12px",
                  margin: 0,
                }}
              >
                Loading notifications...
              </p>
            )}

            {error && (
              <p
                role="alert"
                style={{
                  fontSize: "12px",
                  color: "#DC2626",
                  backgroundColor: "#FEF2F2",
                  borderRadius: "8px",
                  padding: "8px 10px",
                  margin: "4px 4px 8px 4px",
                }}
              >
                {error}
              </p>
            )}

            {!loading && items.length === 0 && (
              <p
                style={{
                  fontSize: "13px",
                  color: "#64748B",
                  textAlign: "center",
                  padding: "24px 12px",
                  margin: 0,
                }}
              >
                You&apos;re all caught up.
              </p>
            )}

            {items.map((item) => {
              const isUnread = !item.read_at;
              const accentColor = SEVERITY_COLORS[item.severity] || SEVERITY_COLORS.info;
              const categoryLabel = CATEGORY_LABELS[item.category] || item.category || "Notice";
              return (
                <div
                  key={item.id}
                  onClick={() => handleNotificationSelect(item)}
                  role="button"
                  tabIndex={0}
                  onKeyDown={(e) => {
                    if (e.key === "Enter" || e.key === " ") {
                      e.preventDefault();
                      handleNotificationSelect(item);
                    }
                  }}
                  style={{
                    display: "flex",
                    flexDirection: "column",
                    gap: "4px",
                    padding: "10px 12px",
                    marginBottom: "4px",
                    borderRadius: "10px",
                    backgroundColor: isUnread ? "#F8FAFC" : "#FFFFFF",
                    border: isUnread
                      ? "1px solid rgba(37, 99, 235, 0.18)"
                      : "1px solid transparent",
                    cursor: "pointer",
                  }}
                >
                  <div
                    style={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: "8px",
                    }}
                  >
                    <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                      <span
                        style={{
                          width: "8px",
                          height: "8px",
                          borderRadius: "999px",
                          backgroundColor: accentColor,
                          flexShrink: 0,
                        }}
                      />
                      <span
                        style={{
                          fontSize: "10px",
                          fontWeight: 700,
                          textTransform: "uppercase",
                          color: "#64748B",
                        }}
                      >
                        {categoryLabel}
                      </span>
                    </div>
                    <span style={{ fontSize: "11px", color: "#94A3B8" }}>
                      {formatTimestamp(item.created_at)}
                    </span>
                  </div>

                  <div
                    style={{
                      display: "flex",
                      alignItems: "flex-start",
                      justifyContent: "space-between",
                      gap: "8px",
                    }}
                  >
                    <div>
                      <p
                        style={{
                          margin: 0,
                          fontSize: "13px",
                          fontWeight: isUnread ? 700 : 500,
                          color: "#0F172A",
                        }}
                      >
                        {item.title}
                      </p>
                      <p
                        style={{
                          margin: "2px 0 0 0",
                          fontSize: "12px",
                          color: "#475569",
                          lineHeight: 1.4,
                        }}
                      >
                        {item.body}
                      </p>
                    </div>
                    {isUnread && (
                      <button
                        type="button"
                        onClick={(e) => handleMarkRead(item.id, e)}
                        style={{
                          flexShrink: 0,
                          backgroundColor: "#EFF6FF",
                          color: "#2563EB",
                          border: "1px solid #BFDBFE",
                          borderRadius: "6px",
                          padding: "3px 7px",
                          fontSize: "11px",
                          fontWeight: 600,
                          cursor: "pointer",
                        }}
                      >
                        Mark read
                      </button>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
