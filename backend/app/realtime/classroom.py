"""
backend/app/realtime/classroom.py

Phase 9 Step 9.5: DB-Verified Classroom Rooms, Roster Synchronization & Live Announcements.

Security & Concurrency Invariants:
- Tenant isolation: Rooms are strictly scoped by `(institution_id, normalized_room_id)`.
- Role-verified DB membership:
  - `student` -> must own a matching `StudentProfile` (`f"{grade}-{section}" == class_section`).
  - `teacher` -> must own a matching `Timetable` assignment in that `institution_id` and `class_section`.
  - `admin` / `platform_admin` -> authorized within their verified active institution.
- Zero long-lived DB sessions: Every DB check opens a short-lived transaction with
  `app.current_institution_id` set, closes the session cleanly, and THEN touches WebSocket / Redis.
"""

from __future__ import annotations

import logging

from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin.models import Timetable
from app.observability.metrics import record_ws_classroom_event, record_ws_drop
from app.realtime.auth import WSIdentityContext, _open_short_lived_db_session
from app.realtime.connection import ManagedConnection
from app.realtime.manager import websocket_manager
from app.realtime.schemas import (
    WSClassroomAnnouncePayload,
    WSClassroomJoinPayload,
    WSClassroomLeavePayload,
    WSEnvelope,
    build_classroom_announcement_envelope,
    build_classroom_joined_envelope,
    build_classroom_left_envelope,
    build_classroom_roster_envelope,
    build_error_envelope,
)
from app.users.models import StudentProfile, User

logger = logging.getLogger("app.realtime.classroom")


def normalize_room_id(class_section: str) -> str:
    """Canonical lowercase room identifier inside a tenant namespace."""
    return class_section.strip().lower()


async def verify_classroom_access(
    db: AsyncSession,
    identity: WSIdentityContext,
    class_section: str,
    *,
    require_announce: bool = False,
) -> tuple[bool, str, str | None]:
    """
    Checks classroom authorization inside PostgreSQL for `identity`.
    Returns `(is_allowed, denial_reason, display_name)`.
    """
    role = identity.role
    if role == "student":
        if require_announce:
            return False, "Students are not permitted to broadcast classroom announcements.", None
        profile = (
            await db.execute(
                select(StudentProfile).where(
                    StudentProfile.institution_id == identity.institution_id,
                    StudentProfile.user_id == identity.user_id,
                )
            )
        ).scalar_one_or_none()
        if profile is None:
            return False, "No active student profile found for this institution.", None
        student_section = f"{profile.grade}-{profile.section}".strip().lower()
        if student_section != normalize_room_id(class_section):
            return False, f"Student is not enrolled in classroom '{class_section}'.", None
        return True, "", None

    if role == "teacher":
        entry_id = (
            await db.execute(
                select(Timetable.id)
                .where(
                    Timetable.institution_id == identity.institution_id,
                    Timetable.teacher_id == identity.user_id,
                    func.lower(Timetable.class_section) == normalize_room_id(class_section),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if entry_id is None:
            return False, f"Teacher is not assigned to classroom '{class_section}'.", None

    elif role not in {"admin", "platform_admin"}:
        return False, f"Role '{role}' cannot access classroom rooms.", None

    if not require_announce:
        return True, "", None

    user = (await db.execute(select(User).where(User.id == identity.user_id))).scalar_one_or_none()
    display_name = (user.name or user.email) if user is not None else role.title()
    return True, "", display_name


class ClassroomService:
    """Handles inbound `classroom.join`, `classroom.leave`, and `classroom.announce` frames."""

    @staticmethod
    def _send_validation_error(
        conn: ManagedConnection,
        code: str,
        detail: str,
        correlation_id: str | None,
    ) -> None:
        websocket_manager.enqueue_envelope(
            conn,
            build_error_envelope(
                code=code,
                detail=detail,
                correlation_id=correlation_id or conn.correlation_id,
            ),
        )

    async def handle_join(self, conn: ManagedConnection, envelope: WSEnvelope) -> bool:
        if conn.identity is None:
            return False
        corr = envelope.correlation_id or conn.correlation_id
        try:
            payload = WSClassroomJoinPayload.model_validate(envelope.payload)
        except ValidationError as exc:
            record_ws_drop("invalid_schema")
            self._send_validation_error(
                conn,
                "INVALID_PAYLOAD",
                exc.errors()[0].get("msg", "Invalid classroom.join payload"),
                corr,
            )
            return False

        async with _open_short_lived_db_session(conn.websocket) as db:
            if hasattr(db, "execute"):
                await db.execute(
                    text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                    {"inst_id": str(conn.identity.institution_id)},
                )
            allowed, denial_reason, _ = await verify_classroom_access(
                db,
                conn.identity,
                payload.class_section,
                require_announce=False,
            )

        if not allowed:
            record_ws_drop("forbidden_classroom")
            self._send_validation_error(conn, "FORBIDDEN_CLASSROOM", denial_reason, corr)
            return False

        room_id = normalize_room_id(payload.class_section)
        was_new, members = await websocket_manager.join_room(
            conn.connection_id,
            room_id,
            class_section=payload.class_section,
        )
        record_ws_classroom_event("classroom.join")
        record_ws_classroom_event("classroom.joined")

        websocket_manager.enqueue_envelope(
            conn,
            build_classroom_joined_envelope(
                class_section=payload.class_section,
                member_count=len(members),
                members=members,
                correlation_id=corr,
            ),
        )

        if was_new and conn.institution_id and conn.user_id:
            record_ws_classroom_event("classroom.roster")
            await websocket_manager.send_to_room(
                conn.institution_id,
                room_id,
                build_classroom_roster_envelope(
                    class_section=payload.class_section,
                    action="joined",
                    user_id=conn.user_id,
                    role=conn.identity.role,
                    member_count=len(members),
                    members=members,
                    correlation_id=corr,
                ),
            )
        return True

    async def handle_leave(self, conn: ManagedConnection, envelope: WSEnvelope) -> bool:
        if conn.identity is None:
            return False
        corr = envelope.correlation_id or conn.correlation_id
        try:
            payload = WSClassroomLeavePayload.model_validate(envelope.payload)
        except ValidationError as exc:
            record_ws_drop("invalid_schema")
            self._send_validation_error(
                conn,
                "INVALID_PAYLOAD",
                exc.errors()[0].get("msg", "Invalid classroom.leave payload"),
                corr,
            )
            return False

        room_id = normalize_room_id(payload.class_section)
        was_member, members = await websocket_manager.leave_room(conn.connection_id, room_id)
        record_ws_classroom_event("classroom.leave")
        record_ws_classroom_event("classroom.left")

        websocket_manager.enqueue_envelope(
            conn,
            build_classroom_left_envelope(
                class_section=payload.class_section,
                correlation_id=corr,
            ),
        )

        if was_member and members and conn.institution_id and conn.user_id:
            record_ws_classroom_event("classroom.roster")
            await websocket_manager.send_to_room(
                conn.institution_id,
                room_id,
                build_classroom_roster_envelope(
                    class_section=payload.class_section,
                    action="left",
                    user_id=conn.user_id,
                    role=conn.identity.role,
                    member_count=len(members),
                    members=members,
                    correlation_id=corr,
                ),
            )
        return True

    async def handle_announce(self, conn: ManagedConnection, envelope: WSEnvelope) -> bool:
        if conn.identity is None:
            return False
        corr = envelope.correlation_id or conn.correlation_id
        try:
            payload = WSClassroomAnnouncePayload.model_validate(envelope.payload)
        except ValidationError as exc:
            record_ws_drop("invalid_schema")
            self._send_validation_error(
                conn,
                "INVALID_PAYLOAD",
                exc.errors()[0].get("msg", "Invalid classroom.announce payload"),
                corr,
            )
            return False

        async with _open_short_lived_db_session(conn.websocket) as db:
            if hasattr(db, "execute"):
                await db.execute(
                    text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                    {"inst_id": str(conn.identity.institution_id)},
                )
            allowed, denial_reason, display_name = await verify_classroom_access(
                db,
                conn.identity,
                payload.class_section,
                require_announce=True,
            )

        if not allowed:
            record_ws_drop("forbidden_classroom")
            self._send_validation_error(conn, "FORBIDDEN_CLASSROOM", denial_reason, corr)
            return False

        room_id = normalize_room_id(payload.class_section)
        inst_id = str(conn.identity.institution_id)
        announcement = build_classroom_announcement_envelope(
            institution_id=inst_id,
            class_section=payload.class_section,
            message=payload.message,
            title=payload.title,
            posted_by=display_name or conn.identity.role.title(),
            posted_by_role=conn.identity.role,
            correlation_id=corr,
        )
        record_ws_classroom_event("classroom.announce")
        record_ws_classroom_event("classroom.announcement")
        await websocket_manager.send_to_room(inst_id, room_id, announcement)
        return True


classroom_service = ClassroomService()
