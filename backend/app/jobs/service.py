"""
backend/app/jobs/service.py

Transactional outbox job service:
- Same-transaction atomic enqueue (background_jobs + job_outbox).
- Concurrency-safe cancellation enforcing canonical lock order:
  public.background_jobs -> public.job_outbox.
- Tenant-scoped status and attempt history queries.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.jobs.models import BackgroundJob, JobOutbox, JobStatus, OutboxStatus
from app.jobs.registry import job_registry
from app.observability.otel import get_tracer, inject_trace_context


class JobNotFoundError(Exception):
    """Raised when a job does not exist within the active tenant scope."""


class JobNotCancellableError(Exception):
    """Raised when a job is already processing or in a terminal state."""


async def enqueue_job(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    job_type: str,
    payload: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
    scheduled_at: datetime | None = None,
    max_attempts: int | None = None,
    backoff_base_seconds: int | None = None,
    created_by_user_id: uuid.UUID | None = None,
) -> BackgroundJob:
    """
    Atomically persists a new BackgroundJob and its JobOutbox event inside the
    caller's uncommitted transaction. Callers are responsible for committing.
    """
    normalized_type = job_type.strip()
    if not normalized_type:
        raise ValueError("job_type must be a non-empty string")

    definition = job_registry.get(normalized_type)
    resolved_max_attempts = (
        max_attempts
        if max_attempts is not None
        else (definition.max_attempts if definition else settings.JOB_DEFAULT_MAX_ATTEMPTS)
    )
    resolved_backoff = (
        backoff_base_seconds
        if backoff_base_seconds is not None
        else (definition.backoff_base_seconds if definition else settings.JOB_BACKOFF_BASE_SECONDS)
    )
    resolved_payload = dict(payload or {})
    if created_by_user_id is not None and "_notify_user_id" not in resolved_payload:
        resolved_payload["_notify_user_id"] = str(created_by_user_id)
    telemetry_carrier = inject_trace_context()
    if telemetry_carrier and "_telemetry" not in resolved_payload:
        resolved_payload["_telemetry"] = telemetry_carrier

    tracer = get_tracer("app.jobs.enqueue")
    with tracer.start_as_current_span(
        f"jobs.enqueue.{normalized_type}",
        attributes={
            "job.type": normalized_type,
            "institution.id": str(institution_id),
        },
    ):
        if idempotency_key:
            existing_stmt = select(BackgroundJob).where(
                BackgroundJob.institution_id == institution_id,
                BackgroundJob.job_type == normalized_type,
                BackgroundJob.idempotency_key == idempotency_key,
                BackgroundJob.status.notin_((JobStatus.FAILED.value, JobStatus.CANCELLED.value)),
            )
            existing = (await db.execute(existing_stmt)).scalars().first()
            if existing is not None:
                return existing

    job = BackgroundJob(
        id=uuid.uuid4(),
        institution_id=institution_id,
        job_type=normalized_type,
        queue_name="default",
        payload=resolved_payload,
        status=JobStatus.PENDING.value,
        idempotency_key=idempotency_key,
        max_attempts=resolved_max_attempts,
        backoff_base_seconds=resolved_backoff,
        created_by_user_id=created_by_user_id,
    )
    outbox_kwargs: dict[str, Any] = {
        "job_id": job.id,
        "institution_id": institution_id,
        "queue_name": "default",
        "payload": resolved_payload,
        "status": OutboxStatus.READY.value,
    }
    if scheduled_at is not None:
        outbox_kwargs["scheduled_at"] = scheduled_at

    outbox = JobOutbox(**outbox_kwargs)

    if not idempotency_key:
        db.add(job)
        await db.flush()
        db.add(outbox)
        await db.flush()
        return job

    try:
        async with db.begin_nested():
            db.add(job)
            await db.flush()
            db.add(outbox)
            await db.flush()
    except IntegrityError:
        if not idempotency_key:
            raise
        winner_stmt = select(BackgroundJob).where(
            BackgroundJob.institution_id == institution_id,
            BackgroundJob.job_type == normalized_type,
            BackgroundJob.idempotency_key == idempotency_key,
            BackgroundJob.status.notin_((JobStatus.FAILED.value, JobStatus.CANCELLED.value)),
        )
        winner = (await db.execute(winner_stmt)).scalars().first()
        if winner is None:
            raise
        return winner

    return job


async def get_job_status(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    job_id: uuid.UUID,
) -> BackgroundJob:
    """Fetches a tenant-scoped BackgroundJob with ordered attempt audit records."""
    stmt = (
        select(BackgroundJob)
        .options(selectinload(BackgroundJob.attempts))
        .where(
            BackgroundJob.id == job_id,
            BackgroundJob.institution_id == institution_id,
        )
    )
    job = (await db.execute(stmt)).scalars().first()
    if job is None:
        raise JobNotFoundError(f"Job {job_id} not found")
    return job


async def cancel_job(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    job_id: uuid.UUID,
) -> tuple[BackgroundJob, bool]:
    """
    Cancels a queued or pending job using the canonical lock order:
      1. Lock public.background_jobs FOR UPDATE
      2. Lock & delete public.job_outbox FOR UPDATE
      3. Transition background_jobs.status -> CANCELLED
    """
    job_stmt = (
        select(BackgroundJob)
        .where(
            BackgroundJob.id == job_id,
            BackgroundJob.institution_id == institution_id,
        )
        .with_for_update()
    )
    job = (await db.execute(job_stmt)).scalars().first()
    if job is None:
        raise JobNotFoundError(f"Job {job_id} not found")

    if job.status == JobStatus.CANCELLED.value:
        return job, True

    if job.status in (
        JobStatus.PROCESSING.value,
        JobStatus.COMPLETED.value,
        JobStatus.FAILED.value,
    ):
        raise JobNotCancellableError(f"Cannot cancel job in '{job.status}' state")

    # Universal Lock Hierarchy Step 2: lock and delete job_outbox
    await db.execute(
        select(JobOutbox.id)
        .where(
            JobOutbox.job_id == job_id,
            JobOutbox.institution_id == institution_id,
        )
        .with_for_update()
    )
    await db.execute(
        delete(JobOutbox).where(
            JobOutbox.job_id == job_id,
            JobOutbox.institution_id == institution_id,
        )
    )

    job.status = JobStatus.CANCELLED.value
    job.dispatch_token = None
    job.queued_at = None
    job.next_retry_at = None
    job.updated_at = func.clock_timestamp()
    await db.flush()
    await db.refresh(job)
    return job, False
