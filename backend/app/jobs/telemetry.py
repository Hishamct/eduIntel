"""
backend/app/jobs/telemetry.py

Worker Observability Foundations (Phase 6 Step 6.6).

Responsibilities:
1. Low-cardinality background job counters & Prometheus-aligned millisecond
   duration histogram buckets (in-memory + best-effort Redis global aggregation).
2. TTL-bounded daemon liveness heartbeats in Redis for dispatcher, worker, and reaper.
3. ARQ Redis queue depth inspection (fail-soft).
4. Pluggable WorkerTelemetrySink hook protocol & Prometheus text renderer for
   seamless Phase 07 integration (OpenTelemetry, Prometheus, Sentry, Jaeger)
   without introducing competing monitoring platforms.
5. CLI readiness probe (`python -m app.jobs.telemetry --check-role <role>`)
   consumed by Docker Compose healthchecks.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import socket
import sys
import threading
from datetime import UTC, datetime
from typing import Any, Protocol

import redis.asyncio as aioredis
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.redis import build_global_redis_key

logger = logging.getLogger("app.jobs.telemetry")

VALID_DAEMON_ROLES: tuple[str, ...] = ("dispatcher", "worker", "reaper")
DURATION_BUCKETS_MS: tuple[int, ...] = (50, 100, 250, 500, 1000, 2500, 5000, 15000, 60000)
_REDIS_METRICS_TTL_SECONDS = 7 * 24 * 3600
_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_.:-]+")


class WorkerTelemetrySink(Protocol):
    """Hook protocol allowing Phase 07 (OTel / Prometheus / Sentry) to subscribe cleanly."""

    def on_counter(self, name: str, amount: int, attributes: dict[str, str] | None = None) -> None: ...

    def on_duration_ms(
        self,
        metric_name: str,
        duration_ms: float,
        attributes: dict[str, str] | None = None,
    ) -> None: ...

    def on_event(self, event_name: str, attributes: dict[str, Any] | None = None) -> None: ...


_sinks_lock = threading.Lock()
_telemetry_sinks: list[WorkerTelemetrySink] = []


def register_telemetry_sink(sink: WorkerTelemetrySink) -> None:
    """Registers an external observability sink (e.g., Phase 07 OpenTelemetry/Prometheus)."""
    with _sinks_lock:
        if sink not in _telemetry_sinks:
            _telemetry_sinks.append(sink)


def unregister_telemetry_sink(sink: WorkerTelemetrySink) -> None:
    """Removes a previously registered telemetry sink."""
    with _sinks_lock:
        if sink in _telemetry_sinks:
            _telemetry_sinks.remove(sink)


def clear_telemetry_sinks() -> None:
    """Clears all registered sinks (primarily for deterministic testing)."""
    with _sinks_lock:
        _telemetry_sinks.clear()


def _snapshot_sinks() -> list[WorkerTelemetrySink]:
    with _sinks_lock:
        return list(_telemetry_sinks)


def default_daemon_instance_id() -> str:
    """Returns a bounded host:pid identifier safe for Redis key suffixes and logs."""
    raw = f"{socket.gethostname()}:{os.getpid()}"
    return _SAFE_ID_RE.sub("-", raw)[:120]


def _bucket_label(bound_ms: int) -> str:
    return f"le_{bound_ms}"


def _empty_histogram() -> dict[str, Any]:
    buckets = {_bucket_label(b): 0 for b in DURATION_BUCKETS_MS}
    buckets["le_inf"] = 0
    return {
        "count": 0,
        "sum_ms": 0.0,
        "max_ms": 0.0,
        "buckets": buckets,
    }


def _matching_bucket_labels(duration_ms: float) -> list[str]:
    labels = [_bucket_label(b) for b in DURATION_BUCKETS_MS if duration_ms <= b]
    labels.append("le_inf")
    return labels


class WorkerMetricsRegistry:
    """Thread-safe aggregate counter and bounded duration registry for background daemons."""

    _INITIAL_COUNTERS: tuple[str, ...] = (
        "dispatcher_sweeps_total",
        "dispatcher_claimed_total",
        "dispatcher_published_total",
        "dispatcher_publish_failed_total",
        "dispatcher_acked_total",
        "dispatcher_sweep_errors_total",
        "worker_delivered_total",
        "worker_completed_total",
        "worker_retried_total",
        "worker_failed_total",
        "worker_ignored_total",
        "worker_heartbeat_errors_total",
        "reaper_sweeps_total",
        "reaper_stale_reaped_total",
        "reaper_lost_queued_reaped_total",
        "reaper_lost_queued_failed_total",
        "reaper_sweep_errors_total",
    )

    _INITIAL_HISTOGRAMS: tuple[str, ...] = (
        "dispatcher_sweep_ms",
        "worker_execution_ms",
        "reaper_sweep_ms",
    )

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[str, int] = dict.fromkeys(self._INITIAL_COUNTERS, 0)
        self._histograms: dict[str, dict[str, Any]] = {
            name: _empty_histogram() for name in self._INITIAL_HISTOGRAMS
        }
        self._by_job_type: dict[str, dict[str, Any]] = {}

    def increment(
        self,
        metric_name: str,
        amount: int = 1,
        *,
        attributes: dict[str, str] | None = None,
    ) -> int:
        if amount <= 0:
            return self.get_counter(metric_name)
        with self._lock:
            self._counters[metric_name] = self._counters.get(metric_name, 0) + amount
            value = self._counters[metric_name]

        for sink in _snapshot_sinks():
            try:
                sink.on_counter(metric_name, amount, attributes)
            except Exception:
                logger.debug("Telemetry sink on_counter failed", exc_info=True)
        return value

    def get_counter(self, metric_name: str) -> int:
        with self._lock:
            return self._counters.get(metric_name, 0)

    def record_duration(
        self,
        metric_name: str,
        duration_ms: float,
        *,
        job_type: str | None = None,
        outcome: str | None = None,
    ) -> None:
        clamped_ms = max(0.0, float(duration_ms))
        hit_labels = _matching_bucket_labels(clamped_ms)
        with self._lock:
            hist = self._histograms.setdefault(metric_name, _empty_histogram())
            hist["count"] += 1
            hist["sum_ms"] = round(hist["sum_ms"] + clamped_ms, 3)
            if clamped_ms > hist["max_ms"]:
                hist["max_ms"] = round(clamped_ms, 3)
            for lbl in hit_labels:
                hist["buckets"][lbl] = hist["buckets"].get(lbl, 0) + 1

            if job_type:
                jt = self._by_job_type.setdefault(
                    job_type,
                    {
                        "completed": 0,
                        "retried": 0,
                        "failed": 0,
                        "count": 0,
                        "sum_ms": 0.0,
                        "max_ms": 0.0,
                    },
                )
                if outcome in ("completed", "retried", "failed"):
                    jt[outcome] += 1
                jt["count"] += 1
                jt["sum_ms"] = round(jt["sum_ms"] + clamped_ms, 3)
                if clamped_ms > jt["max_ms"]:
                    jt["max_ms"] = round(clamped_ms, 3)

        attrs: dict[str, str] = {}
        if job_type:
            attrs["job.type"] = job_type
        if outcome:
            attrs["job.outcome"] = outcome
        for sink in _snapshot_sinks():
            try:
                sink.on_duration_ms(metric_name, clamped_ms, attrs or None)
            except Exception:
                logger.debug("Telemetry sink on_duration_ms failed", exc_info=True)

    def emit_event(self, event_name: str, attributes: dict[str, Any] | None = None) -> None:
        """Forwards structured low-cardinality job/daemon lifecycle events to Phase 07 hooks."""
        for sink in _snapshot_sinks():
            try:
                sink.on_event(event_name, attributes)
            except Exception:
                logger.debug("Telemetry sink on_event failed", exc_info=True)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            histograms_out: dict[str, Any] = {}
            for name, hist in self._histograms.items():
                count = hist["count"]
                avg_ms = round(hist["sum_ms"] / count, 2) if count > 0 else 0.0
                histograms_out[name] = {
                    "count": count,
                    "sum_ms": hist["sum_ms"],
                    "avg_ms": avg_ms,
                    "max_ms": hist["max_ms"],
                    "buckets": dict(hist["buckets"]),
                }
            by_type_out = {
                jt: {
                    **stats,
                    "avg_ms": round(stats["sum_ms"] / stats["count"], 2) if stats["count"] > 0 else 0.0,
                }
                for jt, stats in self._by_job_type.items()
            }
            return {
                "source": "in_process",
                "counters": dict(self._counters),
                "durations": histograms_out,
                "by_job_type": by_type_out,
            }

    def reset(self) -> None:
        with self._lock:
            for key in self._counters:
                self._counters[key] = 0
            self._histograms = {name: _empty_histogram() for name in self._INITIAL_HISTOGRAMS}
            self._by_job_type.clear()


worker_metrics = WorkerMetricsRegistry()


def _metrics_counter_key() -> str:
    return build_global_redis_key("worker_metrics", "counters")


def _metrics_job_type_key() -> str:
    return build_global_redis_key("worker_metrics", "job_types")


def _metrics_histogram_key(metric_name: str) -> str:
    safe_name = _SAFE_ID_RE.sub("_", metric_name)
    return build_global_redis_key("worker_metrics", f"hist:{safe_name}")


def heartbeat_redis_key(role: str, instance_id: str) -> str:
    if role not in VALID_DAEMON_ROLES:
        raise ValueError(f"Unsupported daemon role '{role}'")
    safe_id = _SAFE_ID_RE.sub("-", instance_id).strip("-") or "default"
    return build_global_redis_key("worker_health", f"{role}:{safe_id[:120]}")


async def sync_metrics_to_redis(
    redis_client: Any | None,
    *,
    counters: dict[str, int] | None = None,
    duration_metric: tuple[str, float] | None = None,
    job_type: str | None = None,
    outcome: str | None = None,
) -> None:
    """
    Best-effort global counter & bounded histogram sync into Redis with finite TTL.
    Fail-soft: errors are swallowed cleanly so daemons never block or crash on telemetry.
    """
    if redis_client is None or not settings.WORKER_METRICS_REDIS_SYNC:
        return
    if not hasattr(redis_client, "hincrby"):
        return

    try:
        counter_key = _metrics_counter_key()
        if counters:
            for field, delta in counters.items():
                if delta > 0:
                    await redis_client.hincrby(counter_key, field, int(delta))
            if hasattr(redis_client, "expire"):
                await redis_client.expire(counter_key, _REDIS_METRICS_TTL_SECONDS)

        if duration_metric is not None:
            hist_name, raw_ms = duration_metric
            clamped_ms = max(0.0, float(raw_ms))
            hist_key = _metrics_histogram_key(hist_name)
            await redis_client.hincrby(hist_key, "count", 1)
            if hasattr(redis_client, "hincrbyfloat"):
                await redis_client.hincrbyfloat(hist_key, "sum_ms", round(clamped_ms, 3))
            for lbl in _matching_bucket_labels(clamped_ms):
                await redis_client.hincrby(hist_key, lbl, 1)
            if hasattr(redis_client, "expire"):
                await redis_client.expire(hist_key, _REDIS_METRICS_TTL_SECONDS)

            if job_type:
                jt_key = _metrics_job_type_key()
                safe_jt = _SAFE_ID_RE.sub("_", job_type)
                if outcome in ("completed", "retried", "failed"):
                    await redis_client.hincrby(jt_key, f"{safe_jt}:{outcome}", 1)
                await redis_client.hincrby(jt_key, f"{safe_jt}:count", 1)
                if hasattr(redis_client, "hincrbyfloat"):
                    await redis_client.hincrbyfloat(jt_key, f"{safe_jt}:sum_ms", round(clamped_ms, 3))
                if hasattr(redis_client, "expire"):
                    await redis_client.expire(jt_key, _REDIS_METRICS_TTL_SECONDS)
    except (RedisError, OSError, TimeoutError, Exception) as exc:
        logger.debug("Fail-soft Redis telemetry sync skipped (%s)", type(exc).__name__)


def _decode_redis_hash(raw: dict[Any, Any]) -> dict[str, str]:
    decoded: dict[str, str] = {}
    for k, v in raw.items():
        ks = k.decode("utf-8") if isinstance(k, bytes) else str(k)
        vs = v.decode("utf-8") if isinstance(v, bytes) else str(v)
        decoded[ks] = vs
    return decoded


async def read_shared_worker_metrics(redis_client: Any | None) -> dict[str, Any]:
    """
    Reads global worker metrics from Redis hashes when populated, merging missing keys
    cleanly or falling back to local in-process counters.
    """
    local = worker_metrics.snapshot()
    if redis_client is None or not hasattr(redis_client, "hgetall"):
        return local

    try:
        raw_counters = _decode_redis_hash(await redis_client.hgetall(_metrics_counter_key()))
        if not raw_counters:
            return local

        counters = dict.fromkeys(WorkerMetricsRegistry._INITIAL_COUNTERS, 0)
        for k, v in raw_counters.items():
            try:
                counters[k] = int(float(v))
            except ValueError:
                continue

        durations: dict[str, Any] = {}
        for hist_name in WorkerMetricsRegistry._INITIAL_HISTOGRAMS:
            raw_hist = _decode_redis_hash(await redis_client.hgetall(_metrics_histogram_key(hist_name)))
            hist = _empty_histogram()
            count = int(float(raw_hist.get("count", 0) or 0))
            sum_ms = round(float(raw_hist.get("sum_ms", 0.0) or 0.0), 3)
            for lbl in list(hist["buckets"].keys()):
                hist["buckets"][lbl] = int(float(raw_hist.get(lbl, 0) or 0))
            durations[hist_name] = {
                "count": count,
                "sum_ms": sum_ms,
                "avg_ms": round(sum_ms / count, 2) if count > 0 else 0.0,
                "max_ms": local["durations"].get(hist_name, {}).get("max_ms", 0.0),
                "buckets": hist["buckets"],
            }

        raw_jt = _decode_redis_hash(await redis_client.hgetall(_metrics_job_type_key()))
        by_type: dict[str, dict[str, Any]] = {}
        for field, val in raw_jt.items():
            if ":" not in field:
                continue
            jt_name, stat = field.rsplit(":", 1)
            entry = by_type.setdefault(
                jt_name,
                {"completed": 0, "retried": 0, "failed": 0, "count": 0, "sum_ms": 0.0, "avg_ms": 0.0},
            )
            if stat in ("completed", "retried", "failed", "count"):
                entry[stat] = int(float(val))
            elif stat == "sum_ms":
                entry["sum_ms"] = round(float(val), 3)
        for entry in by_type.values():
            if entry["count"] > 0:
                entry["avg_ms"] = round(entry["sum_ms"] / entry["count"], 2)

        return {
            "source": "redis",
            "counters": counters,
            "durations": durations,
            "by_job_type": by_type,
        }
    except (RedisError, OSError, TimeoutError, Exception) as exc:
        logger.debug("Fail-soft Redis metrics read fell back to local (%s)", type(exc).__name__)
        return local


async def publish_daemon_heartbeat(
    redis_client: Any | None,
    *,
    role: str,
    instance_id: str,
    status: str = "healthy",
    started_at: datetime | None = None,
    last_cycle_ms: float | None = None,
    detail: dict[str, Any] | None = None,
    ttl_seconds: int | None = None,
) -> bool:
    """Writes a TTL-bounded daemon liveness heartbeat to Redis (fail-soft)."""
    if redis_client is None or not hasattr(redis_client, "setex"):
        return False

    ttl = max(5, int(ttl_seconds or settings.WORKER_HEALTH_HEARTBEAT_TTL_SECONDS))
    now = datetime.now(UTC)
    payload = {
        "role": role,
        "instance_id": instance_id,
        "status": status,
        "started_at": (started_at or now).isoformat(),
        "last_heartbeat_at": now.isoformat(),
        "last_cycle_ms": round(float(last_cycle_ms), 2) if last_cycle_ms is not None else None,
        "detail": detail or {},
    }
    try:
        key = heartbeat_redis_key(role, instance_id)
        await redis_client.setex(key, ttl, json.dumps(payload, separators=(",", ":")))
        return True
    except (RedisError, OSError, TimeoutError, Exception) as exc:
        logger.debug("Fail-soft heartbeat publish skipped for %s/%s (%s)", role, instance_id, type(exc).__name__)
        return False


async def clear_daemon_heartbeat(
    redis_client: Any | None,
    *,
    role: str,
    instance_id: str,
) -> None:
    """Removes a daemon's heartbeat key upon graceful shutdown (fail-soft)."""
    if redis_client is None or not hasattr(redis_client, "delete"):
        return
    try:
        await redis_client.delete(heartbeat_redis_key(role, instance_id))
    except (RedisError, OSError, TimeoutError, Exception):
        pass


async def list_daemon_heartbeats(
    redis_client: Any | None,
    *,
    stale_after_seconds: int | None = None,
) -> list[dict[str, Any]]:
    """
    Scans Redis for active/stale daemon heartbeat entries using bounded SCAN.
    Never exposes secrets or tenant identifiers.
    """
    if redis_client is None or not hasattr(redis_client, "scan"):
        return []

    stale_limit = max(1, int(stale_after_seconds or settings.WORKER_HEALTH_STALE_THRESHOLD_SECONDS))
    pattern = build_global_redis_key("worker_health", "*")
    now = datetime.now(UTC)
    entries: list[dict[str, Any]] = []

    try:
        keys: list[Any] = []
        cursor: int | str = 0
        for _ in range(50):
            cursor, batch = await redis_client.scan(cursor=cursor, match=pattern, count=100)
            keys.extend(batch)
            if int(cursor) == 0:
                break

        for key in keys:
            raw_val = await redis_client.get(key)
            if raw_val is None:
                continue
            text_val = raw_val.decode("utf-8") if isinstance(raw_val, bytes) else str(raw_val)
            try:
                data = json.loads(text_val)
            except ValueError:
                continue
            last_hb_raw = data.get("last_heartbeat_at")
            age_seconds: float | None = None
            stale = True
            if isinstance(last_hb_raw, str):
                try:
                    last_hb_dt = datetime.fromisoformat(last_hb_raw)
                    if last_hb_dt.tzinfo is None:
                        last_hb_dt = last_hb_dt.replace(tzinfo=UTC)
                    age_seconds = max(0.0, round((now - last_hb_dt).total_seconds(), 2))
                    stale = age_seconds > stale_limit
                except ValueError:
                    stale = True

            entries.append(
                {
                    "role": str(data.get("role", "unknown")),
                    "instance_id": str(data.get("instance_id", "unknown")),
                    "status": "stale" if stale else str(data.get("status", "healthy")),
                    "started_at": data.get("started_at"),
                    "last_heartbeat_at": last_hb_raw,
                    "age_seconds": age_seconds,
                    "stale": stale,
                    "last_cycle_ms": data.get("last_cycle_ms"),
                    "detail": data.get("detail") if isinstance(data.get("detail"), dict) else {},
                }
            )
    except (RedisError, OSError, TimeoutError, Exception) as exc:
        logger.debug("Fail-soft heartbeat scan failed (%s)", type(exc).__name__)
        return []

    entries.sort(key=lambda item: (item["role"], item["instance_id"]))
    return entries


async def inspect_arq_queue_depth(
    redis_client: Any | None,
    *,
    queue_name: str | None = None,
) -> int | None:
    """Returns current ARQ sorted-set backlog count, or None on Redis failure."""
    if redis_client is None or not hasattr(redis_client, "zcard"):
        return None
    target_queue = queue_name or settings.JOB_DEFAULT_QUEUE_NAME
    try:
        return int(await redis_client.zcard(target_queue))
    except (RedisError, OSError, TimeoutError, Exception) as exc:
        logger.debug("Fail-soft queue depth inspection failed (%s)", type(exc).__name__)
        return None


async def build_worker_health_report(
    redis_client: Any | None,
    *,
    redis_reachable: bool,
    redis_latency_ms: float | None = None,
    require_daemons: bool = False,
) -> tuple[dict[str, Any], int]:
    """
    Constructs the safe global `/health/workers` response payload and HTTP status code.
    Returns `(payload, status_code)` where status_code is 200 (healthy) or 503 (degraded).
    """
    queue_name = settings.JOB_DEFAULT_QUEUE_NAME
    if redis_reachable and redis_client is not None:
        heartbeats = await list_daemon_heartbeats(redis_client)
        queue_depth = await inspect_arq_queue_depth(redis_client, queue_name=queue_name)
        metrics_snapshot = await read_shared_worker_metrics(redis_client)
    else:
        heartbeats = []
        queue_depth = None
        metrics_snapshot = worker_metrics.snapshot()

    daemons: dict[str, dict[str, Any]] = {}
    any_unhealthy = False
    for role in VALID_DAEMON_ROLES:
        role_instances = [hb for hb in heartbeats if hb["role"] == role]
        stale_count = sum(1 for hb in role_instances if hb["stale"] or hb["status"] != "healthy")
        active_count = len(role_instances) - stale_count
        if stale_count > 0:
            any_unhealthy = True
        if require_daemons and active_count == 0:
            any_unhealthy = True
        daemons[role] = {
            "active_count": active_count,
            "stale_count": stale_count,
            "instances": role_instances,
        }

    is_healthy = redis_reachable and not any_unhealthy
    status_label = "ok" if is_healthy else "degraded"
    reasons: list[str] = []
    if not redis_reachable:
        reasons.append("redis_unreachable")
    if any_unhealthy:
        reasons.append("daemon_unhealthy_or_missing")

    payload = {
        "status": status_label,
        "reasons": reasons,
        "redis": {
            "reachable": redis_reachable,
            "latency_ms": redis_latency_ms,
        },
        "queue": {
            "name": queue_name,
            "depth": queue_depth,
        },
        "daemons": daemons,
        "metrics": metrics_snapshot,
    }
    return payload, (200 if is_healthy else 503)


def render_prometheus_metrics(health_payload: dict[str, Any]) -> str:
    """
    Renders Prometheus text-exposition format from `/health/workers` metrics & queue depth
    so Phase 07 Step 7.4 can export worker telemetry directly with zero high-cardinality labels.
    """
    lines: list[str] = []
    metrics = health_payload.get("metrics") or {}
    counters: dict[str, int] = metrics.get("counters") or {}
    durations: dict[str, Any] = metrics.get("durations") or {}
    queue_info: dict[str, Any] = health_payload.get("queue") or {}

    if queue_info.get("depth") is not None:
        lines.append("# HELP eduintel_worker_queue_depth Current queued jobs in ARQ Redis sorted set.")
        lines.append("# TYPE eduintel_worker_queue_depth gauge")
        lines.append(f'eduintel_worker_queue_depth{{queue="{queue_info.get("name", "arq:queue")}"}} {queue_info["depth"]}')

    daemons: dict[str, Any] = health_payload.get("daemons") or {}
    lines.append("# HELP eduintel_daemon_active_instances Active daemon instances with fresh heartbeats.")
    lines.append("# TYPE eduintel_daemon_active_instances gauge")
    for role, summary in daemons.items():
        lines.append(f'eduintel_daemon_active_instances{{role="{role}"}} {summary.get("active_count", 0)}')

    for name, value in sorted(counters.items()):
        prom_name = f"eduintel_{name}"
        lines.append(f"# TYPE {prom_name} counter")
        lines.append(f"{prom_name} {int(value)}")

    for hist_name, hist in sorted(durations.items()):
        prom_hist = f"eduintel_{hist_name}"
        lines.append(f"# TYPE {prom_hist} histogram")
        buckets = hist.get("buckets") or {}
        for bound_ms in DURATION_BUCKETS_MS:
            lbl = _bucket_label(bound_ms)
            lines.append(f'{prom_hist}_bucket{{le="{bound_ms}"}} {int(buckets.get(lbl, 0))}')
        lines.append(f'{prom_hist}_bucket{{le="+Inf"}} {int(buckets.get("le_inf", 0))}')
        lines.append(f"{prom_hist}_sum {float(hist.get('sum_ms', 0.0))}")
        lines.append(f"{prom_hist}_count {int(hist.get('count', 0))}")

    return "\n".join(lines) + "\n"


async def check_role_health_cli(role: str, *, redis_url: str | None = None) -> bool:
    """Verifies at least one fresh heartbeat exists for `role` in Redis."""
    if role not in VALID_DAEMON_ROLES:
        raise ValueError(f"Unsupported role '{role}'; expected one of {VALID_DAEMON_ROLES}")

    target_url = redis_url or settings.REDIS_URL
    client = aioredis.Redis.from_url(
        target_url,
        socket_timeout=2.0,
        socket_connect_timeout=2.0,
    )
    try:
        await asyncio.wait_for(client.ping(), timeout=2.0)
        heartbeats = await list_daemon_heartbeats(client)
        return any(
            hb["role"] == role and not hb["stale"] and hb["status"] == "healthy"
            for hb in heartbeats
        )
    except Exception:
        return False
    finally:
        await client.aclose()


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="EduIntel worker observability readiness CLI.")
    parser.add_argument(
        "--check-role",
        required=True,
        choices=VALID_DAEMON_ROLES,
        help="Daemon role whose fresh Redis heartbeat should be verified.",
    )
    args = parser.parse_args(argv)
    healthy = asyncio.run(check_role_health_cli(args.check_role))
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(_main())
