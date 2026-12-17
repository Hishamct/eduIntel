"""
Security, RBAC, Multi-Tenant Binding & Revocation tests for Phase 9 Step 9.2.
"""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.core.config import Settings, settings
from app.core.database import get_db
from app.core.rate_limiter import reset_all_rate_limiters, ws_handshake_limiter
from app.core.redis import RedisUnavailableError, build_global_redis_key, redis_manager
from app.core.tenant import TenantContext
from app.main import app
from app.observability.metrics import render_all_prometheus_metrics, reset_metrics
from app.realtime.auth import (
    WSIdentityContext,
    authorize_inbound_event,
    verify_identity_active_in_db,
    ws_ticket_store,
)
from app.realtime.manager import websocket_manager
from app.realtime.schemas import WSCloseCode
from tests.conftest import _provision_user


class _StubWebSocket:
    def __init__(self, app_obj=None) -> None:
        self.app = app_obj
        self.accepted = False
        self.closed = False
        self.close_code = None
        self.sent_texts: list[str] = []

    async def accept(self) -> None:
        self.accepted = True

    async def send_text(self, text: str) -> None:
        self.sent_texts.append(text)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_code = code


@pytest.fixture(autouse=True)
def _reset_step92_state():
    reset_metrics()
    reset_all_rate_limiters()
    websocket_manager._draining = False
    yield
    reset_metrics()
    reset_all_rate_limiters()


@pytest.mark.asyncio
async def test_ticket_issue_and_single_use_getdel_atomicity(client, db_connection):
    await redis_manager.initialize()
    inst_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
    token_student = await _provision_user(db_connection, role="student", institution_id=inst_id)

    # 1. Unauthenticated ticket request fails 401
    unauth = await client.post("/ws/ticket")
    assert unauth.status_code == 401

    # 2. HttpOnly cookie auth mints opaque ticket bound to server tenant & role
    client.cookies.set(settings.AUTH_COOKIE_NAME, token_student)
    resp = await client.post("/ws/ticket")
    assert resp.status_code == 200
    body = resp.json()
    raw_ticket = body["ticket"]
    assert body["ws_path"] == "/ws"
    assert body["institution_id"] == str(inst_id)
    assert body["role"] == "student"
    assert body["expires_in_seconds"] == settings.WS_TICKET_TTL_SECONDS

    # 3. Verify Redis stores SHA-256 digest only (never raw ticket plaintext)
    digest = hashlib.sha256(raw_ticket.encode("utf-8")).hexdigest()
    redis_key = build_global_redis_key("ws_ticket", digest)
    if redis_manager.is_reachable:
        async with redis_manager.client_context() as r:
            stored = await r.get(redis_key)
            assert stored is not None
            assert raw_ticket not in str(stored)

    # 4. Concurrent race on consume_ticket allows strictly ONE winner
    outcomes = await asyncio.gather(*(ws_ticket_store.consume_ticket(raw_ticket) for _ in range(10)))
    winners = [o for o in outcomes if o is not None]
    assert len(winners) == 1
    assert winners[0]["role"] == "student"
    assert winners[0]["institution_id"] == str(inst_id)

    # 5. Spoofed X-Institution-Id to another school fails 403
    foreign_inst = uuid.uuid4()
    spoof_resp = await client.post(
        "/ws/ticket",
        headers={"X-Institution-Id": str(foreign_inst)},
    )
    assert spoof_resp.status_code == 403

    await ws_ticket_store.clear_for_tests()


@pytest.mark.asyncio
async def test_verify_identity_active_in_db_and_session_closes_immediately(db_connection):
    inst_id = uuid.uuid4()
    token_teacher = await _provision_user(db_connection, role="teacher", institution_id=inst_id)
    from app.auth.security import decode_access_token

    user_id = uuid.UUID(decode_access_token(token_teacher)["sub"])
    session = AsyncSession(
        bind=db_connection,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )

    closed_states: list[bool] = []

    async def _tracked_db_override():
        try:
            yield session
        finally:
            await session.close()
            closed_states.append(True)

    app.dependency_overrides[get_db] = _tracked_db_override
    try:
        ws = _StubWebSocket(app_obj=app)
        claims = {
            "user_id": str(user_id),
            "institution_id": str(inst_id),
            "role": "student",  # intentionally stale vs DB role ("teacher")
            "is_platform_admin": False,
        }
        identity, reason = await verify_identity_active_in_db(
            ws,  # type: ignore[arg-type]
            claims,
            correlation_id="corr-verify-9201",
        )
        assert identity is not None
        assert reason == ""
        assert identity.role == "teacher"
        assert closed_states == [True]  # Session closed immediately after handshake lookup

        # Revoke membership in DB -> next check fails with membership_revoked
        await session.execute(
            text(
                "UPDATE institution_memberships SET status = 'suspended' "
                "WHERE institution_id = :i AND user_id = :u"
            ),
            {"i": str(inst_id), "u": str(user_id)},
        )
        await session.flush()
        identity2, reason2 = await verify_identity_active_in_db(
            ws,  # type: ignore[arg-type]
            claims,
            correlation_id="corr-verify-9202",
        )
        assert identity2 is None
        assert reason2 == "membership_revoked"

        # Restore membership, suspend institution -> inactive_institution
        await session.execute(
            text(
                "UPDATE institution_memberships SET status = 'active' "
                "WHERE institution_id = :i AND user_id = :u"
            ),
            {"i": str(inst_id), "u": str(user_id)},
        )
        await session.execute(
            text("UPDATE institutions SET is_active = false WHERE id = :i"),
            {"i": str(inst_id)},
        )
        await session.flush()
        identity3, reason3 = await verify_identity_active_in_db(
            ws,  # type: ignore[arg-type]
            claims,
            correlation_id="corr-verify-9203",
        )
        assert identity3 is None
        assert reason3 == "inactive_institution"
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_ticket_store_fails_closed_in_production_without_redis(monkeypatch):
    with pytest.raises(ValidationError):
        Settings(
            DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/eduintel_test",
            ENVIRONMENT="production",
            WS_TICKET_ALLOW_IN_MEMORY_FALLBACK=True,
        )

    monkeypatch.setattr(settings, "ENVIRONMENT", "production")

    async def _fail_redis(*args, **kwargs):
        raise RedisUnavailableError("Redis offline")

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _broken_ctx():
        raise RedisUnavailableError("Redis offline")
        yield  # pragma: no cover

    monkeypatch.setattr(redis_manager, "client_context", _broken_ctx)
    ctx = TenantContext(
        institution_id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        role="student",
    )
    with pytest.raises(HTTPException) as exc_info:
        await ws_ticket_store.issue_ticket(ctx)
    assert exc_info.value.status_code == 503


def test_cswsh_origin_validation_and_handshake_rate_limit(monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr("app.core.rate_limiter.ws_handshake_limiter._use_redis_override", False)

    # 1. Cross-origin browser request blocked fail-closed with 4403
    with pytest.raises(WebSocketDisconnect) as exc_origin:
        with client.websocket_connect(
            "/ws?ticket=unused_but_checked_after_origin",
            headers={"Origin": "https://evil-cswsh.attacker.com"},
        ):
            pass
    assert exc_origin.value.code == WSCloseCode.FORBIDDEN

    # 2. Missing Origin rejected only when WS_REQUIRE_ORIGIN_HEADER=True
    monkeypatch.setattr(settings, "WS_REQUIRE_ORIGIN_HEADER", True)
    with pytest.raises(WebSocketDisconnect) as exc_missing_orig:
        with client.websocket_connect("/ws"):
            pass
    assert exc_missing_orig.value.code == WSCloseCode.FORBIDDEN
    monkeypatch.setattr(settings, "WS_REQUIRE_ORIGIN_HEADER", False)

    # 3. Handshake rate limit enforced per IP
    monkeypatch.setattr(ws_handshake_limiter, "requests_limit", 2)
    monkeypatch.setattr(ws_handshake_limiter._fallback, "requests_limit", 2)
    ws_handshake_limiter.reset()
    for _ in range(2):
        with pytest.raises(WebSocketDisconnect) as exc_unauth:
            with client.websocket_connect("/ws", headers={"Origin": "http://localhost:5173"}):
                pass
        assert exc_unauth.value.code == WSCloseCode.UNAUTHORIZED

    with pytest.raises(WebSocketDisconnect) as exc_rl:
        with client.websocket_connect("/ws", headers={"Origin": "http://localhost:5173"}):
            pass
    assert exc_rl.value.code == WSCloseCode.TRY_AGAIN_LATER

    metrics_text = render_all_prometheus_metrics()
    assert 'eduintel_ws_connections_total{outcome="rejected_origin"}' in metrics_text
    assert 'eduintel_ws_connections_total{outcome="rejected_rate_limit"}' in metrics_text


def test_per_message_rbac_blocks_privilege_escalation(monkeypatch):
    user_id = uuid.UUID("22222222-2222-2222-2222-222222222222")
    inst_id = uuid.UUID("00000000-0000-0000-0000-000000000001")

    async def _fake_verify(websocket, claims, *, correlation_id):  # noqa: ARG001
        return (
            WSIdentityContext(
                user_id=uuid.UUID(claims["user_id"]),
                institution_id=uuid.UUID(claims["institution_id"]),
                role=claims["role"],
                is_platform_admin=False,
                correlation_id=correlation_id,
                authenticated_at=datetime.now(UTC),
            ),
            "",
        )

    monkeypatch.setattr("app.realtime.router.verify_identity_active_in_db", _fake_verify)
    monkeypatch.setattr("app.core.rate_limiter.ws_handshake_limiter._use_redis_override", False)

    student_identity = WSIdentityContext(
        user_id=user_id,
        institution_id=inst_id,
        role="student",
        is_platform_admin=False,
        correlation_id="corr-rbac-unit",
        authenticated_at=datetime.now(UTC),
    )
    assert authorize_inbound_event(student_identity, "system.welcome")[0] is False
    assert authorize_inbound_event(student_identity, "classroom.announce")[0] is False
    assert authorize_inbound_event(student_identity, "exam.submit")[0] is True

    raw_ticket, _ = asyncio.run(
        ws_ticket_store.issue_ticket(
            TenantContext(institution_id=inst_id, user_id=user_id, role="student")
        )
    )
    client = TestClient(app)
    with client.websocket_connect(f"/ws?ticket={raw_ticket}") as ws:
        _ = ws.receive_json()
        ws.send_json({"type": "classroom.announce", "version": 1, "payload": {"msg": "spoof"}})
        err1 = ws.receive_json()
        assert err1["type"] == "system.error"
        assert err1["payload"]["code"] == "FORBIDDEN_EVENT"

        ws.send_json({"type": "system.welcome", "version": 1, "payload": {}})
        err2 = ws.receive_json()
        assert err2["payload"]["code"] == "FORBIDDEN_EVENT"

    asyncio.run(ws_ticket_store.clear_for_tests())


@pytest.mark.asyncio
async def test_live_revocation_on_logout_and_institution_suspension(client, db_connection):
    inst_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
    token_user = await _provision_user(db_connection, role="student", institution_id=inst_id)
    token_padmin = await _provision_user(
        db_connection,
        role="admin",
        is_platform_admin=True,
        institution_id=inst_id,
    )
    from app.auth.security import decode_access_token

    uid = decode_access_token(token_user)["sub"]

    # Register stub sockets on global websocket_manager cleanly for user + tenant
    s_user = _StubWebSocket()
    s_tenant = _StubWebSocket()
    c_u = await websocket_manager.connect(
        s_user,  # type: ignore[arg-type]
        correlation_id="corr-rev-user-1",
        user_id=uid,
        institution_id=str(inst_id),
    )
    c_t = await websocket_manager.connect(
        s_tenant,  # type: ignore[arg-type]
        correlation_id="corr-rev-inst-1",
        user_id=str(uuid.uuid4()),
        institution_id=str(inst_id),
    )
    assert c_u is not None and c_t is not None

    # 1. Logout with Bearer closes only logged-out user's socket with 4401
    logout_resp = await client.post(
        "/auth/logout",
        headers={"Authorization": f"Bearer {token_user}"},
    )
    assert logout_resp.status_code == 200
    assert s_user.closed is True
    assert s_user.close_code == WSCloseCode.UNAUTHORIZED
    assert s_tenant.closed is False

    # 2. Platform Admin suspending institution closes remaining tenant socket with 4403
    suspend_resp = await client.patch(
        f"/institutions/{inst_id}/status",
        json={"is_active": False},
        headers={"Authorization": f"Bearer {token_padmin}"},
    )
    assert suspend_resp.status_code == 200
    assert s_tenant.closed is True
    assert s_tenant.close_code == WSCloseCode.FORBIDDEN
    assert websocket_manager.active_count == 0
