"""
backend/app/notifications/models.py

Multi-tenant PostgreSQL model for Phase 9 Step 9.7 Real-Time Notifications:
- Enforces per-recipient durability (`read_at` independent per user).
- Protected by FORCE ROW LEVEL SECURITY and command-specific split policies.
- Partial indexes keep unread badge counts and recipient idempotency checks fast.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint(
            "category IN ('attendance', 'timetable', 'announcement', 'assignment', 'grading', 'exam', 'system')",
            name="ck_notifications_category",
        ),
        CheckConstraint(
            "severity IN ('info', 'warning', 'urgent')",
            name="ck_notifications_severity",
        ),
        Index(
            "ix_notifications_inst_recipient_created",
            "institution_id",
            "recipient_user_id",
            "created_at",
        ),
        Index(
            "ix_notifications_inst_recipient_unread",
            "institution_id",
            "recipient_user_id",
            postgresql_where=text("read_at IS NULL"),
        ),
        Index(
            "uq_notifications_inst_recipient_idem",
            "institution_id",
            "recipient_user_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    institution_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("institutions.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    recipient_user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    actor_user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'info'"), default="info"
    )
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    target_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(96), nullable=True)
    read_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.clock_timestamp(),
    )
