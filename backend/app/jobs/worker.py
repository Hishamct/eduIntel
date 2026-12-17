"""
backend/app/jobs/worker.py

ARQ Worker Execution Engine (Phase 6 Step 6.2).
Executes under the dedicated `eduintel_worker` role:
1. Consumes zero-trust pointers from Redis (`{job_id, dispatch_token, dispatch_generation}`).
2. Resolves & authorizes job atomically via `fn_resolve_and_claim_job` (supports early arrival).
3. Renews `lock_expires_at` periodically with a bounded heartbeat task.
4. Executes registered async handlers inside `daemon_tenant_session_scope(institution_id)`.
5. Handles completion, non-retryable terminal failure, and PostgreSQL exponential-backoff retry.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from arq.connections import RedisSettings
from opentelemetry import context as otel_context
from opentelemetry.trace import SpanKind, Status, StatusCode
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.config import settings
from app.jobs.db import (
    create_daemon_engine,
    create_daemon_session_factory,
    daemon_tenant_session_scope,
    resolve_daemon_database_url,
)
from app.jobs.registry import JobExecutionContext, NonRetryableJobError, job_registry
from app.jobs.telemetry import (
    clear_daemon_heartbeat,
    default_daemon_instance_id,
    publish_daemon_heartbeat,
    sync_metrics_to_redis,
    worker_metrics,
)
from app.observability.langfuse import init_langfuse, shutdown_langfuse
from app.observability.logging import (
    configure_structured_logging,
    reset_correlation_id,
    set_correlation_id,
)
from app.observability.metrics import PrometheusWorkerSink
from app.observability.otel import (
    OTelWorkerTelemetrySink,
    extract_trace_context,
    get_tracer,
    init_opentelemetry,
    shutdown_opentelemetry,
)
from app.observability.sentry import SentryWorkerSink, init_sentry, shutdown_sentry
from app.realtime.pubsub import publish_user_event
from app.realtime.schemas import build_job_status_envelope

logger = logging.getLogger("app.jobs.worker")

_RESOLVE_SQL = text(
    """
    SELECT job_id, institution_id, job_type, payload, attempt_number, attempt_id
    FROM public.fn_resolve_and_claim_job(
        :job_id,
        :dispatch_token,
        :worker_id,
        make_interval(secs => :execution_timeout)
    )
    """
).bindparams(
    bindparam("job_id", type_=PG_UUID(as_uuid=True)),
    bindparam("dispatch_token", type_=PG_UUID(as_uuid=True)),
)

_HEARTBEAT_SQL = text(
    """
    UPDATE public.background_jobs
    SET lock_expires_at = clock_timestamp() + make_interval(secs => :execution_timeout),
        updated_at = clock_timestamp()
    WHERE id = :job_id
      AND institution_id = :institution_id
      AND locked_by = :worker_id
      AND status = 'PROCESSING'
    """
).bindparams(
    bindparam("job_id", type_=PG_UUID(as_uuid=True)),
    bindparam("institution_id", type_=PG_UUID(as_uuid=True)),
)

_COMPLETE_ATTEMPT_SQL = text(
    """
    UPDATE public.job_attempts
    SET status = 'COMPLETED',
        ended_at = clock_timestamp(),
        execution_duration_ms = EXTRACT(EPOCH FROM (clock_timestamp() - started_at)) * 1000
    WHERE id = :attempt_id
      AND job_id = :job_id
      AND institution_id = :institution_id
      AND status = 'RUNNING'
    """
).bindparams(
    bindparam("attempt_id", type_=PG_UUID(as_uuid=True)),
    bindparam("job_id", type_=PG_UUID(as_uuid=True)),
    bindparam("institution_id", type_=PG_UUID(as_uuid=True)),
)

_COMPLETE_JOB_SQL = text(
    """
    UPDATE public.background_jobs
    SET status = 'COMPLETED',
        result_summary = :result_summary,
        completed_at = clock_timestamp(),
        locked_by = NULL,
        locked_at = NULL,
        lock_expires_at = NULL,
        error_summary = NULL,
        updated_at = clock_timestamp()
    WHERE id = :job_id
      AND institution_id = :institution_id
      AND locked_by = :worker_id
      AND status = 'PROCESSING'
    """
).bindparams(
    bindparam("job_id", type_=PG_UUID(as_uuid=True)),
    bindparam("institution_id", type_=PG_UUID(as_uuid=True)),
    bindparam("result_summary", type_=JSONB()),
)

_FAIL_ATTEMPT_SQL = text(
    """
    UPDATE public.job_attempts
    SET status = 'FAILED',
        error_message = :error_message,
        ended_at = clock_timestamp(),
        execution_duration_ms = EXTRACT(EPOCH FROM (clock_timestamp() - started_at)) * 1000
    WHERE id = :attempt_id
      AND job_id = :job_id
      AND institution_id = :institution_id
      AND status = 'RUNNING'
    """
).bindparams(
    bindparam("attempt_id", type_=PG_UUID(as_uuid=True)),
    bindparam("job_id", type_=PG_UUID(as_uuid=True)),
    bindparam("institution_id", type_=PG_UUID(as_uuid=True)),
)

_FAIL_JOB_TERMINAL_SQL = text(
    """
    UPDATE public.background_jobs
    SET status = 'FAILED',
        failed_at = clock_timestamp(),
        completed_at = clock_timestamp(),
        locked_by = NULL,
        locked_at = NULL,
        lock_expires_at = NULL,
        error_summary = :error_summary,
        updated_at = clock_timestamp()
    WHERE id = :job_id
      AND institution_id = :institution_id
      AND locked_by = :worker_id
      AND status = 'PROCESSING'
    """
).bindparams(
    bindparam("job_id", type_=PG_UUID(as_uuid=True)),
    bindparam("institution_id", type_=PG_UUID(as_uuid=True)),
)

_SCHEDULE_RETRY_JOB_SQL = text(
    """
    UPDATE public.background_jobs
    SET status = 'RETRYING',
        next_retry_at = clock_timestamp() + make_interval(secs => :delay_seconds),
        locked_by = NULL,
        locked_at = NULL,
        lock_expires_at = NULL,
        error_summary = :error_summary,
        updated_at = clock_timestamp()
    WHERE id = :job_id
      AND institution_id = :institution_id
      AND locked_by = :worker_id
      AND status = 'PROCESSING'
    RETURNING queue_name, payload, max_attempts, backoff_base_seconds
    """
).bindparams(
    bindparam("job_id", type_=PG_UUID(as_uuid=True)),
    bindparam("institution_id", type_=PG_UUID(as_uuid=True)),
)

_UPSERT_RETRY_OUTBOX_SQL = text(
    """
    INSERT INTO public.job_outbox (
        job_id, institution_id, queue_name, payload, status, scheduled_at
    ) VALUES (
        :job_id,
        :institution_id,
        :queue_name,
        :payload,
        'READY',
        clock_timestamp() + make_interval(secs => :delay_seconds)
    )
    ON CONFLICT (job_id) DO UPDATE
    SET status = 'READY',
        claim_token = NULL,
        claim_expires_at = NULL,
        scheduled_at = EXCLUDED.scheduled_at
    WHERE job_outbox.status = 'READY'
       OR job_outbox.claim_expires_at <= clock_timestamp()
    """
).bindparams(
    bindparam("job_id", type_=PG_UUID(as_uuid=True)),
    bindparam("institution_id", type_=PG_UUID(as_uuid=True)),
    bindparam("payload", type_=JSONB()),
)

_FETCH_JOB_LIMITS_SQL = text(
    """
    SELECT max_attempts, backoff_base_seconds
    FROM public.background_jobs
    WHERE id = :job_id
      AND institution_id = :institution_id
    """
).bindparams(
    bindparam("job_id", type_=PG_UUID(as_uuid=True)),
    bindparam("institution_id", type_=PG_UUID(as_uuid=True)),
)


@dataclass(frozen=True)
class ClaimedJobRecord:
    job_id: uuid.UUID
    institution_id: uuid.UUID
    job_type: str
    payload: dict[str, Any]
    attempt_number: int
    attempt_id: uuid.UUID


def default_worker_id() -> str:
    return default_daemon_instance_id()


async def _record_worker_outcome(
    redis_client: Any | None,
    *,
    outcome: str,
    job_type: str,
    attempt_number: int,
    duration_ms: float,
    error_type: str | None = None,
) -> None:
    outcome_counter = {
        "completed": "worker_completed_total",
        "retrying": "worker_retried_total",
        "failed": "worker_failed_total",
    }[outcome]
    deltas = {
        "worker_delivered_total": 1,
        outcome_counter: 1,
    }
    for name, amount in deltas.items():
        worker_metrics.increment(name, amount, attributes={"job.type": job_type})
    worker_metrics.record_duration(
        "worker_execution_ms",
        duration_ms,
        job_type=job_type,
        outcome=outcome,
    )
    event_attrs: dict[str, Any] = {
        "job_type": job_type,
        "attempt_number": attempt_number,
        "outcome": outcome,
        "duration_ms": round(duration_ms, 2),
    }
    if error_type:
        event_attrs["error_type"] = error_type
    worker_metrics.emit_event("worker.job_finished", event_attrs)
    await sync_metrics_to_redis(
        redis_client,
        counters=deltas,
        duration_metric=("worker_execution_ms", duration_ms),
        job_type=job_type,
        outcome=outcome,
    )


def _sanitize_error_message(exc: BaseException, limit: int = 1000) -> str:
    msg = f"{type(exc).__name__}: {exc}"
    return msg[:limit]


async def _emit_job_status_event(
    *,
    claimed: ClaimedJobRecord,
    worker_id: str,
    status_value: str,
    detail: str | None = None,
) -> None:
    """Best-effort fail-soft live `job.status` notification strictly after PG commit."""
    payload = claimed.payload or {}
    raw_user_id = (
        payload.get("_notify_user_id")
        or payload.get("created_by_user_id")
        or payload.get("teacher_id")
        or payload.get("user_id")
    )
    if not raw_user_id:
        return
    try:
        envelope = build_job_status_envelope(
            job_id=str(claimed.job_id),
            job_type=claimed.job_type,
            status=status_value,
            attempt_number=claimed.attempt_number,
            detail=detail,
        )
        await publish_user_event(
            user_id=str(raw_user_id),
            institution_id=str(claimed.institution_id),
            envelope=envelope,
            origin_worker_id=worker_id,
        )
    except Exception as exc:
        logger.debug("Fail-soft skipped job.status push job_id=%s: %s", claimed.job_id, exc)


def _compute_backoff_seconds(backoff_base: int, attempt_number: int) -> float:
    exp = min(max(attempt_number - 1, 0), 10)
    base_delay = float(backoff_base * (1 << exp))
    jitter = random.uniform(0.0, min(5.0, base_delay * 0.25))  # nosec B311
    return base_delay + jitter


async def _heartbeat_loop(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    job_id: uuid.UUID,
    institution_id: uuid.UUID,
    worker_id: str,
    execution_timeout: int,
    interval_seconds: int,
    stop_event: asyncio.Event,
) -> None:
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=float(interval_seconds))
            return
        except TimeoutError:
            pass

        try:
            async with daemon_tenant_session_scope(session_factory, institution_id) as session:
                await session.execute(
                    _HEARTBEAT_SQL,
                    {
                        "job_id": job_id,
                        "institution_id": institution_id,
                        "worker_id": worker_id,
                        "execution_timeout": float(execution_timeout),
                    },
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            worker_metrics.increment("worker_heartbeat_errors_total", 1)
            logger.warning("Heartbeat failed for job_id=%s: %s", job_id, exc)


async def process_job_delivery(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    job_id: uuid.UUID,
    dispatch_token: uuid.UUID,
    worker_id: str,
    execution_timeout: int | None = None,
    heartbeat_interval: int | None = None,
    redis_client: Any | None = None,
) -> str:
    """
    Core worker delivery pipeline shared by ARQ entrypoint and unit/integration tests.
    Returns outcome string: 'ignored', 'completed', 'retrying', or 'failed'.
    """
    timeout_secs = execution_timeout or settings.JOB_WORKER_DEFAULT_TIMEOUT_SECONDS
    hb_secs = heartbeat_interval or settings.JOB_WORKER_HEARTBEAT_INTERVAL_SECONDS

    # 1. Cryptographically resolve & claim inside fn_resolve_and_claim_job
    claimed: ClaimedJobRecord | None = None
    async with session_factory() as session:
        async with session.begin():
            res = await session.execute(
                _RESOLVE_SQL,
                {
                    "job_id": job_id,
                    "dispatch_token": dispatch_token,
                    "worker_id": worker_id,
                    "execution_timeout": float(timeout_secs),
                },
            )
            row = res.fetchone()
            if row is not None:
                claimed = ClaimedJobRecord(
                    job_id=row.job_id if isinstance(row.job_id, uuid.UUID) else uuid.UUID(str(row.job_id)),
                    institution_id=(
                        row.institution_id
                        if isinstance(row.institution_id, uuid.UUID)
                        else uuid.UUID(str(row.institution_id))
                    ),
                    job_type=str(row.job_type),
                    payload=dict(row.payload or {}),
                    attempt_number=int(row.attempt_number),
                    attempt_id=(
                        row.attempt_id if isinstance(row.attempt_id, uuid.UUID) else uuid.UUID(str(row.attempt_id))
                    ),
                )

    if claimed is None:
        logger.info("Ignoring stale/cancelled/unauthorized delivery for job_id=%s", job_id)
        worker_metrics.increment("worker_ignored_total", 1)
        await sync_metrics_to_redis(redis_client, counters={"worker_ignored_total": 1})
        return "ignored"

    definition = job_registry.get(claimed.job_type)
    handler_timeout = definition.timeout_seconds if definition else timeout_secs
    exec_started_at = time.monotonic()

    raw_payload = dict(claimed.payload or {})
    telemetry_carrier = raw_payload.get("_telemetry")
    handler_payload = {k: v for k, v in raw_payload.items() if k != "_telemetry"}

    parent_ctx, inherited_corr_id = extract_trace_context(
        telemetry_carrier if isinstance(telemetry_carrier, dict) else None
    )
    corr_token = set_correlation_id(inherited_corr_id) if inherited_corr_id else None
    ctx_token = otel_context.attach(parent_ctx)
    tracer = get_tracer("app.jobs.worker")

    stop_hb = asyncio.Event()
    hb_task = asyncio.create_task(
        _heartbeat_loop(
            session_factory,
            job_id=claimed.job_id,
            institution_id=claimed.institution_id,
            worker_id=worker_id,
            execution_timeout=max(timeout_secs, handler_timeout),
            interval_seconds=max(1, hb_secs),
            stop_event=stop_hb,
        )
    )

    with tracer.start_as_current_span(
        f"jobs.execute.{claimed.job_type}",
        kind=SpanKind.CONSUMER,
        attributes={
            "job.id": str(claimed.job_id),
            "job.type": claimed.job_type,
            "job.attempt_number": claimed.attempt_number,
            "institution.id": str(claimed.institution_id),
        },
    ) as job_span:
        if inherited_corr_id:
            job_span.set_attribute("eduintel.correlation_id", inherited_corr_id)
        try:
            if definition is None:
                raise NonRetryableJobError(f"Unregistered job_type '{claimed.job_type}'")

            async with daemon_tenant_session_scope(session_factory, claimed.institution_id) as tenant_db:
                exec_ctx = JobExecutionContext(
                    job_id=claimed.job_id,
                    institution_id=claimed.institution_id,
                    job_type=claimed.job_type,
                    payload=handler_payload,
                    attempt_number=claimed.attempt_number,
                    attempt_id=claimed.attempt_id,
                    worker_id=worker_id,
                    db=tenant_db,
                    session_factory=session_factory,
                )
                result_summary = await asyncio.wait_for(
                    definition.handler(exec_ctx),
                    timeout=float(handler_timeout),
                )

            # Success persistence inside tenant-scoped RLS session
            async with daemon_tenant_session_scope(session_factory, claimed.institution_id) as finish_db:
                await finish_db.execute(
                    _COMPLETE_ATTEMPT_SQL,
                    {
                        "attempt_id": claimed.attempt_id,
                        "job_id": claimed.job_id,
                        "institution_id": claimed.institution_id,
                    },
                )
                await finish_db.execute(
                    _COMPLETE_JOB_SQL,
                    {
                        "job_id": claimed.job_id,
                        "institution_id": claimed.institution_id,
                        "worker_id": worker_id,
                        "result_summary": result_summary if isinstance(result_summary, dict) else None,
                    },
                )
            elapsed_ms = (time.monotonic() - exec_started_at) * 1000.0
            await _record_worker_outcome(
                redis_client,
                outcome="completed",
                job_type=claimed.job_type,
                attempt_number=claimed.attempt_number,
                duration_ms=elapsed_ms,
            )
            await _emit_job_status_event(
                claimed=claimed,
                worker_id=worker_id,
                status_value="COMPLETED",
            )
            job_span.set_attribute("job.outcome", "completed")
            job_span.set_status(Status(StatusCode.OK))
            return "completed"

        except Exception as exc:
            elapsed_ms = (time.monotonic() - exec_started_at) * 1000.0
            sanitized_err = _sanitize_error_message(exc)
            is_non_retryable = isinstance(exc, NonRetryableJobError)
            job_span.set_attribute("error.type", type(exc).__name__)
            logger.warning(
                "Background job failed: job_id=%s type=%s attempt=%d non_retryable=%s err=%s",
                claimed.job_id,
                claimed.job_type,
                claimed.attempt_number,
                is_non_retryable,
                sanitized_err,
            )

            failure_outcome = "retrying"
            async with daemon_tenant_session_scope(session_factory, claimed.institution_id) as fail_db:
                await fail_db.execute(
                    _FAIL_ATTEMPT_SQL,
                    {
                        "attempt_id": claimed.attempt_id,
                        "job_id": claimed.job_id,
                        "institution_id": claimed.institution_id,
                        "error_message": sanitized_err,
                    },
                )
                limits_row = (
                    await fail_db.execute(
                        _FETCH_JOB_LIMITS_SQL,
                        {"job_id": claimed.job_id, "institution_id": claimed.institution_id},
                    )
                ).fetchone()
                max_attempts = int(limits_row.max_attempts) if limits_row else settings.JOB_DEFAULT_MAX_ATTEMPTS
                backoff_base = int(limits_row.backoff_base_seconds) if limits_row else settings.JOB_BACKOFF_BASE_SECONDS

                if is_non_retryable or claimed.attempt_number >= max_attempts:
                    await fail_db.execute(
                        _FAIL_JOB_TERMINAL_SQL,
                        {
                            "job_id": claimed.job_id,
                            "institution_id": claimed.institution_id,
                            "worker_id": worker_id,
                            "error_summary": sanitized_err,
                        },
                    )
                    failure_outcome = "failed"
                else:
                    delay_seconds = _compute_backoff_seconds(backoff_base, claimed.attempt_number)
                    retry_row = (
                        await fail_db.execute(
                            _SCHEDULE_RETRY_JOB_SQL,
                            {
                                "job_id": claimed.job_id,
                                "institution_id": claimed.institution_id,
                                "worker_id": worker_id,
                                "delay_seconds": delay_seconds,
                                "error_summary": sanitized_err,
                            },
                        )
                    ).fetchone()
                    if retry_row is not None:
                        await fail_db.execute(
                            _UPSERT_RETRY_OUTBOX_SQL,
                            {
                                "job_id": claimed.job_id,
                                "institution_id": claimed.institution_id,
                                "queue_name": str(retry_row.queue_name),
                                "payload": dict(retry_row.payload or {}),
                                "delay_seconds": delay_seconds,
                            },
                        )
                    failure_outcome = "retrying"

            await _record_worker_outcome(
                redis_client,
                outcome=failure_outcome,
                job_type=claimed.job_type,
                attempt_number=claimed.attempt_number,
                duration_ms=elapsed_ms,
                error_type=type(exc).__name__,
            )
            await _emit_job_status_event(
                claimed=claimed,
                worker_id=worker_id,
                status_value="FAILED" if failure_outcome == "failed" else "RETRYING",
                detail=sanitized_err,
            )
            job_span.set_attribute("job.outcome", failure_outcome)
            job_span.set_status(Status(StatusCode.ERROR, type(exc).__name__))
            return failure_outcome
        finally:
            otel_context.detach(ctx_token)
            if corr_token is not None:
                reset_correlation_id(corr_token)
            stop_hb.set()
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass


async def execute_background_job(
    ctx: dict[str, Any],
    *,
    job_id: str,
    dispatch_token: str,
    dispatch_generation: int,
) -> str:
    """ARQ task entrypoint consuming zero-trust Redis dispatch pointers."""
    try:
        parsed_job_id = uuid.UUID(str(job_id))
        parsed_token = uuid.UUID(str(dispatch_token))
    except ValueError:
        logger.warning("Malformed UUID in Redis dispatch payload: job_id=%r", job_id)
        return "ignored"

    session_factory: async_sessionmaker[AsyncSession] = ctx["session_factory"]
    worker_id: str = ctx.get("worker_id") or default_worker_id()

    return await process_job_delivery(
        session_factory=session_factory,
        job_id=parsed_job_id,
        dispatch_token=parsed_token,
        worker_id=worker_id,
        redis_client=ctx.get("redis"),
    )


def register_builtin_job_handlers() -> None:
    """Imports Phase 6.3 workload modules so all task types register on `job_registry`."""
    import app.jobs.email  # noqa: F401
    import app.rag.jobs  # noqa: F401
    import app.reports.jobs  # noqa: F401


async def _worker_liveness_loop(ctx: dict[str, Any]) -> None:
    stop_event: asyncio.Event = ctx["worker_hb_stop"]
    interval = max(
        5,
        min(
            settings.JOB_WORKER_HEARTBEAT_INTERVAL_SECONDS,
            max(5, settings.WORKER_HEALTH_STALE_THRESHOLD_SECONDS // 2),
        ),
    )
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=float(interval))
            return
        except TimeoutError:
            await publish_daemon_heartbeat(
                ctx.get("redis"),
                role="worker",
                instance_id=ctx["worker_id"],
                status="healthy",
                started_at=ctx.get("started_at"),
                detail={"queue": settings.JOB_DEFAULT_QUEUE_NAME},
            )


async def startup(ctx: dict[str, Any]) -> None:
    from app.jobs.telemetry import register_telemetry_sink
    from app.observability.quota.adapter import (
        register_main_event_loop,
        set_metered_ai_service,
    )
    from app.observability.quota.engine import TenantQuotaEngine
    from app.observability.quota.service import MeteredAIService

    configure_structured_logging("eduintel-worker")
    init_opentelemetry("eduintel-worker")
    init_sentry("eduintel-worker")
    init_langfuse()
    otel_sink = OTelWorkerTelemetrySink()
    prom_sink = PrometheusWorkerSink()
    sentry_sink = SentryWorkerSink()
    register_telemetry_sink(otel_sink)
    register_telemetry_sink(prom_sink)
    register_telemetry_sink(sentry_sink)
    ctx["otel_sink"] = otel_sink
    ctx["prom_sink"] = prom_sink
    ctx["sentry_sink"] = sentry_sink

    register_builtin_job_handlers()
    register_main_event_loop(asyncio.get_running_loop())

    db_url = resolve_daemon_database_url(
        settings.WORKER_DATABASE_URL,
        daemon_name="eduintel_worker",
    )
    engine: AsyncEngine = create_daemon_engine(db_url)
    session_factory = create_daemon_session_factory(engine)
    set_metered_ai_service(MeteredAIService(engine=TenantQuotaEngine(session_factory=session_factory)))
    ctx["engine"] = engine
    ctx["session_factory"] = session_factory
    ctx["worker_id"] = default_worker_id()
    ctx["started_at"] = datetime.now(UTC)
    await publish_daemon_heartbeat(
        ctx.get("redis"),
        role="worker",
        instance_id=ctx["worker_id"],
        status="healthy",
        started_at=ctx["started_at"],
        detail={"queue": settings.JOB_DEFAULT_QUEUE_NAME},
    )
    ctx["worker_hb_stop"] = asyncio.Event()
    ctx["worker_hb_task"] = asyncio.create_task(_worker_liveness_loop(ctx))
    logger.info(
        "ARQ worker started (worker_id=%s, queue=%s, handlers=%s).",
        ctx["worker_id"],
        settings.JOB_DEFAULT_QUEUE_NAME,
        job_registry.registered_types(),
    )


async def shutdown(ctx: dict[str, Any]) -> None:
    from app.observability.quota.adapter import register_main_event_loop, set_metered_ai_service

    stop_ev: asyncio.Event | None = ctx.get("worker_hb_stop")
    if stop_ev is not None:
        stop_ev.set()
    hb_task: asyncio.Task[Any] | None = ctx.get("worker_hb_task")
    if hb_task is not None:
        hb_task.cancel()
        try:
            await hb_task
        except asyncio.CancelledError:
            pass

    worker_id = ctx.get("worker_id")
    if worker_id:
        await clear_daemon_heartbeat(
            ctx.get("redis"),
            role="worker",
            instance_id=str(worker_id),
        )

    set_metered_ai_service(None)
    register_main_event_loop(None)
    engine: AsyncEngine | None = ctx.get("engine")
    if engine is not None:
        await engine.dispose()
    otel_sink = ctx.get("otel_sink")
    prom_sink = ctx.get("prom_sink")
    sentry_sink = ctx.get("sentry_sink")
    if otel_sink is not None or prom_sink is not None or sentry_sink is not None:
        from app.jobs.telemetry import unregister_telemetry_sink

        if otel_sink is not None:
            unregister_telemetry_sink(otel_sink)
        if prom_sink is not None:
            unregister_telemetry_sink(prom_sink)
        if sentry_sink is not None:
            unregister_telemetry_sink(sentry_sink)
    shutdown_sentry()
    shutdown_langfuse()
    shutdown_opentelemetry()
    logger.info("ARQ worker shut down cleanly.")


class WorkerSettings:
    """ARQ Worker configuration (`arq app.jobs.worker.WorkerSettings`)."""

    functions = [execute_background_job]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(settings.REDIS_URL)
    queue_name = settings.JOB_DEFAULT_QUEUE_NAME
    max_tries = 1  # PostgreSQL outbox schedules retries durably
    max_jobs = settings.JOB_WORKER_MAX_CONCURRENT
    job_timeout = settings.JOB_WORKER_DEFAULT_TIMEOUT_SECONDS
    retry_jobs = False
