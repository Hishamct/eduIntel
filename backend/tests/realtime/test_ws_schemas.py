"""
Unit tests for Phase 9 Step 9.1 WebSocket versioned JSON envelope schemas & limits.
"""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.realtime.schemas import (
    WSCloseCode,
    WSEnvelope,
    WSEventType,
    WSProtocolError,
    build_closing_envelope,
    build_error_envelope,
    build_ping_envelope,
    build_pong_envelope,
    build_welcome_envelope,
    parse_inbound_frame,
)


def test_envelope_serialization_and_defaults():
    env = build_welcome_envelope(
        connection_id="conn-abc-123",
        heartbeat_interval_seconds=20.0,
        heartbeat_timeout_seconds=45.0,
        correlation_id="corr-valid-1234",
    )
    assert env.version == 1
    assert env.type == WSEventType.SYSTEM_WELCOME
    assert env.correlation_id == "corr-valid-1234"
    decoded = json.loads(env.to_json_text())
    assert decoded["type"] == "system.welcome"
    assert decoded["version"] == 1
    assert decoded["payload"]["connection_id"] == "conn-abc-123"
    assert "timestamp" in decoded


def test_envelope_rejects_extra_fields_and_invalid_type():
    with pytest.raises(ValidationError):
        WSEnvelope.model_validate(
            {
                "type": "system.ping",
                "version": 1,
                "payload": {},
                "unexpected_key": "evil",
            }
        )

    with pytest.raises(ValidationError):
        WSEnvelope(type="INVALID SINGLE WORD", payload={})

    with pytest.raises(ValidationError):
        WSEnvelope(type="system.ping", version=2, payload={})


def test_parse_inbound_frame_enforces_max_bytes_before_json_load():
    oversized = "{" + ("a" * 2048) + "}"
    with pytest.raises(WSProtocolError) as exc_info:
        parse_inbound_frame(oversized, max_bytes=512)
    assert exc_info.value.close_code == WSCloseCode.MESSAGE_TOO_BIG
    assert exc_info.value.code == "MESSAGE_TOO_BIG"


def test_parse_inbound_frame_rejects_non_str_bad_json_and_key_flood():
    with pytest.raises(WSProtocolError) as exc_bin:
        parse_inbound_frame(b"binary")  # type: ignore[arg-type]
    assert exc_bin.value.close_code == WSCloseCode.UNSUPPORTED_DATA

    with pytest.raises(WSProtocolError) as exc_json:
        parse_inbound_frame("{not json")
    assert exc_json.value.close_code == WSCloseCode.INVALID_PAYLOAD
    assert exc_json.value.code == "INVALID_JSON"

    with pytest.raises(WSProtocolError) as exc_list:
        parse_inbound_frame("[]")
    assert exc_list.value.code == "INVALID_ENVELOPE"

    too_many_keys = json.dumps(
        {
            "type": "system.ping",
            "version": 1,
            "payload": {f"k{i}": i for i in range(40)},
        }
    )
    with pytest.raises(WSProtocolError) as exc_flood:
        parse_inbound_frame(too_many_keys)
    assert exc_flood.value.code == "INVALID_ENVELOPE"


def test_parse_inbound_frame_sanitizes_crlf_correlation_id():
    malicious = json.dumps(
        {
            "type": "system.ping",
            "version": 1,
            "correlation_id": "bad\r\nid\nforged",
        }
    )
    with pytest.raises(WSProtocolError) as exc_info:
        parse_inbound_frame(malicious)
    assert exc_info.value.close_code == WSCloseCode.INVALID_PAYLOAD


def test_factory_helpers_build_valid_envelopes():
    ping = build_ping_envelope(correlation_id="corr-ping-1")
    pong = build_pong_envelope(client_ts="2026-12-14T00:00:00Z", correlation_id="corr-ping-1")
    err = build_error_envelope(code="ERR_CODE", detail="Details", correlation_id="corr-ping-1")
    closing = build_closing_envelope(reason="server_shutdown", correlation_id="corr-ping-1")

    assert ping.type == "system.ping"
    assert pong.payload["client_ts"] == "2026-12-14T00:00:00Z"
    assert err.type == "system.error"
    assert closing.payload["reason"] == "server_shutdown"


def test_settings_validate_websocket_bounds():
    with pytest.raises(ValidationError):
        Settings(
            DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/eduintel_test",
            WS_HEARTBEAT_INTERVAL_SECONDS=30.0,
            WS_HEARTBEAT_TIMEOUT_SECONDS=20.0,
        )

    with pytest.raises(ValidationError):
        Settings(
            DATABASE_URL="postgresql+asyncpg://u:p@localhost:5432/eduintel_test",
            WS_MAX_MESSAGE_BYTES=128,
        )
