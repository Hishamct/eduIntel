import { describe, it, expect, beforeEach, vi } from "vitest";
import { render, screen, fireEvent, waitFor, act } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";

const mocks = vi.hoisted(() => ({
  isConnected: true,
  sendEvent: vi.fn(),
  handlers: new Map(),
  getMock: vi.fn(),
  postMock: vi.fn(),
}));

vi.mock("../../src/realtime/useWebSocket", () => ({
  useWebSocket: () => ({
    status: mocks.isConnected ? "OPEN" : "CLOSED",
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
    get: mocks.getMock,
    post: mocks.postMock,
  },
}));

import StudentLiveExams from "../../src/pages/student/LiveExams";
import TeacherLiveExams from "../../src/pages/teacher/LiveExams";
import { WS_EVENT_TYPES } from "../../src/realtime/protocol";

function emitWsEvent(type, payload) {
  const set = mocks.handlers.get(type);
  if (set) {
    for (const handler of set) {
      handler(payload);
    }
  }
}

describe("Phase 9 Step 9.6: Live Examinations UI & WebSocket Sync", () => {
  beforeEach(() => {
    mocks.isConnected = true;
    mocks.sendEvent.mockReset();
    mocks.sendEvent.mockReturnValue(true);
    mocks.handlers.clear();
    mocks.getMock.mockReset();
    mocks.postMock.mockReset();
  });

  it("submits live student answers via WS, renders saved receipt, syncs countdown, and locks on exam.ended", async () => {
    const examId = "11111111-1111-1111-1111-111111111111";
    const questionId = "22222222-2222-2222-2222-222222222222";

    mocks.getMock.mockImplementation((url) => {
      if (url === "/exams/") {
        return Promise.resolve({
          data: [
            {
              id: examId,
              title: "Wave Optics Quiz",
              subject: "PHYSICS",
              class_section: "10-A",
              duration_seconds: 180,
              status: "LIVE",
              seconds_remaining: 95,
              question_count: 1,
              total_marks: 2,
              created_at: "2026-12-16T09:00:00Z",
            },
          ],
        });
      }
      return Promise.resolve({
        data: {
          id: examId,
          title: "Wave Optics Quiz",
          subject: "PHYSICS",
          class_section: "10-A",
          duration_seconds: 180,
          status: "LIVE",
          seconds_remaining: 95,
          question_count: 1,
          total_marks: 2,
          created_at: "2026-12-16T09:00:00Z",
          questions: [
            {
              id: questionId,
              question_order: 1,
              prompt_text: "Which phenomenon proves light is transverse?",
              options: ["Polarization", "Refraction"],
              marks: 2,
              correct_option_index: null,
            },
          ],
          my_submissions: [],
          earned_marks: null,
        },
      });
    });

    render(
      <MemoryRouter>
        <StudentLiveExams />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText(/Which phenomenon proves light is transverse/)).toBeTruthy();
    });
    expect(screen.getByTestId("student-exam-timer").textContent).toBe("01:35");

    // Server tick adjusts countdown cleanly
    act(() => {
      emitWsEvent(WS_EVENT_TYPES.EXAM_TICK, {
        payload: { exam_id: examId, seconds_remaining: 42 },
      });
    });
    expect(screen.getByTestId("student-exam-timer").textContent).toBe("00:42");

    // Clicking option dispatches exam.submit
    fireEvent.click(screen.getByText("Polarization"));
    const submitCall = mocks.sendEvent.mock.calls.find(
      ([eventType]) => eventType === WS_EVENT_TYPES.EXAM_SUBMIT
    );
    expect(submitCall).toBeTruthy();
    expect(submitCall[1].question_id).toBe(questionId);
    expect(submitCall[1].selected_option_index).toBe(0);

    // Server receipt locks question & renders Saved Receipt
    act(() => {
      emitWsEvent(WS_EVENT_TYPES.EXAM_RECEIPT, {
        payload: {
          exam_id: examId,
          question_id: questionId,
          status: "ACCEPTED",
          selected_option_index: 0,
        },
      });
    });
    expect(screen.getByText("Saved Receipt")).toBeTruthy();
    expect(screen.getByText("Polarization").disabled).toBe(true);

    // exam.ended freezes timer cleanly
    act(() => {
      emitWsEvent(WS_EVENT_TYPES.EXAM_ENDED, {
        payload: { exam_id: examId, seconds_remaining: 0, questions: [] },
      });
    });
    expect(screen.getByTestId("student-exam-timer").textContent).toBe("00:00");
  });

  it("falls back to HTTP POST /exams/{id}/submit when WebSocket is disconnected", async () => {
    mocks.isConnected = false;
    const examId = "33333333-3333-3333-3333-333333333333";
    const questionId = "44444444-4444-4444-4444-444444444444";

    mocks.getMock.mockImplementation((url) => {
      if (url === "/exams/") {
        return Promise.resolve({
          data: [{ id: examId, title: "Fallback Quiz", status: "LIVE", class_section: "10-A" }],
        });
      }
      return Promise.resolve({
        data: {
          id: examId,
          title: "Fallback Quiz",
          subject: "MATH",
          class_section: "10-A",
          status: "LIVE",
          seconds_remaining: 60,
          total_marks: 1,
          questions: [
            {
              id: questionId,
              question_order: 1,
              prompt_text: "2 + 2 = ?",
              options: ["3", "4"],
              marks: 1,
            },
          ],
          my_submissions: [],
        },
      });
    });
    mocks.postMock.mockResolvedValueOnce({
      data: {
        exam_id: examId,
        question_id: questionId,
        status: "ACCEPTED",
        selected_option_index: 1,
      },
    });

    render(
      <MemoryRouter>
        <StudentLiveExams />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText("4")).toBeTruthy();
    });
    fireEvent.click(screen.getByText("4"));

    await waitFor(() => {
      expect(mocks.postMock).toHaveBeenCalledWith(
        `/exams/${examId}/submit`,
        expect.objectContaining({
          question_id: questionId,
          selected_option_index: 1,
        })
      );
    });
  });

  it("renders teacher monitor counters updating live on exam.progress", async () => {
    const examId = "55555555-5555-5555-5555-555555555555";
    mocks.getMock.mockImplementation((url) => {
      if (url === "/exams/") {
        return Promise.resolve({
          data: [
            {
              id: examId,
              title: "Bio Quiz",
              class_section: "10-A",
              status: "LIVE",
              seconds_remaining: 120,
            },
          ],
        });
      }
      return Promise.resolve({
        data: {
          id: examId,
          title: "Bio Quiz",
          class_section: "10-A",
          status: "LIVE",
          seconds_remaining: 120,
          participant_count: 1,
          total_submissions: 1,
        },
      });
    });

    render(
      <MemoryRouter>
        <TeacherLiveExams />
      </MemoryRouter>
    );

    await waitFor(() => {
      expect(screen.getByText("Bio Quiz (10-A)")).toBeTruthy();
    });

    act(() => {
      emitWsEvent(WS_EVENT_TYPES.EXAM_PROGRESS, {
        payload: { exam_id: examId, submission_count: 7, participant_count: 4 },
      });
    });
    expect(screen.getByText("4")).toBeTruthy();
    expect(screen.getByText("7")).toBeTruthy();
  });
});
