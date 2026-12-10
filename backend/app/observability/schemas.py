"""
backend/app/observability/schemas.py

Pydantic response schemas for admin observability dashboards.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel


class JobLatencyStatsSchema(BaseModel):
    avg_ms: float | None = None
    p95_ms: float | None = None
    max_ms: float | None = None


class JobTypeBreakdownSchema(BaseModel):
    job_type: str
    total_jobs: int
    completed_count: int
    failed_count: int
    retrying_count: int
    avg_execution_ms: float | None = None


class DeadLetterJobItemSchema(BaseModel):
    id: uuid.UUID
    job_type: str
    attempt_count: int
    max_attempts: int
    error_summary: str | None = None
    failed_at: datetime | None = None
    created_at: datetime


class JobObservabilitySummaryResponse(BaseModel):
    since_hours: int
    active_backlog: int
    status_counts: dict[str, int]
    total_jobs_in_window: int
    completed_count: int
    failed_count: int
    retrying_count: int
    cancelled_count: int
    success_rate: float | None = None
    failure_rate: float | None = None
    avg_attempts_per_job: float | None = None
    queue_wait_ms: JobLatencyStatsSchema
    dispatch_lag_ms: JobLatencyStatsSchema
    execution_duration_ms: JobLatencyStatsSchema
    by_job_type: list[JobTypeBreakdownSchema]
    recent_dlq: list[DeadLetterJobItemSchema]
