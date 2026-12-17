"""
Integration tests for FastAPI WebSocket endpoint `/ws`, `/health/ws`, maintenance gating,
correlation propagation, protocol enforcement, and low-cardinality Prometheus metrics.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from datetime import UTC, datetime

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.core.config import settings
from app.core.rate_limiter import reset_all_rate_limiters
from app.core.tenant import TenantContext
from app.main import app
from app.observability.metrics import render_all_prometheus_metrics, reset_metrics
from app.realtime.auth import WSIdentityContext, ws_ticket_store
from app.realtime.manager import websocket_manager
from app.realtime.schemas import WSCloseCode


@pytest.fixture(autouse=True)
def _clean_ws_test_state(monkeypatch):
    reset_metrics()
    reset_all_rate_limiters()
    websocket_manager._draining = False

    user_id = uuid.UUID("11111111-1111-1111-1111-111111111111")
    inst_id = uuid.UUID("00000000-0000-0000-0000-000000000001")

    async def _fake_verify(websocket, claims, *, correlation_id):  # noqa: ARG001
        return (
            WSIdentityContext(
                user_id=uuid.UUID(claims["user_id"]),
                institution_id=uuid.UUID(claims["institution_id"]),
                role=claims.get("role", "student"),
                is_platform_admin=bool(claims.get("is_platform_admin", False)),
                correlation_id=correlation_id,
                authenticated_at=datetime.now(UTC),
            ),
            "",
        )

    monkeypatch.setattr("app.realtime.router.verify_identity_active_in_db", _fake_verify)
    monkeypatch.setattr("app.core.rate_limiter.ws_handshake_limiter._use_redis_override", False)

    def _mint_ticket(*, role: str = "student") -> str:
        ctx = TenantContext(
            institution_id=inst_id,
            user_id=user_id,
            role=role,
            is_pilot=True,
            is_platform_admin=False,
        )
        raw_ticket, _ = asyncio.run(ws_ticket_store.issue_ticket(ctx))
        return raw_ticket

    yield _mint_ticket
    asyncio.run(ws_ticket_store.clear_for_tests())
    reset_metrics()
    reset_all_rate_limiters()


def test_websocket_rejects_anonymous_connection_without_ticket():
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc_info:
        with client.websocket_connect("/ws"):
            pass
    assert exc_info.value.code == WSCloseCode.UNAUTHORIZED


def test_websocket_welcome_ping_pong_and_health_probe(_clean_ws_test_state):
    client = TestClient(app)
    ticket = _clean_ws_test_state(role="student")
    with client.websocket_connect(
        f"/ws?ticket={ticket}",
        headers={"X-Correlation-ID": "corr-router-9001"},
    ) as ws:
        welcome = ws.receive_json()
        assert welcome["type"] == "system.welcome"
        assert welcome["version"] == 1
        assert welcome["correlation_id"] == "corr-router-9001"
        assert welcome["payload"]["role"] == "student"
        assert "connection_id" in welcome["payload"]

        health_resp = client.get("/health/ws")
        assert health_resp.status_code == 200
        assert health_resp.json()["active_connections"] >= 1

        ws.send_json(
            {
                "type": "system.ping",
                "version": 1,
                "payload": {"client_ts": "2026-12-14T05:00:00Z"},
            }
        )
        pong = ws.receive_json()
        assert pong["type"] == "system.pong"
        assert pong["payload"]["client_ts"] == "2026-12-14T05:00:00Z"

    metrics_text = render_all_prometheus_metrics()
    assert 'eduintel_ws_connections_total{outcome="accepted"} 1' in metrics_text
    assert 'eduintel_ws_messages_total{direction="inbound",event_type="system.ping"} 1' in metrics_text
    assert 'eduintel_ws_messages_total{direction="outbound",event_type="system.welcome"} 1' in metrics_text
    assert 'eduintel_ws_messages_total{direction="outbound",event_type="system.pong"} 1' in metrics_text


def test_websocket_collapses_unknown_event_type_in_prometheus_and_returns_error(_clean_ws_test_state):
    client = TestClient(app)
    ticket = _clean_ws_test_state(role="teacher")
    with client.websocket_connect(f"/ws?ticket={ticket}") as ws:
        _ = ws.receive_json()
        ws.send_json(
            {
                "type": "custom.evil_high_cardinality_name",
                "version": 1,
                "payload": {},
            }
        )
        err = ws.receive_json()
        assert err["type"] == "system.error"
        assert err["payload"]["code"] == "FORBIDDEN_EVENT"

    metrics_text = render_all_prometheus_metrics()
    assert "custom.evil_high_cardinality_name" not in metrics_text
    assert 'eduintel_ws_messages_total{direction="inbound",event_type="other"} 1' in metrics_text


def test_websocket_rejects_oversized_and_binary_frames(_clean_ws_test_state):
    client = TestClient(app)
    with client.websocket_connect(f"/ws?ticket={_clean_ws_test_state()}") as ws:
        _ = ws.receive_json()
        ws.send_bytes(b"\x00\x01\x02")
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_json()
        assert exc_info.value.code == WSCloseCode.UNSUPPORTED_DATA

    oversized_payload = json.dumps(
        {
            "type": "system.ping",
            "version": 1,
            "payload": {"blob": "x" * (settings.WS_MAX_MESSAGE_BYTES + 1024)},
        }
    )
    with client.websocket_connect(f"/ws?ticket={_clean_ws_test_state()}") as ws:
        _ = ws.receive_json()
        ws.send_text(oversized_payload)
        with pytest.raises(WebSocketDisconnect) as exc_big:
            ws.receive_json()
        assert exc_big.value.code == WSCloseCode.MESSAGE_TOO_BIG


def test_websocket_closes_after_repeated_malformed_json_frames(_clean_ws_test_state):
    client = TestClient(app)
    with client.websocket_connect(f"/ws?ticket={_clean_ws_test_state()}") as ws:
        _ = ws.receive_json()
        for _ in range(5):
            with contextlib.suppress(Exception):
                ws.send_text("not-valid-json")
        closed_code = None
        for _ in range(10):
            try:
                msg = ws.receive_json()
                assert msg["type"] == "system.error"
            except WebSocketDisconnect as exc:
                closed_code = exc.code
                break
        assert closed_code == WSCloseCode.POLICY_VIOLATION


def test_websocket_rejected_during_maintenance_mode_and_disabled_flag(monkeypatch):
    client = TestClient(app)

    monkeypatch.setattr("app.core.maintenance.is_maintenance_mode", lambda: True)
    with pytest.raises(WebSocketDisconnect) as exc_maint:
        with client.websocket_connect("/ws"):
            pass
    assert exc_maint.value.code == WSCloseCode.TRY_AGAIN_LATER

    monkeypatch.setattr("app.core.maintenance.is_maintenance_mode", lambda: False)
    monkeypatch.setattr(settings, "WS_ENABLED", False)
    with pytest.raises(WebSocketDisconnect) as exc_dis:
        with client.websocket_connect("/ws"):
            pass
    assert exc_dis.value.code == WSCloseCode.TRY_AGAIN_LATER

    metrics_text = render_all_prometheus_metrics()
    assert 'eduintel_ws_connections_total{outcome="rejected_maintenance"} 1' in metrics_text
    assert 'eduintel_ws_connections_total{outcome="rejected_disabled"} 1' in metrics_text
