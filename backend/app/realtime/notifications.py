"""
backend/app/realtime/notifications.py

Phase 9 Step 9.7: WebSocket Multi-Tab Read/Unread Synchronization Coordinator.
"""

from __future__ import annotations

import logging

from pydantic import ValidationError
from sqlalchemy import text

from app.notifications.service import (
    mark_all_notifications_read,
    mark_notification_read,
    sync_read_state_fail_soft,
)
from app.observability.metrics import record_ws_drop
from app.realtime.auth import _open_short_lived_db_session
from app.realtime.connection import ManagedConnection
from app.realtime.manager import websocket_manager
from app.realtime.schemas import (
    WSEnvelope,
    WSNotificationMarkAllReadPayload,
    WSNotificationMarkReadPayload,
    build_error_envelope,
)

logger = logging.getLogger("app.realtime.notifications")


class WSNotificationCoordinator:
    """Handles inbound `notification.mark_read` & `notification.mark_all_read` WS frames."""

    @staticmethod
    def _send_error(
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

    async def handle_mark_read(self, conn: ManagedConnection, envelope: WSEnvelope) -> bool:
        if conn.identity is None:
            return False
        corr = envelope.correlation_id or conn.correlation_id

        try:
            payload = WSNotificationMarkReadPayload.model_validate(envelope.payload)
        except ValidationError as exc:
            record_ws_drop("invalid_schema")
            self._send_error(
                conn,
                "INVALID_PAYLOAD",
                exc.errors()[0].get("msg", "Invalid notification.mark_read payload"),
                corr,
            )
            return False

        async with _open_short_lived_db_session(conn.websocket) as db:
            if hasattr(db, "execute"):
                await db.execute(
                    text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                    {"inst_id": str(conn.identity.institution_id)},
                )
            read_at, unread_count = await mark_notification_read(
                db,
                institution_id=conn.identity.institution_id,
                user_id=conn.identity.user_id,
                notification_id=payload.notification_id,
            )
            if hasattr(db, "commit"):
                await db.commit()

        if read_at is None:
            self._send_error(conn, "NOTIFICATION_NOT_FOUND", "Notification not found.", corr)
            return False

        await sync_read_state_fail_soft(
            institution_id=conn.identity.institution_id,
            user_id=conn.identity.user_id,
            notification_id=payload.notification_id,
            read_at=read_at,
            unread_count=unread_count,
            correlation_id=corr,
        )
        return True

    async def handle_mark_all_read(self, conn: ManagedConnection, envelope: WSEnvelope) -> bool:
        if conn.identity is None:
            return False
        corr = envelope.correlation_id or conn.correlation_id

        try:
            WSNotificationMarkAllReadPayload.model_validate(envelope.payload)
        except ValidationError as exc:
            record_ws_drop("invalid_schema")
            self._send_error(
                conn,
                "INVALID_PAYLOAD",
                exc.errors()[0].get("msg", "Invalid notification.mark_all_read payload"),
                corr,
            )
            return False

        async with _open_short_lived_db_session(conn.websocket) as db:
            if hasattr(db, "execute"):
                await db.execute(
                    text("SELECT set_config('app.current_institution_id', :inst_id, true)"),
                    {"inst_id": str(conn.identity.institution_id)},
                )
            marked_count, unread_count = await mark_all_notifications_read(
                db,
                institution_id=conn.identity.institution_id,
                user_id=conn.identity.user_id,
            )
            if hasattr(db, "commit"):
                await db.commit()

        await sync_read_state_fail_soft(
            institution_id=conn.identity.institution_id,
            user_id=conn.identity.user_id,
            marked_count=marked_count,
            unread_count=unread_count,
            correlation_id=corr,
        )
        return True


ws_notification_coordinator = WSNotificationCoordinator()
