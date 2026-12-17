"""
backend/app/notifications/schemas.py

Strict Pydantic schemas for Phase 9 Step 9.7 Real-Time Notifications.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

NotificationCategory = Literal[
    "attendance",
    "timetable",
    "announcement",
    "assignment",
    "grading",
    "exam",
    "system",
]

NotificationSeverity = Literal["info", "warning", "urgent"]


class NotificationRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    category: NotificationCategory
    severity: NotificationSeverity
    title: str
    body: str
    target_url: str | None = None
    metadata_json: dict[str, Any] | None = None
    read_at: datetime.datetime | None = None
    created_at: datetime.datetime


class NotificationInboxResponse(BaseModel):
    items: list[NotificationRead] = Field(default_factory=list)
    unread_count: int = 0


class NotificationUnreadCountResponse(BaseModel):
    unread_count: int = 0


class NotificationMarkReadResponse(BaseModel):
    notification_id: uuid.UUID
    read_at: datetime.datetime
    unread_count: int = 0


class NotificationMarkAllReadResponse(BaseModel):
    marked_count: int = 0
    unread_count: int = 0
