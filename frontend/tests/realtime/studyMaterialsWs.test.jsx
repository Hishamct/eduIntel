import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { render, screen, waitFor, act } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

const mocks = vi.hoisted(() => ({
  isConnected: true,
  handlers: new Map(),
  getMock: vi.fn(),
  postMock: vi.fn(),
}));

vi.mock("../../src/realtime/useWebSocket", () => ({
  useWebSocket: () => ({
    status: mocks.isConnected ? "OPEN" : "CLOSED",
    isConnected: mocks.isConnected,
    lastError: null,
    sendEvent: vi.fn(),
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
    post: mocks.postMock,
  },
}));

import StudyMaterials from "../../src/pages/teacher/StudyMaterials";
import { WS_EVENT_TYPES } from "../../src/realtime/protocol";

function emitWsEvent(type, envelope) {
  const set = mocks.handlers.get(type);
  if (set) {
    for (const handler of set) {
      handler(envelope);
    }
  }
}

describe("Phase 9 Step 9.5: StudyMaterials Live RAG Progress via WebSocket", () => {
  beforeEach(() => {
    mocks.isConnected = true;
    mocks.handlers.clear();
    mocks.getMock.mockReset();
    mocks.postMock.mockReset();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("updates ingestion status badges live on rag.progress and suppresses 3s polling while WS is connected", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });

    mocks.getMock
      .mockResolvedValueOnce({
        data: [
          {
            id: "mat-live-1",
            title: "Wave Optics Notes",
            subject: "PHYSICS",
            description: "Interference and diffraction",
            original_filename: "wave_optics.pdf",
            extracted_text: null,
            extraction_method: null,
            ingestion_status: "QUEUED",
            created_at: "2026-12-16T08:00:00Z",
          },
        ],
      })
      .mockResolvedValueOnce({
        data: [
          {
            id: "mat-live-1",
            title: "Wave Optics Notes",
            subject: "PHYSICS",
            description: "Interference and diffraction",
            original_filename: "wave_optics.pdf",
            extracted_text: "Huygens principle describes wavefront propagation.",
            extraction_method: "pdf_text",
            ingestion_status: "COMPLETED",
            created_at: "2026-12-16T08:00:00Z",
          },
        ],
      });

    render(
      <MemoryRouter>
        <StudyMaterials />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText("QUEUED")).toBeTruthy();
    });
    expect(mocks.getMock).toHaveBeenCalledTimes(1);

    // Advance 6.5s while QUEUED and WS connected -> no 3s blind polling should fire
    await vi.advanceTimersByTimeAsync(6500);
    expect(mocks.getMock).toHaveBeenCalledTimes(1);

    // Emit live PROCESSING frame
    act(() => {
      emitWsEvent(WS_EVENT_TYPES.RAG_PROGRESS, {
        type: WS_EVENT_TYPES.RAG_PROGRESS,
        payload: {
          material_id: "mat-live-1",
          job_id: "job-1",
          status: "PROCESSING",
          stage: "extracting",
        },
      });
    });
    expect(screen.getByText("INDEXING...")).toBeTruthy();
    expect(mocks.getMock).toHaveBeenCalledTimes(1);

    // Emit terminal COMPLETED frame -> badge transitions immediately & triggers canonical fetch once
    act(() => {
      emitWsEvent(WS_EVENT_TYPES.RAG_PROGRESS, {
        type: WS_EVENT_TYPES.RAG_PROGRESS,
        payload: {
          material_id: "mat-live-1",
          job_id: "job-1",
          status: "COMPLETED",
          stage: "indexed",
          chunk_count: 4,
        },
      });
    });

    await waitFor(() => {
      expect(screen.getByText("INDEXED")).toBeTruthy();
    });
    expect(mocks.getMock).toHaveBeenCalledTimes(2);
  });

  it("falls back to 3s polling automatically when WebSocket is disconnected", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    mocks.isConnected = false;

    mocks.getMock
      .mockResolvedValueOnce({
        data: [
          {
            id: "mat-fallback-1",
            title: "Cell Division Diagrams",
            subject: "BIOLOGY",
            description: "Mitosis and meiosis",
            original_filename: "cells.pdf",
            extracted_text: null,
            extraction_method: null,
            ingestion_status: "QUEUED",
            created_at: "2026-12-16T08:00:00Z",
          },
        ],
      })
      .mockResolvedValueOnce({
        data: [
          {
            id: "mat-fallback-1",
            title: "Cell Division Diagrams",
            subject: "BIOLOGY",
            description: "Mitosis and meiosis",
            original_filename: "cells.pdf",
            extracted_text: "Mitosis yields two identical diploid cells.",
            extraction_method: "pdf_text",
            ingestion_status: "COMPLETED",
            created_at: "2026-12-16T08:00:00Z",
          },
        ],
      });

    render(
      <MemoryRouter>
        <StudyMaterials />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText("QUEUED")).toBeTruthy();
    });

    await vi.advanceTimersByTimeAsync(3100);

    await waitFor(() => {
      expect(screen.getByText("INDEXED")).toBeTruthy();
    });
    expect(mocks.getMock).toHaveBeenCalledTimes(2);
  });
});
