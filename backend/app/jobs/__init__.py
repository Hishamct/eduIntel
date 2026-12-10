"""
backend/app/jobs/__init__.py

Generic Background Task Worker Engine package (Phase 6 Step 6.2).
Provides transactional outbox job enqueuing, typed task registry, tenant-scoped
status/cancellation APIs, and isolated dispatcher, ARQ worker, and reaper daemons.
"""

from app.jobs.models import BackgroundJob, JobAttempt, JobOutbox, JobStatus
from app.jobs.registry import JobDefinition, JobRegistry, NonRetryableJobError, job_registry
from app.jobs.service import (
    JobNotCancellableError,
    JobNotFoundError,
    cancel_job,
    enqueue_job,
    get_job_status,
)

__all__ = [
    "BackgroundJob",
    "JobAttempt",
    "JobDefinition",
    "JobNotCancellableError",
    "JobNotFoundError",
    "JobOutbox",
    "JobRegistry",
    "JobStatus",
    "NonRetryableJobError",
    "cancel_job",
    "enqueue_job",
    "get_job_status",
    "job_registry",
]
