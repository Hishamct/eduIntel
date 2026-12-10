"""
backend/tests/core/test_coordination_redis_live.py

Live Docker Redis Concurrency & Resilience Verification Suite (Phase 6 Step 6.4 / P6-04-01).

Verifies against real Redis (`REDIS_URL`, skipped cleanly if offline):
1. Multi-worker streaming ceiling (exact 10/institution across 4 concurrent worker instances).
2. Cross-tenant isolation on shared Redis cluster.
3. Reservation token ownership protection (forged/sibling tokens cannot release another's slot).
4. TTL auto-expiration recovery for crashed/abandoned stream leases (noeviction safe).
5. Cross-worker distributed sliding-window rate limiting + key finite PEXPIRE verification.
6. Single-shard fenced DistributedCoordinationLock mutual exclusion & contention release.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
import redis.asyncio as aioredis
from fastapi import HTTPException
from redis.asyncio.connection import ConnectionPool
from starlette.requests import Request

from app.core.config import settings
from app.core.coordination import DistributedCoordinationLock, coordination_metrics
from app.core.rate_limiter import DistributedRateLimiter
from app.core.redis import mask_redis_url, redis_manager
from app.guardrails.streaming_buffer import (
    ConcurrentStreamLimitExceededError,
    InstitutionalStreamManager,
    StreamReservation,
)


@pytest.fixture(autouse=True, scope="module")
def verify_and_prepare_test_database():
    """Module-level override so live Redis coordination tests can run without PG."""
    yield


async def _require_live_redis() -> aioredis.Redis:
    redis_url = getattr(settings, "REDIS_URL", "redis://localhost:6379/0")
    try:
        pool = ConnectionPool.from_url(redis_url, max_connections=5, socket_timeout=1.5, socket_connect_timeout=1.5)
        client = aioredis.Redis(connection_pool=pool)
        await asyncio.wait_for(client.ping(), timeout=1.5)
        await client.aclose()
        await pool.disconnect()
    except Exception as exc:
        pytest.skip(
            f"Live Redis service unavailable at {mask_redis_url(redis_url)} ({type(exc).__name__}: {exc})."
        )
    await redis_manager.initialize()
    assert redis_manager.is_reachable is True
    return await redis_manager.get_client()


def _make_req(peer_host: str = "203.0.113.55") -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/auth/login",
            "headers": [],
            "client": (peer_host, 12345),
        }
    )


class TestLiveRedisDistributedCoordination:
    @pytest.mark.asyncio
    async def test_live_multi_worker_stream_ceiling_and_tenant_isolation(self):
        client = await _require_live_redis()
        inst_a = uuid.uuid4()
        inst_b = uuid.uuid4()

        # Simulate 4 independent FastAPI Uvicorn worker processes sharing Redis
        workers = [InstitutionalStreamManager(max_concurrent=10, lease_ttl_seconds=30, use_redis=True) for _ in range(4)]
        key_a = workers[0]._build_stream_key(inst_a)
        key_b = workers[0]._build_stream_key(inst_b)
        acquired_a: list[tuple[InstitutionalStreamManager, StreamReservation]] = []
        acquired_b: list[tuple[InstitutionalStreamManager, StreamReservation]] = []

        try:
            async def _race_acquire(idx: int):
                mgr = workers[idx % 4]
                res = await mgr.acquire_reservation(inst_a)
                return mgr, res

            # Launch 25 simultaneous acquisitions across 4 independent worker instances
            results = await asyncio.gather(*[_race_acquire(i) for i in range(25)], return_exceptions=True)
            rejected = [r for r in results if isinstance(r, ConcurrentStreamLimitExceededError)]
            acquired_a = [r for r in results if not isinstance(r, Exception)]

            assert len(acquired_a) == 10
            assert len(rejected) == 15
            assert await workers[2].get_active_count_async(inst_a) == 10

            # Verify finite PEXPIRE is set (Redis --maxmemory-policy noeviction safety)
            pttl_a = await client.pttl(key_a)
            assert pttl_a > 0

            # Institution B must be completely unaffected
            res_b = await workers[1].acquire_reservation(inst_b)
            acquired_b.append((workers[1], res_b))
            assert res_b.active_count == 1
            assert await workers[3].get_active_count_async(inst_b) == 1

            # Cross-token ownership check: releasing a forged token must NOT free any slot
            forged = StreamReservation(
                institution_id=str(inst_a),
                reservation_token="forged-" + uuid.uuid4().hex,
                active_count=10,
                lease_ttl_seconds=30,
                mode="redis",
            )
            remaining_after_forged = await workers[0].release_reservation(forged)
            assert remaining_after_forged == 10

            # Releasing a valid reservation from another worker frees strictly 1 slot
            mgr_owner, lease_owner = acquired_a.pop()
            assert await workers[3].release_reservation(lease_owner) == 9
        finally:
            for mgr, lease in acquired_a + acquired_b:
                await mgr.release_reservation(lease)
            await client.delete(key_a, key_b)
            await redis_manager.close()

    @pytest.mark.asyncio
    async def test_live_abandoned_stream_lease_auto_expires_via_ttl(self):
        client = await _require_live_redis()
        inst_id = uuid.uuid4()
        worker_a = InstitutionalStreamManager(max_concurrent=1, lease_ttl_seconds=1, use_redis=True)
        worker_b = InstitutionalStreamManager(max_concurrent=1, lease_ttl_seconds=1, use_redis=True)
        redis_key = worker_a._build_stream_key(inst_id)

        try:
            # Worker A acquires sole slot and simulates crash (never calls release_reservation)
            crashed_lease = await worker_a.acquire_reservation(inst_id, lease_ttl_seconds=1)
            assert crashed_lease.mode == "redis"

            # Immediate attempt on Worker B is rejected
            with pytest.raises(ConcurrentStreamLimitExceededError):
                await worker_b.acquire_reservation(inst_id, lease_ttl_seconds=1)

            # Wait past 1s TTL lease expiration
            await asyncio.sleep(1.25)

            # Worker B automatically prunes abandoned entry & claims fresh slot
            recovered_lease = await worker_b.acquire_reservation(inst_id, lease_ttl_seconds=10)
            assert recovered_lease.active_count == 1
            assert coordination_metrics.snapshot()["stream_reservations_expired_reclaimed_total"] >= 1
            await worker_b.release_reservation(recovered_lease)
        finally:
            await client.delete(redis_key)
            await redis_manager.close()

    @pytest.mark.asyncio
    async def test_live_multi_worker_sliding_window_rate_limiter(self):
        client = await _require_live_redis()
        scope = f"live_rl_{uuid.uuid4().hex[:8]}"
        w1 = DistributedRateLimiter(scope=scope, requests_limit=4, window_seconds=15, use_redis=True)
        w2 = DistributedRateLimiter(scope=scope, requests_limit=4, window_seconds=15, use_redis=True)
        req = _make_req(peer_host="198.51.100.140")
        redis_key = w1.build_key(bucket_id="ip:198.51.100.140")

        try:
            # Split 4 requests evenly across independent worker objects
            await w1(req)
            await w2(req)
            await w1(req)
            await w2(req)

            # Verify finite TTL enforced in Redis
            assert await client.pttl(redis_key) > 0

            # 5th request on either worker is strictly rejected with 429
            with pytest.raises(HTTPException) as exc_info:
                await w2(req)
            assert exc_info.value.status_code == 429
            assert int(exc_info.value.headers["Retry-After"]) >= 1
        finally:
            await client.delete(redis_key)
            await redis_manager.close()

    @pytest.mark.asyncio
    async def test_live_distributed_coordination_lock_fencing(self):
        client = await _require_live_redis()
        lock_name = f"live_lock_{uuid.uuid4().hex[:8]}"
        lock_w1 = DistributedCoordinationLock(lock_name, ttl_seconds=10, fail_soft=False)
        lock_w2 = DistributedCoordinationLock(lock_name, ttl_seconds=10, fail_soft=False)
        redis_key = lock_w1.build_key()

        try:
            lease1 = await lock_w1.try_acquire()
            assert lease1 is not None
            assert await client.pttl(redis_key) > 0

            # Worker 2 cannot acquire while Worker 1 holds the lease
            assert await lock_w2.try_acquire() is None

            # Worker 2's fake lease cannot delete Worker 1's lock
            fake_lease = type(lease1)(key=redis_key, token="wrong-token", ttl_ms=10000, mode="redis")
            assert await lock_w2.release(fake_lease) is False
            assert await client.exists(redis_key) == 1

            # Owner cleanly releases, freeing lock for Worker 2
            assert await lock_w1.release(lease1) is True
            lease2 = await lock_w2.try_acquire()
            assert lease2 is not None
            await lock_w2.release(lease2)
        finally:
            await client.delete(redis_key)
            await redis_manager.close()
