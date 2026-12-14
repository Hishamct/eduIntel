"""
Unit tests for Phase 9 Step 9.1 WebSocketManager lifecycle, backpressure,
capacity caps, heartbeat zombie pruning, and graceful shutdown draining.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from app.observability.metrics import reset_metrics
from app.realtime.manager import WebSocketManager
from app.realtime.schemas import WSCloseCode, build_ping_envelope


class FakeWebSocket:
    def __init__(self, *, slow_send_event: asyncio.Event | None = None) -> None:
        self.accepted: bool = False
        self.closed: bool = False
        self.close_code: int | None = None
        self.close_reason: str | None = None
        self.sent_texts: list[str] = []
        self._slow_send_event = slow_send_event

    async def accept(self) -> None:
        self.accepted = True

    async def send_text(self, text: str) -> None:
        if self._slow_send_event is not None:
            await self._slow_send_event.wait()
        self.sent_texts.append(text)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_code = code
        self.close_reason = reason


@pytest.fixture(autouse=True)
def _clean_metrics():
    reset_metrics()
    yield
    reset_metrics()


@pytest.mark.asyncio
async def test_connect_welcome_send_and_disconnect_lifecycle():
    mgr = WebSocketManager(heartbeat_interval_seconds=10.0, heartbeat_timeout_seconds=30.0)
    ws = FakeWebSocket()

    conn = await mgr.connect(
        ws,  # type: ignore[arg-type]
        correlation_id="corr-life-1",
        user_id="user-1",
        institution_id="inst-1",
    )
    assert conn is not None
    assert ws.accepted is True
    assert mgr.active_count == 1

    delivered = await mgr.send_to_user(
        "user-1",
        build_ping_envelope(correlation_id="corr-life-1"),
    )
    assert delivered == 1

    await asyncio.sleep(0.05)
    decoded = [json.loads(item) for item in ws.sent_texts]
    assert [d["type"] for d in decoded] == ["system.welcome", "system.ping"]

    await mgr.disconnect(conn.connection_id, reason="client_close")
    assert mgr.active_count == 0
    assert await mgr.disconnect(conn.connection_id, reason="client_close") is False


@pytest.mark.asyncio
async def test_worker_capacity_and_per_user_oldest_eviction():
    mgr = WebSocketManager(max_connections_per_user=2, max_connections_per_worker=3)
    s1, s2, s3 = FakeWebSocket(), FakeWebSocket(), FakeWebSocket()

    c1 = await mgr.connect(s1, correlation_id="corr-cap-0001", user_id="u-1")  # type: ignore[arg-type]
    c2 = await mgr.connect(s2, correlation_id="corr-cap-0002", user_id="u-1")  # type: ignore[arg-type]
    c3 = await mgr.connect(s3, correlation_id="corr-cap-0003", user_id="u-1")  # type: ignore[arg-type]

    assert c1 is not None and c2 is not None and c3 is not None
    assert s1.closed is True
    assert s1.close_code == WSCloseCode.CONNECTION_LIMIT_EXCEEDED
    assert mgr.active_count == 2

    # Fill worker limit (currently 2, max=3)
    s4, s5 = FakeWebSocket(), FakeWebSocket()
    c4 = await mgr.connect(s4, correlation_id="corr-cap-0004", user_id="u-2")  # type: ignore[arg-type]
    c5 = await mgr.connect(s5, correlation_id="corr-cap-0005", user_id="u-3")  # type: ignore[arg-type]
    assert c4 is not None
    assert c5 is None
    assert s5.closed is True
    assert s5.close_code == WSCloseCode.TRY_AGAIN_LATER

    await mgr.shutdown()


@pytest.mark.asyncio
async def test_slow_consumer_backpressure_disconnects_offending_socket():
    gate = asyncio.Event()
    mgr = WebSocketManager(outbound_queue_size=2)
    slow_ws = FakeWebSocket(slow_send_event=gate)

    conn = await mgr.connect(
        slow_ws,  # type: ignore[arg-type]
        correlation_id="corr-slow-1",
        send_welcome=True,
    )
    assert conn is not None

    # Allow writer task to pull item #1 (welcome) and block on gate.wait()
    await asyncio.sleep(0.02)

    # Fill bounded queue of size 2 cleanly, then overflow on 3rd send
    assert await mgr.send_to_connection(conn.connection_id, build_ping_envelope()) is True
    assert await mgr.send_to_connection(conn.connection_id, build_ping_envelope()) is True
    assert await mgr.send_to_connection(conn.connection_id, build_ping_envelope()) is False

    # Allow scheduled slow-consumer eviction task to run
    await asyncio.sleep(0.05)
    gate.set()
    assert mgr.active_count == 0
    assert slow_ws.closed is True
    assert slow_ws.close_code == WSCloseCode.POLICY_VIOLATION


@pytest.mark.asyncio
async def test_heartbeat_sweep_evicts_stale_and_pings_healthy():
    mgr = WebSocketManager(heartbeat_interval_seconds=1.0, heartbeat_timeout_seconds=10.0)
    stale_ws = FakeWebSocket()
    fresh_ws = FakeWebSocket()

    c_stale = await mgr.connect(stale_ws, correlation_id="corr-stale", send_welcome=False)  # type: ignore[arg-type]
    c_fresh = await mgr.connect(fresh_ws, correlation_id="corr-fresh", send_welcome=False)  # type: ignore[arg-type]
    assert c_stale is not None and c_fresh is not None

    base = c_fresh.last_seen_monotonic
    c_stale.last_seen_monotonic = base - 25.0

    pings, timed_out = await mgr.run_heartbeat_sweep(now_monotonic=base)
    assert timed_out == 1
    assert pings == 1
    assert stale_ws.closed is True
    assert stale_ws.close_code == WSCloseCode.HEARTBEAT_TIMEOUT
    assert mgr.active_count == 1

    await asyncio.sleep(0.05)
    assert len(fresh_ws.sent_texts) == 1
    assert json.loads(fresh_ws.sent_texts[0])["type"] == "system.ping"

    await mgr.shutdown()


@pytest.mark.asyncio
async def test_graceful_shutdown_sends_closing_and_rejects_new_connections():
    mgr = WebSocketManager()
    ws = FakeWebSocket()
    conn = await mgr.connect(ws, correlation_id="corr-drain")  # type: ignore[arg-type]
    assert conn is not None

    drained = await mgr.shutdown(timeout=2.0)
    assert drained == 1
    assert mgr.is_draining is True
    assert mgr.active_count == 0
    assert ws.closed is True
    assert ws.close_code == WSCloseCode.GOING_AWAY
    assert any(json.loads(msg)["type"] == "system.closing" for msg in ws.sent_texts)

    late_ws = FakeWebSocket()
    assert await mgr.connect(late_ws, correlation_id="corr-late") is None  # type: ignore[arg-type]
    assert late_ws.closed is True
    assert late_ws.close_code == WSCloseCode.GOING_AWAY


@pytest.mark.asyncio
async def test_concurrent_connect_broadcast_disconnect_stress():
    mgr = WebSocketManager(max_connections_per_worker=100, outbound_queue_size=32)
    sockets = [FakeWebSocket() for _ in range(30)]

    conns = await asyncio.gather(
        *(
            mgr.connect(
                ws,  # type: ignore[arg-type]
                correlation_id=f"corr-stress-{idx:04d}",
                institution_id="inst-stress",
            )
            for idx, ws in enumerate(sockets)
        )
    )
    assert all(c is not None for c in conns)
    assert mgr.active_count == 30

    sent = await mgr.send_to_institution("inst-stress", build_ping_envelope())
    assert sent == 30

    await asyncio.sleep(0.05)
    assert all(len(ws.sent_texts) >= 2 for ws in sockets)

    await asyncio.gather(*(mgr.disconnect(c.connection_id) for c in conns if c is not None))
    assert mgr.active_count == 0
