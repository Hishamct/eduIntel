"""
backend/app/realtime/router.py

Phase 9 Steps 9.1 & 9.2: Authenticated WebSocket Handshake, Ticket Minting Endpoint,
CSWSH Origin Validation, Per-Message RBAC & Lifecycle Management.

Notes:
- Starlette/FastAPI `@app.middleware("http")` and `CORSMiddleware` do NOT enforce
  maintenance mode, correlation binding, or browser Origin restrictions on
  WebSocket upgrades; all three are verified explicitly before `accept()`.
- Handshake DB re-verification runs in a short-lived transaction and closes the
  `AsyncSession` completely before entering the long-lived socket receive loop.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from opentelemetry.trace import SpanKind

from app.core import maintenance
from app.core.config import settings
from app.core.rate_limiter import resolve_client_ip, ws_handshake_limiter, ws_ticket_limiter
from app.core.tenant import TenantContext, get_tenant_context
from app.observability.logging import (
    reset_correlation_id,
    resolve_or_generate_correlation_id,
    set_correlation_id,
)
from app.observability.metrics import (
    record_ws_connection,
    record_ws_drop,
    record_ws_message,
)
from app.observability.otel import get_tracer
from app.realtime.ai_stream import ws_assistant_coordinator
from app.realtime.auth import (
    WSTicketResponse,
    authorize_inbound_event,
    validate_websocket_origin,
    verify_identity_active_in_db,
    ws_ticket_store,
)
from app.realtime.classroom import classroom_service
from app.realtime.exams import ws_exam_coordinator
from app.realtime.manager import ManagedConnection, websocket_manager
from app.realtime.notifications import ws_notification_coordinator
from app.realtime.schemas import (
    STEP_9_1_ALLOWED_INBOUND_TYPES,
    WSCloseCode,
    WSEventType,
    WSProtocolError,
    build_error_envelope,
    build_pong_envelope,
    parse_inbound_frame,
)
from app.users.dependencies import get_current_user
from app.users.models import User

logger = logging.getLogger("app.realtime.router")
router = APIRouter(tags=["Realtime"])

_MAX_CONSECUTIVE_PROTOCOL_ERRORS = 5


def _emit_lifecycle_span(
    name: str,
    *,
    connection_id: str,
    correlation_id: str,
    extra: dict | None = None,
) -> None:
    tracer = get_tracer("app.realtime")
    attrs = {
        "ws.connection_id": connection_id,
        "correlation_id": correlation_id,
    }
    if extra:
        attrs.update(extra)
    with tracer.start_as_current_span(name, kind=SpanKind.SERVER, attributes=attrs):
        return


async def _handle_inbound_text(
    conn: ManagedConnection,
    raw_text: str,
    correlation_id: str,
) -> tuple[bool, WSCloseCode | None, str]:
    """
    Parses, authenticates via per-message RBAC, and handles one inbound text frame.
    Returns `(is_valid_protocol_frame, fatal_close_code, close_detail)`.
    """
    try:
        envelope = parse_inbound_frame(raw_text)
    except WSProtocolError as exc:
        drop_reason = (
            "oversized" if exc.close_code == WSCloseCode.MESSAGE_TOO_BIG else "invalid_schema"
        )
        record_ws_drop(drop_reason)
        if exc.close_code in (WSCloseCode.MESSAGE_TOO_BIG, WSCloseCode.UNSUPPORTED_DATA):
            return False, exc.close_code, exc.detail
        websocket_manager.enqueue_envelope(
            conn,
            build_error_envelope(
                code=exc.code,
                detail=exc.detail,
                correlation_id=correlation_id,
            ),
        )
        return False, None, exc.detail

    conn.mark_activity()
    record_ws_message("inbound", envelope.type)

    if conn.identity is None:
        return False, WSCloseCode.UNAUTHORIZED, "Unauthenticated connection"

    authorized, authz_reason = authorize_inbound_event(conn.identity, envelope.type)
    if not authorized:
        record_ws_drop("forbidden_event")
        websocket_manager.enqueue_envelope(
            conn,
            build_error_envelope(
                code="FORBIDDEN_EVENT",
                detail=authz_reason,
                correlation_id=envelope.correlation_id or correlation_id,
            ),
        )
        return False, None, authz_reason

    supported_types = STEP_9_1_ALLOWED_INBOUND_TYPES | {
        WSEventType.AI_PROMPT,
        WSEventType.AI_CANCEL,
        WSEventType.CLASSROOM_JOIN,
        WSEventType.CLASSROOM_LEAVE,
        WSEventType.CLASSROOM_ANNOUNCE,
        WSEventType.EXAM_SUBMIT,
        WSEventType.EXAM_SYNC,
        WSEventType.NOTIFICATION_MARK_READ,
        WSEventType.NOTIFICATION_MARK_ALL_READ,
    }
    if envelope.type not in supported_types:
        websocket_manager.enqueue_envelope(
            conn,
            build_error_envelope(
                code="UNSUPPORTED_EVENT_TYPE",
                detail=f"Event type '{envelope.type}' is not enabled on this endpoint yet.",
                correlation_id=envelope.correlation_id or correlation_id,
            ),
        )
        return True, None, ""

    if envelope.type == WSEventType.SYSTEM_PING:
        websocket_manager.enqueue_envelope(
            conn,
            build_pong_envelope(
                client_ts=envelope.payload.get("client_ts"),
                correlation_id=envelope.correlation_id or correlation_id,
            ),
        )
    elif envelope.type == WSEventType.AI_PROMPT:
        await ws_assistant_coordinator.handle_prompt(conn, envelope)
    elif envelope.type == WSEventType.AI_CANCEL:
        await ws_assistant_coordinator.handle_cancel(conn, envelope)
    elif envelope.type == WSEventType.CLASSROOM_JOIN:
        ok = await classroom_service.handle_join(conn, envelope)
        return ok, None, ""
    elif envelope.type == WSEventType.CLASSROOM_LEAVE:
        ok = await classroom_service.handle_leave(conn, envelope)
        return ok, None, ""
    elif envelope.type == WSEventType.CLASSROOM_ANNOUNCE:
        ok = await classroom_service.handle_announce(conn, envelope)
        return ok, None, ""
    elif envelope.type == WSEventType.EXAM_SUBMIT:
        ok = await ws_exam_coordinator.handle_submit(conn, envelope)
        return ok, None, ""
    elif envelope.type == WSEventType.EXAM_SYNC:
        ok = await ws_exam_coordinator.handle_sync(conn, envelope)
        return ok, None, ""
    elif envelope.type == WSEventType.NOTIFICATION_MARK_READ:
        ok = await ws_notification_coordinator.handle_mark_read(conn, envelope)
        return ok, None, ""
    elif envelope.type == WSEventType.NOTIFICATION_MARK_ALL_READ:
        ok = await ws_notification_coordinator.handle_mark_all_read(conn, envelope)
        return ok, None, ""

    return True, None, ""


@router.post(
    "/ws/ticket",
    response_model=WSTicketResponse,
    dependencies=[Depends(ws_ticket_limiter)],
)
async def issue_websocket_ticket(
    current_user: User = Depends(get_current_user),  # noqa: ARG001
    tenant: TenantContext = Depends(get_tenant_context),
) -> WSTicketResponse:
    """
    Exchanges an authenticated HTTP session (HttpOnly cookie or Bearer JWT) plus
    server-verified TenantContext for a single-use short-lived WebSocket handshake ticket.
    """
    ticket, ttl = await ws_ticket_store.issue_ticket(tenant)
    return WSTicketResponse(
        ticket=ticket,
        expires_in_seconds=ttl,
        ws_path="/ws",
        institution_id=str(tenant.institution_id),
        role=tenant.role,
    )


async def _reject_handshake(
    websocket: WebSocket,
    *,
    code: WSCloseCode,
    reason: str,
    outcome: str,
) -> None:
    record_ws_connection(outcome)
    await websocket.close(code=int(code), reason=reason[:120])


@router.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket) -> None:
    """
    Authenticated multi-tenant WebSocket lifecycle endpoint (`?ticket=<single-use>`).
    Fails closed (`4401`/`4403`) on missing/reused tickets, non-allowlisted Origins,
    or inactive user/institution memberships.
    """
    raw_corr = websocket.headers.get("x-correlation-id") or websocket.query_params.get(
        "correlation_id"
    )
    correlation_id = resolve_or_generate_correlation_id(raw_corr)
    corr_token = set_correlation_id(correlation_id)

    try:
        if not settings.WS_ENABLED:
            await _reject_handshake(
                websocket,
                code=WSCloseCode.TRY_AGAIN_LATER,
                reason="WebSocket disabled",
                outcome="rejected_disabled",
            )
            return

        if maintenance.is_maintenance_mode():
            await _reject_handshake(
                websocket,
                code=WSCloseCode.TRY_AGAIN_LATER,
                reason="Maintenance mode active",
                outcome="rejected_maintenance",
            )
            return

        if not validate_websocket_origin(websocket):
            await _reject_handshake(
                websocket,
                code=WSCloseCode.FORBIDDEN,
                reason="Origin not permitted",
                outcome="rejected_origin",
            )
            return

        client_ip = resolve_client_ip(websocket, ws_handshake_limiter.trusted_proxies)
        allowed_rate, _, _, _ = await ws_handshake_limiter.check_and_consume(
            bucket_id=client_ip
        )
        if not allowed_rate:
            await _reject_handshake(
                websocket,
                code=WSCloseCode.TRY_AGAIN_LATER,
                reason="Handshake rate limit exceeded",
                outcome="rejected_rate_limit",
            )
            return

        raw_ticket = websocket.query_params.get("ticket")
        claims = await ws_ticket_store.consume_ticket(raw_ticket)
        if claims is None:
            await _reject_handshake(
                websocket,
                code=WSCloseCode.UNAUTHORIZED,
                reason="Invalid or expired WebSocket ticket",
                outcome="rejected_unauthorized",
            )
            return

        identity, denial_reason = await verify_identity_active_in_db(
            websocket,
            claims,
            correlation_id=correlation_id,
        )
        if identity is None:
            close_code = (
                WSCloseCode.FORBIDDEN
                if denial_reason in {"inactive_institution", "membership_revoked"}
                else WSCloseCode.UNAUTHORIZED
            )
            outcome = (
                "rejected_forbidden"
                if close_code == WSCloseCode.FORBIDDEN
                else "rejected_unauthorized"
            )
            await _reject_handshake(
                websocket,
                code=close_code,
                reason="Access denied or session revoked",
                outcome=outcome,
            )
            return

        conn = await websocket_manager.connect(
            websocket,
            correlation_id=correlation_id,
            identity=identity,
        )
        if conn is None:
            return

        _emit_lifecycle_span(
            "ws.connect",
            connection_id=conn.connection_id,
            correlation_id=correlation_id,
            extra={"ws.role": identity.role},
        )

        disconnect_reason = "client_close"
        invalid_streak = 0
        try:
            while not conn.is_closed:
                message = await websocket.receive()
                msg_type = message.get("type")
                if msg_type == "websocket.disconnect":
                    disconnect_reason = "client_close"
                    break

                if message.get("bytes") is not None:
                    record_ws_drop("unsupported_binary")
                    disconnect_reason = "protocol_error"
                    await websocket_manager.close_connection(
                        conn.connection_id,
                        code=WSCloseCode.UNSUPPORTED_DATA,
                        close_reason="Binary frames unsupported",
                        metric_reason="protocol_error",
                    )
                    return

                raw_text = message.get("text")
                if raw_text is None:
                    continue

                ok, fatal_code, fatal_detail = await _handle_inbound_text(
                    conn,
                    raw_text,
                    correlation_id,
                )
                if fatal_code is not None:
                    disconnect_reason = "protocol_error"
                    await websocket_manager.close_connection(
                        conn.connection_id,
                        code=fatal_code,
                        close_reason=fatal_detail,
                        metric_reason="protocol_error",
                    )
                    return

                if ok:
                    invalid_streak = 0
                else:
                    invalid_streak += 1
                    if invalid_streak >= _MAX_CONSECUTIVE_PROTOCOL_ERRORS:
                        disconnect_reason = "protocol_error"
                        await websocket_manager.close_connection(
                            conn.connection_id,
                            code=WSCloseCode.POLICY_VIOLATION,
                            close_reason="Too many malformed or unauthorized frames",
                            metric_reason="protocol_error",
                        )
                        return
        except WebSocketDisconnect:
            disconnect_reason = "client_close"
        except Exception as exc:
            logger.warning(
                "WebSocket receive loop failed connection_id=%s error=%s",
                conn.connection_id,
                exc,
            )
            disconnect_reason = "error"
        finally:
            await ws_assistant_coordinator.cancel_for_disconnect(conn.connection_id)
            await websocket_manager.disconnect(conn.connection_id, reason=disconnect_reason)
            _emit_lifecycle_span(
                "ws.disconnect",
                connection_id=conn.connection_id,
                correlation_id=correlation_id,
                extra={"ws.disconnect_reason": disconnect_reason},
            )
    finally:
        reset_correlation_id(corr_token)


@router.get("/health/ws")
async def websocket_health():
    """Low-cardinality readiness/connection summary probe (zero PII)."""
    return websocket_manager.snapshot()
