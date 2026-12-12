import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";

vi.mock("../src/observability/sentry", () => ({
  captureFrontendException: vi.fn(),
  getLastCorrelationId: vi.fn(() => null),
  recordLastCorrelationId: vi.fn(),
}));

import PageLoader from "../src/components/PageLoader";
import App from "../src/App";

describe("Phase 7.6 Frontend Route Code-Splitting", () => {
  beforeEach(() => {
    window.history.pushState({}, "", "/login");
  });

  it("renders accessible loading indicator in PageLoader", () => {
    render(<PageLoader />);
    const loader = screen.getByRole("status");
    expect(loader.textContent).toContain("Loading workspace...");
  });

  it("renders eager Login route immediately without waiting on Suspense", () => {
    render(<App />);
    const heading = screen.getByRole("heading", { name: /EduIntel AI/i });
    expect(heading).toBeTruthy();
  });

  it("lazily resolves secondary routes wrapped in Suspense", async () => {
    window.history.pushState({}, "", "/signup");
    render(<App />);

    await waitFor(() => {
      expect(screen.getByText(/Public Registration Closed/i)).toBeTruthy();
    });
  });
});
