import { describe, it, expect, beforeEach, vi } from "vitest";
import { render, screen } from "@testing-library/react";

vi.mock("@sentry/react", () => ({
  init: vi.fn(),
  withScope: vi.fn((cb) => {
    const scope = { setTag: vi.fn(), setExtras: vi.fn(), setContext: vi.fn() };
    cb(scope);
  }),
  captureException: vi.fn(),
}));

import * as Sentry from "@sentry/react";
import AppErrorBoundary from "../src/components/ErrorBoundary";
import apiClient from "../src/api/client";
import {
  scrubFrontendEvent,
  scrubFrontendBreadcrumb,
  recordLastCorrelationId,
  getLastCorrelationId,
  _resetFrontendSentryForTests,
} from "../src/observability/sentry";

describe("Phase 7 Step 7.3: Frontend Sentry & ErrorBoundary", () => {
  beforeEach(() => {
    _resetFrontendSentryForTests();
    vi.clearAllMocks();
  });

  it("scrubs PII, JWTs, headers, and query strings from Sentry events and breadcrumbs", () => {
    recordLastCorrelationId("corr-fe-7301");

    const rawEvent = {
      message: "Crash for teacher@school.edu Aadhaar 1234 5678 9012 +91 9876543210",
      user: { id: "u-9", email: "teacher@school.edu", ip_address: "10.0.0.1", username: "teacher" },
      request: {
        url: "https://eduintelai.in/api/reset?token=secret123",
        headers: { Authorization: "Bearer my-jwt-secret", Cookie: "access_token=abc" },
        cookies: { access_token: "abc" },
        data: { password: "pw", notes: "Bearer other-tok" },
      },
      extra: {
        token: "jwt-123",
        safeCount: 3,
      },
    };

    const scrubbed = scrubFrontendEvent(rawEvent);
    expect(scrubbed.message).not.toContain("teacher@school.edu");
    expect(scrubbed.message).not.toContain("1234 5678 9012");
    expect(scrubbed.message).not.toContain("9876543210");
    expect(scrubbed.user.email).toBeUndefined();
    expect(scrubbed.user.ip_address).toBeUndefined();
    expect(scrubbed.request.url).toBe("https://eduintelai.in/api/reset");
    expect(scrubbed.request.headers.Authorization).toBe("[REDACTED]");
    expect(scrubbed.request.headers.Cookie).toBe("[REDACTED]");
    expect(scrubbed.request.cookies).toBeUndefined();
    expect(scrubbed.request.data.password).toBe("[REDACTED]");
    expect(scrubbed.extra.token).toBe("[REDACTED]");
    expect(scrubbed.extra.safeCount).toBe(3);
    expect(scrubbed.tags.correlation_id).toBe("corr-fe-7301");

    const crumb = scrubFrontendBreadcrumb({
      message: "Called with jwt eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxIn0.sig",
      data: { email: "a@b.com" },
    });
    expect(crumb.message).toContain("[REDACTED_JWT]");
    expect(crumb.data.email).toBe("[REDACTED]");
  });

  it("AppErrorBoundary catches render errors, calls Sentry capture, and renders recovery UI", () => {
    recordLastCorrelationId("corr-boundary-99");
    const consoleErrorSpy = vi.spyOn(console, "error").mockImplementation(() => {});

    function BrokenComponent() {
      throw new Error("Simulated UI failure");
    }

    render(
      <AppErrorBoundary>
        <BrokenComponent />
      </AppErrorBoundary>
    );

    expect(screen.getByRole("alert")).toBeTruthy();
    expect(screen.getByText("Something went wrong")).toBeTruthy();
    expect(screen.getByText("corr-boundary-99")).toBeTruthy();
    expect(Sentry.captureException).toHaveBeenCalledTimes(1);

    consoleErrorSpy.mockRestore();
  });

  it("records X-Correlation-ID from API responses and captures 5xx errors without breaking 401 handler[0]", async () => {
    const fulfilledHandler = apiClient.interceptors.response.handlers[0].fulfilled;
    const rejectedHandler = apiClient.interceptors.response.handlers[0].rejected;

    fulfilledHandler({
      status: 200,
      headers: { "x-correlation-id": "corr-api-ok-123" },
      data: { ok: true },
    });
    expect(getLastCorrelationId()).toBe("corr-api-ok-123");

    const serverErr = {
      response: { status: 503, headers: { "x-correlation-id": "corr-api-503-456" }, data: {} },
      config: { url: "/api/rag/query?debug=1" },
    };
    await expect(rejectedHandler(serverErr)).rejects.toBe(serverErr);
    expect(getLastCorrelationId()).toBe("corr-api-503-456");
    expect(Sentry.captureException).toHaveBeenCalledTimes(1);
  });
});
