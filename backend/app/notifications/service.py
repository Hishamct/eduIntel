"""
backend/app/notifications/service.py

Multi-tenant Notification persistence, targeted group/section fan-out,
IDOR-safe read/unread state mutations, and post-commit fail-soft WS delivery.
"""

from __future__ import annotations

import datetime
import inspect
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.institutions.models import InstitutionMembership
from app.notifications.models import Notification
from app.notifications.schemas import (
    NotificationCategory,
    NotificationInboxResponse,
    NotificationRead,
    NotificationSeverity,
)
from app.observability.metrics import record_ws_notification
from app.users.models import StudentProfile

logger = logging.getLogger("app.notifications.service")


@dataclass(frozen=True)
class NotificationDispatchItem:
    institution_id: uuid.UUID
    recipient_user_id: uuid.UUID
    notification: NotificationRead
    unread_count: int | None = None


def _extract_uuid_scalars(result: Any) -> list[uuid.UUID]:
    """Extracts unique UUID scalars safely, including under AsyncMock test sessions."""
    scalars_fn = getattr(result, "scalars", None)
    if not callable(scalars_fn):
        return []
    scalars_res = scalars_fn()
    if inspect.iscoroutine(scalars_res):
        scalars_res.close()
        return []
    all_fn = getattr(scalars_res, "all", None)
    if not callable(all_fn):
        return []
    rows = all_fn()
    if inspect.iscoroutine(rows):
        rows.close()
        return []
    if not isinstance(rows, list | tuple):
        return []
    return list(dict.fromkeys(uid for uid in rows if isinstance(uid, uuid.UUID)))


def _extract_rows(result: Any) -> list[Any]:
    """Extracts SQLAlchemy Result rows safely, including under AsyncMock test sessions."""
    all_fn = getattr(result, "all", None)
    if not callable(all_fn):
        return []
    rows = all_fn()
    if inspect.iscoroutine(rows):
        rows.close()
        return []
    if not isinstance(rows, list | tuple):
        return []
    return list(rows)


async def resolve_section_student_ids(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    class_section: str,
) -> list[uuid.UUID]:
    """Resolves active student user IDs enrolled in `class_section` (`grade-section`)."""
    normalized_section = class_section.strip().lower()
    if not normalized_section:
        return []
    result = await db.execute(
        select(StudentProfile.user_id)
        .join(
            InstitutionMembership,
            (InstitutionMembership.user_id == StudentProfile.user_id)
            & (InstitutionMembership.institution_id == StudentProfile.institution_id),
        )
        .where(
            StudentProfile.institution_id == institution_id,
            InstitutionMembership.status == "active",
            InstitutionMembership.role == "student",
            func.lower(StudentProfile.grade + "-" + StudentProfile.section) == normalized_section,
        )
    )
    return _extract_uuid_scalars(result)


async def resolve_institution_user_ids(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    roles: tuple[str, ...] | None = None,
    exclude_user_id: uuid.UUID | None = None,
) -> list[uuid.UUID]:
    """Resolves active member user IDs in `institution_id`, optionally filtered by role."""
    stmt = select(InstitutionMembership.user_id).where(
        InstitutionMembership.institution_id == institution_id,
        InstitutionMembership.status == "active",
    )
    if roles:
        stmt = stmt.where(InstitutionMembership.role.in_(roles))
    result = await db.execute(stmt)
    return [
        uid
        for uid in _extract_uuid_scalars(result)
        if uid != exclude_user_id
    ]


async def get_unread_count(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    user_id: uuid.UUID,
) -> int:
    val = (
        await db.execute(
            select(func.count(Notification.id)).where(
                Notification.institution_id == institution_id,
                Notification.recipient_user_id == user_id,
                Notification.read_at.is_(None),
            )
        )
    ).scalar_one()
    return int(val or 0)


async def create_user_notifications(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    recipient_user_ids: list[uuid.UUID],
    category: NotificationCategory,
    title: str,
    body: str,
    actor_user_id: uuid.UUID | None = None,
    severity: NotificationSeverity = "info",
    target_url: str | None = None,
    metadata: dict[str, Any] | None = None,
    idempotency_key_prefix: str | None = None,
) -> list[NotificationDispatchItem]:
    """
    Persists targeted per-user notifications inside the caller's tenant transaction.
    Uses `ON CONFLICT DO NOTHING` for idempotent retry safety and returns post-commit
    dispatch items (call `dispatch_notifications_fail_soft` after DB commit).
    """
    unique_recipients = list(
        dict.fromkeys(uid for uid in recipient_user_ids if isinstance(uid, uuid.UUID))
    )
    if not unique_recipients:
        return []

    clean_title = title.strip()[:160]
    clean_body = body.strip()[:2000]
    clean_url = target_url.strip()[:255] if target_url else None

    values_list: list[dict[str, Any]] = []
    for uid in unique_recipients:
        idem_key = f"{idempotency_key_prefix}:{uid}"[:96] if idempotency_key_prefix else None
        values_list.append(
            {
                "id": uuid.uuid4(),
                "institution_id": institution_id,
                "recipient_user_id": uid,
                "actor_user_id": actor_user_id,
                "category": category,
                "severity": severity,
                "title": clean_title,
                "body": clean_body,
                "target_url": clean_url,
                "metadata_json": metadata,
                "idempotency_key": idem_key,
            }
        )

    stmt = (
        pg_insert(Notification)
        .values(values_list)
        .on_conflict_do_nothing()
        .returning(
            Notification.id,
            Notification.recipient_user_id,
            Notification.category,
            Notification.severity,
            Notification.title,
            Notification.body,
            Notification.target_url,
            Notification.metadata_json,
            Notification.read_at,
            Notification.created_at,
        )
    )
    exec_res = await db.execute(stmt)
    inserted_rows = _extract_rows(exec_res)
    if not inserted_rows:
        return []

    dispatch_items: list[NotificationDispatchItem] = []
    for row in inserted_rows:
        unread_total = await get_unread_count(
            db,
            institution_id=institution_id,
            user_id=row.recipient_user_id,
        )
        notif_read = NotificationRead(
            id=row.id,
            category=row.category,
            severity=row.severity,
            title=row.title,
            body=row.body,
            target_url=row.target_url,
            metadata_json=row.metadata_json,
            read_at=row.read_at,
            created_at=row.created_at,
        )
        dispatch_items.append(
            NotificationDispatchItem(
                institution_id=institution_id,
                recipient_user_id=row.recipient_user_id,
                notification=notif_read,
                unread_count=unread_total,
            )
        )
    return dispatch_items


async def list_user_notifications(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    user_id: uuid.UUID,
    unread_only: bool = False,
    limit: int = 30,
) -> NotificationInboxResponse:
    stmt = select(Notification).where(
        Notification.institution_id == institution_id,
        Notification.recipient_user_id == user_id,
    )
    if unread_only:
        stmt = stmt.where(Notification.read_at.is_(None))
    stmt = stmt.order_by(Notification.created_at.desc()).limit(max(1, min(100, int(limit))))

    rows = (await db.execute(stmt)).scalars().all()
    unread_count = await get_unread_count(
        db, institution_id=institution_id, user_id=user_id
    )
    return NotificationInboxResponse(
        items=[NotificationRead.model_validate(item) for item in rows],
        unread_count=unread_count,
    )


async def mark_notification_read(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    user_id: uuid.UUID,
    notification_id: uuid.UUID,
) -> tuple[datetime.datetime | None, int]:
    """
    Marks one notification read idempotently inside `(institution_id, recipient_user_id)` scope.
    Returns `(read_at, updated_unread_count)`. Returns `(None, unread_count)` on 404/IDOR.
    """
    row = (
        await db.execute(
            update(Notification)
            .where(
                Notification.id == notification_id,
                Notification.institution_id == institution_id,
                Notification.recipient_user_id == user_id,
            )
            .values(read_at=func.coalesce(Notification.read_at, func.clock_timestamp()))
            .returning(Notification.read_at)
        )
    ).fetchone()
    unread = await get_unread_count(db, institution_id=institution_id, user_id=user_id)
    if row is None:
        return None, unread
    record_ws_notification("system", outcome="read")
    return row.read_at, unread


async def mark_all_notifications_read(
    db: AsyncSession,
    *,
    institution_id: uuid.UUID,
    user_id: uuid.UUID,
) -> tuple[int, int]:
    res = await db.execute(
        update(Notification)
        .where(
            Notification.institution_id == institution_id,
            Notification.recipient_user_id == user_id,
            Notification.read_at.is_(None),
        )
        .values(read_at=func.clock_timestamp())
    )
    marked_count = int(res.rowcount or 0)
    unread = await get_unread_count(db, institution_id=institution_id, user_id=user_id)
    record_ws_notification("system", outcome="read_all")
    return marked_count, unread


async def dispatch_notifications_fail_soft(
    items: list[NotificationDispatchItem],
    *,
    correlation_id: str | None = None,
) -> None:
    """
    Delivers newly persisted `notification.created` frames over WebSocketManager
    strictly AFTER the DB transaction commits. Fails soft on Redis/transport errors.
    """
    from app.realtime.manager import websocket_manager
    from app.realtime.schemas import build_notification_created_envelope

    for item in items:
        try:
            envelope = build_notification_created_envelope(
                notification=item.notification.model_dump(mode="json"),
                unread_count=item.unread_count,
                correlation_id=correlation_id,
            )
            await websocket_manager.send_to_user(
                str(item.recipient_user_id),
                envelope,
                institution_id=str(item.institution_id),
            )
            record_ws_notification(item.notification.category, outcome="delivered")
        except Exception as exc:
            record_ws_notification(item.notification.category, outcome="error")
            logger.debug(
                "Fail-soft skipped WS notification delivery recipient=%s: %s",
                item.recipient_user_id,
                exc,
            )


async def sync_read_state_fail_soft(
    *,
    institution_id: uuid.UUID,
    user_id: uuid.UUID,
    notification_id: uuid.UUID | None = None,
    read_at: datetime.datetime | None = None,
    marked_count: int = 0,
    unread_count: int = 0,
    correlation_id: str | None = None,
) -> None:
    """Synchronizes read/unread badge updates across all open tabs of `(institution_id, user_id)`."""
    from app.realtime.manager import websocket_manager
    from app.realtime.schemas import (
        build_notification_read_all_envelope,
        build_notification_read_envelope,
    )

    try:
        if notification_id is not None and read_at is not None:
            envelope = build_notification_read_envelope(
                notification_id=str(notification_id),
                read_at=read_at.isoformat(),
                unread_count=unread_count,
                correlation_id=correlation_id,
            )
        else:
            envelope = build_notification_read_all_envelope(
                marked_count=marked_count,
                unread_count=unread_count,
                correlation_id=correlation_id,
            )
        await websocket_manager.send_to_user(
            str(user_id),
            envelope,
            institution_id=str(institution_id),
        )
    except Exception as exc:
        logger.debug("Fail-soft skipped cross-tab read sync user=%s: %s", user_id, exc)
