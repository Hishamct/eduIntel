"""
backend/app/jobs/schemas.py

Pydantic response schemas for tenant-scoped background job inspection and cancellation.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class JobAttemptResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    attempt_number: int
    worker_id: str
    status: str
    error_message: str | None = None
    started_at: datetime
    ended_at: datetime | None = None
    execution_duration_ms: float | None = None


class JobStatusResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    institution_id: uuid.UUID
    job_type: str
    queue_name: str
    status: str
    attempt_count: int
    max_attempts: int
    dispatch_generation: int
    next_retry_at: datetime | None = None
    queued_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    failed_at: datetime | None = None
    error_summary: str | None = None
    result_summary: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime
    attempts: list[JobAttemptResponse] = []


class JobCancelResponse(BaseModel):
    id: uuid.UUID
    status: str
    cancelled: bool
    message: str
