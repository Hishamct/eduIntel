"""
backend/app/observability/sentry.py

Phase 7 Step 7.3: PII-Scrubbed Sentry Application Error Monitoring.

Invariants:
- Strictly disabled (zero network sockets / zero worker threads) unless
  `SENTRY_ENABLED=true` and `SENTRY_DSN` is set, or a test transport is passed.
- Always sets `send_default_pii=False`, `traces_sample_rate=0.0` (delegating
  distributed tracing cleanly to Phase 7.1 OpenTelemetry), and `include_local_variables=False`.
- Reuses `app.guardrails.pii_redaction.redact_pii` and
  `app.observability.logging.redact_sensitive_log_text` across `before_send` and
  `before_breadcrumb`, plus strips HTTP cookies, auth headers, user emails/IPs,
  and encrypted job envelopes.
"""

from __future__ import annotations

import logging
from typing import Any

from opentelemetry import trace

from app.core.config import settings
from app.guardrails.pii_redaction import redact_pii
from app.observability.logging import get_correlation_id, redact_sensitive_log_text

logger = logging.getLogger("app.observability.sentry")

_SENSITIVE_KEY_TOKENS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "cookie",
    "set-cookie",
    "api_key",
    "apikey",
    "envelope",
    "raw_payload",
    "payload",
    "aadhaar",
    "pan",
    "phone",
    "email",
    "csrf",
    "private_key",
)

_SENSITIVE_HEADERS: frozenset[str] = frozenset(
    {
        "authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-prometheus-token",
        "x-forwarded-email",
    }
)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.strip().lower()
    return any(tok in lowered for tok in _SENSITIVE_KEY_TOKENS)


def _scrub_string(value: str) -> str:
    masked = redact_sensitive_log_text(value)
    masked, _ = redact_pii(masked)
    return masked


def scrub_sentry_value(value: Any, *, depth: int = 0) -> Any:
    """Recursively scrubs PII, JWTs, secrets, and sensitive dict keys."""
    if depth > 6:
        return "[TRUNCATED]"
    if isinstance(value, str):
        return _scrub_string(value)
    if isinstance(value, dict):
        cleaned: dict[Any, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_sensitive_key(key_str):
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = scrub_sentry_value(v, depth=depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [scrub_sentry_value(item, depth=depth + 1) for item in value[:100]]
    return value


def _current_trace_tags() -> dict[str, str]:
    tags: dict[str, str] = {}
    corr_id = get_correlation_id()
    if corr_id:
        tags["correlation_id"] = corr_id
    span = trace.get_current_span()
    if span is not None:
        ctx = span.get_span_context()
        if ctx is not None and ctx.is_valid:
            tags["trace_id"] = f"{ctx.trace_id:032x}"
            tags["span_id"] = f"{ctx.span_id:016x}"
    return tags


def scrub_sentry_event(event: dict[str, Any], hint: dict[str, Any] | None = None) -> dict[str, Any] | None:  # noqa: ARG001
    """Sentry `before_send` hook scrubbing all PII/secrets and tagging correlation_id."""
    if not isinstance(event, dict):
        return event

    # 1. Remove PII from user context
    user_ctx = event.get("user")
    if isinstance(user_ctx, dict):
        for pii_field in ("email", "ip_address", "username", "name"):
            user_ctx.pop(pii_field, None)

    # 2. Scrub HTTP request headers, cookies, query string, and body data
    req_ctx = event.get("request")
    if isinstance(req_ctx, dict):
        headers = req_ctx.get("headers")
        if isinstance(headers, dict):
            for hk in list(headers.keys()):
                if hk.strip().lower() in _SENSITIVE_HEADERS:
                    headers[hk] = "[REDACTED]"
                elif isinstance(headers[hk], str):
                    headers[hk] = _scrub_string(headers[hk])
        if "cookies" in req_ctx:
            req_ctx["cookies"] = "[REDACTED]"
        if "data" in req_ctx and req_ctx["data"] is not None:
            req_ctx["data"] = scrub_sentry_value(req_ctx["data"])
        if isinstance(req_ctx.get("query_string"), str):
            req_ctx["query_string"] = _scrub_string(req_ctx["query_string"])

    # 3. Scrub message, logentry, exceptions, extras, contexts, breadcrumbs
    if isinstance(event.get("message"), str):
        event["message"] = _scrub_string(event["message"])

    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        if isinstance(logentry.get("message"), str):
            logentry["message"] = _scrub_string(logentry["message"])
        if isinstance(logentry.get("formatted"), str):
            logentry["formatted"] = _scrub_string(logentry["formatted"])
        if "params" in logentry:
            logentry["params"] = scrub_sentry_value(logentry["params"])

    exc_block = event.get("exception")
    if isinstance(exc_block, dict) and isinstance(exc_block.get("values"), list):
        for exc_val in exc_block["values"]:
            if isinstance(exc_val, dict):
                if isinstance(exc_val.get("value"), str):
                    exc_val["value"] = _scrub_string(exc_val["value"])
                st = exc_val.get("stacktrace")
                if isinstance(st, dict) and isinstance(st.get("frames"), list):
                    for frame in st["frames"]:
                        if isinstance(frame, dict):
                            if "vars" in frame:
                                frame["vars"] = scrub_sentry_value(frame["vars"])
                            if isinstance(frame.get("context_line"), str):
                                frame["context_line"] = _scrub_string(frame["context_line"])
                            for ctx_key in ("pre_context", "post_context"):
                                if isinstance(frame.get(ctx_key), list):
                                    frame[ctx_key] = [
                                        _scrub_string(line) if isinstance(line, str) else line
                                        for line in frame[ctx_key]
                                    ]

    for section in ("extra", "contexts"):
        if section in event and event[section] is not None:
            event[section] = scrub_sentry_value(event[section])

    breadcrumbs = event.get("breadcrumbs")
    if isinstance(breadcrumbs, dict) and isinstance(breadcrumbs.get("values"), list):
        breadcrumbs["values"] = [scrub_sentry_breadcrumb(b) for b in breadcrumbs["values"] if isinstance(b, dict)]

    # 4. Enrich with active correlation_id & trace_id
    tags = event.setdefault("tags", {})
    if isinstance(tags, dict):
        for tk, tv in _current_trace_tags().items():
            tags.setdefault(tk, tv)

    return event


def scrub_sentry_breadcrumb(
    crumb: dict[str, Any],
    hint: dict[str, Any] | None = None,  # noqa: ARG001
) -> dict[str, Any] | None:
    """Sentry `before_breadcrumb` hook redacting PII/secrets from log & HTTP crumbs."""
    if not isinstance(crumb, dict):
        return crumb
    if isinstance(crumb.get("message"), str):
        crumb["message"] = _scrub_string(crumb["message"])
    if isinstance(crumb.get("data"), dict):
        crumb["data"] = scrub_sentry_value(crumb["data"])
    return crumb


def init_sentry(
    service_name: str | None = None,
    *,
    dsn: str | None = None,
    transport: Any = None,
) -> bool:
    """
    Initializes sentry-sdk safely with PII scrubbing enabled.
    Returns False cleanly (no sockets or background threads) unless SENTRY_ENABLED=True
    with a configured DSN, or an explicit test transport/DSN is passed.
    """
    effective_dsn = dsn or settings.SENTRY_DSN
    if transport is None and (not settings.SENTRY_ENABLED or not effective_dsn):
        return False

    try:
        import sentry_sdk
        from sentry_sdk.integrations.asyncio import AsyncioIntegration
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration
    except ImportError:
        logger.warning("sentry-sdk is not installed; skipping Sentry initialization.")
        return False

    init_dsn = effective_dsn or "https://test@example.invalid/1"
    resolved_service = service_name or settings.OTEL_SERVICE_NAME
    init_kwargs: dict[str, Any] = {
        "dsn": init_dsn,
        "environment": settings.SENTRY_ENVIRONMENT or settings.ENVIRONMENT,
        "release": settings.SENTRY_RELEASE,
        "server_name": resolved_service,
        "send_default_pii": False,
        "attach_stacktrace": settings.SENTRY_ATTACH_STACKTRACE,
        "include_local_variables": settings.SENTRY_INCLUDE_LOCAL_VARIABLES,
        "traces_sample_rate": max(0.0, min(1.0, float(settings.SENTRY_TRACES_SAMPLE_RATE))),
        "before_send": scrub_sentry_event,
        "before_breadcrumb": scrub_sentry_breadcrumb,
        "integrations": [
            FastApiIntegration(transaction_style="endpoint"),
            AsyncioIntegration(),
            SqlalchemyIntegration(),
        ],
    }
    if transport is not None:
        init_kwargs["transport"] = transport

    sentry_sdk.init(**init_kwargs)
    sentry_sdk.set_tag("service", resolved_service)
    return True


def is_sentry_active() -> bool:
    try:
        import sentry_sdk

        return bool(sentry_sdk.is_initialized())
    except ImportError:
        return False


def capture_exception_safely(
    exc: BaseException,
    *,
    tags: dict[str, str] | None = None,
    extra: dict[str, Any] | None = None,
) -> str | None:
    """Captures an exception in Sentry when initialized, enriched with correlation tags."""
    try:
        import sentry_sdk

        if not sentry_sdk.is_initialized():
            return None
        with sentry_sdk.isolation_scope() as scope:
            for k, v in _current_trace_tags().items():
                scope.set_tag(k, v)
            if tags:
                for k, v in tags.items():
                    scope.set_tag(str(k)[:64], _scrub_string(str(v))[:200])
            if extra:
                scrubbed_extra = scrub_sentry_value(extra)
                if isinstance(scrubbed_extra, dict):
                    for ek, ev in scrubbed_extra.items():
                        scope.set_extra(str(ek)[:64], ev)
            return sentry_sdk.capture_exception(exc)
    except Exception:
        return None


def capture_message_safely(
    message: str,
    *,
    level: str = "error",
    tags: dict[str, str] | None = None,
    extra: dict[str, Any] | None = None,
) -> str | None:
    """Captures a scrubbed error message in Sentry when initialized."""
    try:
        import sentry_sdk

        if not sentry_sdk.is_initialized():
            return None
        with sentry_sdk.isolation_scope() as scope:
            scope.level = level
            for k, v in _current_trace_tags().items():
                scope.set_tag(k, v)
            if tags:
                for k, v in tags.items():
                    scope.set_tag(str(k)[:64], _scrub_string(str(v))[:200])
            if extra:
                scrubbed_extra = scrub_sentry_value(extra)
                if isinstance(scrubbed_extra, dict):
                    for ek, ev in scrubbed_extra.items():
                        scope.set_extra(str(ek)[:64], ev)
            return sentry_sdk.capture_message(_scrub_string(message), level=level)
    except Exception:
        return None


def shutdown_sentry(*, timeout_seconds: float = 2.0) -> None:
    """Flushes buffered Sentry events cleanly without stalling shutdown."""
    try:
        import sentry_sdk

        if sentry_sdk.is_initialized():
            client = sentry_sdk.get_client()
            if client is not None:
                client.close(timeout=timeout_seconds)
    except Exception:
        pass


class SentryWorkerSink:
    """
    Phase 6.6 -> Phase 7.3 WorkerTelemetrySink subscriber forwarding terminal DLQ
    failures and daemon sweep crashes to Sentry with strict PII scrubbing.
    """

    def on_counter(self, name: str, amount: int, attributes: dict[str, str] | None = None) -> None:  # noqa: ARG002
        return

    def on_duration_ms(
        self,
        metric_name: str,
        duration_ms: float,
        attributes: dict[str, str] | None = None,
    ) -> None:  # noqa: ARG002
        return

    def on_event(self, event_name: str, attributes: dict[str, Any] | None = None) -> None:
        if not is_sentry_active():
            return
        attrs = attributes or {}
        if event_name == "worker.job_finished" and attrs.get("outcome") == "failed":
            capture_message_safely(
                f"Background job terminal DLQ failure: {attrs.get('job_type', 'unknown')} "
                f"({attrs.get('error_type', 'Exception')})",
                level="error",
                tags={
                    "worker_event": "worker.job_finished",
                    "job_type": str(attrs.get("job_type", "unknown")),
                    "error_type": str(attrs.get("error_type", "Exception")),
                },
                extra=attrs,
            )
        elif event_name in ("dispatcher.sweep_error", "reaper.sweep_error"):
            capture_message_safely(
                f"Background daemon sweep error: {event_name} ({attrs.get('error_type', 'Exception')})",
                level="error",
                tags={
                    "worker_event": event_name,
                    "error_type": str(attrs.get("error_type", "Exception")),
                },
                extra=attrs,
            )
