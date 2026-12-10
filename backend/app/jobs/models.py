"""
backend/app/jobs/models.py

SQLAlchemy models for the Phase 6.2 Generic Background Task Worker Engine:
- BackgroundJob: Durable tenant-scoped job state machine and fencing ledger.
- JobOutbox: Transactional outbox pointer table (`BIGINT GENERATED ALWAYS AS IDENTITY`).
- JobAttempt: Append/update per-attempt audit history with worker ID and duration.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base


class JobStatus(StrEnum):
    PENDING = "PENDING"
    DISPATCHING = "DISPATCHING"
    QUEUED = "QUEUED"
    PROCESSING = "PROCESSING"
    RETRYING = "RETRYING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class OutboxStatus(StrEnum):
    READY = "READY"
    CLAIMED = "CLAIMED"


class AttemptStatus(StrEnum):
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class BackgroundJob(Base):
    """Durable background job record enforcing multi-tenant RLS and generation fencing."""

    __tablename__ = "background_jobs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        default=uuid.uuid4,
    )
    institution_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("institutions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    job_type: Mapped[str] = mapped_column(String(100), nullable=False)
    queue_name: Mapped[str] = mapped_column(String(100), nullable=False, server_default=text("'default'"), default="default")
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict)
    status: Mapped[str] = mapped_column(String(50), nullable=False, server_default=text("'PENDING'"), default=JobStatus.PENDING.value)
    idempotency_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    dispatch_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    dispatch_generation: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"), default=0)
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"), default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("3"), default=3)
    backoff_base_seconds: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("10"), default=10)
    locked_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lock_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    error_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_summary: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()"))

    outbox_entry: Mapped[JobOutbox | None] = relationship(
        "JobOutbox",
        back_populates="job",
        uselist=False,
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    attempts: Mapped[list[JobAttempt]] = relationship(
        "JobAttempt",
        back_populates="job",
        order_by="JobAttempt.attempt_number",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING', 'DISPATCHING', 'QUEUED', 'PROCESSING', 'RETRYING', 'COMPLETED', 'FAILED', 'CANCELLED')",
            name="ck_background_jobs_status",
        ),
        CheckConstraint("attempt_count >= 0", name="ck_background_jobs_attempt_count_nonneg"),
        CheckConstraint("max_attempts >= 1", name="ck_background_jobs_max_attempts_pos"),
        CheckConstraint("backoff_base_seconds >= 1", name="ck_background_jobs_backoff_pos"),
        Index("ix_background_jobs_inst_status_created", "institution_id", "status", "created_at"),
        Index(
            "ix_background_jobs_processing_lock_exp",
            "lock_expires_at",
            postgresql_where=text("status = 'PROCESSING'"),
        ),
        Index(
            "ix_background_jobs_queued_at",
            "queued_at",
            postgresql_where=text("status = 'QUEUED'"),
        ),
        Index(
            "uq_background_jobs_active_idempotency",
            "institution_id",
            "job_type",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL AND status NOT IN ('FAILED', 'CANCELLED')"),
        ),
    )


class JobOutbox(Base):
    """Transactional outbox event queue polled by the isolated dispatcher daemon."""

    __tablename__ = "job_outbox"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("background_jobs.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    institution_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("institutions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    queue_name: Mapped[str] = mapped_column(String(100), nullable=False, server_default=text("'default'"), default="default")
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=text("'{}'::jsonb"), default=dict)
    status: Mapped[str] = mapped_column(String(50), nullable=False, server_default=text("'READY'"), default=OutboxStatus.READY.value)
    claim_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    claim_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()"))

    job: Mapped[BackgroundJob] = relationship("BackgroundJob", back_populates="outbox_entry")

    __table_args__ = (
        CheckConstraint("status IN ('READY', 'CLAIMED')", name="ck_job_outbox_status"),
        Index("ix_job_outbox_scheduled_id", "scheduled_at", "id"),
        Index("ix_job_outbox_institution_id", "institution_id"),
    )


class JobAttempt(Base):
    """Audit record for each individual worker execution attempt."""

    __tablename__ = "job_attempts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
        default=uuid.uuid4,
    )
    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("background_jobs.id", ondelete="CASCADE"),
        nullable=False,
    )
    institution_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("institutions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    worker_id: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[str] = mapped_column(String(50), nullable=False, server_default=text("'RUNNING'"), default=AttemptStatus.RUNNING.value)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=text("clock_timestamp()"))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    execution_duration_ms: Mapped[float | None] = mapped_column(Float, nullable=True)

    job: Mapped[BackgroundJob] = relationship("BackgroundJob", back_populates="attempts")

    __table_args__ = (
        CheckConstraint("status IN ('RUNNING', 'COMPLETED', 'FAILED')", name="ck_job_attempts_status"),
        UniqueConstraint("job_id", "attempt_number", name="uq_job_attempts_job_attempt_num"),
        Index("ix_job_attempts_inst_job", "institution_id", "job_id"),
    )
