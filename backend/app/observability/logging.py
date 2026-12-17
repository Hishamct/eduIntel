"""
backend/app/observability/logging.py

Phase 7 Step 7.1: Structured JSON Logging & Validated Correlation ID Context.

Invariants:
- Validates incoming `X-Correlation-ID` values against strict allowlist characters
  to prevent log-forging / CRLF header injection.
- Injects `correlation_id`, active OpenTelemetry `trace_id` (32-hex) and `span_id`
  (16-hex), `service`, and `environment` into every structured log record.
- Redacts accidental credential patterns (Bearer tokens, JWTs, password/secret
  parameters) as defense-in-depth before serialization.
"""

from __future__ import annotations

import json
import logging
import re
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import Any

from opentelemetry import trace

from app.core.config import settings

_CORRELATION_ID_RE = re.compile(r"^[a-zA-Z0-9._-]{8,64}$")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}\b")
_SECRET_KV_RE = re.compile(
    r"((?:password|passwd|secret|api_key|token|authorization)\s*[=:]\s*)([^\s,;\"'&]+)",
    re.IGNORECASE,
)

_correlation_id_ctx: ContextVar[str | None] = ContextVar("eduintel_correlation_id", default=None)
_service_name_ctx: ContextVar[str | None] = ContextVar("eduintel_service_name", default=None)


def sanitize_correlation_id(raw: str | None) -> str | None:
    """Returns a validated correlation ID or None if missing/malformed."""
    if not raw or not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if _CORRELATION_ID_RE.fullmatch(candidate):
        return candidate
    return None


def generate_correlation_id() -> str:
    """Generates a fresh 32-char lowercase hex correlation ID."""
    import uuid

    return uuid.uuid4().hex


def resolve_or_generate_correlation_id(raw: str | None = None) -> str:
    """Accepts valid client `X-Correlation-ID` or generates a safe fresh ID."""
    return sanitize_correlation_id(raw) or generate_correlation_id()


def get_correlation_id() -> str | None:
    return _correlation_id_ctx.get()


def set_correlation_id(value: str | None) -> Token[str | None]:
    return _correlation_id_ctx.set(value)


def reset_correlation_id(token: Token[str | None]) -> None:
    _correlation_id_ctx.reset(token)


def redact_sensitive_log_text(message: str) -> str:
    """Best-effort secret redaction for structured log messages."""
    if not message:
        return message
    masked = _BEARER_RE.sub(r"\1[REDACTED]", message)
    masked = _JWT_RE.sub("[REDACTED_JWT]", masked)
    masked = _SECRET_KV_RE.sub(r"\1[REDACTED]", masked)
    return masked


def _active_trace_ids() -> tuple[str | None, str | None]:
    span = trace.get_current_span()
    if span is None:
        return None, None
    ctx = span.get_span_context()
    if ctx is None or not ctx.is_valid:
        return None, None
    return f"{ctx.trace_id:032x}", f"{ctx.span_id:016x}"


class CorrelationContextFilter(logging.Filter):
    """Enriches LogRecords with correlation_id, OTel trace/span IDs, service, and env."""

    def __init__(self, service_name: str | None = None) -> None:
        super().__init__()
        self.service_name = service_name

    def filter(self, record: logging.LogRecord) -> bool:
        trace_id, span_id = _active_trace_ids()
        record.correlation_id = getattr(record, "correlation_id", None) or get_correlation_id()
        record.trace_id = getattr(record, "trace_id", None) or trace_id
        record.span_id = getattr(record, "span_id", None) or span_id
        record.service = (
            getattr(record, "service", None)
            or _service_name_ctx.get()
            or self.service_name
            or settings.OTEL_SERVICE_NAME
        )
        record.environment = getattr(record, "environment", None) or settings.ENVIRONMENT
        return True


class JsonLogFormatter(logging.Formatter):
    """Single-line JSON formatter producing machine-parseable, secret-redacted log lines."""

    def format(self, record: logging.LogRecord) -> str:
        raw_msg = record.getMessage()
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_sensitive_log_text(raw_msg),
            "service": getattr(record, "service", settings.OTEL_SERVICE_NAME),
            "environment": getattr(record, "environment", settings.ENVIRONMENT),
            "correlation_id": getattr(record, "correlation_id", None),
            "trace_id": getattr(record, "trace_id", None),
            "span_id": getattr(record, "span_id", None),
        }
        if record.exc_info and record.exc_info[0] is not None:
            exc_type, exc_val, _ = record.exc_info
            payload["exc_type"] = exc_type.__name__
            if exc_val is not None:
                payload["exc_message"] = redact_sensitive_log_text(str(exc_val))[:500]
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=True)


class TextContextFormatter(logging.Formatter):
    """Human-readable fallback formatter preserving correlation & trace IDs."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        corr = getattr(record, "correlation_id", None) or "-"
        trace_id = getattr(record, "trace_id", None) or "-"
        msg = redact_sensitive_log_text(record.getMessage())
        base = f"{ts} [{record.levelname}] {record.name} corr={corr} trace={trace_id}: {msg}"
        if record.exc_info and record.exc_info[0] is not None:
            exc_type, exc_val, _ = record.exc_info
            err_msg = redact_sensitive_log_text(str(exc_val))[:500] if exc_val else ""
            base = f"{base} | {exc_type.__name__}: {err_msg}"
        return base


def configure_structured_logging(
    service_name: str | None = None,
    *,
    force: bool = False,
) -> logging.Handler:
    """
    Configures root Python logging with CorrelationContextFilter and JSON/text formatting.
    Idempotent unless `force=True`. Returns the managed EduIntel StreamHandler.
    """
    resolved_service = service_name or settings.OTEL_SERVICE_NAME
    _service_name_ctx.set(resolved_service)

    root = logging.getLogger()
    level_name = str(getattr(settings, "LOG_LEVEL", "INFO")).upper()
    level = getattr(logging, level_name, logging.INFO)
    root.setLevel(level)

    existing: logging.Handler | None = None
    for handler in list(root.handlers):
        if getattr(handler, "_eduintel_managed", False):
            existing = handler
            break

    fmt_mode = str(getattr(settings, "LOG_FORMAT", "json")).lower()
    formatter: logging.Formatter = JsonLogFormatter() if fmt_mode != "text" else TextContextFormatter()

    if existing is not None and not force:
        existing.setFormatter(formatter)
        existing.setLevel(level)
        for flt in existing.filters:
            if isinstance(flt, CorrelationContextFilter):
                flt.service_name = resolved_service
        return existing

    # Replace any plain pre-attached basicConfig handlers when explicitly initializing structured logs.
    if force:
        for handler in list(root.handlers):
            root.removeHandler(handler)
    elif existing is not None:
        root.removeHandler(existing)

    stream_handler = logging.StreamHandler()
    stream_handler._eduintel_managed = True  # type: ignore[attr-defined]
    stream_handler.setLevel(level)
    stream_handler.setFormatter(formatter)
    stream_handler.addFilter(CorrelationContextFilter(service_name=resolved_service))

    # Clear unconfigured default StreamHandlers added by basicConfig so lines aren't duplicated
    for handler in list(root.handlers):
        if isinstance(handler, logging.StreamHandler) and not getattr(handler, "_eduintel_managed", False):
            # Preserve pytest's LogCaptureHandler or file handlers by checking exact StreamHandler class
            if type(handler) is logging.StreamHandler:
                root.removeHandler(handler)

    root.addHandler(stream_handler)
    return stream_handler
