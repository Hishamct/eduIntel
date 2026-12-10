import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import StudyMaterials from "../src/pages/teacher/StudyMaterials";
import apiClient from "../src/api/client";

vi.mock("../src/api/client", () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
  },
}));

describe("StudyMaterials async RAG indexing UI", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("renders queued and indexed ingestion status badges and polls until settled", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });

    apiClient.get
      .mockResolvedValueOnce({
        data: [
          {
            id: "mat-queued",
            title: "Thermodynamics PDF",
            subject: "PHYSICS",
            description: "Lecture 1",
            original_filename: "thermo.pdf",
            extracted_text: null,
            extraction_method: null,
            ingestion_status: "QUEUED",
            created_at: "2026-12-07T10:00:00Z",
          },
        ],
      })
      .mockResolvedValueOnce({
        data: [
          {
            id: "mat-queued",
            title: "Thermodynamics PDF",
            subject: "PHYSICS",
            description: "Lecture 1",
            original_filename: "thermo.pdf",
            extracted_text: "First law of thermodynamics.",
            extraction_method: "pdf_text",
            ingestion_status: "COMPLETED",
            created_at: "2026-12-07T10:00:00Z",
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
    expect(apiClient.get).toHaveBeenCalledTimes(2);
  });
});
