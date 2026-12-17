"""
backend/app/observability/langfuse.py

Phase 7 Step 7.4: PII-Scrubbed Langfuse AI & RAG Observability.

Privacy & Safety Invariants:
- Strictly disabled (zero network sockets / zero background worker threads) unless
  `LANGFUSE_ENABLED=true` with explicit `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY`,
  or when an `InMemoryLangfuseExporter` is attached in tests.
- Defaults to metadata-only (`LANGFUSE_LOG_CONTENT=False`): omits prompt/output
  text completely while recording model, provider, fallback flags, tokens, latency,
  INR cost, RAG cosine distances, Socratic redirection flags, and guardrail verdicts.
- Even when `LANGFUSE_LOG_CONTENT=True`, text is strictly routed through
  `sanitize_prompt_for_provider` -> `redact_pii` -> `redact_sensitive_log_text`
  before dispatch.
- Links every observation cleanly to Phase 7.1 OTel `trace_id` and `correlation_id`.
"""

from __future__ import annotations

import logging
import threading
from typing import Any, Protocol

from opentelemetry import trace

from app.core.config import settings
from app.guardrails.pii_redaction import redact_pii
from app.observability.logging import get_correlation_id, redact_sensitive_log_text

logger = logging.getLogger("app.observability.langfuse")

_SENSITIVE_META_KEYS: tuple[str, ...] = (
    "password",
    "secret",
    "token",
    "authorization",
    "cookie",
    "api_key",
    "email",
    "phone",
    "aadhaar",
    "pan",
    "envelope",
)


class LangfuseExporterProtocol(Protocol):
    def record_generation(self, record: dict[str, Any]) -> None: ...

    def record_span(self, record: dict[str, Any]) -> None: ...

    def record_score(self, record: dict[str, Any]) -> None: ...

    def flush(self) -> None: ...

    def shutdown(self) -> None: ...


class InMemoryLangfuseExporter:
    """Thread-safe in-memory Langfuse recorder for deterministic unit & CI testing."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.generations: list[dict[str, Any]] = []
        self.spans: list[dict[str, Any]] = []
        self.scores: list[dict[str, Any]] = []

    def record_generation(self, record: dict[str, Any]) -> None:
        with self._lock:
            self.generations.append(record)

    def record_span(self, record: dict[str, Any]) -> None:
        with self._lock:
            self.spans.append(record)

    def record_score(self, record: dict[str, Any]) -> None:
        with self._lock:
            self.scores.append(record)

    def flush(self) -> None:
        return

    def shutdown(self) -> None:
        return

    def clear(self) -> None:
        with self._lock:
            self.generations.clear()
            self.spans.clear()
            self.scores.clear()


def _sanitize_text_pipeline(value: str, *, max_chars: int = 2000) -> str:
    from app.core.llm_provider import sanitize_prompt_for_provider

    cleaned = sanitize_prompt_for_provider(value)
    cleaned, _ = redact_pii(cleaned)
    cleaned = redact_sensitive_log_text(cleaned)
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 3] + "..."
    return cleaned


def scrub_langfuse_data(data: Any, *, depth: int = 0, **kwargs: Any) -> Any:  # noqa: ARG001
    """Recursive sanitizer passed as Langfuse SDK `mask` function and helper."""
    if depth > 6:
        return "[TRUNCATED]"
    if isinstance(data, str):
        return _sanitize_text_pipeline(data)
    if isinstance(data, dict):
        cleaned: dict[Any, Any] = {}
        for k, v in data.items():
            lower_k = str(k).lower()
            if any(tok in lower_k for tok in _SENSITIVE_META_KEYS):
                cleaned[k] = "[REDACTED]"
            else:
                cleaned[k] = scrub_langfuse_data(v, depth=depth + 1)
        return cleaned
    if isinstance(data, (list, tuple)):
        return [scrub_langfuse_data(item, depth=depth + 1) for item in data[:50]]
    return data


def scrub_ai_text(text: str | None, *, allow_content: bool | None = None, max_chars: int = 2000) -> str | None:
    """
    Applies EduIntel's content-export policy:
    returns None when LANGFUSE_LOG_CONTENT is False; otherwise double-redacts PII/secrets.
    """
    enabled_content = settings.LANGFUSE_LOG_CONTENT if allow_content is None else allow_content
    if not enabled_content or not text:
        return None
    return _sanitize_text_pipeline(text, max_chars=max_chars)


def estimate_usage_cost_inr(
    provider: str | None,
    input_tokens: int | None,
    output_tokens: int | None,
) -> float | None:
    if input_tokens is None and output_tokens is None:
        return None
    in_tok = max(0, int(input_tokens or 0))
    out_tok = max(0, int(output_tokens or 0))
    norm = (provider or "gemini").strip().lower()
    if norm == "groq":
        in_rate = float(settings.GROQ_INPUT_COST_PER_1K_INR)
        out_rate = float(settings.GROQ_OUTPUT_COST_PER_1K_INR)
    else:
        in_rate = float(settings.GEMINI_INPUT_COST_PER_1K_INR)
        out_rate = float(settings.GEMINI_OUTPUT_COST_PER_1K_INR)
    return round((in_tok / 1000.0) * in_rate + (out_tok / 1000.0) * out_rate, 6)


def _current_correlation_metadata() -> dict[str, str | None]:
    corr_id = get_correlation_id()
    trace_id: str | None = None
    span_id: str | None = None
    span = trace.get_current_span()
    if span is not None:
        ctx = span.get_span_context()
        if ctx is not None and ctx.is_valid:
            trace_id = f"{ctx.trace_id:032x}"
            span_id = f"{ctx.span_id:016x}"
    return {
        "correlation_id": corr_id,
        "trace_id": trace_id,
        "span_id": span_id,
    }


class SDKLangfuseAdapter:
    """Production Langfuse v3 SDK adapter wrapping PII masking & fail-soft calls."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def record_generation(self, record: dict[str, Any]) -> None:
        trace_ctx = {"trace_id": record["trace_id"]} if record.get("trace_id") else None
        usage_details: dict[str, int] = {}
        if record.get("input_tokens") is not None:
            usage_details["input"] = int(record["input_tokens"])
        if record.get("output_tokens") is not None:
            usage_details["output"] = int(record["output_tokens"])
        cost_details = (
            {"total": float(record["estimated_cost_inr"])}
            if record.get("estimated_cost_inr") is not None
            else None
        )
        gen = self._client.start_generation(
            trace_context=trace_ctx,
            name=record.get("name", "llm.generation"),
            model=record.get("model"),
            input=record.get("input"),
            output=record.get("output"),
            version=record.get("prompt_version"),
            level="ERROR" if record.get("outcome") in ("error", "blocked") else "DEFAULT",
            metadata=scrub_langfuse_data(record.get("metadata") or {}),
            usage_details=usage_details or None,
            cost_details=cost_details,
        )
        gen.end()

    def record_span(self, record: dict[str, Any]) -> None:
        trace_ctx = {"trace_id": record["trace_id"]} if record.get("trace_id") else None
        span = self._client.start_span(
            trace_context=trace_ctx,
            name=record.get("name", "ai.span"),
            input=record.get("input"),
            output=record.get("output"),
            version=record.get("prompt_version"),
            level="ERROR" if record.get("error") else "DEFAULT",
            metadata=scrub_langfuse_data(record.get("metadata") or {}),
        )
        span.end()

    def record_score(self, record: dict[str, Any]) -> None:
        self._client.create_score(
            name=str(record["name"]),
            value=record["value"],
            trace_id=record.get("trace_id"),
            data_type=record.get("data_type", "NUMERIC"),
            comment=record.get("comment"),
            metadata=scrub_langfuse_data(record.get("metadata") or {}),
        )

    def flush(self) -> None:
        self._client.flush()

    def shutdown(self) -> None:
        self._client.shutdown()


_EXPORTER_LOCK = threading.Lock()
_ACTIVE_EXPORTER: LangfuseExporterProtocol | None = None


def init_langfuse(*, exporter: LangfuseExporterProtocol | None = None) -> bool:
    """
    Initializes Langfuse observability safely.
    - When `exporter` is passed (tests), activates that recorder immediately.
    - Otherwise initializes the Langfuse SDK ONLY if `LANGFUSE_ENABLED=True` and
      both `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` are configured.
    """
    global _ACTIVE_EXPORTER
    if exporter is not None:
        with _EXPORTER_LOCK:
            _ACTIVE_EXPORTER = exporter
        return True

    if not settings.LANGFUSE_ENABLED or not settings.LANGFUSE_PUBLIC_KEY or not settings.LANGFUSE_SECRET_KEY:
        return False

    try:
        from langfuse import Langfuse
    except ImportError:
        logger.warning("langfuse package not installed; skipping Langfuse initialization.")
        return False

    client = Langfuse(
        public_key=settings.LANGFUSE_PUBLIC_KEY,
        secret_key=settings.LANGFUSE_SECRET_KEY,
        host=settings.LANGFUSE_HOST,
        environment=settings.ENVIRONMENT,
        flush_at=max(1, int(settings.LANGFUSE_FLUSH_AT)),
        sample_rate=max(0.0, min(1.0, float(settings.LANGFUSE_SAMPLE_RATE))),
        mask=scrub_langfuse_data,
    )
    with _EXPORTER_LOCK:
        _ACTIVE_EXPORTER = SDKLangfuseAdapter(client)
    return True


def is_langfuse_active() -> bool:
    with _EXPORTER_LOCK:
        return _ACTIVE_EXPORTER is not None


def shutdown_langfuse() -> None:
    global _ACTIVE_EXPORTER
    with _EXPORTER_LOCK:
        exp = _ACTIVE_EXPORTER
        _ACTIVE_EXPORTER = None
    if exp is not None:
        try:
            exp.flush()
            exp.shutdown()
        except Exception:
            pass


def record_llm_generation(
    *,
    operation: str,
    provider: str,
    model: str,
    outcome: str,
    used_fallback: bool = False,
    fallback_from: str | None = None,
    latency_ms: int | None = None,
    input_tokens: int | None = None,
    output_tokens: int | None = None,
    sanitized_prompt: str | None = None,
    sanitized_output: str | None = None,
    error_type: str | None = None,
) -> None:
    with _EXPORTER_LOCK:
        exp = _ACTIVE_EXPORTER
    if exp is None:
        return

    corr = _current_correlation_metadata()
    est_cost = estimate_usage_cost_inr(provider, input_tokens, output_tokens)
    record: dict[str, Any] = {
        "name": f"llm.{operation}",
        "trace_id": corr["trace_id"],
        "span_id": corr["span_id"],
        "correlation_id": corr["correlation_id"],
        "provider": provider,
        "model": model,
        "operation": operation,
        "outcome": outcome,
        "used_fallback": bool(used_fallback),
        "fallback_from": fallback_from,
        "latency_ms": latency_ms,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "estimated_cost_inr": est_cost,
        "prompt_version": settings.LANGFUSE_PROMPT_VERSION,
        "input": scrub_ai_text(sanitized_prompt),
        "output": scrub_ai_text(sanitized_output),
        "metadata": {
            "provider": provider,
            "model": model,
            "operation": operation,
            "outcome": outcome,
            "used_fallback": bool(used_fallback),
            "fallback_from": fallback_from,
            "latency_ms": latency_ms,
            "estimated_cost_inr": est_cost,
            "correlation_id": corr["correlation_id"],
            "trace_id": corr["trace_id"],
            "error_type": error_type,
            "content_logged": bool(settings.LANGFUSE_LOG_CONTENT),
        },
    }
    try:
        exp.record_generation(record)
    except Exception as exc:
        logger.warning("Fail-soft Langfuse generation export skipped (%s)", type(exc).__name__)


def record_rag_retrieval(
    *,
    collection_name: str,
    n_results: int,
    retrieved_count: int,
    distances: list[float] | None = None,
    socratic_mode: bool = False,
    guardrail_blocked: bool = False,
    block_reason: str | None = None,
    indirect_injection_omitted: int = 0,
    sanitized_query: str | None = None,
) -> None:
    with _EXPORTER_LOCK:
        exp = _ACTIVE_EXPORTER
    if exp is None:
        return

    corr = _current_correlation_metadata()
    numeric_dists = [float(d) for d in (distances or []) if isinstance(d, (int, float))]
    min_dist = round(min(numeric_dists), 6) if numeric_dists else None
    mean_dist = round(sum(numeric_dists) / len(numeric_dists), 6) if numeric_dists else None

    record: dict[str, Any] = {
        "name": "rag.retrieve_and_generate",
        "trace_id": corr["trace_id"],
        "correlation_id": corr["correlation_id"],
        "prompt_version": settings.LANGFUSE_PROMPT_VERSION,
        "error": guardrail_blocked,
        "input": scrub_ai_text(sanitized_query),
        "output": None,
        "metadata": {
            "collection_name": collection_name,
            "n_results": int(n_results),
            "retrieved_count": int(retrieved_count),
            "min_distance": min_dist,
            "mean_distance": mean_dist,
            "socratic_mode": bool(socratic_mode),
            "guardrail_blocked": bool(guardrail_blocked),
            "block_reason": block_reason,
            "indirect_injection_omitted": int(indirect_injection_omitted),
            "correlation_id": corr["correlation_id"],
            "trace_id": corr["trace_id"],
        },
    }
    try:
        exp.record_span(record)
    except Exception as exc:
        logger.warning("Fail-soft Langfuse RAG span export skipped (%s)", type(exc).__name__)


def record_agent_node_span(
    *,
    node_name: str,
    step_order: int,
    duration_ms: int,
    status: str = "ok",
    error_type: str | None = None,
) -> None:
    with _EXPORTER_LOCK:
        exp = _ACTIVE_EXPORTER
    if exp is None:
        return

    corr = _current_correlation_metadata()
    record: dict[str, Any] = {
        "name": f"langgraph.node.{node_name}",
        "trace_id": corr["trace_id"],
        "correlation_id": corr["correlation_id"],
        "prompt_version": settings.LANGFUSE_PROMPT_VERSION,
        "error": status != "ok",
        "metadata": {
            "node_name": node_name,
            "step_order": int(step_order),
            "duration_ms": int(duration_ms),
            "status": status,
            "error_type": error_type,
            "correlation_id": corr["correlation_id"],
            "trace_id": corr["trace_id"],
        },
    }
    try:
        exp.record_span(record)
    except Exception:
        pass


def record_eval_score(
    *,
    name: str,
    value: float | str,
    trace_id: str | None = None,
    data_type: str = "NUMERIC",
    comment: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> None:
    with _EXPORTER_LOCK:
        exp = _ACTIVE_EXPORTER
    if exp is None:
        return

    corr = _current_correlation_metadata()
    try:
        exp.record_score(
            {
                "name": name,
                "value": value,
                "trace_id": trace_id or corr["trace_id"],
                "data_type": data_type,
                "comment": comment,
                "metadata": {**(metadata or {}), "prompt_version": settings.LANGFUSE_PROMPT_VERSION},
            }
        )
    except Exception as exc:
        logger.warning("Fail-soft Langfuse score export skipped (%s)", type(exc).__name__)
