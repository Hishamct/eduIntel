"""
backend/app/realtime/auth.py

Phase 9 Step 9.2: WebSocket Ephemeral Ticket Authentication, CSWSH Origin Validation,
Short-Lived DB Identity Re-Verification, and Per-Message RBAC Authorization.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import re
import secrets
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException, WebSocket, status
from pydantic import BaseModel
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal, get_db
from app.core.redis import RedisUnavailableError, build_global_redis_key, redis_manager
from app.core.tenant import TenantContext
from app.institutions.models import Institution, InstitutionMembership
from app.observability.metrics import record_ws_ticket
from app.realtime.schemas import WSEventType
from app.users.models import User

logger = logging.getLogger("app.realtime.auth")

_TICKET_FORMAT_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")
_MAX_LOCAL_TICKETS = 10_000

_SERVER_ONLY_EVENTS: frozenset[str] = frozenset(
    {
        WSEventType.SYSTEM_WELCOME,
        WSEventType.SYSTEM_ERROR,
        WSEventType.SYSTEM_CLOSING,
        "job.status",
        "rag.progress",
        "notification.created",
        "notification.read",
        "notification.read_all",
        "ai.started",
        "ai.token",
        "ai.done",
        "ai.error",
        "presence.state",
        "classroom.joined",
        "classroom.left",
        "classroom.roster",
        "classroom.announcement",
        "exam.started",
        "exam.question",
        "exam.tick",
        "exam.receipt",
        "exam.progress",
        "exam.ended",
        "exam.state",
    }
)

_ROLE_INBOUND_CAPABILITIES: dict[str, frozenset[str]] = {
    WSEventType.SYSTEM_PING: frozenset({"student", "teacher", "admin", "platform_admin"}),
    WSEventType.SYSTEM_PONG: frozenset({"student", "teacher", "admin", "platform_admin"}),
    WSEventType.SYSTEM_ACK: frozenset({"student", "teacher", "admin", "platform_admin"}),
    "ai.prompt": frozenset({"student"}),
    "ai.cancel": frozenset({"student"}),
    "classroom.join": frozenset({"student", "teacher", "admin", "platform_admin"}),
    "classroom.leave": frozenset({"student", "teacher", "admin", "platform_admin"}),
    "classroom.announce": frozenset({"teacher", "admin", "platform_admin"}),
    "exam.submit": frozenset({"student"}),
    "exam.sync": frozenset({"student", "teacher", "admin", "platform_admin"}),
    "notification.mark_read": frozenset({"student", "teacher", "admin", "platform_admin"}),
    "notification.mark_all_read": frozenset({"student", "teacher", "admin", "platform_admin"}),
    "session.typing": frozenset({"student", "teacher", "admin", "platform_admin"}),
}


@dataclass(frozen=True)
class WSIdentityContext:
    """Server-verified identity bound permanently to an authenticated WebSocket."""

    user_id: uuid.UUID
    institution_id: uuid.UUID
    role: str
    is_platform_admin: bool
    correlation_id: str
    authenticated_at: datetime


class WSTicketResponse(BaseModel):
    ticket: str
    expires_in_seconds: int
    ws_path: str = "/ws"
    institution_id: str
    role: str


def _hash_ticket(raw_ticket: str) -> str:
    return hashlib.sha256(raw_ticket.encode("utf-8")).hexdigest()


def _normalize_origin(raw_origin: str | None) -> str | None:
    if not raw_origin or not isinstance(raw_origin, str):
        return None
    stripped = raw_origin.strip()
    if not stripped:
        return None
    parsed = urlparse(stripped)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc:
        return None
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def validate_websocket_origin(websocket: WebSocket) -> bool:
    """
    Protects against Cross-Site WebSocket Hijacking (CSWSH) since Starlette's
    CORSMiddleware does not enforce browser Origin rules on WebSocket upgrades.
    """
    raw_origin = websocket.headers.get("origin")
    if raw_origin is None:
        return not bool(getattr(settings, "WS_REQUIRE_ORIGIN_HEADER", False))

    normalized = _normalize_origin(raw_origin)
    if normalized is None:
        return False

    configured_origins = list(getattr(settings, "CORS_ORIGINS", []))
    frontend_url = getattr(settings, "FRONTEND_BASE_URL", None)
    if frontend_url:
        configured_origins.append(frontend_url)

    allowed = {
        norm
        for candidate in configured_origins
        if (norm := _normalize_origin(candidate)) is not None
    }
    return normalized in allowed


class WSTicketStore:
    """
    Stores single-use opaque WebSocket handshake tickets keyed strictly by
    SHA-256 digest in Redis (`SET EX` + atomic `GETDEL`). Falls back to a
    bounded in-memory map strictly when permitted in non-production environments.
    """

    def __init__(self) -> None:
        self._local_lock = asyncio.Lock()
        self._local_tickets: dict[str, tuple[float, str]] = {}

    @property
    def allow_in_memory_fallback(self) -> bool:
        if settings.is_production:
            return False
        explicit = getattr(settings, "WS_TICKET_ALLOW_IN_MEMORY_FALLBACK", None)
        if explicit is not None:
            return bool(explicit)
        return True

    def _prune_expired_local_locked(self, now_monotonic: float) -> None:
        expired = [k for k, (exp, _) in self._local_tickets.items() if exp <= now_monotonic]
        for key in expired:
            self._local_tickets.pop(key, None)

    async def issue_ticket(self, tenant: TenantContext) -> tuple[str, int]:
        raw_ticket = secrets.token_urlsafe(32)
        digest = _hash_ticket(raw_ticket)
        ttl = int(getattr(settings, "WS_TICKET_TTL_SECONDS", 30))
        payload_json = json.dumps(
            {
                "user_id": str(tenant.user_id),
                "institution_id": str(tenant.institution_id),
                "role": tenant.role,
                "is_platform_admin": bool(tenant.is_platform_admin),
                "issued_at": datetime.now(UTC).isoformat(),
            }
        )
        redis_key = build_global_redis_key("ws_ticket", digest)

        try:
            async with redis_manager.client_context() as client:
                await client.set(redis_key, payload_json, ex=ttl)
            record_ws_ticket("issued")
            return raw_ticket, ttl
        except (RedisUnavailableError, RedisError, OSError) as exc:
            if not self.allow_in_memory_fallback:
                record_ws_ticket("unavailable")
                logger.error("Redis unavailable while issuing WebSocket ticket: %s", exc)
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Real-time authentication service temporarily unavailable.",
                ) from exc

            logger.warning("Redis unavailable; using dev/test in-memory WS ticket store: %s", exc)
            now_mono = time.monotonic()
            async with self._local_lock:
                self._prune_expired_local_locked(now_mono)
                if len(self._local_tickets) >= _MAX_LOCAL_TICKETS:
                    oldest_key = min(
                        self._local_tickets,
                        key=lambda k: self._local_tickets[k][0],
                    )
                    self._local_tickets.pop(oldest_key, None)
                self._local_tickets[digest] = (now_mono + ttl, payload_json)
            record_ws_ticket("issued")
            return raw_ticket, ttl

    async def consume_ticket(self, raw_ticket: str | None) -> dict[str, Any] | None:
        if not raw_ticket or not isinstance(raw_ticket, str):
            record_ws_ticket("rejected_invalid")
            return None
        candidate = raw_ticket.strip()
        if not _TICKET_FORMAT_RE.fullmatch(candidate):
            record_ws_ticket("rejected_invalid")
            return None

        digest = _hash_ticket(candidate)
        redis_key = build_global_redis_key("ws_ticket", digest)
        raw_payload: str | bytes | None = None

        try:
            async with redis_manager.client_context() as client:
                raw_payload = await client.getdel(redis_key)
        except (RedisUnavailableError, RedisError, OSError) as exc:
            if not self.allow_in_memory_fallback:
                record_ws_ticket("unavailable")
                logger.error("Redis unavailable while verifying WebSocket ticket: %s", exc)
                return None
            raw_payload = None

        if raw_payload is None and self.allow_in_memory_fallback:
            now_mono = time.monotonic()
            async with self._local_lock:
                self._prune_expired_local_locked(now_mono)
                entry = self._local_tickets.pop(digest, None)
                if entry is not None and entry[0] > now_mono:
                    raw_payload = entry[1]

        if raw_payload is None:
            record_ws_ticket("rejected_invalid")
            return None

        if isinstance(raw_payload, bytes):
            raw_payload = raw_payload.decode("utf-8", errors="ignore")

        try:
            decoded = json.loads(raw_payload)
        except json.JSONDecodeError:
            record_ws_ticket("rejected_invalid")
            return None

        if not isinstance(decoded, dict):
            record_ws_ticket("rejected_invalid")
            return None

        record_ws_ticket("consumed")
        return decoded

    async def clear_for_tests(self) -> None:
        async with self._local_lock:
            self._local_tickets.clear()


ws_ticket_store = WSTicketStore()


@asynccontextmanager
async def _open_short_lived_db_session(websocket: WebSocket) -> AsyncIterator[AsyncSession]:
    """
    Opens a short-lived AsyncSession solely for handshake identity verification,
    supporting FastAPI `get_db` dependency overrides in tests while never holding
    a connection across an open WebSocket's lifetime.
    """
    app_obj = getattr(websocket, "app", None)
    overrides = getattr(app_obj, "dependency_overrides", {}) or {}
    override_fn = overrides.get(get_db)

    if override_fn is not None:
        dep_result = override_fn()
        if inspect.isasyncgen(dep_result):
            try:
                session = await anext(dep_result)
                yield session
            finally:
                await dep_result.aclose()
            return
        if inspect.isawaitable(dep_result):
            session = await dep_result
            yield session
            return

    async with AsyncSessionLocal() as session:
        yield session


async def verify_identity_active_in_db(
    websocket: WebSocket,
    claims: dict[str, Any],
    *,
    correlation_id: str,
) -> tuple[WSIdentityContext | None, str]:
    """
    Re-checks active User, Institution, and InstitutionMembership status in PG
    and derives the fresh DB role before opening the long-lived socket loop.
    Returns `(WSIdentityContext, denial_reason)`.
    """
    try:
        user_uuid = uuid.UUID(str(claims.get("user_id", "")))
        inst_uuid = uuid.UUID(str(claims.get("institution_id", "")))
    except (ValueError, TypeError):
        return None, "invalid_claims"

    async with _open_short_lived_db_session(websocket) as db:
        user = (await db.execute(select(User).where(User.id == user_uuid))).scalar_one_or_none()
        if user is None or not user.is_active:
            return None, "inactive_user"

        inst = (
            await db.execute(select(Institution).where(Institution.id == inst_uuid))
        ).scalar_one_or_none()
        if inst is None or not inst.is_active:
            return None, "inactive_institution"

        is_platform_admin = bool(getattr(user, "is_platform_admin", False))
        effective_role = "platform_admin" if is_platform_admin else None

        if not is_platform_admin:
            membership = (
                await db.execute(
                    select(InstitutionMembership).where(
                        InstitutionMembership.institution_id == inst_uuid,
                        InstitutionMembership.user_id == user_uuid,
                        InstitutionMembership.status == "active",
                    )
                )
            ).scalar_one_or_none()
            if membership is None:
                return None, "membership_revoked"
            effective_role = membership.role

    return (
        WSIdentityContext(
            user_id=user_uuid,
            institution_id=inst_uuid,
            role=effective_role or str(claims.get("role", "student")),
            is_platform_admin=is_platform_admin,
            correlation_id=correlation_id,
            authenticated_at=datetime.now(UTC),
        ),
        "",
    )


def authorize_inbound_event(identity: WSIdentityContext, event_type: str) -> tuple[bool, str]:
    """
    Per-message RBAC gate enforced against server-verified `WSIdentityContext`.
    Blocks client emission of server-only events and role-restricted actions.
    """
    normalized = (event_type or "").strip().lower()
    if normalized in _SERVER_ONLY_EVENTS:
        return False, f"Clients cannot emit server-originated event '{normalized}'."

    allowed_roles = _ROLE_INBOUND_CAPABILITIES.get(normalized)
    if allowed_roles is None:
        return False, f"Event type '{normalized}' is not permitted."

    if identity.role not in allowed_roles:
        return False, f"Role '{identity.role}' is not authorized to emit '{normalized}'."

    return True, ""
