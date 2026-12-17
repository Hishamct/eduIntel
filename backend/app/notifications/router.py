"""
backend/app/notifications/router.py

Authenticated Multi-Tenant REST APIs for Notification Inbox Catch-Up & Read Sync:
- GET /notifications/
- GET /notifications/unread-count
- PATCH /notifications/{notification_id}/read
- POST /notifications/read-all
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenant import TenantContext, get_tenant_db, require_tenant_role
from app.notifications import service
from app.notifications.schemas import (
    NotificationInboxResponse,
    NotificationMarkAllReadResponse,
    NotificationMarkReadResponse,
    NotificationUnreadCountResponse,
)
from app.users.dependencies import require_role
from app.users.models import User

router = APIRouter(prefix="/notifications", tags=["notifications"])


@router.get("/", response_model=NotificationInboxResponse)
async def list_my_notifications(
    unread_only: bool = False,
    limit: int = Query(default=30, ge=1, le=100),
    current_user: User = Depends(require_role("student", "teacher", "admin")),
    tenant: TenantContext = Depends(require_tenant_role("student", "teacher", "admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    return await service.list_user_notifications(
        db,
        institution_id=tenant.institution_id,
        user_id=current_user.id,
        unread_only=unread_only,
        limit=limit,
    )


@router.get("/unread-count", response_model=NotificationUnreadCountResponse)
async def get_my_unread_count(
    current_user: User = Depends(require_role("student", "teacher", "admin")),
    tenant: TenantContext = Depends(require_tenant_role("student", "teacher", "admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    count = await service.get_unread_count(
        db,
        institution_id=tenant.institution_id,
        user_id=current_user.id,
    )
    return NotificationUnreadCountResponse(unread_count=count)


@router.patch("/{notification_id}/read", response_model=NotificationMarkReadResponse)
async def mark_one_notification_read(
    notification_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_role("student", "teacher", "admin")),
    tenant: TenantContext = Depends(require_tenant_role("student", "teacher", "admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    read_at, unread_count = await service.mark_notification_read(
        db,
        institution_id=tenant.institution_id,
        user_id=current_user.id,
        notification_id=notification_id,
    )
    if read_at is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Notification not found.",
        )

    background_tasks.add_task(
        service.sync_read_state_fail_soft,
        institution_id=tenant.institution_id,
        user_id=current_user.id,
        notification_id=notification_id,
        read_at=read_at,
        unread_count=unread_count,
    )
    return NotificationMarkReadResponse(
        notification_id=notification_id,
        read_at=read_at,
        unread_count=unread_count,
    )


@router.post("/read-all", response_model=NotificationMarkAllReadResponse)
async def mark_all_my_notifications_read(
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_role("student", "teacher", "admin")),
    tenant: TenantContext = Depends(require_tenant_role("student", "teacher", "admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    marked_count, unread_count = await service.mark_all_notifications_read(
        db,
        institution_id=tenant.institution_id,
        user_id=current_user.id,
    )
    background_tasks.add_task(
        service.sync_read_state_fail_soft,
        institution_id=tenant.institution_id,
        user_id=current_user.id,
        marked_count=marked_count,
        unread_count=unread_count,
    )
    return NotificationMarkAllReadResponse(
        marked_count=marked_count,
        unread_count=unread_count,
    )
