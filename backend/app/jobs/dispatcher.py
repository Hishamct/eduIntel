"""
backend/app/jobs/dispatcher.py

Outbox Dispatcher Daemon (Phase 6 Step 6.2).
Executes using the dedicated `eduintel_dispatcher` PostgreSQL role:
1. Claims READY or expired DISPATCHING outbox rows via `fn_claim_outbox_batch`.
2. Publishes zero-trust pointers `{job_id, dispatch_token, dispatch_generation}`
   to the single default ARQ Redis queue outside any open DB transaction.
3. Atomically acknowledges successfully enqueued rows via dual-key fenced
   `fn_acknowledge_outbox_batch`.
"""

from __future__ import annotations

import asyncio
import logging
import signal
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings
from redis.exceptions import RedisError
from sqlalchemy import BigInteger, bindparam, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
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

logger = logging.getLogger("app.jobs.dispatcher")

_CLAIM_SQL = text(
    """
    SELECT outbox_id, job_id, institution_id, queue_name, payload, dispatch_token, dispatch_generation
    FROM public.fn_claim_outbox_batch(
        :batch_size,
        make_interval(secs => :lease_seconds),
        :claim_token
    )
    """
).bindparams(
    bindparam("claim_token", type_=PG_UUID(as_uuid=True)),
)

_ACK_SQL = text(
    """
    SELECT outbox_id, job_id
    FROM public.fn_acknowledge_outbox_batch(
        :claim_token,
        :outbox_ids,
        :dispatch_tokens
    )
    """
).bindparams(
    bindparam("claim_token", type_=PG_UUID(as_uuid=True)),
    bindparam("outbox_ids", type_=ARRAY(BigInteger())),
    bindparam("dispatch_tokens", type_=ARRAY(PG_UUID(as_uuid=True))),
)


@dataclass(frozen=True)
class ClaimedOutboxItem:
    outbox_id: int
    job_id: uuid.UUID
    dispatch_token: uuid.UUID
    dispatch_generation: int


class OutboxDispatcher:
    """Polls PostgreSQL job_outbox and publishes zero-trust dispatch pointers to ARQ/Redis."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        redis_pool: ArqRedis | Any,
        batch_size: int | None = None,
        lease_seconds: int | None = None,
        poll_interval_seconds: float | None = None,
        queue_name: str | None = None,
        instance_id: str | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._redis_pool = redis_pool
        self.batch_size = batch_size if batch_size is not None else settings.JOB_OUTBOX_BATCH_SIZE
        self.lease_seconds = lease_seconds if lease_seconds is not None else settings.JOB_OUTBOX_LEASE_SECONDS
        self.poll_interval_seconds = (
            poll_interval_seconds
            if poll_interval_seconds is not None
            else settings.JOB_OUTBOX_POLL_INTERVAL_SECONDS
        )
        self.queue_name = queue_name or settings.JOB_DEFAULT_QUEUE_NAME
        self.instance_id = instance_id or default_daemon_instance_id()
        self._started_at = datetime.now(UTC)

    async def claim_batch(self, claim_token: uuid.UUID) -> list[ClaimedOutboxItem]:
        """Step 1: Claims an eligible outbox batch inside a short PostgreSQL transaction."""
        async with self._session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    _CLAIM_SQL,
                    {
                        "batch_size": self.batch_size,
                        "lease_seconds": float(self.lease_seconds),
                        "claim_token": claim_token,
                    },
                )
                rows = result.fetchall()
                return [
                    ClaimedOutboxItem(
                        outbox_id=int(r.outbox_id),
                        job_id=r.job_id if isinstance(r.job_id, uuid.UUID) else uuid.UUID(str(r.job_id)),
                        dispatch_token=(
                            r.dispatch_token
                            if isinstance(r.dispatch_token, uuid.UUID)
                            else uuid.UUID(str(r.dispatch_token))
                        ),
                        dispatch_generation=int(r.dispatch_generation),
                    )
                    for r in rows
                ]

    async def publish_batch(self, items: list[ClaimedOutboxItem]) -> list[ClaimedOutboxItem]:
        """
        Step 2: Publishes zero-trust pointers to Redis outside DB transactions.
        Returns only items successfully persisted to Redis; failed items stay un-acked
        so their outbox lease expires safely for subsequent recovery.
        """
        published: list[ClaimedOutboxItem] = []
        for item in items:
            deterministic_arq_id = f"{item.job_id}:{item.dispatch_generation}"
            try:
                await self._redis_pool.enqueue_job(
                    "execute_background_job",
                    job_id=str(item.job_id),
                    dispatch_token=str(item.dispatch_token),
                    dispatch_generation=item.dispatch_generation,
                    _job_id=deterministic_arq_id,
                    _queue_name=self.queue_name,
                )
                published.append(item)
            except (RedisError, OSError, TimeoutError) as exc:
                logger.warning(
                    "Redis enqueue failed for job_id=%s gen=%d (%s); leaving outbox lease to expire safely.",
                    item.job_id,
                    item.dispatch_generation,
                    type(exc).__name__,
                )
        return published

    async def acknowledge_batch(
        self,
        claim_token: uuid.UUID,
        items: list[ClaimedOutboxItem],
    ) -> int:
        """Step 3: Dual-key fenced PostgreSQL acknowledgement."""
        if not items:
            return 0
        outbox_ids = [item.outbox_id for item in items]
        dispatch_tokens = [item.dispatch_token for item in items]
        async with self._session_factory() as session:
            async with session.begin():
                result = await session.execute(
                    _ACK_SQL,
                    {
                        "claim_token": claim_token,
                        "outbox_ids": outbox_ids,
                        "dispatch_tokens": dispatch_tokens,
                    },
                )
                return len(result.fetchall())

    async def run_once(self) -> int:
        """Executes a single claim -> Redis publish -> dual-fenced ack cycle."""
        started = time.monotonic()
        if is_maintenance_mode():
            elapsed_ms = (time.monotonic() - started) * 1000.0
            worker_metrics.emit_event("dispatcher.quiesced", {"reason": "maintenance_mode"})
            await publish_daemon_heartbeat(
                self._redis_pool,
                role="dispatcher",
                instance_id=self.instance_id,
                status="healthy",
                started_at=self._started_at,
                last_cycle_ms=elapsed_ms,
                detail={"queue": self.queue_name, "quiesced": True},
            )
            return 0
        tracer = get_tracer("app.jobs.dispatcher")
        with tracer.start_as_current_span("jobs.dispatcher.sweep") as sweep_span:
            claim_token = uuid.uuid4()
            claimed = await self.claim_batch(claim_token)
            published: list[ClaimedOutboxItem] = []
            acked = 0
            if claimed:
                published = await self.publish_batch(claimed)
                if published:
                    acked = await self.acknowledge_batch(claim_token, published)

            publish_failed = len(claimed) - len(published)
            elapsed_ms = (time.monotonic() - started) * 1000.0
            sweep_span.set_attribute("dispatcher.claimed", len(claimed))
            sweep_span.set_attribute("dispatcher.published", len(published))
            sweep_span.set_attribute("dispatcher.acked", acked)
            deltas = {"dispatcher_sweeps_total": 1}
            if claimed:
                deltas["dispatcher_claimed_total"] = len(claimed)
            if published:
                deltas["dispatcher_published_total"] = len(published)
            if publish_failed > 0:
                deltas["dispatcher_publish_failed_total"] = publish_failed
            if acked > 0:
                deltas["dispatcher_acked_total"] = acked

            for metric_name, delta in deltas.items():
                worker_metrics.increment(metric_name, delta)
            worker_metrics.record_duration("dispatcher_sweep_ms", elapsed_ms)
            worker_metrics.emit_event(
                "dispatcher.sweep",
                {
                    "claimed": len(claimed),
                    "published": len(published),
                    "publish_failed": publish_failed,
                    "acked": acked,
                    "duration_ms": round(elapsed_ms, 2),
                },
            )
            await sync_metrics_to_redis(
                self._redis_pool,
                counters=deltas,
                duration_metric=("dispatcher_sweep_ms", elapsed_ms),
            )
            await publish_daemon_heartbeat(
                self._redis_pool,
                role="dispatcher",
                instance_id=self.instance_id,
                status="healthy",
                started_at=self._started_at,
                last_cycle_ms=elapsed_ms,
                detail={
                    "queue": self.queue_name,
                    "last_claimed": len(claimed),
                    "last_acked": acked,
                },
            )
            return acked

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        """Runs continuous outbox polling with bounded failure backoff until stop_event is set."""
        consecutive_errors = 0
        while not stop_event.is_set():
            try:
                dispatched_count = await self.run_once()
                consecutive_errors = 0
                delay = 0.05 if dispatched_count >= self.batch_size else self.poll_interval_seconds
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                consecutive_errors += 1
                backoff = min(30.0, self.poll_interval_seconds * (2 ** min(consecutive_errors, 6)))
                worker_metrics.increment("dispatcher_sweep_errors_total", 1)
                worker_metrics.emit_event(
                    "dispatcher.sweep_error",
                    {"error_type": type(exc).__name__},
                )
                await sync_metrics_to_redis(
                    self._redis_pool,
                    counters={"dispatcher_sweep_errors_total": 1},
                )
                await publish_daemon_heartbeat(
                    self._redis_pool,
                    role="dispatcher",
                    instance_id=self.instance_id,
                    status="degraded",
                    started_at=self._started_at,
                    detail={"last_error": type(exc).__name__},
                )
                logger.warning(
                    "Outbox dispatcher sweep error (%s): %s; retrying in %.2fs",
                    type(exc).__name__,
                    exc,
                    backoff,
                )
                delay = backoff

            try:
                await asyncio.wait_for(stop_event.wait(), timeout=delay)
            except TimeoutError:
                pass


async def run_dispatcher_daemon() -> None:
    """CLI entrypoint running the OutboxDispatcher daemon with graceful shutdown."""
    configure_structured_logging("eduintel-dispatcher")
    init_opentelemetry("eduintel-dispatcher")
    init_sentry("eduintel-dispatcher")
    otel_sink = OTelWorkerTelemetrySink()
    prom_sink = PrometheusWorkerSink()
    sentry_sink = SentryWorkerSink()
    register_telemetry_sink(otel_sink)
    register_telemetry_sink(prom_sink)
    register_telemetry_sink(sentry_sink)
    db_url = resolve_daemon_database_url(
        settings.DISPATCHER_DATABASE_URL,
        daemon_name="eduintel_dispatcher",
    )
    engine: AsyncEngine = create_daemon_engine(db_url)
    session_factory = create_daemon_session_factory(engine)
    redis_pool = await create_pool(
        RedisSettings.from_dsn(settings.REDIS_URL),
        default_queue_name=settings.JOB_DEFAULT_QUEUE_NAME,
    )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    dispatcher = OutboxDispatcher(session_factory=session_factory, redis_pool=redis_pool)
    await publish_daemon_heartbeat(
        redis_pool,
        role="dispatcher",
        instance_id=dispatcher.instance_id,
        status="healthy",
        started_at=dispatcher._started_at,
        detail={"queue": dispatcher.queue_name},
    )
    logger.info("Outbox dispatcher started (queue=%s).", dispatcher.queue_name)
    try:
        await dispatcher.run_forever(stop_event)
    finally:
        await clear_daemon_heartbeat(
            redis_pool,
            role="dispatcher",
            instance_id=dispatcher.instance_id,
        )
        await redis_pool.aclose()
        await engine.dispose()
        unregister_telemetry_sink(otel_sink)
        unregister_telemetry_sink(prom_sink)
        unregister_telemetry_sink(sentry_sink)
        shutdown_sentry()
        shutdown_opentelemetry()
        logger.info("Outbox dispatcher shut down cleanly.")


if __name__ == "__main__":
    configure_structured_logging("eduintel-dispatcher")
    asyncio.run(run_dispatcher_daemon())
