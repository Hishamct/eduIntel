"""
backend/app/realtime/schemas.py

Phase 9 Step 9.1: Versioned WebSocket JSON Envelope, Close Codes & Strict Inbound Parsing.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from enum import IntEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.core.config import settings
from app.observability.logging import sanitize_correlation_id

WS_PROTOCOL_VERSION: int = 1
_EVENT_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}\.[a-z][a-z0-9_.]{0,63}$")
_MAX_INBOUND_PAYLOAD_KEYS = 32


class WSCloseCode(IntEnum):
    """Canonical WebSocket close codes shared between server and frontend clients."""

    NORMAL = 1000
    GOING_AWAY = 1001
    PROTOCOL_ERROR = 1002
    UNSUPPORTED_DATA = 1003
    INVALID_PAYLOAD = 1007
    POLICY_VIOLATION = 1008
    MESSAGE_TOO_BIG = 1009
    TRY_AGAIN_LATER = 1013
    HEARTBEAT_TIMEOUT = 4000
    CONNECTION_LIMIT_EXCEEDED = 4008
    UNAUTHORIZED = 4401
    FORBIDDEN = 4403


class WSEventType:
    """Stable dot-namespaced event identifiers for EduIntel real-time frames."""

    SYSTEM_WELCOME = "system.welcome"
    SYSTEM_PING = "system.ping"
    SYSTEM_PONG = "system.pong"
    SYSTEM_ACK = "system.ack"
    SYSTEM_ERROR = "system.error"
    SYSTEM_CLOSING = "system.closing"
    AI_PROMPT = "ai.prompt"
    AI_CANCEL = "ai.cancel"
    AI_STARTED = "ai.started"
    AI_TOKEN = "ai.token"
    AI_DONE = "ai.done"
    AI_ERROR = "ai.error"
    CLASSROOM_JOIN = "classroom.join"
    CLASSROOM_LEAVE = "classroom.leave"
    CLASSROOM_ANNOUNCE = "classroom.announce"
    CLASSROOM_JOINED = "classroom.joined"
    CLASSROOM_LEFT = "classroom.left"
    CLASSROOM_ROSTER = "classroom.roster"
    CLASSROOM_ANNOUNCEMENT = "classroom.announcement"
    RAG_PROGRESS = "rag.progress"
    JOB_STATUS = "job.status"
    EXAM_SUBMIT = "exam.submit"
    EXAM_SYNC = "exam.sync"
    EXAM_STARTED = "exam.started"
    EXAM_QUESTION = "exam.question"
    EXAM_TICK = "exam.tick"
    EXAM_RECEIPT = "exam.receipt"
    EXAM_PROGRESS = "exam.progress"
    EXAM_ENDED = "exam.ended"
    EXAM_STATE = "exam.state"
    NOTIFICATION_CREATED = "notification.created"
    NOTIFICATION_READ = "notification.read"
    NOTIFICATION_READ_ALL = "notification.read_all"
    NOTIFICATION_MARK_READ = "notification.mark_read"
    NOTIFICATION_MARK_ALL_READ = "notification.mark_all_read"


STEP_9_1_ALLOWED_INBOUND_TYPES: frozenset[str] = frozenset(
    {
        WSEventType.SYSTEM_PING,
        WSEventType.SYSTEM_PONG,
        WSEventType.SYSTEM_ACK,
    }
)


class WSProtocolError(Exception):
    """Structured WebSocket protocol or validation failure."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        close_code: WSCloseCode | None = None,
    ) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.close_code = close_code


class _BaseEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str
    version: Literal[1] = WS_PROTOCOL_VERSION
    payload: dict[str, Any] = Field(default_factory=dict)
    correlation_id: str | None = None

    @field_validator("type")
    @classmethod
    def _validate_event_type(cls, value: str) -> str:
        candidate = value.strip().lower()
        if not _EVENT_TYPE_RE.fullmatch(candidate):
            raise ValueError(
                "Envelope 'type' must follow '<domain>.<event>' lowercase dot notation."
            )
        return candidate

    @field_validator("correlation_id", mode="before")
    @classmethod
    def _validate_correlation_id(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("correlation_id must be a string.")
        sanitized = sanitize_correlation_id(value)
        if sanitized is None:
            raise ValueError("correlation_id contains invalid characters or length.")
        return sanitized


class WSEnvelope(_BaseEnvelope):
    """Canonical server-to-client versioned real-time envelope."""

    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))

    def to_json_text(self) -> str:
        return self.model_dump_json()


class WSInboundEnvelope(_BaseEnvelope):
    """Strict client-to-server JSON frame envelope with key-count defense."""

    timestamp: datetime | None = None

    @field_validator("payload")
    @classmethod
    def _bound_payload_keys(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(value) > _MAX_INBOUND_PAYLOAD_KEYS:
            raise ValueError(
                f"Inbound payload cannot contain more than {_MAX_INBOUND_PAYLOAD_KEYS} top-level keys."
            )
        return value


class WSAIQueryPayload(BaseModel):
    """Strict inbound `ai.prompt` payload matching PortalAssistantRequest invariants."""

    model_config = ConfigDict(extra="forbid")

    session_id: str = Field(min_length=1, max_length=64)
    query: str = Field(min_length=1, max_length=4000)
    client_turn_id: str | None = Field(default=None, max_length=64)
    cancel_previous: bool = False

    @field_validator("session_id", "query")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Field cannot be blank or whitespace-only.")
        return stripped

    @field_validator("client_turn_id")
    @classmethod
    def _strip_optional_turn(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class WSAICancelPayload(BaseModel):
    """Inbound `ai.cancel` payload allowing targeted or active-connection abort."""

    model_config = ConfigDict(extra="forbid")

    session_id: str | None = Field(default=None, max_length=64)
    client_turn_id: str | None = Field(default=None, max_length=64)


_CLASS_SECTION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")


def normalize_class_section(raw_value: str) -> str:
    """Validates and strips a canonical class section identifier (e.g. `10-A`)."""
    cleaned = raw_value.strip()
    if not cleaned or not _CLASS_SECTION_RE.fullmatch(cleaned):
        raise ValueError(
            "class_section must be 1-32 alphanumeric characters with '-', '_', or '.' separators."
        )
    return cleaned


class WSClassroomJoinPayload(BaseModel):
    """Inbound `classroom.join` request targeting a tenant-scoped class section."""

    model_config = ConfigDict(extra="forbid")

    class_section: str = Field(min_length=1, max_length=32)

    @field_validator("class_section")
    @classmethod
    def _validate_section(cls, value: str) -> str:
        return normalize_class_section(value)


class WSClassroomLeavePayload(BaseModel):
    """Inbound `classroom.leave` request leaving an active classroom room."""

    model_config = ConfigDict(extra="forbid")

    class_section: str = Field(min_length=1, max_length=32)

    @field_validator("class_section")
    @classmethod
    def _validate_section(cls, value: str) -> str:
        return normalize_class_section(value)


class WSClassroomAnnouncePayload(BaseModel):
    """Inbound `classroom.announce` live message broadcast by an authorized teacher/admin."""

    model_config = ConfigDict(extra="forbid")

    class_section: str = Field(min_length=1, max_length=32)
    message: str = Field(min_length=1, max_length=1000)
    title: str | None = Field(default=None, max_length=160)

    @field_validator("class_section")
    @classmethod
    def _validate_section(cls, value: str) -> str:
        return normalize_class_section(value)

    @field_validator("message")
    @classmethod
    def _strip_message(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Announcement message cannot be blank.")
        return cleaned

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class WSExamSubmitPayload(BaseModel):
    """Inbound `exam.submit` answer frame submitted by an enrolled student."""

    model_config = ConfigDict(extra="forbid")

    exam_id: uuid.UUID
    question_id: uuid.UUID
    selected_option_index: int = Field(ge=0, le=5)
    client_submission_id: str | None = Field(default=None, max_length=64)

    @field_validator("client_submission_id")
    @classmethod
    def _clean_client_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class WSExamSyncPayload(BaseModel):
    """Inbound `exam.sync` recovery request after reconnect/reload."""

    model_config = ConfigDict(extra="forbid")

    exam_id: uuid.UUID


class WSNotificationMarkReadPayload(BaseModel):
    """Inbound `notification.mark_read` frame marking one user notification read."""

    model_config = ConfigDict(extra="forbid")

    notification_id: uuid.UUID


class WSNotificationMarkAllReadPayload(BaseModel):
    """Inbound `notification.mark_all_read` frame clearing all unread alerts."""

    model_config = ConfigDict(extra="forbid")


def parse_inbound_frame(raw_text: str, *, max_bytes: int | None = None) -> WSInboundEnvelope:
    """
    Validates raw WebSocket text frame size BEFORE JSON parsing, then enforces
    the versioned WSInboundEnvelope contract.
    """
    if not isinstance(raw_text, str):
        raise WSProtocolError(
            "UNSUPPORTED_DATA",
            "Only UTF-8 JSON text frames are accepted.",
            close_code=WSCloseCode.UNSUPPORTED_DATA,
        )

    limit = max_bytes if max_bytes is not None else settings.WS_MAX_MESSAGE_BYTES
    byte_len = len(raw_text.encode("utf-8"))
    if byte_len > limit:
        raise WSProtocolError(
            "MESSAGE_TOO_BIG",
            f"Message size {byte_len} bytes exceeds maximum allowed {limit} bytes.",
            close_code=WSCloseCode.MESSAGE_TOO_BIG,
        )

    try:
        decoded = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise WSProtocolError(
            "INVALID_JSON",
            f"Malformed JSON frame: {exc.msg}.",
            close_code=WSCloseCode.INVALID_PAYLOAD,
        ) from exc

    if not isinstance(decoded, dict):
        raise WSProtocolError(
            "INVALID_ENVELOPE",
            "WebSocket JSON payload must be a JSON object.",
            close_code=WSCloseCode.INVALID_PAYLOAD,
        )

    try:
        return WSInboundEnvelope.model_validate(decoded)
    except ValidationError as exc:
        raise WSProtocolError(
            "INVALID_ENVELOPE",
            f"Envelope validation failed: {exc.errors()[0].get('msg', 'invalid fields')}",
            close_code=WSCloseCode.INVALID_PAYLOAD,
        ) from exc


def build_welcome_envelope(
    *,
    connection_id: str,
    heartbeat_interval_seconds: float,
    heartbeat_timeout_seconds: float,
    correlation_id: str | None = None,
    role: str | None = None,
    institution_id: str | None = None,
) -> WSEnvelope:
    payload: dict[str, Any] = {
        "connection_id": connection_id,
        "protocol_version": WS_PROTOCOL_VERSION,
        "heartbeat_interval_seconds": heartbeat_interval_seconds,
        "heartbeat_timeout_seconds": heartbeat_timeout_seconds,
    }
    if role is not None:
        payload["role"] = role
    if institution_id is not None:
        payload["institution_id"] = institution_id
    return WSEnvelope(
        type=WSEventType.SYSTEM_WELCOME,
        correlation_id=correlation_id,
        payload=payload,
    )


def build_ping_envelope(*, correlation_id: str | None = None) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.SYSTEM_PING,
        correlation_id=correlation_id,
        payload={"server_ts": datetime.now(UTC).isoformat()},
    )


def build_pong_envelope(
    *,
    client_ts: Any = None,
    correlation_id: str | None = None,
) -> WSEnvelope:
    payload: dict[str, Any] = {"server_ts": datetime.now(UTC).isoformat()}
    if isinstance(client_ts, str) and len(client_ts) <= 64:
        payload["client_ts"] = client_ts
    return WSEnvelope(
        type=WSEventType.SYSTEM_PONG,
        correlation_id=correlation_id,
        payload=payload,
    )


def build_error_envelope(
    *,
    code: str,
    detail: str,
    correlation_id: str | None = None,
) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.SYSTEM_ERROR,
        correlation_id=correlation_id,
        payload={"code": code, "detail": detail[:256]},
    )


def build_closing_envelope(
    *,
    reason: str,
    correlation_id: str | None = None,
) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.SYSTEM_CLOSING,
        correlation_id=correlation_id,
        payload={"reason": reason},
    )


def build_ai_started_envelope(
    *,
    session_id: str,
    client_turn_id: str,
    correlation_id: str | None = None,
) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.AI_STARTED,
        correlation_id=correlation_id,
        payload={
            "session_id": session_id,
            "client_turn_id": client_turn_id,
        },
    )


def build_ai_token_envelope(
    *,
    session_id: str,
    client_turn_id: str,
    delta: str,
    correlation_id: str | None = None,
) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.AI_TOKEN,
        correlation_id=correlation_id,
        payload={
            "session_id": session_id,
            "client_turn_id": client_turn_id,
            "delta": delta,
        },
    )


def build_ai_done_envelope(
    *,
    session_id: str,
    client_turn_id: str,
    status: str,
    token_count: int = 0,
    grounded: bool | None = None,
    block_reason: str | None = None,
    detail: str | None = None,
    correlation_id: str | None = None,
) -> WSEnvelope:
    payload: dict[str, Any] = {
        "session_id": session_id,
        "client_turn_id": client_turn_id,
        "status": status,
        "token_count": int(token_count),
    }
    if grounded is not None:
        payload["grounded"] = bool(grounded)
    if block_reason:
        payload["block_reason"] = str(block_reason)[:120]
    if detail:
        payload["detail"] = str(detail)[:256]
    return WSEnvelope(
        type=WSEventType.AI_DONE,
        correlation_id=correlation_id,
        payload=payload,
    )


def build_ai_error_envelope(
    *,
    session_id: str | None,
    client_turn_id: str | None,
    code: str,
    detail: str,
    correlation_id: str | None = None,
) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.AI_ERROR,
        correlation_id=correlation_id,
        payload={
            "session_id": session_id,
            "client_turn_id": client_turn_id,
            "code": code,
            "detail": str(detail)[:256],
        },
    )


def build_classroom_joined_envelope(
    *,
    class_section: str,
    member_count: int,
    members: list[dict[str, Any]],
    correlation_id: str | None = None,
) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.CLASSROOM_JOINED,
        correlation_id=correlation_id,
        payload={
            "class_section": class_section,
            "member_count": max(0, int(member_count)),
            "members": members,
        },
    )


def build_classroom_left_envelope(
    *,
    class_section: str,
    correlation_id: str | None = None,
) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.CLASSROOM_LEFT,
        correlation_id=correlation_id,
        payload={"class_section": class_section},
    )


def build_classroom_roster_envelope(
    *,
    class_section: str,
    action: str,
    user_id: str,
    role: str,
    member_count: int,
    members: list[dict[str, Any]],
    correlation_id: str | None = None,
) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.CLASSROOM_ROSTER,
        correlation_id=correlation_id,
        payload={
            "class_section": class_section,
            "action": action,
            "user_id": user_id,
            "role": role,
            "member_count": max(0, int(member_count)),
            "members": members,
        },
    )


def build_classroom_announcement_envelope(
    *,
    institution_id: str,
    class_section: str | None,
    message: str,
    posted_by: str,
    posted_by_role: str,
    title: str | None = None,
    announcement_id: str | None = None,
    correlation_id: str | None = None,
) -> WSEnvelope:
    payload: dict[str, Any] = {
        "institution_id": institution_id,
        "class_section": class_section,
        "message": str(message)[:1000],
        "posted_by": str(posted_by)[:120],
        "posted_by_role": str(posted_by_role)[:32],
    }
    if title:
        payload["title"] = str(title)[:160]
    if announcement_id:
        payload["announcement_id"] = announcement_id
    return WSEnvelope(
        type=WSEventType.CLASSROOM_ANNOUNCEMENT,
        correlation_id=correlation_id,
        payload=payload,
    )


def build_rag_progress_envelope(
    *,
    material_id: str,
    job_id: str,
    status: str,
    stage: str,
    chunk_count: int | None = None,
    subject: str | None = None,
    title: str | None = None,
    error: str | None = None,
    correlation_id: str | None = None,
) -> WSEnvelope:
    payload: dict[str, Any] = {
        "material_id": material_id,
        "job_id": job_id,
        "status": status,
        "stage": stage,
    }
    if chunk_count is not None:
        payload["chunk_count"] = int(chunk_count)
    if subject:
        payload["subject"] = str(subject)[:80]
    if title:
        payload["title"] = str(title)[:160]
    if error:
        payload["error"] = str(error)[:256]
    return WSEnvelope(
        type=WSEventType.RAG_PROGRESS,
        correlation_id=correlation_id,
        payload=payload,
    )


def build_job_status_envelope(
    *,
    job_id: str,
    job_type: str,
    status: str,
    attempt_number: int = 1,
    detail: str | None = None,
    correlation_id: str | None = None,
) -> WSEnvelope:
    payload: dict[str, Any] = {
        "job_id": job_id,
        "job_type": job_type,
        "status": status,
        "attempt_number": int(attempt_number),
    }
    if detail:
        payload["detail"] = str(detail)[:256]
    return WSEnvelope(
        type=WSEventType.JOB_STATUS,
        correlation_id=correlation_id,
        payload=payload,
    )


def build_exam_started_envelope(
    *,
    exam_id: str,
    title: str,
    subject: str,
    class_section: str,
    duration_seconds: int,
    started_at: str | None,
    ends_at: str | None,
    seconds_remaining: int,
    question_count: int,
    total_marks: int,
    correlation_id: str | None = None,
) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.EXAM_STARTED,
        correlation_id=correlation_id,
        payload={
            "exam_id": exam_id,
            "title": str(title)[:160],
            "subject": str(subject)[:80],
            "class_section": class_section,
            "duration_seconds": int(duration_seconds),
            "started_at": started_at,
            "ends_at": ends_at,
            "seconds_remaining": max(0, int(seconds_remaining)),
            "question_count": int(question_count),
            "total_marks": int(total_marks),
        },
    )


def build_exam_question_envelope(
    *,
    exam_id: str,
    question_id: str,
    question_order: int,
    prompt_text: str,
    options: list[str],
    marks: int,
    correlation_id: str | None = None,
) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.EXAM_QUESTION,
        correlation_id=correlation_id,
        payload={
            "exam_id": exam_id,
            "question_id": question_id,
            "question_order": int(question_order),
            "prompt_text": prompt_text,
            "options": list(options),
            "marks": int(marks),
        },
    )


def build_exam_tick_envelope(
    *,
    exam_id: str,
    seconds_remaining: int,
    correlation_id: str | None = None,
) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.EXAM_TICK,
        correlation_id=correlation_id,
        payload={
            "exam_id": exam_id,
            "seconds_remaining": max(0, int(seconds_remaining)),
            "server_ts": datetime.now(UTC).isoformat(),
        },
    )


def build_exam_receipt_envelope(
    *,
    exam_id: str,
    question_id: str,
    submission_id: str | None,
    status: str,
    selected_option_index: int,
    submitted_at: str,
    client_submission_id: str | None = None,
    correlation_id: str | None = None,
) -> WSEnvelope:
    payload: dict[str, Any] = {
        "exam_id": exam_id,
        "question_id": question_id,
        "submission_id": submission_id,
        "status": status,
        "selected_option_index": int(selected_option_index),
        "submitted_at": submitted_at,
    }
    if client_submission_id:
        payload["client_submission_id"] = client_submission_id
    return WSEnvelope(
        type=WSEventType.EXAM_RECEIPT,
        correlation_id=correlation_id,
        payload=payload,
    )


def build_exam_progress_envelope(
    *,
    exam_id: str,
    question_id: str,
    submission_count: int,
    participant_count: int,
    correlation_id: str | None = None,
) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.EXAM_PROGRESS,
        correlation_id=correlation_id,
        payload={
            "exam_id": exam_id,
            "question_id": question_id,
            "submission_count": int(submission_count),
            "participant_count": int(participant_count),
        },
    )


def build_exam_ended_envelope(
    *,
    exam_id: str,
    class_section: str,
    ended_at: str | None,
    questions: list[dict[str, Any]],
    correlation_id: str | None = None,
) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.EXAM_ENDED,
        correlation_id=correlation_id,
        payload={
            "exam_id": exam_id,
            "class_section": class_section,
            "ended_at": ended_at,
            "seconds_remaining": 0,
            "questions": questions,
        },
    )


def build_exam_state_envelope(
    *,
    state_payload: dict[str, Any],
    correlation_id: str | None = None,
) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.EXAM_STATE,
        correlation_id=correlation_id,
        payload=state_payload,
    )


def build_notification_created_envelope(
    *,
    notification: dict[str, Any],
    unread_count: int | None = None,
    correlation_id: str | None = None,
) -> WSEnvelope:
    payload: dict[str, Any] = {"notification": notification}
    if unread_count is not None:
        payload["unread_count"] = max(0, int(unread_count))
    return WSEnvelope(
        type=WSEventType.NOTIFICATION_CREATED,
        correlation_id=correlation_id,
        payload=payload,
    )


def build_notification_read_envelope(
    *,
    notification_id: str,
    read_at: str,
    unread_count: int,
    correlation_id: str | None = None,
) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.NOTIFICATION_READ,
        correlation_id=correlation_id,
        payload={
            "notification_id": notification_id,
            "read_at": read_at,
            "unread_count": max(0, int(unread_count)),
        },
    )


def build_notification_read_all_envelope(
    *,
    marked_count: int,
    unread_count: int = 0,
    correlation_id: str | None = None,
) -> WSEnvelope:
    return WSEnvelope(
        type=WSEventType.NOTIFICATION_READ_ALL,
        correlation_id=correlation_id,
        payload={
            "marked_count": max(0, int(marked_count)),
            "unread_count": max(0, int(unread_count)),
        },
    )
