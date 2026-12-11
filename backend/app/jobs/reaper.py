"""
backend/app/jobs/reaper.py

Background Reaper Daemon (Phase 6 Step 6.2).
Executes using the dedicated `eduintel_reaper` PostgreSQL role:
1. Reaps crashed/stalled PROCESSING worker leases via `fn_reap_stale_jobs_batch`.
2. Recovers QUEUED messages dropped by Redis restarts/evictions via
   `fn_reap_lost_queued_jobs_batch`.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import redis.asyncio as aioredis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.maintenance import is_maintenance_mode
from app.jobs.db import (
    create_daemon_engine,
    create_daemon_session_factory,
    resolve_daemon_database_url,
)
from app.jobs.telemetry import (
    clear_daemon_heartbeat,
    default_daemon_instance_id,
    publish_daemon_heartbeat,
    register_telemetry_sink,
    sync_metrics_to_redis,
    unregister_telemetry_sink,
    worker_metrics,
)
from app.observability.logging import configure_structured_logging
from app.observability.metrics import PrometheusWorkerSink
from app.observability.otel import OTelWorkerTelemetrySink, get_tracer, init_opentelemetry, shutdown_opentelemetry
from app.observability.sentry import SentryWorkerSink, init_sentry, shutdown_sentry

logger = logging.getLogger("app.jobs.reaper")

_REAP_STALE_SQL = text(
    """
    SELECT reaped_job_id, new_status, attempt_count
    FROM public.fn_reap_stale_jobs_batch(:batch_size)
    """
)

_REAP_LOST_QUEUED_SQL = text(
    """
    SELECT recovered_job_id, new_status
    FROM public.fn_reap_lost_queued_jobs_batch(
        make_interval(secs => :lost_threshold_seconds),
        :batch_size
    )
    """
)


@dataclass(frozen=True)
class ReaperSweepResult:
    stale_reaped_count: int
    lost_queued_recovered_count: int


class JobReaper:
    """Executes bounded recovery sweeps for stale worker leases and lost queued messages."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        batch_size: int | None = None,
        lost_threshold_seconds: int | None = None,
        interval_seconds: int | None = None,
        redis_client: Any | None = None,
        instance_id: str | None = None,
    ) -> None:
        self._session_factory = session_factory
        self.batch_size = batch_size or settings.JOB_REAPER_BATCH_SIZE
        self.lost_threshold_seconds = (
            lost_threshold_seconds
            if lost_threshold_seconds is not None
            else settings.JOB_LOST_QUEUED_THRESHOLD_SECONDS
        )
        self.interval_seconds = interval_seconds or settings.JOB_REAPER_INTERVAL_SECONDS
        self._redis_client = redis_client
        self.instance_id = instance_id or default_daemon_instance_id()
        self._started_at = datetime.now(UTC)

    async def _reap_stale_rows(self) -> list[Any]:
        async with self._session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    _REAP_STALE_SQL,
                    {"batch_size": self.batch_size},
                )
                return list(result.fetchall())

    async def reap_stale_jobs(self) -> int:
        return len(await self._reap_stale_rows())

    async def _reap_lost_queued_rows(self) -> list[Any]:
        async with self._session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    _REAP_LOST_QUEUED_SQL,
                    {
                        "lost_threshold_seconds": float(self.lost_threshold_seconds),
                        "batch_size": self.batch_size,
                    },
                )
                return list(result.fetchall())

    async def reap_lost_queued_jobs(self) -> int:
        return len(await self._reap_lost_queued_rows())

    async def run_once(self) -> ReaperSweepResult:
        started = time.monotonic()
        if is_maintenance_mode():
            elapsed_ms = (time.monotonic() - started) * 1000.0
            worker_metrics.emit_event("reaper.quiesced", {"reason": "maintenance_mode"})
            await publish_daemon_heartbeat(
                self._redis_client,
                role="reaper",
                instance_id=self.instance_id,
                status="healthy",
                started_at=self._started_at,
                last_cycle_ms=elapsed_ms,
                detail={"quiesced": True},
            )
            return ReaperSweepResult(stale_reaped_count=0, lost_queued_recovered_count=0)
        tracer = get_tracer("app.jobs.reaper")
        with tracer.start_as_current_span("jobs.reaper.sweep") as sweep_span:
            stale_rows = await self._reap_stale_rows()
            lost_rows = await self._reap_lost_queued_rows()
            stale_count = len(stale_rows)
            lost_count = len(lost_rows)
            lost_failed_count = sum(1 for r in lost_rows if str(getattr(r, "new_status", "")) == "FAILED")
            elapsed_ms = (time.monotonic() - started) * 1000.0
            sweep_span.set_attribute("reaper.stale_reaped", stale_count)
            sweep_span.set_attribute("reaper.lost_queued_recovered", lost_count)

            if stale_count or lost_count:
                logger.info(
                    "Reaper sweep recovered stale_jobs=%d lost_queued_jobs=%d",
                    stale_count,
                    lost_count,
                )

            deltas = {"reaper_sweeps_total": 1}
            if stale_count:
                deltas["reaper_stale_reaped_total"] = stale_count
            if lost_count:
                deltas["reaper_lost_queued_reaped_total"] = lost_count
            if lost_failed_count:
                deltas["reaper_lost_queued_failed_total"] = lost_failed_count

            for metric_name, delta in deltas.items():
                worker_metrics.increment(metric_name, delta)
            worker_metrics.record_duration("reaper_sweep_ms", elapsed_ms)
            worker_metrics.emit_event(
                "reaper.sweep",
                {
                    "stale_reaped": stale_count,
                    "lost_queued_recovered": lost_count,
                    "lost_queued_failed": lost_failed_count,
                    "duration_ms": round(elapsed_ms, 2),
                },
            )
            await sync_metrics_to_redis(
                self._redis_client,
                counters=deltas,
                duration_metric=("reaper_sweep_ms", elapsed_ms),
            )
            await publish_daemon_heartbeat(
                self._redis_client,
                role="reaper",
                instance_id=self.instance_id,
                status="healthy",
                started_at=self._started_at,
                last_cycle_ms=elapsed_ms,
                detail={
                    "stale_reaped": stale_count,
                    "lost_queued_recovered": lost_count,
                },
            )

            return ReaperSweepResult(
                stale_reaped_count=stale_count,
                lost_queued_recovered_count=lost_count,
            )

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                worker_metrics.increment("reaper_sweep_errors_total", 1)
                worker_metrics.emit_event(
                    "reaper.sweep_error",
                    {"error_type": type(exc).__name__},
                )
                await sync_metrics_to_redis(
                    self._redis_client,
                    counters={"reaper_sweep_errors_total": 1},
                )
                await publish_daemon_heartbeat(
                    self._redis_client,
                    role="reaper",
                    instance_id=self.instance_id,
                    status="degraded",
                    started_at=self._started_at,
                    detail={"last_error": type(exc).__name__},
                )
                logger.warning("Reaper sweep encountered error (%s): %s", type(exc).__name__, exc)

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=float(self.interval_seconds))
            except TimeoutError:
                pass


async def run_reaper_daemon() -> None:
    """CLI entrypoint running the JobReaper daemon with graceful shutdown."""
    configure_structured_logging("eduintel-reaper")
    init_opentelemetry("eduintel-reaper")
    init_sentry("eduintel-reaper")
    otel_sink = OTelWorkerTelemetrySink()
    prom_sink = PrometheusWorkerSink()
    sentry_sink = SentryWorkerSink()
    register_telemetry_sink(otel_sink)
    register_telemetry_sink(prom_sink)
    register_telemetry_sink(sentry_sink)
    db_url = resolve_daemon_database_url(
        settings.REAPER_DATABASE_URL,
        daemon_name="eduintel_reaper",
    )
    engine: AsyncEngine = create_daemon_engine(db_url)
    session_factory = create_daemon_session_factory(engine)

    redis_client: aioredis.Redis | None = None
    if settings.WORKER_METRICS_REDIS_SYNC:
        try:
            redis_client = aioredis.Redis.from_url(
                settings.REDIS_URL,
                socket_timeout=settings.REDIS_SOCKET_TIMEOUT_SECONDS,
                socket_connect_timeout=settings.REDIS_CONNECT_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            logger.warning("Reaper Redis telemetry initialization skipped (%s)", type(exc).__name__)
            redis_client = None

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    reaper = JobReaper(session_factory=session_factory, redis_client=redis_client)
    await publish_daemon_heartbeat(
        redis_client,
        role="reaper",
        instance_id=reaper.instance_id,
        status="healthy",
        started_at=reaper._started_at,
        detail={"interval_seconds": reaper.interval_seconds},
    )
    logger.info("Job reaper daemon started (interval=%ds).", reaper.interval_seconds)
    try:
        await reaper.run_forever(stop_event)
    finally:
        await clear_daemon_heartbeat(
            redis_client,
            role="reaper",
            instance_id=reaper.instance_id,
        )
        if redis_client is not None:
            try:
                await redis_client.aclose()
            except Exception:
                pass
        await engine.dispose()
        unregister_telemetry_sink(otel_sink)
        unregister_telemetry_sink(prom_sink)
        unregister_telemetry_sink(sentry_sink)
        shutdown_sentry()
        shutdown_opentelemetry()
        logger.info("Job reaper daemon shut down cleanly.")


if __name__ == "__main__":
    configure_structured_logging("eduintel-reaper")
    asyncio.run(run_reaper_daemon())
