import logging

from fastapi import APIRouter, BackgroundTasks, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.tenant import TenantContext, get_tenant_db, require_tenant_role
from app.notifications.service import (
    create_user_notifications,
    dispatch_notifications_fail_soft,
    resolve_institution_user_ids,
)
from app.observability.metrics import record_ws_classroom_event
from app.realtime.pubsub import publish_institution_event
from app.realtime.schemas import build_classroom_announcement_envelope
from app.users.dependencies import require_role
from app.users.models import User

from . import service
from .schemas import AnnouncementCreate, AnnouncementOut

logger = logging.getLogger("app.announcements.router")
router = APIRouter(prefix="/announcements", tags=["announcements"])


async def _broadcast_institution_announcement_safe(
    *,
    institution_id: str,
    announcement_id: str,
    title: str,
    message: str,
    posted_by: str,
    posted_by_role: str,
) -> None:
    """Pushes a post-commit institution announcement event fail-softly to connected sockets."""
    try:
        envelope = build_classroom_announcement_envelope(
            institution_id=institution_id,
            class_section=None,
            title=title,
            message=message,
            posted_by=posted_by,
            posted_by_role=posted_by_role,
            announcement_id=announcement_id,
        )
        record_ws_classroom_event("classroom.announcement")
        await publish_institution_event(
            institution_id=institution_id,
            envelope=envelope,
            origin_worker_id="announcements-api",
        )
    except Exception as exc:
        logger.debug("Fail-soft skipped institution announcement WS push: %s", exc)


@router.get("/", response_model=list[AnnouncementOut])
async def list_announcements(
    current_user: User = Depends(require_role("student", "teacher", "admin")),
    tenant: TenantContext = Depends(require_tenant_role("student", "teacher", "admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    return await service.get_all_announcements(
        db=db,
        institution_id=tenant.institution_id,
    )


@router.post("/", response_model=AnnouncementOut, status_code=status.HTTP_201_CREATED)
async def post_announcement(
    payload: AnnouncementCreate,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_role("admin")),
    tenant: TenantContext = Depends(require_tenant_role("admin")),
    db: AsyncSession = Depends(get_tenant_db),
):
    posted_by = current_user.name or current_user.email
    announcement = await service.create_announcement(
        db=db,
        institution_id=tenant.institution_id,
        title=payload.title,
        body=payload.body,
        posted_by=posted_by,
    )
    recipient_ids = await resolve_institution_user_ids(
        db,
        institution_id=tenant.institution_id,
        exclude_user_id=current_user.id,
    )
    notif_items = await create_user_notifications(
        db,
        institution_id=tenant.institution_id,
        recipient_user_ids=recipient_ids,
        actor_user_id=current_user.id,
        category="announcement",
        title=announcement.title,
        body=announcement.body,
        metadata={"announcement_id": str(announcement.id)},
        idempotency_key_prefix=f"announcement:{announcement.id}",
    )
    if notif_items:
        background_tasks.add_task(dispatch_notifications_fail_soft, notif_items)
    background_tasks.add_task(
        _broadcast_institution_announcement_safe,
        institution_id=str(tenant.institution_id),
        announcement_id=str(announcement.id),
        title=announcement.title,
        message=announcement.body,
        posted_by=posted_by,
        posted_by_role=tenant.role,
    )
    return announcement
