"""
Integration & unit tests for Phase 9 Step 9.3:
Redis Pub/Sub cross-worker fan-out, standalone ARQ-style publishing,
tenant channel isolation, cross-worker revocation, TTL-bounded ZSET presence,
distributed tab eviction, and fail-soft degradation.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager

import pytest

from app.core.redis import RedisUnavailableError, redis_manager
from app.observability.metrics import render_all_prometheus_metrics, reset_metrics
from app.realtime.manager import WebSocketManager
from app.realtime.presence import RedisPresenceTracker
from app.realtime.pubsub import (
    PubSubDispatchMessage,
    build_global_ws_channel,
    build_tenant_ws_channel,
    publish_dispatch_message,
    publish_user_event,
    verify_channel_message,
)
from app.realtime.schemas import WSCloseCode, WSEventType, build_ping_envelope


class _RelayTestWebSocket:
    def __init__(self) -> None:
        self.accepted = False
        self.closed = False
        self.close_code: int | None = None
        self.close_reason: str | None = None
        self.sent_texts: list[str] = []

    async def accept(self) -> None:
        self.accepted = True

    async def send_text(self, text: str) -> None:
        self.sent_texts.append(text)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = True
        self.close_code = code
        self.close_reason = reason


async def _wait_until(predicate, *, timeout: float = 2.5, step: float = 0.02) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(step)
    return bool(predicate())


@pytest.fixture(autouse=True)
def _reset_step93_metrics():
    reset_metrics()
    yield
    reset_metrics()


@pytest.mark.asyncio
async def test_multi_worker_pubsub_fanout_echo_free_and_tenant_isolated():
    await redis_manager.initialize()
    assert redis_manager.is_reachable, "Live Docker Redis is required for Step 9.3 integration tests"

    inst1 = f"inst-93-a-{uuid.uuid4().hex[:8]}"
    inst2 = f"inst-93-b-{uuid.uuid4().hex[:8]}"

    mgr_a = WebSocketManager(
        heartbeat_interval_seconds=30.0,
        heartbeat_timeout_seconds=60.0,
        pubsub_enabled=True,
        worker_id="worker-alpha-93",
    )
    mgr_b = WebSocketManager(
        heartbeat_interval_seconds=30.0,
        heartbeat_timeout_seconds=60.0,
        pubsub_enabled=True,
        worker_id="worker-beta-93",
    )
    mgr_a.start()
    mgr_b.start()

    try:
        assert await mgr_a.wait_for_pubsub_ready(timeout=3.0)
        assert await mgr_b.wait_for_pubsub_ready(timeout=3.0)

        s1 = _RelayTestWebSocket()
        s2 = _RelayTestWebSocket()
        s3 = _RelayTestWebSocket()

        c1 = await mgr_a.connect(
            s1,  # type: ignore[arg-type]
            correlation_id="corr-fanout-0001",
            user_id="user-alpha",
            institution_id=inst1,
            send_welcome=False,
        )
        c2 = await mgr_b.connect(
            s2,  # type: ignore[arg-type]
            correlation_id="corr-fanout-0002",
            user_id="user-beta",
            institution_id=inst1,
            send_welcome=False,
        )
        c3 = await mgr_b.connect(
            s3,  # type: ignore[arg-type]
            correlation_id="corr-fanout-0003",
            user_id="user-other",
            institution_id=inst2,
            send_welcome=False,
        )
        assert c1 is not None and c2 is not None and c3 is not None

        # 1. Worker A broadcasts to inst1 -> s1 gets 1 local copy, s2 gets 1 Pub/Sub copy, s3 gets 0
        local_delivered = await mgr_a.send_to_institution(
            inst1,
            build_ping_envelope(correlation_id="corr-fanout-1111"),
        )
        assert local_delivered == 1
        assert await _wait_until(lambda: len(s1.sent_texts) == 1 and len(s2.sent_texts) == 1)
        await asyncio.sleep(0.08)
        assert len(s1.sent_texts) == 1  # Echo-free on origin worker!
        assert len(s2.sent_texts) == 1
        assert len(s3.sent_texts) == 0  # Zero cross-tenant leakage!

        # 2. Standalone ARQ-style publish reaches user-beta on Worker B directly
        ok = await publish_user_event(
            user_id="user-beta",
            institution_id=inst1,
            envelope=build_ping_envelope(correlation_id="corr-arq-worker-1"),
            origin_worker_id="arq-worker-01",
        )
        assert ok is True
        assert await _wait_until(lambda: len(s2.sent_texts) == 2)
        assert json.loads(s2.sent_texts[1])["correlation_id"] == "corr-arq-worker-1"
        assert len(s1.sent_texts) == 1
        assert len(s3.sent_texts) == 0
    finally:
        await mgr_a.shutdown()
        await mgr_b.shutdown()

    metrics_text = render_all_prometheus_metrics()
    assert 'eduintel_ws_pubsub_messages_total{direction="published",scope="institution"}' in metrics_text
    assert 'eduintel_ws_pubsub_messages_total{direction="dropped_echo",scope="institution"}' in metrics_text
    assert 'eduintel_ws_pubsub_messages_total{direction="received",scope="user"}' in metrics_text


@pytest.mark.asyncio
async def test_pubsub_blocks_cross_tenant_channel_spoofing():
    await redis_manager.initialize()
    inst_a = f"inst-sec-a-{uuid.uuid4().hex[:6]}"
    inst_b = f"inst-sec-b-{uuid.uuid4().hex[:6]}"

    forged_inst = PubSubDispatchMessage(
        scope="institution",
        origin_worker_id="evil-sender",
        target_institution_id=inst_b,
        envelope=build_ping_envelope().model_dump(mode="json"),
    )
    assert verify_channel_message(build_tenant_ws_channel(inst_a), forged_inst) is False
    assert await publish_dispatch_message(build_tenant_ws_channel(inst_a), forged_inst) is False

    forged_global = PubSubDispatchMessage(
        scope="user",
        origin_worker_id="evil-sender",
        target_institution_id=inst_b,
        target_user_id="u-1",
        envelope=build_ping_envelope().model_dump(mode="json"),
    )
    assert verify_channel_message(build_global_ws_channel(), forged_global) is False


@pytest.mark.asyncio
async def test_cross_worker_revocation_for_logout_and_institution_suspension():
    await redis_manager.initialize()
    inst_id = f"inst-rev-{uuid.uuid4().hex[:8]}"

    mgr_a = WebSocketManager(pubsub_enabled=True, worker_id="worker-rev-a")
    mgr_b = WebSocketManager(pubsub_enabled=True, worker_id="worker-rev-b")
    mgr_a.start()
    mgr_b.start()

    try:
        assert await mgr_a.wait_for_pubsub_ready(timeout=3.0)
        assert await mgr_b.wait_for_pubsub_ready(timeout=3.0)

        sock_user = _RelayTestWebSocket()
        sock_tenant = _RelayTestWebSocket()

        c_u = await mgr_b.connect(
            sock_user,  # type: ignore[arg-type]
            correlation_id="corr-rev-cross-1",
            user_id="user-rev-target",
            institution_id=inst_id,
            send_welcome=False,
        )
        c_t = await mgr_b.connect(
            sock_tenant,  # type: ignore[arg-type]
            correlation_id="corr-rev-cross-2",
            user_id="user-bystander",
            institution_id=inst_id,
            send_welcome=False,
        )
        assert c_u is not None and c_t is not None

        # Logout happens on Worker A -> Worker B closes sock_user with 4401!
        await mgr_a.revoke_user_connections("user-rev-target", reason="User logged out")
        assert await _wait_until(lambda: sock_user.closed is True)
        assert sock_user.close_code == WSCloseCode.UNAUTHORIZED
        assert sock_tenant.closed is False

        # Institution suspension happens on Worker A -> Worker B closes sock_tenant with 4403!
        await mgr_a.revoke_institution_connections(inst_id, reason="Institution suspended")
        assert await _wait_until(lambda: sock_tenant.closed is True)
        assert sock_tenant.close_code == WSCloseCode.FORBIDDEN
        assert mgr_b.active_count == 0
    finally:
        await mgr_a.shutdown()
        await mgr_b.shutdown()


@pytest.mark.asyncio
async def test_distributed_zset_presence_ttl_renewal_and_cross_worker_tab_eviction():
    await redis_manager.initialize()
    inst_id = f"inst-pres-{uuid.uuid4().hex[:8]}"
    user_id = f"user-pres-{uuid.uuid4().hex[:8]}"
    presence_a = RedisPresenceTracker(ttl_seconds=15)
    presence_b = RedisPresenceTracker(ttl_seconds=15)

    mgr_a = WebSocketManager(
        max_connections_per_user=2,
        pubsub_enabled=True,
        worker_id="worker-pres-a",
        presence=presence_a,
    )
    mgr_b = WebSocketManager(
        max_connections_per_user=2,
        pubsub_enabled=True,
        worker_id="worker-pres-b",
        presence=presence_b,
    )
    mgr_a.start()
    mgr_b.start()

    try:
        assert await mgr_a.wait_for_pubsub_ready(timeout=3.0)
        assert await mgr_b.wait_for_pubsub_ready(timeout=3.0)

        s1, s2, s3 = _RelayTestWebSocket(), _RelayTestWebSocket(), _RelayTestWebSocket()
        c1 = await mgr_a.connect(
            s1,  # type: ignore[arg-type]
            correlation_id="corr-pres-0001",
            user_id=user_id,
            institution_id=inst_id,
            send_welcome=False,
        )
        await asyncio.sleep(0.02)
        c2 = await mgr_a.connect(
            s2,  # type: ignore[arg-type]
            correlation_id="corr-pres-0002",
            user_id=user_id,
            institution_id=inst_id,
            send_welcome=False,
        )
        await asyncio.sleep(0.02)
        assert c1 is not None and c2 is not None

        # Opening 3rd tab on Worker B with cluster cap=2 evicts oldest tab (s1 on Worker A)
        c3 = await mgr_b.connect(
            s3,  # type: ignore[arg-type]
            correlation_id="corr-pres-0003",
            user_id=user_id,
            institution_id=inst_id,
            send_welcome=False,
        )
        assert c3 is not None
        assert await _wait_until(lambda: s1.closed is True)
        assert s1.close_code == WSCloseCode.CONNECTION_LIMIT_EXCEEDED
        assert s2.closed is False and s3.closed is False

        online = await mgr_b.get_online_users(inst_id)
        assert online == [user_id]

        # Verify finite PEXPIRE TTLs on both Redis ZSET keys (--maxmemory-policy noeviction safe)
        async with redis_manager.client_context() as r:
            u_pttl = await r.pttl(presence_a.user_key(inst_id, user_id))
            i_pttl = await r.pttl(presence_a.institution_key(inst_id))
            assert 0 < u_pttl <= 20000
            assert 0 < i_pttl <= 20000

        # Heartbeat sweep renews leases & emits pings cleanly
        pings, stale = await mgr_b.run_heartbeat_sweep()
        assert pings == 1 and stale == 0
        assert await _wait_until(lambda: len(s3.sent_texts) == 1)
        assert json.loads(s3.sent_texts[0])["type"] == WSEventType.SYSTEM_PING
    finally:
        await mgr_a.shutdown()
        await mgr_b.shutdown()

    # Clean disconnect/shutdown removes presence roster cleanly
    assert await presence_a.get_online_users(inst_id) == []


@pytest.mark.asyncio
async def test_fail_soft_degradation_when_redis_unreachable(monkeypatch):
    mgr = WebSocketManager(pubsub_enabled=True, worker_id="worker-failsoft")
    ws = _RelayTestWebSocket()
    conn = await mgr.connect(
        ws,  # type: ignore[arg-type]
        correlation_id="corr-failsoft-01",
        user_id="user-local",
        institution_id="inst-failsoft",
        send_welcome=False,
    )
    assert conn is not None

    @asynccontextmanager
    async def _down_redis():
        raise RedisUnavailableError("Redis offline in test")
        yield  # pragma: no cover

    monkeypatch.setattr(redis_manager, "client_context", _down_redis)

    delivered = await mgr.send_to_institution(
        "inst-failsoft",
        build_ping_envelope(correlation_id="corr-failsoft-02"),
    )
    assert delivered == 1
    assert await mgr.get_online_users("inst-failsoft") == ["user-local"]
    assert await _wait_until(lambda: len(ws.sent_texts) == 1)

    await mgr.shutdown()
