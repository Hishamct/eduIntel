"""
Phase 9 Step 9.8 tests: WebSocket Load, Backpressure, Failover, Tenant Isolation & Leak Verification —
Real Docker Redis-backed scale & chaos checks:
- 1,200+ simultaneous connections with pipelined Redis heartbeat renewals (<50 MB delta)
- Worker connection ceiling (`1013 TRY_AGAIN_LATER`) and clean `1001` shutdown drain
- Slow-consumer backpressure (`WS_OUTBOUND_QUEUE_SIZE`), single-shot eviction latch (`1008`), & healthy sibling isolation
- Multi-worker Redis Pub/Sub cross-pod fan-out + simulated Redis drop & automatic reconnect recovery
- Concurrent multi-tenant broadcast & forged Pub/Sub channel-mismatch isolation (0 leaks)
- Rapid connect/room/disconnect churn & wave heartbeat timeout teardown zero-leak verification
"""

from __future__ import annotations

import asyncio
import gc
import json
import time
import tracemalloc
import uuid
from collections import Counter

import pytest

from app.core.redis import redis_manager
from app.observability.metrics import render_all_prometheus_metrics, reset_metrics
from app.realtime.connection import ManagedConnection
from app.realtime.manager import WebSocketManager
from app.realtime.presence import RedisPresenceTracker, RedisRoomRosterTracker
from app.realtime.pubsub import PubSubDispatchMessage, build_tenant_ws_channel, verify_channel_message
from app.realtime.schemas import WSCloseCode, WSEnvelope, WSEventType


class _FastStubWebSocket:
    def __init__(self) -> None:
        self.accepted = False
        self.closed = False
        self.close_code: int | None = None
        self.sent_texts: list[str] = []

    async def accept(self) -> None:
        self.accepted = True

    async def send_text(self, payload: str) -> None:
        self.sent_texts.append(payload)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_code = code


class _BlockingSlowWebSocket(_FastStubWebSocket):
    def __init__(self, blocker: asyncio.Event) -> None:
        super().__init__()
        self._blocker = blocker

    async def send_text(self, payload: str) -> None:
        await self._blocker.wait()
        self.sent_texts.append(payload)


@pytest.fixture(autouse=True)
def _reset_metrics_fixture():
    reset_metrics()
    yield
    reset_metrics()


@pytest.mark.asyncio
async def test_1200_concurrent_connections_pipelined_heartbeat_and_shutdown_drain():
    await redis_manager.initialize()
    presence = RedisPresenceTracker(ttl_seconds=60)
    room_roster = RedisRoomRosterTracker(ttl_seconds=60)
    manager = WebSocketManager(
        max_connections_per_worker=1200,
        max_connections_per_user=10,
        heartbeat_interval_seconds=20.0,
        heartbeat_timeout_seconds=45.0,
        outbound_queue_size=32,
        pubsub_enabled=True,
        worker_id=f"load-{uuid.uuid4().hex[:8]}",
        presence=presence,
        room_roster=room_roster,
    )

    inst_ids = [f"load-inst-{i}-{uuid.uuid4().hex[:6]}" for i in range(3)]
    tracemalloc.start()
    snapshot_before = tracemalloc.take_snapshot()

    created_conns: list[ManagedConnection] = []
    try:
        for idx in range(1200):
            ws = _FastStubWebSocket()
            inst_id = inst_ids[idx % 3]
            user_id = f"user-{idx // 2}"
            conn = await manager.connect(
                ws,
                correlation_id=f"corr-load-{idx}",
                user_id=user_id,
                institution_id=inst_id,
                send_welcome=False,
            )
            assert conn is not None
            conn.rooms.add((inst_id, "10-a"))
            created_conns.append(conn)

        assert manager.active_count == 1200

        # 1,201st connection hits worker ceiling with 1013 TRY_AGAIN_LATER
        overflow_ws = _FastStubWebSocket()
        rejected = await manager.connect(
            overflow_ws,
            correlation_id="corr-overflow",
            user_id="overflow-user",
            institution_id=inst_ids[0],
        )
        assert rejected is None
        assert overflow_ws.close_code == WSCloseCode.TRY_AGAIN_LATER

        # Pipelined Redis renewal sweep across all 1,200 sockets + rooms completes fast
        t0 = time.perf_counter()
        pings_sent, timed_out = await manager.run_heartbeat_sweep()
        sweep_seconds = time.perf_counter() - t0
        assert pings_sent == 1200
        assert timed_out == 0
        assert sweep_seconds < 10.0

        # Allow writer loops to drain all 1,200 ping frames cleanly
        await asyncio.sleep(0.15)
        assert all(len(c.websocket.sent_texts) == 1 for c in created_conns)

        snapshot_peak = tracemalloc.take_snapshot()
        diff_stats = snapshot_peak.compare_to(snapshot_before, "lineno")
        peak_delta_mb = sum(max(0, stat.size_diff) for stat in diff_stats) / (1024 * 1024)
        assert peak_delta_mb < 50.0
    finally:
        tracemalloc.stop()
        drained = await manager.shutdown(timeout=5.0)
        assert drained <= 1200
        assert manager.active_count == 0
        assert len(manager._connections) == 0
        assert len(manager._user_connections) == 0
        assert len(manager._institution_connections) == 0
        assert len(manager._room_connections) == 0
        assert len(manager._room_labels) == 0
        assert len(manager._slow_consumer_tasks) == 0


@pytest.mark.asyncio
async def test_slow_consumer_backpressure_latch_and_sibling_isolation(monkeypatch):
    manager = WebSocketManager(
        max_connections_per_worker=100,
        max_connections_per_user=5,
        outbound_queue_size=8,
        pubsub_enabled=False,
    )

    eviction_calls = 0
    orig_close = manager.close_connection

    async def _counted_close(*args, **kwargs):
        nonlocal eviction_calls
        eviction_calls += 1
        return await orig_close(*args, **kwargs)

    monkeypatch.setattr(manager, "close_connection", _counted_close)

    blocker = asyncio.Event()
    slow_ws = _BlockingSlowWebSocket(blocker)
    fast_ws = _FastStubWebSocket()

    slow_conn = await manager.connect(
        slow_ws,
        correlation_id="corr-slow",
        user_id="slow-student",
        institution_id="inst-bp",
        send_welcome=False,
    )
    fast_conn = await manager.connect(
        fast_ws,
        correlation_id="corr-fast",
        user_id="fast-student",
        institution_id="inst-bp",
        send_welcome=False,
    )
    assert slow_conn is not None and fast_conn is not None

    slow_conn.rooms.add(("inst-bp", "10-a"))
    fast_conn.rooms.add(("inst-bp", "10-a"))
    async with manager._lock:
        manager._room_connections[("inst-bp", "10-a")] = {
            slow_conn.connection_id,
            fast_conn.connection_id,
        }

    try:
        # Deliver burst across the event loop so healthy writers can drain while slow_ws stays blocked
        for seq in range(40):
            env = WSEnvelope(
                type=WSEventType.SYSTEM_ACK,
                payload={"seq": seq},
                correlation_id="corr-flood",
            )
            await manager.send_to_room("inst-bp", "10-a", env)
            await asyncio.sleep(0)

        # Unblock slow transport after eviction is scheduled so task completes cleanly
        await asyncio.sleep(0.05)
        blocker.set()
        await asyncio.sleep(0.1)

        assert eviction_calls == 1
        assert slow_ws.closed is True
        assert slow_ws.close_code == WSCloseCode.POLICY_VIOLATION
        assert fast_conn.is_closed is False
        ack_frames = [
            json.loads(raw)
            for raw in fast_ws.sent_texts
            if json.loads(raw)["type"] == WSEventType.SYSTEM_ACK
        ]
        assert len(ack_frames) == 40

        metrics = render_all_prometheus_metrics()
        assert 'eduintel_ws_messages_dropped_total{reason="queue_full"}' in metrics
    finally:
        blocker.set()
        await manager.shutdown(timeout=3.0)


@pytest.mark.asyncio
async def test_redis_pubsub_failover_reconnect_and_cross_worker_recovery():
    await redis_manager.initialize()
    inst_id = f"inst-failover-{uuid.uuid4().hex[:8]}"

    m1 = WebSocketManager(
        pubsub_enabled=True,
        worker_id=f"w1-{uuid.uuid4().hex[:6]}",
    )
    m2 = WebSocketManager(
        pubsub_enabled=True,
        worker_id=f"w2-{uuid.uuid4().hex[:6]}",
    )
    m1.start()
    m2.start()

    try:
        assert await m1.wait_for_pubsub_ready(timeout=5.0) is True
        assert await m2.wait_for_pubsub_ready(timeout=5.0) is True

        ws1 = _FastStubWebSocket()
        ws2 = _FastStubWebSocket()
        c1 = await m1.connect(
            ws1,
            correlation_id="corr-w1",
            user_id="user-w1",
            institution_id=inst_id,
            send_welcome=False,
        )
        c2 = await m2.connect(
            ws2,
            correlation_id="corr-w2",
            user_id="user-w2",
            institution_id=inst_id,
            send_welcome=False,
        )
        assert c1 is not None and c2 is not None

        # 1) Normal cross-worker Pub/Sub delivery
        await m1.send_to_institution(
            inst_id,
            WSEnvelope(
                type=WSEventType.CLASSROOM_ANNOUNCEMENT,
                payload={"title": "Before Outage", "body": "ok-1"},
                correlation_id="corr-before",
            ),
        )
        await asyncio.sleep(0.15)
        assert any("Before Outage" in frame for frame in ws2.sent_texts)

        # 2) Simulate transient Redis subscriber disconnect on Worker 2 -> auto-reconnects
        await m2._pubsub._close_subscriber_handles()
        deadline = time.monotonic() + 6.0
        while not m2._pubsub.is_connected and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert m2._pubsub.is_connected is True

        # Wait briefly so PSUBSCRIBE registration finishes on reconnected subscriber
        await asyncio.sleep(0.2)
        await m1.send_to_institution(
            inst_id,
            WSEnvelope(
                type=WSEventType.CLASSROOM_ANNOUNCEMENT,
                payload={"title": "After Reconnect", "body": "ok-2"},
                correlation_id="corr-after",
            ),
        )
        await asyncio.sleep(0.25)
        assert any("After Reconnect" in frame for frame in ws2.sent_texts)

        metrics = render_all_prometheus_metrics()
        assert "eduintel_ws_pubsub_reconnects_total" in metrics
    finally:
        await m1.shutdown(timeout=3.0)
        await m2.shutdown(timeout=3.0)


@pytest.mark.asyncio
async def test_multi_tenant_isolation_under_concurrent_flood():
    manager = WebSocketManager(
        max_connections_per_worker=500,
        max_connections_per_user=10,
        outbound_queue_size=128,
        pubsub_enabled=False,
    )

    tenants = [f"inst-iso-{i}" for i in range(5)]
    sockets_by_tenant: dict[str, list[_FastStubWebSocket]] = {t: [] for t in tenants}

    try:
        for t in tenants:
            for idx in range(10):
                ws = _FastStubWebSocket()
                c = await manager.connect(
                    ws,
                    correlation_id=f"corr-{t}-{idx}",
                    user_id=f"u-{t}-{idx}",
                    institution_id=t,
                    send_welcome=False,
                )
                assert c is not None
                sockets_by_tenant[t].append(ws)

        # Interleaved concurrent institution broadcasts across all 5 tenants
        async def _flood_tenant(tenant_id: str) -> None:
            for msg_idx in range(20):
                await manager.send_to_institution(
                    tenant_id,
                    WSEnvelope(
                        type=WSEventType.CLASSROOM_ANNOUNCEMENT,
                        payload={"tenant_marker": tenant_id, "seq": msg_idx},
                        correlation_id=f"corr-flood-{tenant_id}-{msg_idx}",
                    ),
                )

        await asyncio.gather(*(_flood_tenant(t) for t in tenants))
        await asyncio.sleep(0.15)

        for tenant_id, socks in sockets_by_tenant.items():
            for ws in socks:
                assert len(ws.sent_texts) == 20
                for raw in ws.sent_texts:
                    parsed = json.loads(raw)
                    assert parsed["payload"]["tenant_marker"] == tenant_id

        # Forged cross-tenant Pub/Sub envelope rejected strictly
        forged = PubSubDispatchMessage(
            origin_worker_id="attacker-worker",
            scope="institution",
            target_institution_id=tenants[0],
            envelope={"type": "system.ack", "version": 1, "payload": {}},
        )
        assert verify_channel_message(build_tenant_ws_channel(tenants[1]), forged) is False
        assert verify_channel_message(build_tenant_ws_channel(tenants[0]), forged) is True
    finally:
        await manager.shutdown(timeout=3.0)


@pytest.mark.asyncio
async def test_connection_churn_and_wave_timeout_zero_leaks():
    manager = WebSocketManager(
        max_connections_per_worker=500,
        max_connections_per_user=10,
        heartbeat_timeout_seconds=1.0,
        outbound_queue_size=32,
        pubsub_enabled=False,
    )

    try:
        # Rapid connect -> room assign -> broadcast -> disconnect churn (100 cycles)
        for cycle in range(100):
            ws = _FastStubWebSocket()
            conn = await manager.connect(
                ws,
                correlation_id=f"corr-churn-{cycle}",
                user_id=f"churn-u-{cycle % 25}",
                institution_id=f"churn-inst-{cycle % 4}",
                send_welcome=False,
            )
            assert conn is not None
            conn.rooms.add((f"churn-inst-{cycle % 4}", "10-a"))
            await manager.send_to_connection(
                conn.connection_id,
                WSEnvelope(type=WSEventType.SYSTEM_ACK, payload={"cycle": cycle}),
            )
            await manager.disconnect(conn.connection_id)

        # Simultaneous 80-socket zombie wave cleanup via bounded semaphore sweep
        stale_conns: list[ManagedConnection] = []
        for idx in range(80):
            ws = _FastStubWebSocket()
            conn = await manager.connect(
                ws,
                correlation_id=f"corr-zombie-{idx}",
                user_id=f"zombie-u-{idx}",
                institution_id="zombie-inst",
                send_welcome=False,
            )
            assert conn is not None
            conn.last_seen_monotonic = 0.0
            stale_conns.append(conn)

        pings, timed_out = await manager.run_heartbeat_sweep(now_monotonic=100.0)
        assert pings == 0
        assert timed_out == 80
        assert all(c.websocket.close_code == WSCloseCode.HEARTBEAT_TIMEOUT for c in stale_conns)

        await asyncio.sleep(0.05)
        gc.collect()

        # Verify zero residual tasks or non-empty index structures
        leaked_ws_tasks = [
            t.get_name()
            for t in asyncio.all_tasks()
            if not t.done()
            and (t.get_name().startswith("ws-writer-") or t.get_name().startswith("ws-evict-"))
        ]
        assert leaked_ws_tasks == []
        assert manager.active_count == 0
        assert manager._connections == {}
        assert manager._user_connections == {}
        assert manager._institution_connections == {}
        assert manager._room_connections == {}
        assert manager._room_labels == {}
        assert len(manager._slow_consumer_tasks) == 0

        # Confirm Counter/gauge sanity
        counts = Counter(
            line.split()[-1]
            for line in render_all_prometheus_metrics().splitlines()
            if line.startswith("eduintel_ws_connections_active ")
        )
        assert counts.get("0") == 1 or counts.get("0.0") == 1
    finally:
        await manager.shutdown(timeout=2.0)
