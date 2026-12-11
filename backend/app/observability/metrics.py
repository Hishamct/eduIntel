"""
backend/app/observability/metrics.py

Phase 7 Step 7.2: Thread-Safe, Low-Cardinality Prometheus 0.0.4 Metrics Registry,
Infrastructure/AI Collectors, and `PrometheusWorkerSink`.

Design Invariants:
- Strict cardinality firewall: rejects high-cardinality label keys (`user_id`,
  `institution_id`, `session_id`, `job_id`, `trace_id`, `email`, `prompt`, `raw_path`).
- Zero extra runtime dependencies; interoperates seamlessly with Phase 6.6's
  `render_prometheus_metrics()` without duplicate `# TYPE` definitions.
- Non-blocking live snapshots for DB connection pool, Redis reachability &
  coordination counters, and external circuit breakers (`< 1ms` overhead).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Mapping
from typing import Any

from app.jobs.telemetry import render_prometheus_metrics

logger = logging.getLogger("app.observability.metrics")

HTTP_DURATION_BUCKETS_MS: tuple[float, ...] = (
    5.0,
    10.0,
    25.0,
    50.0,
    100.0,
    250.0,
    500.0,
    1000.0,
    2500.0,
    5000.0,
    15000.0,
    60000.0,
)

AI_DURATION_BUCKETS_MS: tuple[float, ...] = (
    50.0,
    100.0,
    250.0,
    500.0,
    1000.0,
    2500.0,
    5000.0,
    10000.0,
    25000.0,
    60000.0,
)

FORBIDDEN_LABEL_KEYS: frozenset[str] = frozenset(
    {
        "user_id",
        "institution_id",
        "tenant_id",
        "session_id",
        "job_id",
        "trace_id",
        "span_id",
        "correlation_id",
        "email",
        "student_id",
        "teacher_id",
        "prompt",
        "raw_path",
    }
)


def _escape_label_value(val: Any) -> str:
    text = str(val if val is not None else "")
    return text.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _format_labels(label_names: tuple[str, ...], label_values: tuple[str, ...]) -> str:
    if not label_names:
        return ""
    pairs = [f'{k}="{_escape_label_value(v)}"' for k, v in zip(label_names, label_values, strict=True)]
    return "{" + ",".join(pairs) + "}"


def _validate_label_names(label_names: tuple[str, ...]) -> None:
    for key in label_names:
        if key.strip().lower() in FORBIDDEN_LABEL_KEYS:
            raise ValueError(f"High-cardinality Prometheus label key '{key}' is forbidden.")


class MetricCounter:
    """Thread-safe monotonic Prometheus counter with fixed label schema."""

    def __init__(self, name: str, help_text: str, label_names: tuple[str, ...] = ()) -> None:
        _validate_label_names(label_names)
        self.name = name
        self.help_text = help_text
        self.label_names = label_names
        self._lock = threading.Lock()
        self._values: dict[tuple[str, ...], float] = {}

    def inc(self, amount: float = 1.0, **labels: Any) -> None:
        if amount < 0:
            raise ValueError("Prometheus counter cannot decrement")
        key = _extract_label_tuple(self.label_names, labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + float(amount)

    def get(self, **labels: Any) -> float:
        key = _extract_label_tuple(self.label_names, labels)
        with self._lock:
            return self._values.get(key, 0.0)

    def reset(self) -> None:
        with self._lock:
            self._values.clear()

    def render_lines(self) -> list[str]:
        with self._lock:
            items = sorted(self._values.items())
        if not items and self.label_names:
            return []
        lines = [f"# HELP {self.name} {self.help_text}", f"# TYPE {self.name} counter"]
        if not items:
            lines.append(f"{self.name} 0")
            return lines
        for label_vals, val in items:
            lbl = _format_labels(self.label_names, label_vals)
            rendered = int(val) if val.is_integer() else round(val, 6)
            lines.append(f"{self.name}{lbl} {rendered}")
        return lines


class MetricGauge:
    """Thread-safe Prometheus gauge with fixed label schema."""

    def __init__(self, name: str, help_text: str, label_names: tuple[str, ...] = ()) -> None:
        _validate_label_names(label_names)
        self.name = name
        self.help_text = help_text
        self.label_names = label_names
        self._lock = threading.Lock()
        self._values: dict[tuple[str, ...], float] = {}

    def set(self, value: float, **labels: Any) -> None:
        key = _extract_label_tuple(self.label_names, labels)
        with self._lock:
            self._values[key] = float(value)

    def inc(self, amount: float = 1.0, **labels: Any) -> None:
        key = _extract_label_tuple(self.label_names, labels)
        with self._lock:
            self._values[key] = self._values.get(key, 0.0) + float(amount)

    def dec(self, amount: float = 1.0, **labels: Any) -> None:
        key = _extract_label_tuple(self.label_names, labels)
        with self._lock:
            self._values[key] = max(0.0, self._values.get(key, 0.0) - float(amount))

    def get(self, **labels: Any) -> float:
        key = _extract_label_tuple(self.label_names, labels)
        with self._lock:
            return self._values.get(key, 0.0)

    def reset(self) -> None:
        with self._lock:
            self._values.clear()

    def render_lines(self) -> list[str]:
        with self._lock:
            items = sorted(self._values.items())
        if not items and self.label_names:
            return []
        lines = [f"# HELP {self.name} {self.help_text}", f"# TYPE {self.name} gauge"]
        if not items:
            lines.append(f"{self.name} 0")
            return lines
        for label_vals, val in items:
            lbl = _format_labels(self.label_names, label_vals)
            rendered = int(val) if val.is_integer() else round(val, 6)
            lines.append(f"{self.name}{lbl} {rendered}")
        return lines


class MetricHistogram:
    """Thread-safe Prometheus cumulative histogram."""

    def __init__(
        self,
        name: str,
        help_text: str,
        *,
        label_names: tuple[str, ...] = (),
        buckets: tuple[float, ...] = HTTP_DURATION_BUCKETS_MS,
    ) -> None:
        _validate_label_names(label_names)
        self.name = name
        self.help_text = help_text
        self.label_names = label_names
        self.buckets = tuple(sorted(float(b) for b in buckets))
        self._lock = threading.Lock()
        self._series: dict[tuple[str, ...], dict[str, Any]] = {}

    def observe(self, value: float, **labels: Any) -> None:
        numeric = max(0.0, float(value))
        key = _extract_label_tuple(self.label_names, labels)
        with self._lock:
            entry = self._series.get(key)
            if entry is None:
                entry = {
                    "buckets": [0] * len(self.buckets),
                    "sum": 0.0,
                    "count": 0,
                }
                self._series[key] = entry
            for idx, bound in enumerate(self.buckets):
                if numeric <= bound:
                    entry["buckets"][idx] += 1
            entry["sum"] += numeric
            entry["count"] += 1

    def reset(self) -> None:
        with self._lock:
            self._series.clear()

    def render_lines(self) -> list[str]:
        with self._lock:
            items = sorted((k, {"buckets": list(v["buckets"]), "sum": v["sum"], "count": v["count"]}) for k, v in self._series.items())
        if not items:
            return []
        lines = [f"# HELP {self.name} {self.help_text}", f"# TYPE {self.name} histogram"]
        for label_vals, stats in items:
            base_pairs = [
                f'{k}="{_escape_label_value(v)}"'
                for k, v in zip(self.label_names, label_vals, strict=True)
            ]
            for idx, bound in enumerate(self.buckets):
                b_str = int(bound) if bound.is_integer() else bound
                lbl = "{" + ",".join([*base_pairs, f'le="{b_str}"']) + "}"
                lines.append(f"{self.name}_bucket{lbl} {stats['buckets'][idx]}")
            inf_lbl = "{" + ",".join([*base_pairs, 'le="+Inf"']) + "}"
            lines.append(f"{self.name}_bucket{inf_lbl} {stats['count']}")
            base_lbl = "{" + ",".join(base_pairs) + "}" if base_pairs else ""
            lines.append(f"{self.name}_sum{base_lbl} {round(stats['sum'], 3)}")
            lines.append(f"{self.name}_count{base_lbl} {stats['count']}")
        return lines


def _extract_label_tuple(label_names: tuple[str, ...], labels: Mapping[str, Any]) -> tuple[str, ...]:
    for key in labels:
        if key.strip().lower() in FORBIDDEN_LABEL_KEYS:
            raise ValueError(f"High-cardinality Prometheus label '{key}' is forbidden.")
    return tuple(str(labels.get(name, "unknown"))[:120] for name in label_names)


# ==============================================================================
# Core Application Metrics Singleton Definitions
# ==============================================================================

http_requests_in_flight = MetricGauge(
    "eduintel_http_requests_in_flight",
    "Active FastAPI HTTP requests currently being processed.",
)
http_requests_total = MetricCounter(
    "eduintel_http_requests_total",
    "Total HTTP requests processed partitioned by method, route template, and status class.",
    label_names=("method", "route", "status_class"),
)
http_request_duration_ms = MetricHistogram(
    "eduintel_http_request_duration_ms",
    "HTTP request execution duration in milliseconds by method and route template.",
    label_names=("method", "route"),
    buckets=HTTP_DURATION_BUCKETS_MS,
)

ai_requests_total = MetricCounter(
    "eduintel_ai_requests_total",
    "Total LLM provider invocations partitioned by provider, model, operation, and outcome.",
    label_names=("provider", "model", "operation", "outcome"),
)
ai_fallback_total = MetricCounter(
    "eduintel_ai_fallback_total",
    "Total LLM primary-to-fallback provider failovers.",
    label_names=("from_provider", "to_provider", "operation"),
)
ai_tokens_total = MetricCounter(
    "eduintel_ai_tokens_total",
    "Total AI tokens processed partitioned by provider and token direction.",
    label_names=("provider", "token_type"),
)
ai_latency_ms = MetricHistogram(
    "eduintel_ai_latency_ms",
    "External LLM provider call duration in milliseconds.",
    label_names=("provider", "operation"),
    buckets=AI_DURATION_BUCKETS_MS,
)
ai_quota_denials_total = MetricCounter(
    "eduintel_ai_quota_denials_total",
    "Total AI quota and tenant FinOps policy rejections.",
    label_names=("code", "limit_type"),
)
worker_sink_events_total = MetricCounter(
    "eduintel_worker_sink_events_total",
    "Structured background worker lifecycle events observed via WorkerTelemetrySink.",
    label_names=("event_name",),
)

ws_connections_active = MetricGauge(
    "eduintel_ws_connections_active",
    "Active WebSocket connections currently held open on this worker.",
)
ws_connections_total = MetricCounter(
    "eduintel_ws_connections_total",
    "Total WebSocket handshake attempts partitioned by admission outcome.",
    label_names=("outcome",),
)
ws_disconnects_total = MetricCounter(
    "eduintel_ws_disconnects_total",
    "Total WebSocket disconnections partitioned by normalized reason.",
    label_names=("reason",),
)
ws_messages_total = MetricCounter(
    "eduintel_ws_messages_total",
    "Total WebSocket JSON envelopes processed by direction and bounded event type.",
    label_names=("direction", "event_type"),
)
ws_messages_dropped_total = MetricCounter(
    "eduintel_ws_messages_dropped_total",
    "Total WebSocket messages dropped or rejected due to backpressure or invalid frames.",
    label_names=("reason",),
)
ws_heartbeat_timeouts_total = MetricCounter(
    "eduintel_ws_heartbeat_timeouts_total",
    "Total WebSocket connections terminated due to missed heartbeat responses.",
)
ws_tickets_total = MetricCounter(
    "eduintel_ws_tickets_total",
    "Total WebSocket authentication tickets processed partitioned by outcome.",
    label_names=("outcome",),
)
ws_pubsub_connected = MetricGauge(
    "eduintel_ws_pubsub_connected",
    "Whether this worker's dedicated Redis Pub/Sub WebSocket listener is connected (1=yes, 0=no).",
)
ws_pubsub_messages_total = MetricCounter(
    "eduintel_ws_pubsub_messages_total",
    "Total cross-worker WebSocket Pub/Sub messages handled by direction and scope.",
    label_names=("direction", "scope"),
)
ws_pubsub_reconnects_total = MetricCounter(
    "eduintel_ws_pubsub_reconnects_total",
    "Total Redis Pub/Sub WebSocket subscriber reconnect cycles.",
)
ws_ai_streams_total = MetricCounter(
    "eduintel_ws_ai_streams_total",
    "Total WebSocket AI streaming turns partitioned by terminal outcome.",
    label_names=("outcome",),
)
ws_classroom_events_total = MetricCounter(
    "eduintel_ws_classroom_events_total",
    "Total classroom room actions and broadcast deliveries by event type.",
    label_names=("event_type",),
)
ws_exam_events_total = MetricCounter(
    "eduintel_ws_exam_events_total",
    "Total live exam WebSocket events partitioned by event type and outcome.",
    label_names=("event_type", "outcome"),
)
ws_notifications_total = MetricCounter(
    "eduintel_ws_notifications_total",
    "Total real-time notifications delivered or acknowledged by category and outcome.",
    label_names=("category", "outcome"),
)

_ALLOWED_NOTIFICATION_CATEGORIES: frozenset[str] = frozenset(
    {
        "attendance",
        "timetable",
        "announcement",
        "assignment",
        "grading",
        "exam",
        "system",
    }
)

_WS_ALLOWED_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "system.welcome",
        "system.ping",
        "system.pong",
        "system.ack",
        "system.error",
        "system.closing",
        "job.status",
        "rag.progress",
        "notification.created",
        "notification.read",
        "notification.read_all",
        "notification.mark_read",
        "notification.mark_all_read",
        "ai.prompt",
        "ai.cancel",
        "ai.started",
        "ai.token",
        "ai.done",
        "ai.error",
        "session.typing",
        "presence.state",
        "classroom.join",
        "classroom.leave",
        "classroom.announce",
        "classroom.joined",
        "classroom.left",
        "classroom.roster",
        "classroom.announcement",
        "exam.submit",
        "exam.sync",
        "exam.started",
        "exam.question",
        "exam.tick",
        "exam.receipt",
        "exam.progress",
        "exam.ended",
        "exam.state",
    }
)

_ALL_CORE_METRICS = (
    http_requests_in_flight,
    http_requests_total,
    http_request_duration_ms,
    ai_requests_total,
    ai_fallback_total,
    ai_tokens_total,
    ai_latency_ms,
    ai_quota_denials_total,
    worker_sink_events_total,
    ws_connections_active,
    ws_connections_total,
    ws_disconnects_total,
    ws_messages_total,
    ws_messages_dropped_total,
    ws_heartbeat_timeouts_total,
    ws_tickets_total,
    ws_pubsub_connected,
    ws_pubsub_messages_total,
    ws_pubsub_reconnects_total,
    ws_ai_streams_total,
    ws_classroom_events_total,
    ws_exam_events_total,
    ws_notifications_total,
)


def record_http_request(method: str, route: str, status_code: int, duration_ms: float) -> None:
    norm_method = (method or "UNKNOWN").upper()[:12]
    norm_route = route or "UNMATCHED"
    status_class = f"{max(1, int(status_code) // 100)}xx"
    http_requests_total.inc(1, method=norm_method, route=norm_route, status_class=status_class)
    http_request_duration_ms.observe(duration_ms, method=norm_method, route=norm_route)


def record_ai_call(
    *,
    provider: str,
    model: str,
    operation: str,
    outcome: str,
    latency_ms: float | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
) -> None:
    norm_provider = (provider or "unknown").lower()[:40]
    norm_model = (model or "unknown")[:80]
    norm_op = (operation or "generate")[:40]
    norm_outcome = (outcome or "ok")[:40]
    ai_requests_total.inc(1, provider=norm_provider, model=norm_model, operation=norm_op, outcome=norm_outcome)
    if latency_ms is not None and latency_ms >= 0:
        ai_latency_ms.observe(float(latency_ms), provider=norm_provider, operation=norm_op)
    if input_tokens is not None and input_tokens > 0:
        ai_tokens_total.inc(int(input_tokens), provider=norm_provider, token_type="input")
    if output_tokens is not None and output_tokens > 0:
        ai_tokens_total.inc(int(output_tokens), provider=norm_provider, token_type="output")


def record_ai_fallback(*, from_provider: str, to_provider: str, operation: str) -> None:
    ai_fallback_total.inc(
        1,
        from_provider=(from_provider or "gemini").lower()[:40],
        to_provider=(to_provider or "groq").lower()[:40],
        operation=(operation or "generate")[:40],
    )


def record_ai_quota_denial(*, code: str, limit_type: str = "none") -> None:
    ai_quota_denials_total.inc(1, code=(code or "QUOTA_ERROR")[:64], limit_type=(limit_type or "none")[:40])


class PrometheusWorkerSink:
    """
    Phase 6.6 -> Phase 7.2 WorkerTelemetrySink subscriber tracking structured
    worker lifecycle event counters cleanly with zero high-cardinality labels.
    """

    def on_counter(self, name: str, amount: int, attributes: dict[str, str] | None = None) -> None:  # noqa: ARG002
        # Worker outcome counters are exported cleanly via Redis-aggregated render_prometheus_metrics()
        return

    def on_duration_ms(
        self,
        metric_name: str,
        duration_ms: float,
        attributes: dict[str, str] | None = None,
    ) -> None:  # noqa: ARG002
        return

    def on_event(self, event_name: str, attributes: dict[str, Any] | None = None) -> None:  # noqa: ARG002
        safe_event = str(event_name or "unknown").strip()[:80]
        worker_sink_events_total.inc(1, event_name=safe_event)


def _render_db_pool_lines() -> list[str]:
    from app.core.database import engine

    pool = getattr(engine, "pool", None)
    if pool is None:
        return []
    specs = (
        ("eduintel_db_pool_size", "Configured SQLAlchemy async pool size.", "size"),
        ("eduintel_db_pool_checked_in", "Idle PostgreSQL connections currently in the pool.", "checkedin"),
        ("eduintel_db_pool_checked_out", "Active PostgreSQL connections checked out by requests.", "checkedout"),
        ("eduintel_db_pool_overflow", "Current SQLAlchemy overflow connections allocated.", "overflow"),
    )
    lines: list[str] = []
    for metric_name, help_text, method_name in specs:
        getter = getattr(pool, method_name, None)
        if callable(getter):
            try:
                val = int(getter())
                lines.append(f"# HELP {metric_name} {help_text}")
                lines.append(f"# TYPE {metric_name} gauge")
                lines.append(f"{metric_name} {val}")
            except Exception:
                pass
    return lines


def _render_redis_and_coordination_lines() -> list[str]:
    from app.core.coordination import coordination_metrics
    from app.core.redis import redis_manager

    lines: list[str] = [
        "# HELP eduintel_redis_reachable Whether Redis operational connectivity is currently healthy (1=yes, 0=no).",
        "# TYPE eduintel_redis_reachable gauge",
        f"eduintel_redis_reachable {1 if redis_manager.is_reachable else 0}",
    ]
    pool = getattr(redis_manager, "_pool", None)
    if pool is not None:
        in_use = len(getattr(pool, "_in_use_connections", set()))
        available = len(getattr(pool, "_available_connections", []))
        lines.extend(
            [
                "# HELP eduintel_redis_pool_in_use Active Redis connections currently checked out.",
                "# TYPE eduintel_redis_pool_in_use gauge",
                f"eduintel_redis_pool_in_use {in_use}",
                "# HELP eduintel_redis_pool_available Idle Redis connections available in pool.",
                "# TYPE eduintel_redis_pool_available gauge",
                f"eduintel_redis_pool_available {available}",
            ]
        )

    snap = coordination_metrics.snapshot()
    for name, value in sorted(snap.items()):
        prom_name = f"eduintel_coordination_{name}"
        lines.append(f"# TYPE {prom_name} counter")
        lines.append(f"{prom_name} {int(value)}")
    return lines


def _render_circuit_breaker_lines() -> list[str]:
    from app.core.resilience import CircuitState, get_all_circuit_snapshots

    snapshots = get_all_circuit_snapshots()
    if not snapshots:
        return []

    state_map = {
        CircuitState.CLOSED.value: 0,
        CircuitState.HALF_OPEN.value: 1,
        CircuitState.OPEN.value: 2,
    }
    lines: list[str] = [
        "# HELP eduintel_circuit_breaker_state External circuit breaker state (0=closed, 1=half_open, 2=open).",
        "# TYPE eduintel_circuit_breaker_state gauge",
    ]
    for name, snap in sorted(snapshots.items()):
        lines.append(
            f'eduintel_circuit_breaker_state{{circuit="{_escape_label_value(name)}"}} '
            f"{state_map.get(snap.get('state'), 0)}"
        )

    lines.extend(
        [
            "# HELP eduintel_circuit_breaker_failure_count Consecutive failures tracked on each breaker.",
            "# TYPE eduintel_circuit_breaker_failure_count gauge",
        ]
    )
    for name, snap in sorted(snapshots.items()):
        lines.append(
            f'eduintel_circuit_breaker_failure_count{{circuit="{_escape_label_value(name)}"}} '
            f"{int(snap.get('failure_count', 0))}"
        )

    for metric_key, suffix, help_txt in (
        ("trips_total", "trips_total", "Total transitions into OPEN circuit state."),
        ("short_circuits_total", "short_circuits_total", "Total calls blocked fail-fast while OPEN."),
        ("half_open_probes_total", "half_open_probes_total", "Total recovery probe attempts in HALF_OPEN state."),
    ):
        prom_name = f"eduintel_circuit_breaker_{suffix}"
        lines.append(f"# HELP {prom_name} {help_txt}")
        lines.append(f"# TYPE {prom_name} counter")
        for name, snap in sorted(snapshots.items()):
            lines.append(
                f'{prom_name}{{circuit="{_escape_label_value(name)}"}} {int(snap.get(metric_key, 0))}'
            )
    return lines


def render_all_prometheus_metrics(worker_health_payload: dict[str, Any] | None = None) -> str:
    """
    Produces complete Prometheus 0.0.4 text exposition combining core HTTP/AI/quota
    metrics, live SQLAlchemy pool gauges, Redis & coordination snapshots, external
    circuit breaker states, and Phase 6.6 worker/queue metrics without duplicate `# TYPE` headers.
    """
    sections: list[str] = []
    seen_types: set[str] = set()

    def _append_lines(raw_lines: list[str]) -> None:
        filtered: list[str] = []
        for line in raw_lines:
            if line.startswith("# TYPE "):
                parts = line.split()
                fam = parts[2] if len(parts) >= 3 else line
                if fam in seen_types:
                    continue
                seen_types.add(fam)
            filtered.append(line)
        if filtered:
            sections.extend(filtered)

    for metric in _ALL_CORE_METRICS:
        _append_lines(metric.render_lines())

    _append_lines(_render_db_pool_lines())
    _append_lines(_render_redis_and_coordination_lines())
    _append_lines(_render_circuit_breaker_lines())

    if worker_health_payload:
        worker_text = render_prometheus_metrics(worker_health_payload)
        _append_lines([ln for ln in worker_text.splitlines() if ln.strip()])

    return "\n".join(sections) + "\n"


def reset_metrics() -> None:
    """Clears in-process core Prometheus metrics (deterministic testing support)."""
    for metric in _ALL_CORE_METRICS:
        metric.reset()


def normalize_ws_event_type_label(event_type: str | None) -> str:
    """Collapses arbitrary client event names to an allowlist to protect TSDB cardinality."""
    if not event_type or not isinstance(event_type, str):
        return "other"
    normalized = event_type.strip().lower()
    return normalized if normalized in _WS_ALLOWED_EVENT_TYPES else "other"


def set_ws_active_connections(count: int) -> None:
    ws_connections_active.set(max(0, int(count)))


def record_ws_connection(outcome: str) -> None:
    ws_connections_total.inc(1, outcome=(outcome or "unknown").strip().lower()[:40])


def record_ws_disconnect(reason: str) -> None:
    ws_disconnects_total.inc(1, reason=(reason or "unknown").strip().lower()[:40])


def record_ws_message(direction: str, event_type: str | None) -> None:
    norm_dir = "inbound" if direction == "inbound" else "outbound"
    ws_messages_total.inc(1, direction=norm_dir, event_type=normalize_ws_event_type_label(event_type))


def record_ws_drop(reason: str) -> None:
    ws_messages_dropped_total.inc(1, reason=(reason or "unknown").strip().lower()[:40])


def record_ws_heartbeat_timeout() -> None:
    ws_heartbeat_timeouts_total.inc(1)


def record_ws_ticket(outcome: str) -> None:
    ws_tickets_total.inc(1, outcome=(outcome or "unknown").strip().lower()[:40])


def set_ws_pubsub_connected(connected: bool) -> None:
    ws_pubsub_connected.set(1 if connected else 0)


def record_ws_pubsub_message(direction: str, scope: str) -> None:
    ws_pubsub_messages_total.inc(
        1,
        direction=(direction or "unknown").strip().lower()[:24],
        scope=(scope or "unknown").strip().lower()[:24],
    )


def record_ws_pubsub_reconnect() -> None:
    ws_pubsub_reconnects_total.inc(1)


def record_ws_ai_stream(outcome: str) -> None:
    ws_ai_streams_total.inc(1, outcome=(outcome or "unknown").strip().lower()[:32])


def record_ws_classroom_event(event_type: str) -> None:
    norm = (event_type or "").strip().lower()
    if norm not in _WS_ALLOWED_EVENT_TYPES:
        norm = "other"
    ws_classroom_events_total.inc(1, event_type=norm)


def record_ws_exam_event(event_type: str, *, outcome: str) -> None:
    norm = (event_type or "").strip().lower()
    if norm not in _WS_ALLOWED_EVENT_TYPES:
        norm = "other"
    norm_outcome = (outcome or "ok").strip().lower()[:32]
    ws_exam_events_total.inc(1, event_type=norm, outcome=norm_outcome)


def record_ws_notification(category: str, *, outcome: str) -> None:
    norm_cat = (category or "").strip().lower()
    if norm_cat not in _ALLOWED_NOTIFICATION_CATEGORIES:
        norm_cat = "other"
    norm_outcome = (outcome or "delivered").strip().lower()[:32]
    ws_notifications_total.inc(1, category=norm_cat, outcome=norm_outcome)
