import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { render, screen, fireEvent, waitFor, act } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

const mocks = vi.hoisted(() => ({
  isConnected: true,
  sendEvent: vi.fn(),
  handlers: new Map(),
  getMock: vi.fn(),
  patchMock: vi.fn(),
  postMock: vi.fn(),
}));

vi.mock("../../src/realtime/useWebSocket", () => ({
  useWebSocket: ({ enabled } = {}) => ({
    status: enabled === false ? "CLOSED" : mocks.isConnected ? "OPEN" : "CLOSED",
    isConnected: enabled === false ? false : mocks.isConnected,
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
    get: mocks.getMock,
    patch: mocks.patchMock,
    post: mocks.postMock,
  },
}));

import NotificationCenter from "../../src/components/NotificationCenter";
import TopBar from "../../src/components/ui/TopBar";
import { WS_EVENT_TYPES } from "../../src/realtime/protocol";

function emitWsEvent(type, envelope) {
  const set = mocks.handlers.get(type);
  if (set) {
    for (const handler of set) {
      handler(envelope);
    }
  }
}

describe("Phase 9 Step 9.7: NotificationCenter & TopBar Bell Sync", () => {
  beforeEach(() => {
    mocks.isConnected = true;
    mocks.sendEvent.mockReset();
    mocks.sendEvent.mockReturnValue(true);
    mocks.handlers.clear();
    mocks.getMock.mockReset();
    mocks.patchMock.mockReset();
    mocks.postMock.mockReset();
    sessionStorage.clear();
  });

  afterEach(() => {
    sessionStorage.clear();
  });

  it("never triggers GET /notifications/ on unauthenticated TopBar renders", () => {
    render(
      <MemoryRouter>
        <TopBar notificationsCount={0} />
      </MemoryRouter>
    );

    expect(mocks.getMock).not.toHaveBeenCalled();
    expect(screen.getByTitle("Notifications")).toBeTruthy();
  });

  it("hydrates notifications, updates live on WS events, and syncs read actions over WS", async () => {
    mocks.getMock.mockResolvedValueOnce({
      data: {
        items: [
          {
            id: "notif-1",
            category: "attendance",
            severity: "warning",
            title: "Attendance Alert",
            body: "You were marked absent today.",
            target_url: "/student",
            read_at: null,
            created_at: "2026-12-16T09:00:00Z",
          },
        ],
        unread_count: 1,
      },
    });

    render(
      <MemoryRouter>
        <NotificationCenter enabled />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByTestId("notification-unread-badge").textContent).toBe("1");
    });

    // Live notification.created from another role
    act(() => {
      emitWsEvent(WS_EVENT_TYPES.NOTIFICATION_CREATED, {
        payload: {
          notification: {
            id: "notif-2",
            category: "homework",
            severity: "info",
            title: "Homework Graded: Kinematics",
            body: "Score 48/50",
            target_url: "/student",
            read_at: null,
            created_at: "2026-12-16T09:05:00Z",
          },
          unread_count: 2,
        },
      });
    });

    expect(screen.getByTestId("notification-unread-badge").textContent).toBe("2");

    // Open popover
    fireEvent.click(screen.getByTestId("notification-bell-button"));
    expect(screen.getByText("Homework Graded: Kinematics")).toBeTruthy();
    expect(screen.getByText("Attendance Alert")).toBeTruthy();

    // Mark first unread item read via WS
    const markReadButtons = screen.getAllByText("Mark read");
    fireEvent.click(markReadButtons[0]);

    expect(mocks.sendEvent).toHaveBeenCalledWith(
      WS_EVENT_TYPES.NOTIFICATION_MARK_READ,
      { notification_id: "notif-2" }
    );
    expect(screen.getByTestId("notification-unread-badge").textContent).toBe("1");

    // Multi-tab notification.read event syncs remaining unread item cleanly
    act(() => {
      emitWsEvent(WS_EVENT_TYPES.NOTIFICATION_READ, {
        payload: {
          notification_id: "notif-1",
          read_at: "2026-12-16T09:10:00Z",
          unread_count: 0,
        },
      });
    });

    expect(screen.queryByTestId("notification-unread-badge")).toBeNull();
  });

  it("falls back to REST PATCH/POST read endpoints when WebSocket is disconnected", async () => {
    mocks.isConnected = false;
    mocks.getMock.mockResolvedValueOnce({
      data: {
        items: [
          {
            id: "notif-offline-1",
            category: "assignment",
            severity: "info",
            title: "New Physics Assignment",
            body: "Solve 5 problems",
            read_at: null,
            created_at: "2026-12-16T08:00:00Z",
          },
          {
            id: "notif-offline-2",
            category: "timetable",
            severity: "info",
            title: "Timetable Updated",
            body: "Period 3 swapped",
            read_at: null,
            created_at: "2026-12-16T08:10:00Z",
          },
        ],
        unread_count: 2,
      },
    });
    mocks.patchMock.mockResolvedValueOnce({
      data: {
        notification_id: "notif-offline-1",
        read_at: "2026-12-16T08:15:00Z",
        unread_count: 1,
      },
    });
    mocks.postMock.mockResolvedValueOnce({
      data: {
        marked_count: 1,
        unread_count: 0,
      },
    });

    render(
      <MemoryRouter>
        <NotificationCenter enabled />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByTestId("notification-unread-badge").textContent).toBe("2");
    });

    fireEvent.click(screen.getByTestId("notification-bell-button"));
    const readButtons = screen.getAllByText("Mark read");
    fireEvent.click(readButtons[0]);

    await waitFor(() => {
      expect(mocks.patchMock).toHaveBeenCalledWith(
        "/notifications/notif-offline-1/read"
      );
      expect(screen.getByTestId("notification-unread-badge").textContent).toBe("1");
    });

    fireEvent.click(screen.getByText("Mark all read"));
    await waitFor(() => {
      expect(mocks.postMock).toHaveBeenCalledWith("/notifications/read-all");
      expect(screen.queryByTestId("notification-unread-badge")).toBeNull();
    });
  });
});
