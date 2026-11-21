"""
backend/app/jobs/router.py

Tenant-scoped API endpoints for inspecting and cancelling background jobs.
All database queries bind to `get_tenant_db` with Row-Level Security enforcement.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenant import TenantContext, get_tenant_context, get_tenant_db
from app.jobs.schemas import JobCancelResponse, JobStatusResponse
from app.jobs.service import (
    JobNotCancellableError,
    JobNotFoundError,
    cancel_job,
    get_job_status,
)

router = APIRouter(prefix="/jobs", tags=["jobs"])


def _ensure_job_access(tenant: TenantContext, created_by_user_id: uuid.UUID | None) -> None:
    """Restricts job inspection/cancellation to institution admins, teachers, or the job creator."""
    if tenant.is_platform_admin or tenant.role in ("admin", "teacher", "platform_admin"):
        return
    if created_by_user_id is not None and created_by_user_id == tenant.user_id:
        return
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Insufficient permissions to access this background job.",
    )


@router.get("/{job_id}", response_model=JobStatusResponse)
async def get_job_status_endpoint(
    job_id: uuid.UUID,
    tenant: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_tenant_db),
):
    """Returns current status, metadata, and attempt history for a tenant background job."""
    try:
        job = await get_job_status(db, institution_id=tenant.institution_id, job_id=job_id)
    except JobNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Background job not found.") from exc

    _ensure_job_access(tenant, job.created_by_user_id)
    return job


@router.post("/{job_id}/cancel", response_model=JobCancelResponse)
async def cancel_job_endpoint(
    job_id: uuid.UUID,
    tenant: TenantContext = Depends(get_tenant_context),
    db: AsyncSession = Depends(get_tenant_db),
):
    """Cancels an eligible pending/dispatched/queued/retrying job within the tenant."""
    try:
        existing = await get_job_status(db, institution_id=tenant.institution_id, job_id=job_id)
    except JobNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Background job not found.") from exc

    _ensure_job_access(tenant, existing.created_by_user_id)

    try:
        job, already_cancelled = await cancel_job(
            db,
            institution_id=tenant.institution_id,
            job_id=job_id,
        )
        await db.commit()
    except JobNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Background job not found.") from exc
    except JobNotCancellableError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return JobCancelResponse(
        id=job.id,
        status=job.status,
        cancelled=True,
        message="Job was already cancelled." if already_cancelled else "Job cancelled successfully.",
    )
