"""
backend/app/observability/otel.py

Phase 7 Step 7.1: OpenTelemetry Core SDK Lifecycle, W3C Propagation,
Sanitized SQLAlchemy Cursor Spans, and WorkerTelemetrySink Bridge.

Invariants:
- Fails soft and opens ZERO network sockets unless `OTEL_ENABLED=true` AND an
  explicit `OTEL_EXPORTER_OTLP_ENDPOINT` is provided (loopback network-guard safe).
- Sanitizes SQL queries (strips string & numeric literals, never records bind
  parameters or student/tenant PII).
- Uses a reloadable managed SpanProcessor so tests can attach/detach
  InMemorySpanExporter without hitting OTel's global TracerProvider override lock.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Mapping
from typing import Any

from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.propagate import extract, inject, set_global_textmap
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
)
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import SpanKind, Status, StatusCode, Tracer
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from sqlalchemy import event

from app.core.config import settings
from app.observability.logging import get_correlation_id, sanitize_correlation_id

logger = logging.getLogger("app.observability.otel")

_SQL_STRING_LITERAL_RE = re.compile(r"'(?:''|[^'])*'")
_SQL_NUMERIC_LITERAL_RE = re.compile(r"\b\d+(?:\.\d+)?\b")
_SQL_WHITESPACE_RE = re.compile(r"\s+")
_SPAN_STACK_KEY = "_eduintel_otel_spans"
_ENGINE_INSTRUMENTED_KEY = "eduintel_otel_instrumented"


class _ManagedSpanProcessor(SpanProcessor):
    """Delegates spans to replaceable inner processors for clean lifecycle & tests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._processors: list[SpanProcessor] = []

    def set_processors(self, processors: list[SpanProcessor]) -> None:
        with self._lock:
            old = self._processors
            self._processors = list(processors)
        for proc in old:
            try:
                proc.shutdown()
            except Exception:
                pass

    def on_start(self, span: Span, parent_context: otel_context.Context | None = None) -> None:
        with self._lock:
            procs = list(self._processors)
        for proc in procs:
            proc.on_start(span, parent_context)

    def on_end(self, span: ReadableSpan) -> None:
        with self._lock:
            procs = list(self._processors)
        for proc in procs:
            proc.on_end(span)

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        with self._lock:
            procs = list(self._processors)
        ok = True
        for proc in procs:
            try:
                ok = bool(proc.force_flush(timeout_millis)) and ok
            except Exception:
                ok = False
        return ok

    def shutdown(self) -> None:
        with self._lock:
            procs = self._processors
            self._processors = []
        for proc in procs:
            try:
                proc.shutdown()
            except Exception:
                pass


_PROVIDER_LOCK = threading.Lock()
_TRACER_PROVIDER: TracerProvider | None = None
_MANAGED_PROCESSOR = _ManagedSpanProcessor()
_GLOBAL_TEXTMAP_INITIALIZED = False


def _ensure_provider_installed(service_name: str, sample_rate: float) -> TracerProvider:
    global _TRACER_PROVIDER, _GLOBAL_TEXTMAP_INITIALIZED
    with _PROVIDER_LOCK:
        if not _GLOBAL_TEXTMAP_INITIALIZED:
            set_global_textmap(TraceContextTextMapPropagator())
            _GLOBAL_TEXTMAP_INITIALIZED = True
        if _TRACER_PROVIDER is None:
            resource = Resource.create(
                {
                    "service.name": service_name,
                    "deployment.environment": settings.ENVIRONMENT,
                    "service.version": "1.0.0",
                }
            )
            clamped_rate = min(1.0, max(0.0, float(sample_rate)))
            sampler = ParentBased(TraceIdRatioBased(clamped_rate))
            provider = TracerProvider(resource=resource, sampler=sampler)
            provider.add_span_processor(_MANAGED_PROCESSOR)
            trace.set_tracer_provider(provider)
            _TRACER_PROVIDER = provider
        return _TRACER_PROVIDER


def init_opentelemetry(
    service_name: str | None = None,
    *,
    span_exporter: SpanExporter | None = None,
    sample_rate: float | None = None,
) -> TracerProvider:
    """
    Initializes OpenTelemetry tracing safely.
    - When `span_exporter` is supplied (e.g., `InMemorySpanExporter` in tests), attaches
      a synchronous `SimpleSpanProcessor`.
    - Otherwise, exports over OTLP gRPC ONLY if `OTEL_ENABLED=True` and
      `OTEL_EXPORTER_OTLP_ENDPOINT` is configured.
    - Always activates W3C `TraceContextTextMapPropagator` so trace IDs flow locally even
      without an external collector.
    """
    resolved_name = service_name or settings.OTEL_SERVICE_NAME
    resolved_rate = settings.OTEL_SAMPLE_RATE if sample_rate is None else sample_rate
    provider = _ensure_provider_installed(resolved_name, resolved_rate)

    processors: list[SpanProcessor] = []
    if span_exporter is not None:
        processors.append(SimpleSpanProcessor(span_exporter))
    else:
        if settings.OTEL_ENABLED and settings.OTEL_EXPORTER_OTLP_ENDPOINT:
            otlp_exporter = OTLPSpanExporter(
                endpoint=settings.OTEL_EXPORTER_OTLP_ENDPOINT,
                insecure=settings.OTEL_EXPORTER_OTLP_INSECURE,
                timeout=5,
            )
            processors.append(BatchSpanProcessor(otlp_exporter))
        if settings.OTEL_ENABLED and settings.OTEL_CONSOLE_EXPORT:
            processors.append(SimpleSpanProcessor(ConsoleSpanExporter()))

    _MANAGED_PROCESSOR.set_processors(processors)
    return provider


def shutdown_opentelemetry(*, timeout_millis: int = 2000) -> None:
    """Flushes pending spans and shuts down active span processors cleanly."""
    try:
        _MANAGED_PROCESSOR.force_flush(timeout_millis=timeout_millis)
    finally:
        _MANAGED_PROCESSOR.shutdown()


def get_tracer(name: str) -> Tracer:
    """Returns a tracer from the active EduIntel TracerProvider (or no-op before init)."""
    if _TRACER_PROVIDER is not None:
        return _TRACER_PROVIDER.get_tracer(name)
    return trace.get_tracer(name)


def inject_trace_context(*, correlation_id: str | None = None) -> dict[str, str]:
    """
    Injects non-PII W3C traceparent/tracestate headers plus validated correlation_id
    into a lightweight carrier dictionary for outbox propagation.
    """
    carrier: dict[str, str] = {}
    inject(carrier)
    corr = sanitize_correlation_id(correlation_id or get_correlation_id())
    if corr:
        carrier["correlation_id"] = corr
    return carrier


def extract_trace_context(carrier: Mapping[str, Any] | None) -> tuple[otel_context.Context, str | None]:
    """
    Extracts W3C trace Context and validated correlation_id from a carrier dictionary.
    Never trusts arbitrary non-string/oversized correlation values.
    """
    if not carrier or not isinstance(carrier, Mapping):
        return otel_context.get_current(), None
    normalized: dict[str, str] = {}
    for key in ("traceparent", "tracestate"):
        val = carrier.get(key)
        if isinstance(val, str) and val.strip():
            normalized[key] = val.strip()[:512]
    ctx = extract(normalized)
    raw_corr = carrier.get("correlation_id")
    corr = sanitize_correlation_id(raw_corr if isinstance(raw_corr, str) else None)
    return ctx, corr


def sanitize_sql_statement(statement: str, *, max_length: int = 256) -> tuple[str, str]:
    """
    Extracts SQL verb and returns a literal-free, bounded statement suitable for spans.
    Never exposes bind parameters or inline string/numeric constants.
    """
    if not statement:
        return "SQL", ""
    collapsed = _SQL_WHITESPACE_RE.sub(" ", statement).strip()
    upper_head = collapsed[:24].upper()
    operation = "SQL"
    for verb in ("SELECT", "INSERT", "UPDATE", "DELETE", "WITH", "BEGIN", "COMMIT", "ROLLBACK", "SET", "CALL"):
        if upper_head.startswith(verb):
            operation = verb
            break
    sanitized = _SQL_STRING_LITERAL_RE.sub("'?'", collapsed)
    sanitized = _SQL_NUMERIC_LITERAL_RE.sub("?", sanitized)
    if len(sanitized) > max_length:
        sanitized = sanitized[: max_length - 3] + "..."
    return operation, sanitized


def instrument_sqlalchemy_engine(db_engine: Any) -> bool:
    """
    Attaches idempotent OpenTelemetry cursor listeners on a SQLAlchemy Engine/AsyncEngine.
    Safe when called repeatedly; strips all SQL literals and never records bind values.
    """
    sync_engine = getattr(db_engine, "sync_engine", db_engine)
    if sync_engine is None:
        return False

    info = getattr(sync_engine, "info", None)
    if isinstance(info, dict):
        if info.get(_ENGINE_INSTRUMENTED_KEY):
            return False
        info[_ENGINE_INSTRUMENTED_KEY] = True

    def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        if not settings.OTEL_TRACE_DB_QUERIES:
            return
        parent_span = trace.get_current_span()
        # Avoid noisy unparented spans unless tracing is explicitly enabled or parent is recording
        if not settings.OTEL_ENABLED and (parent_span is None or not parent_span.is_recording()):
            return
        operation, sanitized_sql = sanitize_sql_statement(str(statement or ""))
        tracer = get_tracer("app.db.sqlalchemy")
        span = tracer.start_span(
            f"db.postgresql.{operation}",
            kind=SpanKind.CLIENT,
            attributes={
                "db.system": "postgresql",
                "db.operation": operation,
                "db.statement": sanitized_sql,
                "db.executemany": bool(executemany),
            },
        )
        spans = getattr(context, _SPAN_STACK_KEY, None)
        if spans is None:
            spans = []
            setattr(context, _SPAN_STACK_KEY, spans)
        spans.append(span)

    def _after_cursor_execute(conn, cursor, statement, parameters, context, executemany):  # noqa: ARG001
        spans = getattr(context, _SPAN_STACK_KEY, None)
        if not spans:
            return
        span = spans.pop()
        try:
            rowcount = getattr(cursor, "rowcount", None)
            if isinstance(rowcount, int) and rowcount >= 0:
                span.set_attribute("db.rowcount", rowcount)
            span.set_status(Status(StatusCode.OK))
        finally:
            span.end()

    def _handle_error(exception_context):
        exec_ctx = getattr(exception_context, "execution_context", None)
        if exec_ctx is None:
            return
        spans = getattr(exec_ctx, _SPAN_STACK_KEY, None)
        if not spans:
            return
        span = spans.pop()
        try:
            orig_exc = getattr(exception_context, "original_exception", None)
            err_type = type(orig_exc).__name__ if orig_exc is not None else "DatabaseError"
            span.set_attribute("error.type", err_type)
            span.set_status(Status(StatusCode.ERROR, err_type))
        finally:
            span.end()

    event.listen(sync_engine, "before_cursor_execute", _before_cursor_execute)
    event.listen(sync_engine, "after_cursor_execute", _after_cursor_execute)
    event.listen(sync_engine, "handle_error", _handle_error)
    return True


def _safe_event_attributes(attributes: dict[str, Any] | None) -> dict[str, str | int | float | bool]:
    if not attributes:
        return {}
    safe: dict[str, str | int | float | bool] = {}
    for key, val in attributes.items():
        if key in ("payload", "envelope", "email", "token", "password", "raw_payload"):
            continue
        if isinstance(val, (bool, int, float, str)):
            safe[str(key)] = val if not isinstance(val, str) else val[:200]
        elif val is not None:
            safe[str(key)] = str(val)[:200]
    return safe


class OTelWorkerTelemetrySink:
    """
    Phase 6.6 -> Phase 7.1 bridge subscribing to WorkerTelemetrySink events
    and attaching low-cardinality lifecycle events onto the active OTel span.
    Implements app.jobs.telemetry.WorkerTelemetrySink structurally.
    """

    def on_counter(self, name: str, amount: int, attributes: dict[str, str] | None = None) -> None:
        span = trace.get_current_span()
        if span is not None and span.is_recording():
            attrs = _safe_event_attributes(attributes)
            attrs["metric.name"] = str(name)
            attrs["metric.amount"] = int(amount)
            span.add_event("worker.counter", attributes=attrs)

    def on_duration_ms(
        self,
        metric_name: str,
        duration_ms: float,
        attributes: dict[str, str] | None = None,
    ) -> None:
        span = trace.get_current_span()
        if span is not None and span.is_recording():
            attrs = _safe_event_attributes(attributes)
            attrs["metric.name"] = str(metric_name)
            attrs["metric.duration_ms"] = round(float(duration_ms), 2)
            span.add_event("worker.duration", attributes=attrs)

    def on_event(self, event_name: str, attributes: dict[str, Any] | None = None) -> None:
        span = trace.get_current_span()
        if span is not None and span.is_recording():
            span.add_event(str(event_name), attributes=_safe_event_attributes(attributes))
