/**
 * frontend/src/observability/sentry.js
 *
 * Phase 7 Step 7.3: PII-Scrubbed Sentry Frontend Monitoring.
 * - Fails soft (inert no-op) unless `VITE_SENTRY_DSN` is explicitly configured.
 * - Never sends default PII, JWTs, Authorization headers, email addresses,
 *   Aadhaar/PAN strings, or phone numbers.
 * - Tags frontend exceptions with the latest backend `X-Correlation-ID` response header.
 */

import * as Sentry from "@sentry/react";

const EMAIL_RE = /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g;
const JWT_RE = /\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{2,}\b/g;
const BEARER_RE = /(Bearer\s+)[A-Za-z0-9\-._~+/]+=*/gi;
const AADHAAR_RE = /(?<!\d)\d{4}[\s-]?\d{4}[\s-]?\d{4}(?!\d)/g;
const INDIA_PHONE_RE = /(?<!\d)(?:\+91[\s-]?|0)?[6-9]\d{9}(?!\d)/g;

const SENSITIVE_KEYS = [
  "password",
  "passwd",
  "secret",
  "token",
  "authorization",
  "cookie",
  "email",
  "phone",
  "aadhaar",
  "pan",
  "payload",
  "envelope",
];

let lastCorrelationId = null;
let initialized = false;

export function recordLastCorrelationId(id) {
  if (typeof id === "string" && /^[a-zA-Z0-9._-]{8,64}$/.test(id.trim())) {
    lastCorrelationId = id.trim();
  }
}

export function getLastCorrelationId() {
  return lastCorrelationId;
}

export function scrubPiiString(value) {
  if (typeof value !== "string" || !value) {
    return value;
  }
  return value
    .replace(BEARER_RE, "$1[REDACTED]")
    .replace(JWT_RE, "[REDACTED_JWT]")
    .replace(EMAIL_RE, "[REDACTED-EMAIL]")
    .replace(AADHAAR_RE, "[REDACTED-AADHAAR]")
    .replace(INDIA_PHONE_RE, "[REDACTED-PHONE]");
}

function isSensitiveKey(key) {
  const lower = String(key || "").toLowerCase();
  return SENSITIVE_KEYS.some((tok) => lower.includes(tok));
}

export function scrubFrontendValue(value, depth = 0) {
  if (depth > 6) {
    return "[TRUNCATED]";
  }
  if (typeof value === "string") {
    return scrubPiiString(value);
  }
  if (Array.isArray(value)) {
    return value.slice(0, 100).map((item) => scrubFrontendValue(item, depth + 1));
  }
  if (value && typeof value === "object") {
    const out = {};
    for (const [k, v] of Object.entries(value)) {
      if (isSensitiveKey(k)) {
        out[k] = "[REDACTED]";
      } else {
        out[k] = scrubFrontendValue(v, depth + 1);
      }
    }
    return out;
  }
  return value;
}

export function scrubFrontendEvent(event) {
  if (!event || typeof event !== "object") {
    return event;
  }
  if (event.user && typeof event.user === "object") {
    delete event.user.email;
    delete event.user.ip_address;
    delete event.user.username;
  }
  if (event.request && typeof event.request === "object") {
    if (event.request.headers && typeof event.request.headers === "object") {
      event.request.headers = scrubFrontendValue(event.request.headers);
    }
    if (typeof event.request.url === "string") {
      event.request.url = scrubPiiString(event.request.url.split("?")[0]);
    }
    delete event.request.cookies;
    if (event.request.data !== undefined) {
      event.request.data = scrubFrontendValue(event.request.data);
    }
  }
  if (typeof event.message === "string") {
    event.message = scrubPiiString(event.message);
  }
  if (event.exception?.values && Array.isArray(event.exception.values)) {
    event.exception.values = event.exception.values.map((item) => ({
      ...item,
      value: scrubPiiString(item?.value),
    }));
  }
  if (event.extra) {
    event.extra = scrubFrontendValue(event.extra);
  }
  if (event.contexts) {
    event.contexts = scrubFrontendValue(event.contexts);
  }
  event.tags = {
    ...(event.tags || {}),
    ...(lastCorrelationId ? { correlation_id: lastCorrelationId } : {}),
  };
  return event;
}

export function scrubFrontendBreadcrumb(breadcrumb) {
  if (!breadcrumb || typeof breadcrumb !== "object") {
    return breadcrumb;
  }
  return {
    ...breadcrumb,
    message: scrubPiiString(breadcrumb.message),
    data: breadcrumb.data ? scrubFrontendValue(breadcrumb.data) : breadcrumb.data,
  };
}

export function initFrontendSentry() {
  const dsn = import.meta.env?.VITE_SENTRY_DSN;
  if (!dsn || initialized) {
    return false;
  }
  Sentry.init({
    dsn,
    environment: import.meta.env?.MODE || "development",
    release: import.meta.env?.VITE_SENTRY_RELEASE || undefined,
    sendDefaultPii: false,
    beforeSend: scrubFrontendEvent,
    beforeBreadcrumb: scrubFrontendBreadcrumb,
  });
  initialized = true;
  return true;
}

export function captureFrontendException(error, context = {}) {
  const safeTags = {};
  if (context.correlationId || lastCorrelationId) {
    safeTags.correlation_id = String(context.correlationId || lastCorrelationId).slice(0, 64);
  }
  if (context.route) {
    safeTags.route = scrubPiiString(String(context.route).split("?")[0]).slice(0, 120);
  }
  if (context.statusCode) {
    safeTags.http_status = String(context.statusCode);
  }

  Sentry.withScope((scope) => {
    Object.entries(safeTags).forEach(([k, v]) => scope.setTag(k, v));
    if (context.extra) {
      scope.setExtras(scrubFrontendValue(context.extra));
    }
    if (context.componentStack) {
      scope.setContext("react", {
        componentStack: scrubPiiString(String(context.componentStack)).slice(0, 2000),
      });
    }
    Sentry.captureException(error);
  });
}

export function _resetFrontendSentryForTests() {
  lastCorrelationId = null;
  initialized = false;
}
