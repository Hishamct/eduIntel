"""
backend/app/jobs/registry.py

Typed task registry mapping background `job_type` names to async execution handlers,
timeout bounds, and retry configuration.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


class NonRetryableJobError(Exception):
    """Raised when a job fails permanently and must not be retried."""


@dataclass(frozen=True)
class JobExecutionContext:
    """Trusted context resolved from PostgreSQL by fn_resolve_and_claim_job."""

    job_id: Any
    institution_id: Any
    job_type: str
    payload: dict[str, Any]
    attempt_number: int
    attempt_id: Any
    worker_id: str
    db: AsyncSession
    session_factory: async_sessionmaker[AsyncSession] | None = None


JobHandler = Callable[[JobExecutionContext], Awaitable[dict[str, Any] | None]]


@dataclass(frozen=True)
class JobDefinition:
    job_type: str
    handler: JobHandler
    max_attempts: int = 3
    timeout_seconds: int = 300
    backoff_base_seconds: int = 10


class JobRegistry:
    """In-process registry mapping registered job types to handler coroutines."""

    def __init__(self) -> None:
        self._definitions: dict[str, JobDefinition] = {}

    def register(
        self,
        job_type: str,
        handler: JobHandler,
        *,
        max_attempts: int = 3,
        timeout_seconds: int = 300,
        backoff_base_seconds: int = 10,
    ) -> JobDefinition:
        if not job_type or not job_type.strip():
            raise ValueError("job_type must be a non-empty string")
        if not inspect.iscoroutinefunction(handler):
            raise TypeError(f"Handler for job_type '{job_type}' must be an async coroutine function")
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        if timeout_seconds < 1:
            raise ValueError("timeout_seconds must be >= 1")
        if backoff_base_seconds < 1:
            raise ValueError("backoff_base_seconds must be >= 1")

        definition = JobDefinition(
            job_type=job_type.strip(),
            handler=handler,
            max_attempts=max_attempts,
            timeout_seconds=timeout_seconds,
            backoff_base_seconds=backoff_base_seconds,
        )
        self._definitions[definition.job_type] = definition
        return definition

    def get(self, job_type: str) -> JobDefinition | None:
        return self._definitions.get(job_type)

    def registered_types(self) -> tuple[str, ...]:
        return tuple(sorted(self._definitions.keys()))


async def _system_noop_handler(ctx: JobExecutionContext) -> dict[str, Any]:
    """Built-in lightweight diagnostic task used for Phase 6.2 smoke verification."""
    return {"acknowledged": True, "echo": ctx.payload.get("echo")}


job_registry = JobRegistry()
job_registry.register(
    "system.noop",
    _system_noop_handler,
    max_attempts=3,
    timeout_seconds=30,
    backoff_base_seconds=5,
)
